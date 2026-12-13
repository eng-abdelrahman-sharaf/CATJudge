"""
FreeExploreJudge -- free-exploration QA agent for a single project

Key differences from CatJudge:
- no task / test_case / expected_result
- the first turn injects only project_doc
- the answer is either PASS (no bugs) or NOT_PASS (bugs found)
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import os
import re
import time
from collections import defaultdict
from typing import Optional

from ..llm .openai_compatible_utils import (
    COST_TOKEN_KEYS,
    empty_cost_tokens,
    format_message,
    remove_images_from_messages,
)
from ..tools import CatJudgeService, PLAYWRIGHT_TOOLS
from ._internal_dispatch import (
    SUPPORTED_API_PROVIDERS,
    parse_usage_v2,
    route_format_v2,
    send_one_request_v2,
)
from .prompts import BUG_CONFIRM_PROMPT, FREE_EXPLORE_PROMPT


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def format_time(seconds):
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


def extract_bug_report(text: str) -> dict | None:
    """Extract the ```json block from an assistant response and parse it.

    Returns None if no valid JSON block found.
    """
    if not text:
        return None
    pattern = r"```json\s*\n?(.*?)\n?\s*```"
    match = re.search(pattern, text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except (json.JSONDecodeError, TypeError):
        return None


        # ============================================================================
        # FreeExploreJudge -- single project exploratory QA agent
        # ============================================================================
SCENARIO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "add_scenario",
            "description": "Save a newly discovered test scenario to the persistent scenarios.json file with status 'pending'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short, unique title for the scenario.",
                    },
                    "description": {
                        "type": "string",
                        "description": "What this scenario tests (user flow, edge case, or state).",
                    },
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered steps to execute this scenario.",
                    },
                },
                "required": ["title", "description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_scenario_result",
            "description": "Record the test result of a scenario in the persistent scenarios.json file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Title of the scenario (must match an existing scenario, or a new one will be created).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["passed", "failed", "skipped"],
                        "description": "Outcome of checking the scenario.",
                    },
                    "result": {
                        "type": "string",
                        "description": "Summary of what happened when testing the scenario, including any bug details if failed.",
                    },
                },
                "required": ["title", "status", "result"],
            },
        },
    },
]


class FreeExploreJudge:
    """Run free-exploration QA against a single project."""

    _SETUP_MAX_RETRIES = 3
    _SETUP_RETRY_DELAY = 5

    _SCREENSHOT_BACKENDS = {
        "pyautogui": "pyautogui_screenshot",
        "playwright": "playwright_screenshot",
    }

    def __init__(
        self,
        session_id: str,
        log_dir: str,
        project_info: dict,
        model: str = "aws.claude-opus-4.5",
    api_provider :str ="openai_compatible",
        vllm_base_url: str | None = None,
        max_iter: int = 30,
        max_snapshots: int = 1,
        tool_execution_interval: float = 0.1,
        enable_time_control: bool = False,
        enable_debug_log: bool = True,
        enable_readtimeout_handle: bool = True,
        enable_last_screenshot_only: bool = False,
        generation_kwargs: dict | None = None,
        server_url: str | None = None,
        screenshot_backend: str = "playwright",
        enable_bug_confirm: bool = False,
        bug_confirm_max_iter: int = 20,
        bug_confirm_model: str | None = None,
    ) -> None:
        if api_provider not in SUPPORTED_API_PROVIDERS:
            raise ValueError(
                f"Unknown api_provider: {api_provider!r}, "
                f"expected one of {SUPPORTED_API_PROVIDERS}"
            )
        self.model = model
        self.api_provider = api_provider
        # base_url for the vLLM backend; only used when api_provider == 'vllm'.
        # None falls back to vllm_serve_api_utils.DEFAULT_VLLM_BASE_URL.
        self.vllm_base_url = vllm_base_url
        self.generation_kwargs = generation_kwargs

        self.max_iter = max_iter
        self.enable_bug_confirm = enable_bug_confirm
        self.bug_confirm_max_iter = bug_confirm_max_iter
        self.bug_confirm_model = bug_confirm_model
        self.screenshot_backend = screenshot_backend
        self.max_snapshots = max_snapshots
        self.tool_execution_interval = tool_execution_interval
        self.enable_time_control = enable_time_control
        self.enable_debug_log = enable_debug_log
        self.enable_readtimeout_handle = enable_readtimeout_handle
        self.enable_last_screenshot_only = enable_last_screenshot_only
        self.snapshot_fields = ["interaction", "iter", "total_requests.ideal"]

        self.session_id = session_id
        self.project_info = project_info
        project_name = project_info["project_name"]

        # log & monitor
        self.log_dir = {
            "root": os.path.join(log_dir, project_name),
            "trajectory": os.path.join(log_dir, project_name, "trajectory.json"),
            "media": os.path.join(log_dir, project_name, "media"),
            "summary": os.path.join(log_dir, project_name, "summary.json"),
            "log": os.path.join(log_dir, project_name, "info.log"),
            "trajectory_confirm": os.path.join(log_dir, project_name, "trajectory_confirm.json"),
            "media_confirm": os.path.join(log_dir, project_name, "media_confirm"),
            "scenarios": os.path.join(log_dir, project_name, "scenarios.json"),
        }
        os.makedirs(self.log_dir["media"], exist_ok=True)

        self.interaction = [{"role": "system", "content": FREE_EXPLORE_PROMPT}]
        self.screenshot_paths: list[str] = []
        self.screenshot_cnt = 0
        self.iter = 0
        self.total_requests = {"ideal": 0, "actual": 0}
        self.total_tokens = empty_cost_tokens()
        self.total_tool_calls = 0
        self.tool_frequency = defaultdict(int)
        self.time = {"total_time": 0, "agent_workflow_time": 0}
        self.test_summary = "Exploration Not Complete."
        self.test_result = None
        self.bug_confirm_report: dict | None = None
        self.snapshots: dict = {}
        self.readtimeout_cnt = {"current": 0, "limit": 5}
        self.logger = logging.getLogger(self.__class__.__name__)

        # service
        service_kwargs = {}
        if server_url is not None:
            service_kwargs["server_url"] = server_url
        self.service = CatJudgeService(**service_kwargs)
        self.tools = list(PLAYWRIGHT_TOOLS) + SCENARIO_TOOLS

        # ------------------------------------------------------------------
        # Snapshot management
        # ------------------------------------------------------------------
    def _save_snapshot(self, fields=None):
        target_fields = fields if fields is not None else self.snapshot_fields
        snapshot = {}
        for field in target_fields:
            if field not in self.snapshot_fields:
                continue
            top = field.split(".")[0]
            snapshot[top] = copy.deepcopy(getattr(self, top))
        if len(self.snapshots) >= self.max_snapshots:
            del self.snapshots[min(self.snapshots.keys())]
        self.snapshots[self.iter] = snapshot

    def _restore_snapshot(self, target_iter, fields=None):
        if target_iter not in self.snapshots:
            raise KeyError(f"No snapshot at iter={target_iter}")
        snapshot = self.snapshots[target_iter]
        target_fields = fields if fields is not None else list(snapshot.keys())
        for field in target_fields:
            parts = field.split(".")
            top = parts[0]
            if top not in snapshot:
                continue
            if len(parts) == 1:
                setattr(self, top, copy.deepcopy(snapshot[top]))
            else:
                getattr(self, top)[parts[1]] = copy.deepcopy(snapshot[top][parts[1]])

                # ------------------------------------------------------------------
                # Setup with retry
                # ------------------------------------------------------------------
    def _precleanup_environment(self):
        """Kill leftover server processes from an upstream stage before setup.

        A coding agent often self-tests with something like ``nohup node
        server.js &`` and forgets the final kill, leaving a process listening on
        the target port. It belongs to no catjudge session, so session-level
        cleanup misses it and the *first* setup hits ``EADDRINUSE``; retrying
        only re-hits the same foreign process, so all three attempts fail and
        free_explore produces nothing.

        Never raises: this is a best-effort fallback, and setup must proceed even
        if the server is too old to expose the endpoint.
        """
        from ..env import client as _client

        try:
            result = _client.env_precleanup(
                tear_down_commands=self.project_info.get("tear_down_commands"),
                project_path=self.project_info.get("project_path"),
                project_url=self.project_info.get("project_url"),
                server_url=self.service.server_url,
                timeout=self.service.timeout,
            )
            self.logger.info(
                "[%s] pre-setup cleanup: %s",
                self.project_info["project_name"], result.get("detail", result),
            )
            if result.get("port_freed") is False:
                self.logger.warning(
                    "[%s] pre-setup cleanup could NOT free port %s — "
                    "setup will likely fail with EADDRINUSE",
                    self.project_info["project_name"], result.get("port"),
                )
        except Exception as e:
            self.logger.warning(
                "[%s] pre-setup cleanup skipped (%s): %s",
                self.project_info["project_name"], type(e).__name__, e,
            )

    def _setup_with_retry(self):
        import requests as _requests
        from ..env import client as _client

        last_exc = None
        project_name = self.project_info["project_name"]

        # Clear upstream leftovers before the first setup (see _precleanup_environment).
        self._precleanup_environment()

        for attempt in range(1, self._SETUP_MAX_RETRIES + 1):
            try:
                html_file = (
                    project_name + ".html"
                    if not self.project_info.get("project_url")
                    else None
                )
                self.service.setup(
                    task_name=project_name,  # free explore: task_name = project_name
                    html_file=html_file,
                    session_id=self.session_id,
                    enable_video=False,
                    project_url=self.project_info.get("project_url"),
                    project_path=self.project_info.get("project_path"),
                    set_up_commands=self.project_info.get("set_up_commands"),
                    tear_down_commands=self.project_info.get("tear_down_commands"),
                )
                return
            except _requests.exceptions.HTTPError as e:
                last_exc = e
                status_code = e.response.status_code if e.response is not None else 0
                if status_code == 400 and "already exists" in str(e.response.text).lower():
                    self.logger.warning(
                        "[%s] session %s already exists (attempt %d/%d), closing stale session...",
                        project_name, self.session_id, attempt, self._SETUP_MAX_RETRIES,
                    )
                    try:
                        _client.session_close(
                            session_id=self.session_id,
                            server_url=self.service.server_url,
                            timeout=self.service.timeout,
                        )
                    except Exception:
                        pass
                elif status_code < 500:
                    raise
                else:
                    self.logger.warning(
                        "[%s] setup HTTP %d (attempt %d/%d): %s",
                        project_name, status_code, attempt, self._SETUP_MAX_RETRIES, e,
                    )
            except (_requests.exceptions.ConnectionError, _requests.exceptions.Timeout) as e:
                last_exc = e
                self.logger.warning(
                    "[%s] setup connection error (attempt %d/%d): %s",
                    project_name, attempt, self._SETUP_MAX_RETRIES, e,
                )
            except RuntimeError as e:
                last_exc = e
                self.logger.warning(
                    "[%s] browser open failed (attempt %d/%d): %s",
                    project_name, attempt, self._SETUP_MAX_RETRIES, e,
                )
            if attempt < self._SETUP_MAX_RETRIES:
                time.sleep(self._SETUP_RETRY_DELAY)
                # Clean again before retrying: the failed attempt may itself have
                # left a half-dead listener (set_up_commands started the server
                # but the health check never passed).
                self._precleanup_environment()

        raise last_exc

        # ------------------------------------------------------------------
        # Screenshot
        # ------------------------------------------------------------------
    def _take_screenshot(self, number, max_retries=3, retry_delay=2):
        """Take a screenshot via the service method for self.screenshot_backend."""
        method_name = self._SCREENSHOT_BACKENDS.get(self.screenshot_backend, "playwright_screenshot")
        screenshot_fn = getattr(self.service, method_name)
        media_dir = self.log_dir["media_confirm"] if getattr(self, "_confirm_phase", False) else self.log_dir["media"]
        screenshot_path = os.path.join(
            media_dir, f"test_{self.session_id}_{number}.png"
        )
        screenshot_result = None
        for attempt in range(1, max_retries + 1):
            try:
                screenshot_result = screenshot_fn(path=screenshot_path)
            except Exception as e:
                self.logger.warning(
                    "Screenshot attempt %d/%d raised exception for '%s': %s. %s",
                    attempt, max_retries, number, e,
                    f"Retrying in {retry_delay}s..." if attempt < max_retries else "No more retries.",
                )
                if attempt < max_retries:
                    time.sleep(retry_delay)
                    continue
                raise

            screenshot_path_real = screenshot_result.get('path') or screenshot_path

            if screenshot_result.get('success', False) and screenshot_path_real and os.path.isfile(screenshot_path_real):
                if screenshot_path_real != screenshot_path:
                    self.logger.warning(
                        "Screenshot path mismatch: expected %s, got %s. Using actual path.",
                        screenshot_path, screenshot_path_real,
                    )
                    screenshot_path = screenshot_path_real
                break

            self.logger.warning(
                "Screenshot attempt %d/%d failed for '%s': %s. %s",
                attempt, max_retries, number,
                screenshot_result.get('error', 'unknown error'),
                f"Retrying in {retry_delay}s..." if attempt < max_retries else "No more retries.",
            )
            if attempt < max_retries:
                time.sleep(retry_delay)
        else:
            error_detail = screenshot_result.get('error', 'unknown error') if screenshot_result else 'no result'
            raise RuntimeError(
                f"Screenshot failed after {max_retries} attempts for "
                f"'{number}' (session={self.session_id}): {error_detail}"
            )

        self.screenshot_paths.append(screenshot_path)
        self.screenshot_cnt += 1
        return encode_image(screenshot_path)

        # ------------------------------------------------------------------
        # Core loop
        # ------------------------------------------------------------------
    def run(self) -> dict:
        self.time["total_time"] = time.time()
        setup_done = False
        project_name = self.project_info["project_name"]

        try:
            self._setup_with_retry()
            setup_done = True
            self.service.set_server_debug_log(self.enable_debug_log)
            self.service.set_client_debug_log(self.enable_debug_log)

            self.service.recording_control(
                "start",
                os.path.join(self.log_dir["media"], f"test_{self.session_id}.mp4"),
            )
            if self.enable_time_control:
                self.service.time_pause()
            self._take_screenshot("initial")

            self.time["agent_workflow_time"] = time.time()

            while True:
                try:
                    self._save_snapshot(fields=self.snapshot_fields)
                    if self._run_one_iteration():
                        break

                    if self.max_iter != -1 and self.iter >= self.max_iter:
                        self.logger.warning("[%s] reached max-iter limit: %d", project_name, self.max_iter)
                        self.test_summary = f"Interrupted by MAX_ITER_LIMIT ({self.max_iter})."
                        self.test_result = "Failed"
                        break

                except Exception as exc:
                    if (
                        self.enable_readtimeout_handle
                        and "read timed out" in str(exc).lower()
                        and self.readtimeout_cnt["current"] < self.readtimeout_cnt["limit"]
                    ):
                        self.logger.warning("[%s] read timeout at iter %d, reverting...", project_name, self.iter)
                        self.readtimeout_cnt["current"] += 1
                        self._restore_snapshot(target_iter=self.iter, fields=["interaction", "iter", "total_requests.ideal"])
                        continue
                    elif "read timed out" in str(exc).lower():
                        self.test_summary = f"Interrupted by READ_TIME_OUT: limit {self.readtimeout_cnt['limit']}."
                    else:
                        self.logger.error("[%s] exception: %s", project_name, exc)
                        self.test_summary = f"Interrupted by EXCEPTION ({exc})."
                    self.test_result = "Failed"
                    break

            self.time["agent_workflow_time"] = time.time() - self.time["agent_workflow_time"]

            # Bug confirm phase: teardown + fresh setup + confirm loop
            if self.enable_bug_confirm and setup_done:
                explore_bug_report = extract_bug_report(self.test_summary)
                if explore_bug_report and explore_bug_report.get("bugs"):
                    try:
                        self._run_bug_confirm(explore_bug_report)
                        setup_done = False  # _run_bug_confirm already did teardown
                    except Exception as exc:
                        self.logger.error("[%s] bug confirm phase exception: %s", project_name, exc)
                        self.bug_confirm_report = None

        finally:
            if setup_done:
                try:
                    self.service.recording_control(
                        "stop",
                        os.path.join(self.log_dir["media"], f"test_{self.session_id}.mp4"),
                    )
                except Exception as e:
                    self.logger.warning("recording_control('stop') failed: %s", e)
                try:
                    self.service.teardown()
                except Exception as e:
                    self.logger.warning("teardown() failed: %s", e)

        self.time["total_time"] = time.time() - self.time["total_time"]
        self._save_trajectory()
        self._save_summary()
        return self._get_summary()

        # ------------------------------------------------------------------
        # Bug Confirm phase
        # ------------------------------------------------------------------
    def _run_bug_confirm(self, bug_report: dict) -> None:
        """Teardown current session, setup fresh env, and run a confirm agent."""
        project_name = self.project_info["project_name"]
        self.logger.info("[%s] starting bug confirm phase", project_name)

        # Teardown the explore session
        try:
            self.service.recording_control(
                "stop",
                os.path.join(self.log_dir["media"], f"test_{self.session_id}.mp4"),
            )
        except Exception as e:
            self.logger.warning("recording_control('stop') before confirm failed: %s", e)
        try:
            self.service.teardown()
        except Exception as e:
            self.logger.warning("teardown() before confirm failed: %s", e)

            # Save explore trajectory before resetting state
        self._save_trajectory()

        # Reset agent state for confirm phase
        self._explore_model = self.model  # save original model
        if self.bug_confirm_model:
            self.model = self.bug_confirm_model

        self.interaction = [{"role": "system", "content": BUG_CONFIRM_PROMPT}]
        self.iter = 0
        self.test_result = None
        self.test_summary = "Bug Confirmation Not Complete."
        self.snapshots = {}
        self.readtimeout_cnt = {"current": 0, "limit": 5}
        self.screenshot_paths = []
        self.screenshot_cnt = 0

        # Switch log paths to confirm variants
        self._confirm_phase = True
        os.makedirs(self.log_dir["media_confirm"], exist_ok=True)

        # Setup fresh session
        self._setup_with_retry()
        self.service.set_server_debug_log(self.enable_debug_log)
        self.service.set_client_debug_log(self.enable_debug_log)

        self.service.recording_control(
            "start",
            os.path.join(self.log_dir["media_confirm"], f"test_{self.session_id}_confirm.mp4"),
        )
        if self.enable_time_control:
            self.service.time_pause()
        self._take_screenshot("confirm_initial")

        # Inject bug report as first user message (no project doc)
        bug_report_str = json.dumps(bug_report, indent=2, ensure_ascii=False)
        user_prompt = (
            "Below is a bug report from a previous exploratory QA session. "
            "Please reproduce and confirm each bug.\n\n"
            f"```json\n{bug_report_str}\n```"
        )
        self.interaction = format_message(
            user_prompt,
            image_path=self.screenshot_paths[-1],
            history=self.interaction,
        )

        # Run confirm loop (reuse _run_one_iteration)
        confirm_max_iter = self.bug_confirm_max_iter
        while True:
            try:
                self._save_snapshot(fields=self.snapshot_fields)
                if self._run_one_iteration():
                    break

                if confirm_max_iter != -1 and self.iter >= confirm_max_iter:
                    self.logger.warning(
                        "[%s] bug confirm reached max-iter limit: %d", project_name, confirm_max_iter
                    )
                    self.test_summary = f"Bug confirm interrupted by MAX_ITER_LIMIT ({confirm_max_iter})."
                    self.test_result = "Failed"
                    break

            except Exception as exc:
                if (
                    self.enable_readtimeout_handle
                    and "read timed out" in str(exc).lower()
                    and self.readtimeout_cnt["current"] < self.readtimeout_cnt["limit"]
                ):
                    self.logger.warning("[%s] confirm read timeout at iter %d, reverting...", project_name, self.iter)
                    self.readtimeout_cnt["current"] += 1
                    self._restore_snapshot(target_iter=self.iter, fields=["interaction", "iter", "total_requests.ideal"])
                    continue
                elif "read timed out" in str(exc).lower():
                    self.test_summary = f"Bug confirm interrupted by READ_TIME_OUT: limit {self.readtimeout_cnt['limit']}."
                else:
                    self.logger.error("[%s] confirm exception: %s", project_name, exc)
                    self.test_summary = f"Bug confirm interrupted by EXCEPTION ({exc})."
                self.test_result = "Failed"
                break

                # Stop recording for confirm phase
        try:
            self.service.recording_control(
                "stop",
                os.path.join(self.log_dir["media_confirm"], f"test_{self.session_id}_confirm.mp4"),
            )
        except Exception as e:
            self.logger.warning("recording_control('stop') confirm failed: %s", e)

            # Teardown confirm session (final teardown in run() will be a safe no-op)
        try:
            self.service.teardown()
        except Exception as e:
            self.logger.warning("teardown() confirm failed: %s", e)

            # Parse confirm report
        self.bug_confirm_report = extract_bug_report(self.test_summary)

        # Save confirm trajectory
        self._save_trajectory_confirm()

        # Restore original model and phase flag
        self.model = self._explore_model
        self._confirm_phase = False

    def _save_trajectory_confirm(self):
        with open(self.log_dir["trajectory_confirm"], "w") as f:
            trajectory = remove_images_from_messages(self.interaction, self.screenshot_paths)
            json.dump(trajectory, f, indent=4, ensure_ascii=False)
            f.write(
                f"\n\n--- Stats (Bug Confirm) ---\n"
                f"Iterations: {self.iter}/{self.bug_confirm_max_iter}\n"
                f"Result: {self.test_result}\n"
                f"Summary: {self.test_summary}\n"
            )

    def _run_one_iteration(self) -> bool:
        project_name = self.project_info["project_name"]

        if self.iter == 0:
            # First turn: inject project_doc.
            doc_path = self.project_info["project_path"] + "/project_doc/project_doc.md"
            try:
                with open(doc_path, "r", encoding="utf-8") as f:
                    doc_str = f.read()
            except FileNotFoundError:
                doc_str = "(Project documentation not found.)"

            user_prompt = "Project Documentation:\n" + doc_str
            existing_scenarios = self._load_scenarios()
            if existing_scenarios:
                user_prompt += (
                    "\n\nExisting Scenarios (resuming from previous run — "
                    "continue with 'pending' scenarios and discover any remaining ones; "
                    "do not re-test already completed scenarios):\n"
                    + json.dumps(existing_scenarios, indent=2, ensure_ascii=False)
                )

            self.interaction = format_message(
                user_prompt,
                image_path=self.screenshot_paths[-1],
                history=self.interaction,
            )

        self.interaction = route_format_v2(
            self.api_provider,
            model=self.model,
            messages=self.interaction,
            reasoning_content=getattr(self, "_last_reasoning_content", None),
        )
        response, tool_calls, usage, actual_requests_num, reasoning_content = (
            send_one_request_v2(
                self.api_provider,
                self.model,
                self.interaction,
                tools=self.tools,
                vllm_base_url=self.vllm_base_url,
                **(self.generation_kwargs or {}),
            )
        )
        # Cache this turn's reasoning_content; next turn
        # route_format_for_different_models decides, per model, whether to write it
        # back onto the previous assistant tool_call message.
        self._last_reasoning_content = reasoning_content
        self.total_requests["ideal"] += 1
        self.total_requests["actual"] += actual_requests_num
        cost_tokens = parse_usage_v2(self.api_provider, usage)
        for k in COST_TOKEN_KEYS:
            self.total_tokens[k] += cost_tokens[k]

        if tool_calls:
            self.interaction += [{"role": "assistant", "content": response, "tool_calls": tool_calls}]
            tool_call_results = self._execute_tool_calls(tool_calls)
            self.interaction += tool_call_results
            if self.test_result is not None:
                self.test_summary = response
                # Fallback: if current response has no bug report, search backward
                # through conversation history for the turn that contains it
                if self.test_result.upper() == "NOT_PASS" and not extract_bug_report(response):
                    for msg in reversed(self.interaction):
                        if msg.get("role") == "assistant" and extract_bug_report(msg.get("content", "")):
                            self.test_summary = msg["content"]
                            break
                return True
        else:
            self.interaction += [{"role": "assistant", "content": response}]

        if self.enable_last_screenshot_only:
            self.interaction = remove_images_from_messages(self.interaction, keep_latest_images=1)

        self.iter += 1
        return False

        # ------------------------------------------------------------------
        # Tool execution
        # ------------------------------------------------------------------
    def _load_scenarios(self) -> list[dict]:
        """Load persisted scenarios from scenarios.json if it exists."""
        path = self.log_dir["scenarios"]
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_scenarios(self, scenarios: list[dict]) -> None:
        """Persist scenarios to scenarios.json."""
        with open(self.log_dir["scenarios"], "w", encoding="utf-8") as f:
            json.dump(scenarios, f, indent=2, ensure_ascii=False)

    def _handle_add_scenario(self, args: dict) -> str:
        """Add a new scenario to scenarios.json if not already present."""
        scenarios = self._load_scenarios()
        title = args.get("title", "").strip()
        for existing in scenarios:
            if existing.get("title") == title:
                return json.dumps({"status": "already_exists", "scenario": existing})
        entry = {
            "id": len(scenarios) + 1,
            "title": title,
            "description": args.get("description", ""),
            "steps": args.get("steps", []),
            "status": "pending",
            "result": None,
        }
        scenarios.append(entry)
        self._save_scenarios(scenarios)
        return json.dumps({"status": "added", "scenario": entry})

    def _handle_record_scenario_result(self, args: dict) -> str:
        """Update an existing scenario's result in scenarios.json (or create if missing)."""
        scenarios = self._load_scenarios()
        title = args.get("title", "").strip()
        status = args.get("status", "passed")
        result = args.get("result", "")
        for existing in scenarios:
            if existing.get("title") == title:
                existing["status"] = status
                existing["result"] = result
                self._save_scenarios(scenarios)
                return json.dumps({"status": "updated", "scenario": existing})
        entry = {
            "id": len(scenarios) + 1,
            "title": title,
            "description": "",
            "steps": [],
            "status": status,
            "result": result,
        }
        scenarios.append(entry)
        self._save_scenarios(scenarios)
        return json.dumps({"status": "created_and_updated", "scenario": entry})

    def _execute_one_tool_call(self, tool_call):
        tool_call_id = tool_call["id"]
        tool_name = tool_call["function"]["name"]
        tool_arguments = json.loads(tool_call["function"]["arguments"])

        if tool_name == "answer":
            self.test_result = tool_arguments["judgement"].upper()
            return {"role": "tool", "tool_call_id": tool_call_id, "content": self.test_result}
        if tool_name == "add_scenario":
            return {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": self._handle_add_scenario(tool_arguments),
            }
        if tool_name == "record_scenario_result":
            return {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": self._handle_record_scenario_result(tool_arguments),
            }

        self.total_tool_calls += 1
        self.tool_frequency[tool_name] += 1

        if self.enable_time_control:
            self.service.time_resume()
            try:
                result = getattr(self.service, tool_name)(**tool_arguments)
                self.service.time_fast_forward(1000 * self.tool_execution_interval)
            finally:
                try:
                    self.service.time_pause()
                except Exception:
                    pass
        elif tool_name in ("time_fast_forward", "wait"):
            self.service.playwright_wait_for_timeout(tool_arguments["milliseconds"])
            result = {"success": True}
            self.service.playwright_wait_for_timeout(self.tool_execution_interval * 1000)
        else:
            try:
                result = getattr(self.service, tool_name)(**tool_arguments)
            except AttributeError:
                result = {"success": False, "message": "Unknown Tool."}
            except Exception as e:
                result = {"success": False, "message": tool_name + " got an " + str(e).split("got an ")[-1]}
            else:
                self.service.playwright_wait_for_timeout(self.tool_execution_interval * 1000)

        base64_image = self._take_screenshot(self.iter)

        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": [
                {"type": "text", "text": json.dumps(result)},
                {
                    "type": "image_url",
                    "image_url": {
                        "detail": "auto",
                        "url": f"data:image/png;base64,{base64_image}",
                    },
                },
            ],
        }

    def _execute_tool_calls(self, tool_calls):
        return [self._execute_one_tool_call(tc) for tc in tool_calls]

        # ------------------------------------------------------------------
        # Persistence
        # ------------------------------------------------------------------
    def _save_trajectory(self):
        with open(self.log_dir["trajectory"], "w") as f:
            trajectory = remove_images_from_messages(self.interaction, self.screenshot_paths)
            json.dump(trajectory, f, indent=4, ensure_ascii=False)
            f.write(
                f"\n\n--- Stats ---\n"
                f"Iterations: {self.iter}/{self.max_iter}\n"
                f"Result: {self.test_result}\n"
                f"Summary: {self.test_summary}\n"
                f"Requests: {self.total_requests}\n"
                f"Tokens: {self.total_tokens}\n"
                f"Tool calls: {self.total_tool_calls}\n"
                f"Tool frequency: {dict(self.tool_frequency)}\n"
                f"Time: {self.time}\n"
            )

    def _get_summary(self) -> dict:
        bug_report = extract_bug_report(self.test_summary)
        bug_count = len(bug_report.get("bugs", [])) if bug_report else 0

        # If bug confirm was run, use confirmed bugs for final count
        confirmed_bug_count = None
        if self.bug_confirm_report is not None:
            confirmed_bugs = self.bug_confirm_report.get("confirmed_bugs", [])
            confirmed_bug_count = len(confirmed_bugs)

        summary = {
            "test": {
                "total_iter": f"{self.iter}/{self.max_iter}",
                "summary": self.test_summary,
                "result": self.test_result,
                "bug_report": bug_report,
                "bug_count": bug_count,
            },
            "cost": {
                "total_requests": self.total_requests,
                "total_tokens": self.total_tokens,
                "total_time": self.time,
                "rpm": (
                    self.total_requests["actual"] / (self.time["total_time"] / 60)
                    if self.time["total_time"] > 0
                    else 0.0
                ),
            },
            "tools": {
                "total_calls": self.total_tool_calls,
                "tool_frequency": dict(self.tool_frequency),
            },
        }

        if self.bug_confirm_report is not None:
            summary["test"]["bug_confirm_report"] = self.bug_confirm_report
            summary["test"]["confirmed_bug_count"] = confirmed_bug_count

        return summary

    def _save_summary(self):
        with open(self.log_dir["summary"], "w") as f:
            json.dump(self._get_summary(), f, indent=4, ensure_ascii=False)
