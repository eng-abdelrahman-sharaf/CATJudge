"""
bash -- Shell command execution tool.

Core functionality rewritten from src/tools/BashTool/BashTool.ts.
Executes commands via subprocess with timeout, background execution,
process-tree cleanup, and output truncation.  Permission-checking,
sandbox enforcement, and readFileState tracking are omitted.
"""

from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import threading
import uuid
from typing import Any, Callable

DEFAULT_TIMEOUT_MS = 120_000  # 2 minutes
MAX_TIMEOUT_MS = 600_000  # 10 minutes
MAX_OUTPUT_LINES = 20_000
MAX_OUTPUT_BYTES = 1_000_000  # ~1 MB


def _detect_shell() -> tuple[str, str]:
    """Return ``(shell_path, shell_name)``."""
    if platform.system() == "Windows":
        for name in ("pwsh", "powershell"):
            path = shutil.which(name)
            if path:
                return path, "powershell"
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return comspec, "cmd"

    shell = os.environ.get("SHELL", "/bin/sh")
    for candidate in (shell, "/bin/bash", "/bin/zsh", "/bin/sh"):
        if os.path.isfile(candidate):
            return candidate, os.path.basename(candidate)
    return "/bin/sh", "sh"


def _kill_tree(pid: int) -> None:
    """Send SIGTERM to the process group rooted at *pid*."""
    if platform.system() == "Windows":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
        )
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def _truncate_output(text: str) -> tuple[str, bool]:
    """Truncate output if it exceeds line or byte limits.

    Returns ``(possibly_truncated_text, was_truncated)``.
    """
    lines = text.split("\n")
    truncated = False

    if len(lines) > MAX_OUTPUT_LINES:
        lines = lines[:MAX_OUTPUT_LINES]
        truncated = True

    result = "\n".join(lines)
    if len(result.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        # Byte-level truncation
        encoded = result.encode("utf-8", errors="replace")[:MAX_OUTPUT_BYTES]
        result = encoded.decode("utf-8", errors="replace")
        truncated = True

    return result, truncated


def run_command(
    command: str,
    timeout: int | None = None,
    workdir: str | None = None,
    description: str = "",
    run_in_background: bool = False,
    *,
    project_dir: str | None = None,
    on_output: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute *command* in a shell and return the combined output.

    Parameters
    ----------
    command:
        The shell command to run.
    timeout:
        Timeout in milliseconds.  Defaults to 120000 (2 minutes).
        Maximum 600000 (10 minutes).
    workdir:
        Working directory.  Defaults to *project_dir* or cwd.
    description:
        Short human-readable description (5-10 words).
    run_in_background:
        If True, launch the command in the background and return immediately
        with a task ID.  The output is written to a temp file.
    project_dir:
        Fallback base directory.
    on_output:
        Optional callback ``(text: str) -> None`` called as output arrives
        (foreground mode only).

    Returns
    -------
    dict with ``output``, ``exit_code``, ``timed_out``, ``truncated``,
    ``description``.  In background mode, also includes
    ``background_task_id`` and ``output_file``.
    """
    base = project_dir or os.getcwd()
    cwd = workdir or base
    if not os.path.isabs(cwd):
        cwd = os.path.join(base, cwd)

    timeout_ms = timeout or DEFAULT_TIMEOUT_MS
    if timeout_ms > MAX_TIMEOUT_MS:
        timeout_ms = MAX_TIMEOUT_MS
    timeout_s = timeout_ms / 1000

    shell_path, shell_name = _detect_shell()

    is_windows = platform.system() == "Windows"
    is_powershell = shell_name == "powershell"

    if is_windows and is_powershell:
        args = [shell_path, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-Command", command]
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
    else:
        args = [shell_path, "-l", "-c", command]
        kwargs = {
            "cwd": cwd,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "start_new_session": not is_windows,
        }

    # -- Background mode ----------------------------------------------
    if run_in_background:
        task_id = str(uuid.uuid4())[:8]
        output_dir = os.path.join(base, ".claude", "task_outputs")
        os.makedirs(output_dir, exist_ok=True)
        output_file = os.path.join(output_dir, f"{task_id}.txt")

        def _background_runner():
            try:
                proc = subprocess.Popen(args, **kwargs)
                chunks: list[str] = []

                def _reader():
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        chunks.append(raw_line.decode("utf-8", errors="replace"))

                reader = threading.Thread(target=_reader, daemon=True)
                reader.start()
                proc.wait()
                reader.join(timeout=5)
                with open(output_file, "w", encoding="utf-8") as f:
                    f.write("".join(chunks))
            except Exception as e:
                with open(output_file, "w", encoding="utf-8") as f:
                    f.write(f"Error: {e}")

        bg_thread = threading.Thread(target=_background_runner, daemon=True)
        bg_thread.start()

        return {
            "output": f"Command launched in background (task_id={task_id}). "
                      f"Output will be written to: {output_file}",
            "exit_code": None,
            "timed_out": False,
            "truncated": False,
            "description": description,
            "background_task_id": task_id,
            "output_file": output_file,
        }

    # -- Foreground mode ----------------------------------------------
    proc = subprocess.Popen(args, **kwargs)

    output_chunks: list[str] = []
    timed_out = False

    def _reader():
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            text = raw_line.decode("utf-8", errors="replace")
            output_chunks.append(text)
            if on_output:
                on_output("".join(output_chunks))

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc.pid)
        proc.wait(timeout=5)

    reader.join(timeout=5)

    output = "".join(output_chunks)

    # Append metadata
    metadata_lines: list[str] = []
    if timed_out:
        metadata_lines.append(
            f"Command timed out after {timeout_ms}ms"
        )

    output_text, truncated = _truncate_output(output)
    if truncated:
        metadata_lines.append(
            "Output was truncated. Use Read with offset/limit or Grep to "
            "search the full content."
        )

    if metadata_lines:
        output_text += "\n\n" + "\n".join(metadata_lines)

    return {
        "output": output_text,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "truncated": truncated,
        "description": description,
    }
