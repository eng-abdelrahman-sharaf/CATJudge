"""
CatJudge Server - Virtual Display Manager

Manages Xvfb virtual displays; each session gets its own.
"""

import asyncio
import logging
import os
import signal
import subprocess
import time
from typing import Optional

from ..config import DEFAULT_DISPLAY_WIDTH, DEFAULT_DISPLAY_HEIGHT, DEFAULT_DISPLAY_DEPTH, XVFB_LOG_DIR

logger = logging.getLogger(__name__)

# Concurrent Xvfb startups race on /tmp/.X11-unix (worst as a non-root user when
# the directory is owned by root), hence the retries and wait caps.
XVFB_START_MAX_RETRIES = 3
XVFB_SOCKET_WAIT_SECONDS = 10       # max seconds per attempt to wait for the socket
XVFB_SOCKET_POLL_INTERVAL = 0.2     # poll interval
XVFB_RETRY_BACKOFF_BASE = 1.0       # wait between retries = base * attempt (1s, 2s, 3s ...)


class VirtualDisplayManager:
    """Manages Xvfb virtual display for headless GUI operations."""

    def __init__(
        self,
        display_num: int,
        width: int = DEFAULT_DISPLAY_WIDTH,
        height: int = DEFAULT_DISPLAY_HEIGHT,
        depth: int = DEFAULT_DISPLAY_DEPTH
    ):
        self.display_num = display_num
        self.width = width
        self.height = height
        self.depth = depth
        self.process: Optional[subprocess.Popen] = None
        self.display_str = f":{display_num}"
        self._log_file = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start(self) -> bool:
        """Start the virtual display, with automatic retries.

        When many Xvfb processes start concurrently, some may fail to create
        the Unix socket inside /tmp/.X11-unix due to race conditions.
        This method retries up to XVFB_START_MAX_RETRIES times to work around
        transient failures.
        """
        if self.process is not None:
            logger.warning(f"Virtual display {self.display_str} already running")
            return True

        for attempt in range(1, XVFB_START_MAX_RETRIES + 1):
            success = await self._try_start_once(attempt)
            if success:
                return True

            if attempt < XVFB_START_MAX_RETRIES:
                backoff = XVFB_RETRY_BACKOFF_BASE * attempt
                logger.warning(
                    f"Xvfb {self.display_str}: attempt {attempt}/{XVFB_START_MAX_RETRIES} "
                    f"failed, retrying in {backoff:.1f}s ..."
                )
                await asyncio.sleep(backoff)

        logger.error(
            f"Xvfb {self.display_str}: all {XVFB_START_MAX_RETRIES} attempts exhausted"
        )
        return False

    def stop(self):
        """Stop the virtual display."""
        if self.process:
            try:
                exit_code = self.process.poll()
                if exit_code is not None:
                    logger.warning(
                        f"Xvfb {self.display_str} already exited with code {exit_code}"
                    )
                else:
                    os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                    self.process.wait(timeout=5)
            except Exception as e:
                logger.warning(f"Error stopping Xvfb {self.display_str}: {e}")
                try:
                    os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                except Exception:
                    pass
            finally:
                self.process = None
                self._close_log_file()
                logger.info(f"Virtual display {self.display_str} stopped")

    def is_running(self) -> bool:
        """Check if the virtual display is running."""
        return self.process is not None and self.process.poll() is None

    def is_socket_alive(self) -> bool:
        """Check if the X11 socket file exists (Xvfb truly functional)."""
        socket_path = f"/tmp/.X11-unix/X{self.display_num}"
        return os.path.exists(socket_path)

    async def restart(self) -> bool:
        """Stop and restart the Xvfb process.

        Used when Xvfb has crashed mid-session (socket disappeared).
        Returns True if the restart succeeded and the socket is ready.
        """
        logger.warning(f"Restarting Xvfb on {self.display_str}")
        self.stop()
        # stop() already cleared self.process, so start() won't bail out as "already running"
        return await self.start()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _try_start_once(self, attempt: int) -> bool:
        """Execute a single Xvfb start attempt.

        Returns True if the socket becomes ready within the timeout.
        On failure, kills the process and cleans up stale files.
        """
        try:
            # ---- Step 1: Clean up stale processes and files ----
            # _cleanup_stale does blocking subprocess.run calls, so it must go
            # through the thread pool to keep the event loop free.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._cleanup_stale, attempt)
            await asyncio.sleep(0.3)

            # ---- Step 2: Launch Xvfb ----
            cmd = [
                "Xvfb", self.display_str,
                "-screen", "0", f"{self.width}x{self.height}x{self.depth}",
                "-ac",           # Disable access control
                "+extension", "GLX",
                "+render",
                "-noreset"
            ]

            os.makedirs(XVFB_LOG_DIR, exist_ok=True)
            log_path = os.path.join(XVFB_LOG_DIR, f"xvfb_{self.display_num}.log")
            self._log_file = open(log_path, "a")
            self.process = subprocess.Popen(
                cmd,
                stdout=self._log_file,
                stderr=self._log_file,
                preexec_fn=os.setsid
            )

            # ---- Step 3: Wait for socket ----
            socket_path = f"/tmp/.X11-unix/X{self.display_num}"
            polls = int(XVFB_SOCKET_WAIT_SECONDS / XVFB_SOCKET_POLL_INTERVAL)
            for _ in range(polls):
                if self.process.poll() is not None:
                    logger.error(
                        f"Xvfb {self.display_str} exited early with code "
                        f"{self.process.returncode} (attempt {attempt})"
                    )
                    self._dump_xvfb_log_tail(log_path)
                    self._close_log_file()
                    self.process = None
                    return False

                if os.path.exists(socket_path):
                    logger.info(
                        f"Virtual display started on {self.display_str} "
                        f"(socket ready, attempt {attempt})"
                    )
                    return True

                await asyncio.sleep(XVFB_SOCKET_POLL_INTERVAL)

            # ---- Step 4: Timeout - socket never appeared ----
            logger.error(
                f"Xvfb {self.display_str}: process alive (pid={self.process.pid}) "
                f"but socket {socket_path} not ready after {XVFB_SOCKET_WAIT_SECONDS}s, "
                f"killing (attempt {attempt})"
            )
            self._dump_xvfb_log_tail(log_path)
            self.stop()
            return False

        except Exception as e:
            logger.error(
                f"Failed to start virtual display {self.display_str} "
                f"(attempt {attempt}): {e}"
            )
            if self.process is not None:
                self.stop()
            return False

    def _cleanup_stale(self, attempt: int):
        """Remove stale Xvfb lock files and sockets, and kill lingering processes.

        /tmp/.X{N}-lock and /tmp/.X11-unix/X{N} can survive a crashed Xvfb.
        Left in place, a new Xvfb refuses to start on that display because the
        lock file already exists.
        """
        # 1. Kill any existing Xvfb on this display
        subprocess.run(
            ["pkill", "-9", "-f", f"Xvfb {self.display_str}\\b"],
            capture_output=True,
            timeout=5
        )

        # 2. Remove stale lock file: /tmp/.X{N}-lock
        lock_file = f"/tmp/.X{self.display_num}-lock"
        try:
            if os.path.exists(lock_file):
                os.remove(lock_file)
                logger.info(
                    f"Removed stale lock file {lock_file} (attempt {attempt})"
                )
        except OSError as e:
            logger.warning(f"Could not remove {lock_file}: {e}")

        # 3. Remove stale socket: /tmp/.X11-unix/X{N}
        socket_file = f"/tmp/.X11-unix/X{self.display_num}"
        try:
            if os.path.exists(socket_file):
                os.remove(socket_file)
                logger.info(
                    f"Removed stale socket {socket_file} (attempt {attempt})"
                )
        except OSError as e:
            logger.warning(f"Could not remove {socket_file}: {e}")

    def _dump_xvfb_log_tail(self, log_path: str, lines: int = 10):
        """Read the last N lines of the Xvfb log and write them to the server log.

        Helps diagnose why Xvfb failed to create its socket.
        """
        try:
            with open(log_path, "r") as f:
                all_lines = f.readlines()
                tail = all_lines[-lines:] if len(all_lines) >= lines else all_lines
                tail_text = "".join(tail).rstrip()
            if tail_text:
                logger.error(
                    f"Xvfb {self.display_str} log tail:\n{tail_text}"
                )
        except Exception:
            pass

    def _close_log_file(self):
        """Close the Xvfb log file handle."""
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
