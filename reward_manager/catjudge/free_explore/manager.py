"""
FreeExploreManager -- multi-project orchestration (single server / docker pool)

Differences from the original implementation:
- The ``prepared_data``-keyword pickle dataset loading is gone; callers pass
  projects explicitly via ``load_projects(project_list=[Project(...), ...])``.
- No CLI / argparse entry point.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

from tqdm import tqdm

from ..llm.openai_compatible_utils import COST_TOKEN_KEYS, empty_cost_tokens
from ._internal_dispatch import SUPPORTED_API_PROVIDERS
from .judge import FreeExploreJudge, format_time
from .schema import Project


class FreeExploreManager:
    """Drive free exploration over many projects, in single-server or multi-Docker mode."""

    def __init__(
        self,
        log_dir: str = "./logs",
        max_workers: int = 4,
        model: str = "aws.claude-opus-4.5",
        api_provider: str = "openai_compatible",
        vllm_base_url: str | None = None,
        max_iter: int = 30,
        tool_execution_interval: float = 1.2,
        enable_time_control: bool = False,
        enable_debug_log: bool = True,
        enable_last_screenshot_only: bool = False,
        generation_kwargs: dict | None = None,
        server_url: str | None = None,
        server_urls: List[str] | None = None,
        resume_from_checkpoint: bool = False,
        rerun_failed: bool = False,
        try_until_success: bool = False,
        screenshot_backend: str = "playwright",
        enable_bug_confirm: bool = False,
        bug_confirm_model: str | None = None,
    ) -> None:
        self.log_dir = {
            "root": log_dir,
            "summary": os.path.join(log_dir, "manager_detailed_report.json"),
            "result": os.path.join(log_dir, "manager_statistics_report.json"),
        }
        os.makedirs(self.log_dir["root"], exist_ok=True)
        self.max_workers = max_workers

        if api_provider not in SUPPORTED_API_PROVIDERS:
            raise ValueError(
                f"Unknown api_provider: {api_provider!r}, "
                f"expected one of {SUPPORTED_API_PROVIDERS}"
            )
        self.model = model
        self.api_provider = api_provider
        self.vllm_base_url = vllm_base_url
        self.max_iter = max_iter
        self.tool_execution_interval = tool_execution_interval
        self.enable_time_control = enable_time_control
        self.enable_debug_log = enable_debug_log
        self.enable_last_screenshot_only = enable_last_screenshot_only
        self.generation_kwargs = generation_kwargs or {}
        self.server_url = server_url
        self.server_urls = server_urls
        self._results_lock = threading.Lock()
        self.resume_from_checkpoint = resume_from_checkpoint
        self.rerun_failed = rerun_failed
        self.enable_bug_confirm = enable_bug_confirm
        self.bug_confirm_model = bug_confirm_model
        self.try_until_success = try_until_success
        self.screenshot_backend = screenshot_backend

        self.projects: List[Project] = []
        self.results: Dict[str, dict] = {}  # {project_name: summary_dict}
        self.statistics = "Not finished yet."
        self.parallel_time = 0.0

        self.logger = logging.getLogger(self.__class__.__name__)

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------
    def load_projects(self, project_list: List[Project]) -> None:
        """Load the list of projects to explore.

        Unlike the original implementation, only an explicit ``project_list`` is
        accepted. Unpickle your own dataset and build ``Project`` objects
        yourself, caller-side.
        """
        self.projects = list(project_list)

    # ------------------------------------------------------------------
    # Resume helpers
    # ------------------------------------------------------------------
    def _should_skip_project(self, project_name: str) -> bool:
        summary_path = os.path.join(self.log_dir["root"], project_name, "summary.json")
        if not os.path.isfile(summary_path):
            return False
        try:
            with open(summary_path) as f:
                summary = json.load(f)
            result = summary.get("test", {}).get("result", "")
            if self.rerun_failed:
                return result.upper() != "FAILED"
            return result is not None and result != ""
        except Exception:
            return False

    def _load_existing_result(self, project_name: str) -> dict | None:
        summary_path = os.path.join(self.log_dir["root"], project_name, "summary.json")
        if not os.path.isfile(summary_path):
            return None
        try:
            with open(summary_path) as f:
                return json.load(f)
        except Exception:
            return None

    def _clean_project_dir(self, project_name: str):
        project_dir = os.path.join(self.log_dir["root"], project_name)
        media_dir = os.path.join(project_dir, "media")
        if os.path.isdir(media_dir):
            shutil.rmtree(media_dir)
        for fname in ("summary.json", "trajectory.json"):
            fpath = os.path.join(project_dir, fname)
            if os.path.isfile(fpath):
                os.remove(fpath)

    # ------------------------------------------------------------------
    # Single project execution
    # ------------------------------------------------------------------
    def _run_single_project(self, project: Project, server_url: str | None = None) -> dict:
        session_id = uuid.uuid4().hex[:12]
        effective_url = server_url if server_url is not None else self.server_url

        project_info = {
            "project_name": project.project_name,
            "project_path": project.project_path,
            "project_prompt": project.project_prompt,
            "project_url": project.project_url,
            "set_up_commands": project.set_up_commands,
            "tear_down_commands": project.tear_down_commands,
        }

        judge = FreeExploreJudge(
            session_id=session_id,
            log_dir=self.log_dir["root"],
            project_info=project_info,
            model=self.model,
            api_provider=self.api_provider,
            vllm_base_url=self.vllm_base_url,
            max_iter=self.max_iter,
            tool_execution_interval=self.tool_execution_interval,
            enable_time_control=self.enable_time_control,
            enable_debug_log=self.enable_debug_log,
            enable_last_screenshot_only=self.enable_last_screenshot_only,
            generation_kwargs=self.generation_kwargs,
            server_url=effective_url,
            screenshot_backend=self.screenshot_backend,
            enable_bug_confirm=self.enable_bug_confirm,
            bug_confirm_model=self.bug_confirm_model,
        )

        self.logger.info("[%s] starting exploration (session=%s, server=%s)", project.project_name, session_id, effective_url)
        return judge.run()

    # ------------------------------------------------------------------
    # Pool worker for multi-Docker mode
    # ------------------------------------------------------------------
    def _pool_worker(self, ip_pool: queue.Queue, project_q: queue.Queue, pbar: tqdm) -> None:
        while True:
            try:
                item = project_q.get_nowait()
            except queue.Empty:
                return

            project_name, project = item
            server_url = ip_pool.get()
            self.logger.info("[%s] dispatched to %s", project_name, server_url)
            try:
                summary = self._run_single_project(project, server_url=server_url)
            except Exception as exc:
                self.logger.error("[%s] exception on %s: %s", project_name, server_url, exc, exc_info=True)
                summary = {
                    "test": {"result": "Failed", "summary": f"Manager-level exception: {exc}",
                             "bug_report": None, "bug_count": 0},
                }
            finally:
                ip_pool.put(server_url)

            with self._results_lock:
                self.results[project_name] = summary

            result_str = summary.get("test", {}).get("result", "Unknown")
            pbar.set_postfix_str(f"{project_name}@{server_url.split('//')[-1]} → {result_str}")
            pbar.update(1)
            project_q.task_done()

    # ------------------------------------------------------------------
    # Main orchestration
    # ------------------------------------------------------------------
    def run_all(self) -> Dict[str, dict]:
        if not self.projects:
            self.logger.warning("No projects loaded.")
            return {}

        enable_filter = self.resume_from_checkpoint or self.rerun_failed

        # Filter out already-completed projects.
        pending_projects: List[Project] = []
        skipped = 0
        for project in self.projects:
            if enable_filter and self._should_skip_project(project.project_name):
                existing = self._load_existing_result(project.project_name)
                if existing:
                    self.results[project.project_name] = existing
                skipped += 1
            else:
                pending_projects.append(project)

        if enable_filter:
            self.logger.info("Resume/rerun filter: %d skipped, %d to run", skipped, len(pending_projects))

        if self.server_urls:
            self.logger.info(
                "Multi-Docker mode: %d servers, %d projects to explore",
                len(self.server_urls), len(pending_projects),
            )
        else:
            self.logger.info(
                "Single-server mode: %d projects (max %d parallel)",
                len(pending_projects), self.max_workers,
            )

        self.parallel_time = time.time()
        retry_round = 0
        MAX_RETRY_ROUNDS = 5

        while True:
            retry_round += 1
            if not pending_projects:
                break

            self.logger.info("=== round %d: %d projects ===", retry_round, len(pending_projects))

            if self.server_urls:
                # ====== Multi-Docker mode ======
                ip_pool: queue.Queue = queue.Queue()
                for url in self.server_urls:
                    ip_pool.put(url)

                project_q: queue.Queue = queue.Queue()
                for p in pending_projects:
                    project_q.put((p.project_name, p))

                pbar = tqdm(
                    total=len(pending_projects),
                    desc=f"Exploring (round {retry_round}, {len(self.server_urls)} servers)",
                    unit="project",
                )
                n_workers = min(len(self.server_urls), project_q.qsize())
                threads: List[threading.Thread] = []
                for i in range(n_workers):
                    t = threading.Thread(
                        target=self._pool_worker,
                        args=(ip_pool, project_q, pbar),
                        name=f"explore-worker-{i}",
                        daemon=True,
                    )
                    t.start()
                    threads.append(t)
                for t in threads:
                    t.join()
                pbar.close()

            else:
                # ====== Single-server mode ======
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    future_to_name: Dict[Any, str] = {}
                    for project in pending_projects:
                        future = pool.submit(self._run_single_project, project)
                        future_to_name[future] = project.project_name

                    pbar = tqdm(
                        as_completed(future_to_name),
                        total=len(future_to_name),
                        desc=f"Exploring (round {retry_round})",
                        unit="project",
                    )
                    for future in pbar:
                        pname = future_to_name[future]
                        try:
                            summary = future.result()
                        except Exception as exc:
                            self.logger.error("[%s] exception: %s", pname, exc, exc_info=True)
                            summary = {
                                "test": {"result": "Failed", "summary": f"Manager-level exception: {exc}",
                                         "bug_report": None, "bug_count": 0},
                            }
                        self.results[pname] = summary
                        result_str = summary.get("test", {}).get("result", "Unknown")
                        pbar.set_postfix_str(f"{pname} → {result_str}")
                    pbar.close()

            # try-until-success retry
            if not self.try_until_success:
                break
            if retry_round >= MAX_RETRY_ROUNDS:
                self.logger.warning("Reached max retry rounds (%d).", MAX_RETRY_ROUNDS)
                break

            # Collect retryable failed projects.
            retry_projects = []
            project_map = {p.project_name: p for p in self.projects}
            for pname, summary in self.results.items():
                result_str = summary.get("test", {}).get("result", "").upper()
                summary_text = summary.get("test", {}).get("summary", "")
                if result_str == "FAILED" and "MAX_ITER_LIMIT" not in summary_text:
                    if pname in project_map:
                        retry_projects.append(project_map[pname])

            if not retry_projects:
                self.logger.info("No retriable failures after round %d.", retry_round)
                break

            self.logger.info("%d retriable failures, scheduling re-run...", len(retry_projects))
            for p in retry_projects:
                self._clean_project_dir(p.project_name)
            pending_projects = retry_projects

        self.parallel_time = time.time() - self.parallel_time
        self._save_global_report()
        return self.results

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------
    def _save_global_report(self):
        report_path = self.log_dir["summary"]
        statistics_path = self.log_dir["result"]

        num_projects = len(self.results)
        pass_num = 0
        bug_found_num = 0
        failed_num = 0
        failed_list: list[dict] = []
        total_bug_count = 0
        severity_dist: Dict[str, int] = defaultdict(int)
        category_dist: Dict[str, int] = defaultdict(int)

        # cost accumulators
        cost_tokens = empty_cost_tokens()
        cost_requests = {"ideal": 0, "actual": 0}
        cost_time = {"total_time": 0.0, "agent_workflow_time": 0.0}
        total_tool_calls = 0
        tool_freq: Dict[str, int] = defaultdict(int)

        # detailed report
        detailed: Dict[str, dict] = {}

        for pname, summary in self.results.items():
            result_str = (summary.get("test", {}).get("result") or "").upper()
            if result_str == "PASS":
                pass_num += 1
            elif result_str == "NOT_PASS":
                bug_found_num += 1
            elif result_str == "FAILED":
                failed_num += 1
                failed_list.append({
                    "project_name": pname,
                    "failed_reason": summary.get("test", {}).get("summary", "Unknown"),
                })

            # bug statistics
            bug_report = summary.get("test", {}).get("bug_report")
            bug_count = summary.get("test", {}).get("bug_count", 0)
            total_bug_count += bug_count
            if bug_report and isinstance(bug_report.get("bugs"), list):
                for bug in bug_report["bugs"]:
                    sev = bug.get("severity", "unknown")
                    cat = bug.get("category", "unknown")
                    severity_dist[sev] += 1
                    category_dist[cat] += 1

            # cost aggregation
            cost = summary.get("cost", {})
            for k in COST_TOKEN_KEYS:
                cost_tokens[k] += cost.get("total_tokens", {}).get(k, 0)
            for k in ("ideal", "actual"):
                cost_requests[k] += cost.get("total_requests", {}).get(k, 0)
            for k in ("total_time", "agent_workflow_time"):
                cost_time[k] += cost.get("total_time", {}).get(k, 0)

            # tool aggregation
            tools = summary.get("tools", {})
            total_tool_calls += tools.get("total_calls", 0)
            for tn, cnt in tools.get("tool_frequency", {}).items():
                tool_freq[tn] += cnt

            # detailed entry
            detailed[pname] = {
                "result": summary.get("test", {}).get("result"),
                "summary": summary.get("test", {}).get("summary", ""),
                "bug_count": bug_count,
                "cost": cost,
                "tools": tools,
            }

        # statistics report
        statistics = {
            "project_level": {
                "total": num_projects,
                "pass_num": f"{pass_num} / {num_projects}" if num_projects > 0 else "N/A",
                "pass_rate": f"{pass_num * 100 / num_projects:.2f} %" if num_projects > 0 else "N/A",
                "bug_found_num": bug_found_num,
                "failed": {
                    "num": failed_num,
                    "list": failed_list,
                },
            },
            "bug_statistics": {
                "total_bugs": total_bug_count,
                "severity_distribution": dict(severity_dist),
                "category_distribution": dict(category_dist),
            },
            "cost": {
                "total": {
                    "total_tokens": cost_tokens,
                    "total_requests": cost_requests,
                    "total_time": {k: format_time(v) for k, v in cost_time.items()},
                    "rpm": cost_requests["actual"] / (cost_time["total_time"] / 60) if cost_time["total_time"] > 0 else 0.0,
                },
                "average": {
                    "project_level": {
                        "total_tokens": {k: v / num_projects if num_projects > 0 else 0 for k, v in cost_tokens.items()},
                        "total_requests": {k: v / num_projects if num_projects > 0 else 0 for k, v in cost_requests.items()},
                        "total_time": {k: format_time(v / num_projects) if num_projects > 0 else "0:00:00" for k, v in cost_time.items()},
                        "rpm": (cost_requests["actual"] / num_projects) / ((cost_time["total_time"] / num_projects) / 60)
                        if num_projects > 0 and cost_time["total_time"] > 0
                        else 0.0,
                    },
                },
                "parallel_cost": {
                    "total_time": format_time(self.parallel_time),
                    "rpm": cost_requests["actual"] / (self.parallel_time / 60) if self.parallel_time > 0 else 0.0,
                },
            },
            "tool": {
                "total_tool_calls": total_tool_calls,
                "total_tool_frequency": dict(tool_freq),
            },
        }

        with open(report_path, "w") as f:
            json.dump(detailed, f, indent=4, ensure_ascii=False)
        self.logger.info("Detailed report saved to %s", report_path)

        with open(statistics_path, "w") as f:
            json.dump(statistics, f, indent=4, ensure_ascii=False)
        self.logger.info("Statistics report saved to %s", statistics_path)

        self.statistics = statistics
