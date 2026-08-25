"""
AssistantAgent - general-purpose multi-turn conversation framework.

Decoupled from any particular application: the caller supplies the tool list (in
OpenAI function-calling format), the system prompt and the model name, and wires up
the actual tool backend through the tool_executor callback.

Usage:
    from reward_manager.catjudge.agent import AssistantAgent

    agent = AssistantAgent(tools=MY_TOOLS, system_prompt=MY_PROMPT, model=MODEL)
    result = agent.run(user_message="...")
"""

from __future__ import annotations

import copy
import json
import logging
import time
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional

from ..llm.openai_compatible_utils import (
    empty_cost_tokens,
    format_message,
    parse_usage_to_cost_tokens,
    remove_images_from_messages,
    route_format_for_different_models,
    send_one_request_to_openai_compatible_v2,
)

# Token buckets tracked per request. Mirrors the key set of
# ``parse_usage_to_cost_tokens`` / ``free_explore.judge``'s COST_TOKEN_KEYS so
# the two subsystems report cost in the same shape.
COST_TOKEN_KEYS = ("prompt", "completion", "cache_read", "cache_write", "total")

# ---------------------------------------------------------------------------
# Global placeholders - to be filled in by the user
# ---------------------------------------------------------------------------
TOOLS: List[dict] = []          # tool list in OpenAI function-calling format
SYSTEM_PROMPT: str = ""         # system prompt
MODEL: str = ""                 # model name (e.g. "aws.claude-opus-4.5")

logger = logging.getLogger(__name__)


# ===========================================================================
# AssistantAgent
# ===========================================================================

