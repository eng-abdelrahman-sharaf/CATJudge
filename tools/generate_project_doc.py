"""Generate QA-focused project documentation with catjudge's AssistantAgent.

Reads an existing web project's source tree and writes:

    <out>/project_doc.md     QA-focused documentation (5-section structure)
    <out>/meta_data.json     tech_stack / set_up_commands /
                             tear_down_commands / project_url

``project_doc.md`` is what ``FreeExploreJudge`` injects on its first turn, and
``meta_data.json`` describes how to launch the project, so this script is the
usual way to produce the input the judge expects.

The authoritative spec for both deliverables is an external prompt file
(``doc_generation_prompt.md``, shipped next to this script), passed to the model
as the user message. This script only orchestrates: it assembles the prompt,
runs the agent loop, verifies the deliverables exist, and writes a cost log.

Usage:

    export OPENAI_COMPATIBLE_URL=...
    export OPENAI_COMPATIBLE_API_KEY=...
    PYTHONPATH=/path/to/repo python -m tools.generate_project_doc \\
        --prompt tools/doc_generation_prompt.md \\
        --src    /path/to/project/src \\
        --out    /path/to/project/project_doc \\
        --model  <model-name>

Exit codes: 0 = both deliverables written and valid, 20 = the agent ran but a
deliverable is missing or malformed, 21 = the agent could not run at all
(bad config, import failure, or an exception).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Optional

EXIT_OK = 0
EXIT_MISSING_ARTIFACT = 20
EXIT_AGENT_ERROR = 21

# Reading a small web project and writing two files takes roughly ten turns;
# this leaves room for a large source tree without letting a confused model spin.
DEFAULT_MAX_ITER = 30

# Documentation is written in a single tool call, so keep a high ceiling.
DEFAULT_MAX_TOKENS = 16384


class StreamJsonLog:
    """Append-only JSONL writer for the run's trace and cost.

    Emits a ``system``/``init`` line, one ``assistant`` line per turn, and a
    terminal ``result`` line carrying usage, turn count and timings. The schema
    matches the streaming-JSON format emitted by common agent CLIs, so existing
    cost tooling can parse it; consumers should read the last ``result`` line and
    ignore everything else.
    """

    def __init__(self, path: str):
        self.path = path
        self._fh = open(path, "w", encoding="utf-8")

    def emit(self, obj: dict) -> None:
        self._fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._fh.flush()

    def emit_result(
        self,
        *,
        is_error: bool,
        subtype: str,
        num_turns: int,
        duration_ms: int,
        duration_api_ms: int,
        prompt_tokens: int,
        completion_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        stop_reason: str = "",
        extra: Optional[dict] = None,
    ) -> None:
        """Emit the terminal ``result`` line.

        The cache buckets are load-bearing, not decoration: for claude-family
        models the request carries ``cache_control``, so the gateway books nearly
        all input under cache_read and leaves prompt_tokens in the single digits.
        Reporting them as zero would erase almost the entire input cost.
        """
        payload: dict[str, Any] = {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "num_turns": num_turns,
            "duration_ms": duration_ms,
            "duration_api_ms": duration_api_ms,
            "stop_reason": stop_reason,
            "usage": {
                "input_tokens": prompt_tokens,
                "output_tokens": completion_tokens,
                "cache_read_input_tokens": cache_read_tokens,
                "cache_creation_input_tokens": cache_write_tokens,
            },
        }
        if extra:
            payload.update(extra)
        self.emit(payload)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


def build_user_message(prompt_text: str, src_dir: str, out_dir: str) -> str:
    """Prepend a tool-orientation preamble to the spec, which is appended verbatim.

    The spec is the single source of truth and must never be paraphrased,
    summarised or re-ordered here: every rule in it maps to a real failure mode,
    and a second copy of any rule is one more thing to keep in sync.

    The preamble covers only what the spec cannot know -- that this agent's tools
    are named ``write_file`` / ``glob_files`` rather than the ``Write`` / ``Glob``
    of other harnesses, and that a turn ends with an explicit ``submit`` call.
    """
    lines = [
        "You are documenting a web project that already exists on disk.",
        "",
        "Your tools are named as follows (they replace the Read/Write/Glob/Grep/"
        "Bash tools referred to in other contexts):",
        "",
        "  * `glob_files`  - find files by glob pattern",
        "  * `grep`        - regex search inside file contents",
        "  * `read_file`   - read one file",
        "  * `write_file`  - create or overwrite one file",
        "  * `edit_file`   - find-and-replace inside an existing file",
        "  * `bash`        - run a shell command",
        "  * `submit`      - end your turn (takes no arguments)",
        "",
        "Read the actual source with `glob_files` / `read_file` before you write "
        "anything, produce the deliverables with `write_file`, then call `submit` "
        "exactly once when they are all written. Do not call `submit` before the "
        "files exist on disk, and do not answer with the documentation as chat "
        "text - only files written to disk count.",
    ]

    # The spec hard-codes /workspace/src and /workspace/project_doc. Mention a
    # redirected path only when it actually differs, so the common case reads
    # exactly as the spec was tuned against.
    overrides = []
    if src_dir.rstrip("/") != "/workspace/src":
        overrides.append(
            f"  * Read the source from `{src_dir}` (NOT /workspace/src) "
            f"wherever the specification says /workspace/src."
        )
    if out_dir.rstrip("/") != "/workspace/project_doc":
        overrides.append(
            f"  * Write the deliverables into `{out_dir}` (NOT "
            f"/workspace/project_doc) wherever the specification says "
            f"/workspace/project_doc."
        )
    if overrides:
        lines += [
            "",
            "PATH OVERRIDES for this run - these take precedence over the paths "
            "written in the specification below:",
            "",
            *overrides,
        ]

    lines += [
        "",
        "The complete and authoritative specification of what to write follows. "
        "Follow it exactly.",
        "",
        "=====================================================================",
        "",
        prompt_text,
    ]
    return "\n".join(lines)


def verify_artifacts(out_dir: Path) -> list[str]:
    """Return human-readable problems with the deliverables; empty means valid.

    Checked here, while the agent's trajectory is still in the log, rather than
    surfacing later as an unexplained judge failure.
    """
    problems: list[str] = []

    doc_md = out_dir / "project_doc.md"
    meta_json = out_dir / "meta_data.json"

    if not out_dir.is_dir():
        return [f"{out_dir} was never created"]

    if not doc_md.is_file():
        problems.append(f"missing {doc_md}")
    elif not doc_md.read_text(encoding="utf-8", errors="replace").strip():
        problems.append(f"{doc_md} is empty")

    if not meta_json.is_file():
        problems.append(f"missing {meta_json}")
    else:
        try:
            meta = json.loads(meta_json.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError as e:
            problems.append(f"{meta_json} is not valid JSON: {e}")
        else:
            required = ("tech_stack", "set_up_commands",
                        "tear_down_commands", "project_url")
            for key in required:
                if key not in meta:
                    problems.append(f"{meta_json} missing field: {key}")
            if not meta.get("project_url"):
                problems.append(f"{meta_json} has empty project_url")

    return problems


def _default_prompt_path() -> str:
    return str(Path(__file__).resolve().parent / "doc_generation_prompt.md")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Generate project documentation using catjudge's AssistantAgent.",
    )
    ap.add_argument("--prompt", default=_default_prompt_path(),
                    help="path to doc_generation_prompt.md "
                         "(defaults to the copy next to this script)")
    ap.add_argument("--src", default="/workspace/src",
                    help="source tree the agent should read")
    ap.add_argument("--out", default="/workspace/project_doc",
                    help="directory the two deliverables go into")
    ap.add_argument("--project-dir", default="/workspace",
                    help="base dir for the code tools' relative paths")
    ap.add_argument("--model", default=None,
                    help="model name (defaults to $DOC_MODEL)")
    ap.add_argument("--max-iter", type=int, default=DEFAULT_MAX_ITER)
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    ap.add_argument("--log", default="/tmp/doc_generation.log",
                    help="stream-json trace and cost log")
    ap.add_argument("--package-root", default=None,
                    help="dir containing reward_manager/ (defaults to "
                         "$CATJUDGE_PACKAGE_ROOT, else this script's parent dir)")
    return ap.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    t_start = time.time()

    log = StreamJsonLog(args.log)

    model = args.model or os.environ.get("DOC_MODEL") or ""
    if not model:
        print("[doc-gen] ERROR: no model given (--model / $DOC_MODEL)",
              file=sys.stderr)
        log.emit_result(
            is_error=True, subtype="error_no_model", num_turns=0,
            duration_ms=0, duration_api_ms=0,
            prompt_tokens=0, completion_tokens=0,
            stop_reason="no_model",
        )
        log.close()
        return EXIT_AGENT_ERROR

    package_root = (args.package_root
                    or os.environ.get("CATJUDGE_PACKAGE_ROOT")
                    or str(Path(__file__).resolve().parent.parent))
    if package_root not in sys.path:
        sys.path.insert(0, package_root)

    print(f"[doc-gen] model={model}")
    print(f"[doc-gen] package_root={package_root}")
    print(f"[doc-gen] src={args.src} out={args.out}")
    print(f"[doc-gen] max_iter={args.max_iter} log={args.log}")

    log.emit({
        "type": "system",
        "subtype": "init",
        "model": model,
        "src": args.src,
        "out": args.out,
        "max_iter": args.max_iter,
        "package_root": package_root,
    })

    try:
        from reward_manager.catjudge.agent import (
            DOC_GEN_SYSTEM_PROMPT,
            AssistantAgent,
            create_code_tool_executor,
        )
        from reward_manager.catjudge.tools.tools import (
            CODE_READ_TOOLS,
            CODE_WRITE_TOOLS,
        )
    except Exception as exc:
        print(f"[doc-gen] ERROR: cannot import the catjudge agent: {exc}\n"
              f"          Is {package_root} the directory containing "
              f"reward_manager/?", file=sys.stderr)
        traceback.print_exc()
        log.emit_result(
            is_error=True, subtype="error_import", num_turns=0,
            duration_ms=int((time.time() - t_start) * 1000), duration_api_ms=0,
            prompt_tokens=0, completion_tokens=0,
            stop_reason=f"import_error: {type(exc).__name__}",
        )
        log.close()
        return EXIT_AGENT_ERROR

    # The gateway helper reads these with os.environ[...], which would raise
    # KeyError deep inside the retry loop; fail early with a clear message.
    for var in ("OPENAI_COMPATIBLE_URL", "OPENAI_COMPATIBLE_API_KEY"):
        if not os.environ.get(var):
            print(f"[doc-gen] ERROR: {var} is not set.", file=sys.stderr)
            log.emit_result(
                is_error=True, subtype="error_no_gateway_env", num_turns=0,
                duration_ms=int((time.time() - t_start) * 1000),
                duration_api_ms=0, prompt_tokens=0, completion_tokens=0,
                stop_reason=f"missing_env:{var}",
            )
            log.close()
            return EXIT_AGENT_ERROR

    prompt_path = Path(args.prompt)
    if not prompt_path.is_file():
        print(f"[doc-gen] ERROR: prompt file missing: {prompt_path}",
              file=sys.stderr)
        log.emit_result(
            is_error=True, subtype="error_no_prompt", num_turns=0,
            duration_ms=int((time.time() - t_start) * 1000), duration_api_ms=0,
            prompt_tokens=0, completion_tokens=0, stop_reason="no_prompt_file",
        )
        log.close()
        return EXIT_AGENT_ERROR

    prompt_text = prompt_path.read_text(encoding="utf-8")
    user_message = build_user_message(prompt_text, args.src, args.out)
    print(f"[doc-gen] user_message: {len(user_message)} chars "
          f"(spec: {len(prompt_text)})")

    # The spec also tells the model to create this directory; doing it here means
    # a model that forgets still succeeds instead of failing on a missing parent.
    Path(args.out).mkdir(parents=True, exist_ok=True)

    tools = CODE_READ_TOOLS + CODE_WRITE_TOOLS

    def _on_tool_start(name: str, arguments: dict) -> None:
        # Log only the discriminating argument: write_file's `content` can be
        # tens of kilobytes.
        hint = (arguments.get("file_path") or arguments.get("pattern")
                or arguments.get("command") or "")
        print(f"[doc-gen]   -> {name} {str(hint)[:120]}")

    agent = AssistantAgent(
        model=model,
        system_prompt=DOC_GEN_SYSTEM_PROMPT,
        tools=tools,
        tool_executor=create_code_tool_executor(project_dir=args.project_dir),
        max_iter=args.max_iter,
        max_tokens=args.max_tokens,
        stop_tool_name="submit",
        # A bare text reply means the model wrote prose instead of calling
        # write_file. Do not stop on it -- let the loop give it another chance.
        stop_on_text_reply=False,
        on_tool_start=_on_tool_start,
    )

    try:
        result = agent.run(user_message=user_message)
    except Exception as exc:
        print(f"[doc-gen] ERROR: agent.run() raised: {exc}", file=sys.stderr)
        traceback.print_exc()
        log.emit_result(
            is_error=True, subtype="error_agent_raised",
            num_turns=getattr(agent, "iter", 0),
            duration_ms=int((time.time() - t_start) * 1000), duration_api_ms=0,
            prompt_tokens=agent.total_tokens.get("prompt", 0),
            completion_tokens=agent.total_tokens.get("completion", 0),
            cache_read_tokens=agent.total_tokens.get("cache_read", 0),
            cache_write_tokens=agent.total_tokens.get("cache_write", 0),
            stop_reason=f"exception: {type(exc).__name__}",
        )
        log.close()
        return EXIT_AGENT_ERROR

    stats = result.get("stats", {})
    tokens = stats.get("total_tokens", {})
    requests_stat = stats.get("total_requests", {})
    elapsed = stats.get("time_elapsed", time.time() - t_start)

    print(f"[doc-gen] stop_result={result.get('stop_result')!r} "
          f"stop_reason={result.get('stop_reason')!r}")
    print(f"[doc-gen] iterations={result.get('iterations')} "
          f"tool_calls={stats.get('total_tool_calls')} "
          f"tools={stats.get('tool_frequency')}")
    print(f"[doc-gen] tokens prompt={tokens.get('prompt')} "
          f"completion={tokens.get('completion')} "
          f"cache_read={tokens.get('cache_read')} "
          f"cache_write={tokens.get('cache_write')} "
          f"total={tokens.get('total')} "
          f"requests={requests_stat} elapsed={elapsed:.1f}s")

    # Per-turn trace, images stripped. Useful for understanding why a document
    # came out the way it did; ignored by cost parsers.
    try:
        for msg in agent.get_messages_for_export():
            if msg.get("role") != "assistant":
                continue
            log.emit({
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": msg.get("content"),
                    "tool_calls": msg.get("tool_calls"),
                },
            })
    except Exception as exc:  # the trace is a nice-to-have, never fatal
        print(f"[doc-gen] WARN: could not export message trace: {exc}")

    problems = verify_artifacts(Path(args.out))
    duration_ms = int((time.time() - t_start) * 1000)
    # No wire-level API timing is available; agent wall-clock is the closest
    # honest proxy, since the local tools are fast relative to the LLM.
    duration_api_ms = int(elapsed * 1000)

    if problems:
        print("[doc-gen] ERROR: deliverables incomplete:", file=sys.stderr)
        for p in problems:
            print(f"[doc-gen]   - {p}", file=sys.stderr)
        log.emit_result(
            is_error=True, subtype="error_missing_artifact",
            num_turns=int(result.get("iterations") or 0),
            duration_ms=duration_ms, duration_api_ms=duration_api_ms,
            prompt_tokens=int(tokens.get("prompt") or 0),
            completion_tokens=int(tokens.get("completion") or 0),
            cache_read_tokens=int(tokens.get("cache_read") or 0),
            cache_write_tokens=int(tokens.get("cache_write") or 0),
            stop_reason=str(result.get("stop_reason") or ""),
            extra={"problems": problems},
        )
        log.close()
        return EXIT_MISSING_ARTIFACT

    print("[doc-gen] deliverables OK:")
    for name in ("project_doc.md", "meta_data.json"):
        p = Path(args.out) / name
        print(f"[doc-gen]   {p} ({p.stat().st_size} bytes)")

    log.emit_result(
        is_error=False, subtype="success",
        num_turns=int(result.get("iterations") or 0),
        duration_ms=duration_ms, duration_api_ms=duration_api_ms,
        prompt_tokens=int(tokens.get("prompt") or 0),
        completion_tokens=int(tokens.get("completion") or 0),
        cache_read_tokens=int(tokens.get("cache_read") or 0),
        cache_write_tokens=int(tokens.get("cache_write") or 0),
        stop_reason=str(result.get("stop_reason") or ""),
    )
    log.close()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