class AssistantAgent:
    """General-purpose multi-turn conversation agent framework.

    Main loop:
        1. Send the system prompt plus conversation history to the LLM.
        2. On tool_calls, execute them in order and append the results to history.
        3. On a plain-text reply, append it to history and continue.
        4. Repeat until a stop condition is hit (stop tool called / max_iter
           reached / text reply when configured to stop on one).

    Stop conditions are governed by ``stop_tool_name``:
      - The loop ends when the model calls the tool named ``stop_tool_name``.
      - With ``stop_on_text_reply=True``, a plain-text reply also ends the loop.

    Tool execution comes from the ``tool_executor`` callback, whose signature is:
        (tool_name: str, tool_arguments: dict) -> dict | str
    Its return value is serialized to a JSON string as the tool message content.
    """

    def __init__(
        self,
        # --- LLM config ---
        model: str = "",
        system_prompt: str = "",
        tools: List[dict] | None = None,
        # --- tool execution ---
        tool_executor: Optional[Callable[[str, dict], Any]] = None,
        # --- conversation control ---
        max_iter: int = 25,
        max_tokens: int = 16384,
        stop_tool_name: str = "submit",
        stop_on_text_reply: bool = False,
        # --- message management ---
        enable_last_screenshot_only: bool = False,
        keep_latest_images: int = 1,
        # --- generation params ---
        generation_kwargs: dict | None = None,
        # --- callbacks ---
        on_tool_start: Optional[Callable[[str, dict], None]] = None,
        on_tool_end: Optional[Callable[[str, dict, Any], None]] = None,
        on_iteration_end: Optional[Callable[[int, List[dict]], None]] = None,
    ):
        # Explicit arguments win over the module-level globals.
        self.model = model or MODEL
        self.system_prompt = system_prompt or SYSTEM_PROMPT
        self.tools = tools if tools is not None else TOOLS
        self.generation_kwargs = generation_kwargs or {}

        self.tool_executor = tool_executor

        self.max_iter = max_iter
        self.max_tokens = max_tokens
        self.stop_tool_name = stop_tool_name
        self.stop_on_text_reply = stop_on_text_reply

        self.enable_last_screenshot_only = enable_last_screenshot_only
        self.keep_latest_images = keep_latest_images

        self.on_tool_start = on_tool_start
        self.on_tool_end = on_tool_end
        self.on_iteration_end = on_iteration_end

        # Runtime state (re-initialized by run()).
        self._reset_state()

    # ------------------------------------------------------------------
    # State management
    # ------------------------------------------------------------------

    def _reset_state(self):
        """Reset runtime state so the agent can be run() more than once."""
        self.messages: List[dict] = []
        self.iter: int = 0
        self.stop_result: Any = None         # result returned by the stop tool
        self.stop_reason: str = ""           # why the loop ended
        self.finished: bool = False

        # reasoning_content from the previous turn. Some model families reject an
        # assistant tool_call message that lacks it, so it is cached here and
        # route_format_for_different_models decides per model whether to backfill.
        self._last_reasoning_content: Optional[str] = None

        # Stats: four token buckets + total, same shape as
        # parse_usage_to_cost_tokens and free_explore.judge's COST_TOKEN_KEYS.
        self.total_requests: Dict[str, int] = {"ideal": 0, "actual": 0}
        self.total_tokens: Dict[str, int] = empty_cost_tokens()
        self.total_tool_calls: int = 0
        self.tool_frequency: Dict[str, int] = defaultdict(int)
        self.time_elapsed: float = 0.0

    # ------------------------------------------------------------------
    # Tool execution
    # ------------------------------------------------------------------

    def execute_tool(self, tool_name: str, tool_arguments: dict) -> Any:
        """Execute a single tool call.

        The default implementation delegates to the self.tool_executor callback;
        subclasses may override it with custom tool-execution logic.

        Args:
            tool_name: name of the tool
            tool_arguments: dict of tool arguments

        Returns:
            The tool result, to be serialized as JSON into a tool message.
        """
        if self.tool_executor is None:
            raise NotImplementedError(
                "No tool_executor provided. Either pass tool_executor to __init__() "
                "or subclass AssistantAgent and override execute_tool()."
            )
        return self.tool_executor(tool_name, tool_arguments)

    def _execute_one_tool_call(self, tool_call: dict) -> dict:
        """Handle a single tool_call and return the resulting tool message."""
        tool_call_id = tool_call["id"]
        tool_name = tool_call["function"]["name"]
        tool_arguments = json.loads(tool_call["function"]["arguments"])

        if tool_name == self.stop_tool_name:
            self.stop_result = tool_arguments
            self.finished = True
            return {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": json.dumps(tool_arguments, ensure_ascii=False),
            }

        self.total_tool_calls += 1
        self.tool_frequency[tool_name] += 1

        if self.on_tool_start:
            self.on_tool_start(tool_name, tool_arguments)

        try:
            result = self.execute_tool(tool_name, tool_arguments)
        except Exception as e:
            result = {"success": False, "error": f"{type(e).__name__}: {e}"}

        if self.on_tool_end:
            self.on_tool_end(tool_name, tool_arguments, result)

        content = self._build_tool_content(result)

        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": content,
        }

    def _build_tool_content(self, result: Any) -> str | list:
        """Convert a tool result into the content of a tool message.

        Serializes to a JSON string by default. Subclasses may override this to
        support multimodal content, e.g. embedded screenshots.

        Args:
            result: value returned by the tool

        Returns:
            A string, or a list of content blocks.
        """
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False)

    def _execute_tool_calls(self, tool_calls: list) -> List[dict]:
        """Execute every tool_call in order and return the tool messages."""
        tool_messages = []
        for tool_call in tool_calls:
            tool_message = self._execute_one_tool_call(tool_call)
            tool_messages.append(tool_message)
            # Once the stop tool has run, skip the remaining tool_calls.
            if self.finished:
                break
        return tool_messages

    # ------------------------------------------------------------------
    # One iteration
    # ------------------------------------------------------------------

    def _run_one_iteration(self) -> bool:
        """Run one LLM call plus its tool executions.

        Returns:
            True when the conversation is over (break the loop), False to continue.
        """
        # Adapt the message format per model family. For claude-family models this
        # adds cache_control, which is what forces the v2 request function below
        # for correct token accounting.
        formatted_messages = route_format_for_different_models(
            model=self.model,
            messages=self.messages,
            reasoning_content=self._last_reasoning_content,
        )

        # v2 returns the raw usage dict, not v1's two pre-computed integers.
        response, tool_calls, usage, actual_requests_num, reasoning_content = (
            send_one_request_to_openai_compatible_v2(
                self.model,
                formatted_messages,
                tools=self.tools if self.tools else None,
                max_tokens=self.max_tokens,
                **self.generation_kwargs,
            )
        )
        # Cache this turn's reasoning_content so the next call can backfill it into
        # the preceding assistant tool_call message: some model families reject a
        # tool_call message that lacks it, and the gateway answers 400.
        self._last_reasoning_content = reasoning_content

        # Token accounting must use v2: claude-family requests carry cache_control, so
        # the gateway books nearly all input under cache buckets (prompt_tokens drops
        # to single digits) and v1, which ignores cache fields, loses the input cost.
        self.total_requests["ideal"] += 1
        self.total_requests["actual"] += actual_requests_num
        cost_tokens = parse_usage_to_cost_tokens(usage)
        for k in COST_TOKEN_KEYS:
            self.total_tokens[k] += cost_tokens[k]

        if tool_calls:
            self.messages.append({
                "role": "assistant",
                "content": response,
                "tool_calls": tool_calls,
            })
            tool_messages = self._execute_tool_calls(tool_calls)
            self.messages.extend(tool_messages)

            if self.finished:
                self.stop_result = "Success"
                self.stop_reason = f"stop_tool ({self.stop_tool_name})"
                return True
        else:
            # Plain-text reply.
            self.messages.append({
                "role": "assistant",
                "content": response,
            })
            if self.stop_on_text_reply:
                self.stop_result = response
                self.stop_reason = "text_reply"
                self.finished = True
                return True

        # Optionally keep only the newest screenshots to save tokens.
        if self.enable_last_screenshot_only:
            self.messages = remove_images_from_messages(
                self.messages, keep_latest_images=self.keep_latest_images
            )

        if self.on_iteration_end:
            self.on_iteration_end(self.iter, self.messages)

        self.iter += 1
        return False

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def run(
        self,
        user_message: str = "",
        image_path: str | None = None,
        initial_messages: List[dict] | None = None,
    ) -> dict:
        """Run the multi-turn conversation and return a result summary.

        Args:
            user_message: text of the first user message.
            image_path: optional image for the first turn, embedded as base64.
            initial_messages: optional pre-built message list, which skips the
                              automatic system+user construction. When given,
                              user_message and image_path are ignored.

        Returns:
            A dict with stop_result, stop_reason, stats and so on.
        """
        self._reset_state()
        start_time = time.time()

        # --- Build the initial messages ---
        if initial_messages is not None:
            self.messages = list(initial_messages)
        else:
            self.messages = [{"role": "system", "content": self.system_prompt}]
            if user_message:
                self.messages = format_message(
                    user_message,
                    image_path=image_path,
                    history=self.messages,
                )

        # --- Conversation loop ---
        while True:
            try:
                if self._run_one_iteration():
                    break

                if self.max_iter != -1 and self.iter >= self.max_iter:
                    logger.warning("Reached max_iter limit: %d", self.max_iter)
                    self.stop_reason = f"max_iter ({self.max_iter})"
                    self.stop_result = "Failed"
                    self.finished = True
                    break

            except Exception as exc:
                logger.error("Unrecoverable exception at iter=%d: %s", self.iter, exc)
                self.stop_reason = f"exception ({type(exc).__name__}: {exc})"
                self.stop_result = "Failed"
                self.finished = True
                break

        self.time_elapsed = time.time() - start_time
        return self._build_result()

    # ------------------------------------------------------------------
    # Result construction
    # ------------------------------------------------------------------

    def _build_result(self) -> dict:
        """Build and return the run's result summary."""
        return {
            "stop_result": self.stop_result,
            "stop_reason": self.stop_reason,
            "finished": self.finished,
            "iterations": self.iter,
            "max_iter": self.max_iter,
            "messages": self.messages,
            "stats": {
                "total_requests": dict(self.total_requests),
                "total_tokens": dict(self.total_tokens),
                "total_tool_calls": self.total_tool_calls,
                "tool_frequency": dict(self.tool_frequency),
                "time_elapsed": self.time_elapsed,
            },
        }

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    def get_last_assistant_message(self) -> str | None:
        """Return the text content of the most recent assistant message."""
        for msg in reversed(self.messages):
            if msg["role"] == "assistant":
                content = msg.get("content", "")
                return content if isinstance(content, str) else ""
        return None

    def get_messages_for_export(self) -> List[dict]:
        """Return the conversation history with images stripped (for persistence / debugging)."""
        return remove_images_from_messages(
            copy.deepcopy(self.messages), keep_latest_images=0
        )
