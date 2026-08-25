"""
CatJudge Server - Session Management

Session data structure and the global session registry. Each Session owns a
dedicated background thread with its own asyncio event loop, so Playwright
operations are isolated per session and never block one another.
"""

import asyncio
import logging
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Coroutine, Optional

from .virtual_display import VirtualDisplayManager
from .screen_recorder import ScreenRecorder
from .browser_manager import PlaywrightBrowserManager

logger = logging.getLogger(__name__)

# Default timeout (seconds) for operations dispatched to a session thread
SESSION_CORO_TIMEOUT = 60.0


def _run_loop_in_thread(loop: asyncio.AbstractEventLoop) -> None:
    """Run the event loop in a background thread until loop.stop() is called."""
    asyncio.set_event_loop(loop)
    loop.run_forever()


@dataclass
class Session:
    """
    A session, with its own virtual display and event loop thread.

    Thread isolation model:
    - _loop: the session's dedicated asyncio event loop
    - _thread: daemon thread running _loop
    - run_coro(): safely dispatch a coroutine from the FastAPI main thread to
      the session thread and await its result
    """
    session_id: str
    display: VirtualDisplayManager
    task_name: str
    recorder: Optional[ScreenRecorder] = None
    browser: Optional[PlaywrightBrowserManager] = None
    video_path: Optional[str] = None
    html_file: Optional[str] = None
    project_url: Optional[str] = None  # URL the browser actually opened (set by browser_open)
    project_path: Optional[str] = None  # project dir; cwd for set_up/tear_down commands
    set_up_commands: Optional[list[str]] = None  # startup commands run (recorded by browser_open)
    tear_down_commands: Optional[list[str]] = None  # shutdown commands to run on close
    app_port: Optional[int] = None  # allocated app port, injected as PORT for set_up_commands
    bg_process: Optional[subprocess.Popen] = None  # dev server process (started by browser_open)
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    script_execution_count: int = 0

    # Thread isolation fields (excluded from dataclass compare/repr)
    _loop: Optional[asyncio.AbstractEventLoop] = field(
        default=None, init=False, repr=False, compare=False
    )
    _thread: Optional[threading.Thread] = field(
        default=None, init=False, repr=False, compare=False
    )

    def touch(self) -> None:
        """Update last_activity timestamp to current time."""
        self.last_activity = time.time()

    def idle_seconds(self) -> float:
        """Return seconds since the last activity on this session."""
        return time.time() - self.last_activity

    def kill_bg_process(self) -> None:
        """Kill the dev server process group and make sure its port is freed.

        SIGTERM with a 5s grace period, then SIGKILL. Afterwards ensure_port_free()
        sweeps any grandchild killpg missed and confirms the port is idle, so the
        next session cannot connect to the old dev server.
        """
        if self.bg_process is None:
            self.ensure_port_free()
            return
        proc = self.bg_process
        self.bg_process = None
        if proc.poll() is not None:
            logger.info(f"Session {self.session_id}: bg process (pid={proc.pid}) already exited")
            self.ensure_port_free()
            return
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            proc.wait(timeout=5)
            logger.info(f"Session {self.session_id}: bg process (pid={proc.pid}) terminated gracefully")
        except ProcessLookupError:
            pass  # already exited
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                logger.warning(f"Session {self.session_id}: bg process (pid={proc.pid}) force killed")
            except ProcessLookupError:
                pass
        except Exception as e:
            logger.warning(f"Session {self.session_id}: error killing bg process: {e}")

        self.ensure_port_free()

    def ensure_port_free(self) -> None:
        """Kill leftover listeners on the port and confirm it is free.

        Public: besides teardown, ``browser_open`` calls this when
        ``set_up_commands`` fails, so a stale listener cannot make the setup
        retry hit ``EADDRINUSE``.

        Covers what killpg cannot reach:
        - npm/node grandchildren detached into their own process group
        - process gone but the TCP socket still in TIME_WAIT/CLOSE_WAIT
        - a previous dev server on the same fixed port not fully exited

        Delegates to ``utils.free_port``, which locates PIDs via ``/proc`` and
        ``os.kill``, using ``fuser`` only as a fallback. An earlier version
        shelled out to ``fuser -k`` alone with errors sent to DEVNULL: on images
        without psmisc that is command-not-found, so cleanup silently did
        nothing and the port was never actually released.

        Port precedence:
        1. the real serving port parsed from project_url
        2. app_port (the allocated PORT env var) as a fallback
        """
        from ..utils import free_port, port_from_url

        port = port_from_url(self.project_url) or self.app_port
        if not port:
            return

        if free_port(port):
            logger.info(f"Session {self.session_id}: port {port} is free")
        else:
            logger.warning(f"Session {self.session_id}: port {port} still occupied")

    def start_loop(self) -> None:
        """Start the session's dedicated event loop thread."""
        if self._loop is not None:
            logger.warning(f"Session {self.session_id}: event loop already running")
            return

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=_run_loop_in_thread,
            args=(self._loop,),
            name=f"session-{self.session_id}",
            daemon=True,
        )
        self._thread.start()
        logger.info(f"Session {self.session_id}: event loop thread started")

    def stop_loop(self) -> None:
        """Stop the session event loop and wait for its thread to finish."""
        if self._loop is None:
            return

        loop = self._loop
        thread = self._thread
        self._loop = None
        self._thread = None

        try:
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(timeout=10)
                if thread.is_alive():
                    logger.warning(
                        f"Session {self.session_id}: event loop thread did not exit in 10s"
                    )
        except Exception as e:
            logger.warning(f"Session {self.session_id}: error stopping loop: {e}")
        finally:
            # Cancel anything still pending, then close the loop
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                loop.close()
            except Exception:
                pass

        logger.info(f"Session {self.session_id}: event loop thread stopped")

    async def run_coro(
        self,
        coro: Coroutine,
        timeout: float = SESSION_CORO_TIMEOUT,
    ) -> Any:
        """
        Dispatch a coroutine from the FastAPI main thread to the session thread
        and await its result.

        Submits via asyncio.run_coroutine_threadsafe() to the session thread's
        event loop, then awaits the result without blocking the main loop.

        Args:
            coro: the coroutine object to run
            timeout: timeout in seconds

        Returns:
            The coroutine's return value.

        Raises:
            RuntimeError: if the session event loop is not running
            asyncio.TimeoutError: on timeout, when the session thread raised
                nothing more specific
            Exception: whatever the coroutine itself raised
        """
        if self._loop is None or self._thread is None or not self._thread.is_alive():
            raise RuntimeError(
                f"Session {self.session_id}: event loop not running"
            )

        self.touch()  # mark activity on every dispatched coroutine

        future = asyncio.run_coroutine_threadsafe(coro, self._loop)

        # Await on the main loop, pushing the blocking future.result() into the
        # thread pool so the main event loop stays responsive.
        main_loop = asyncio.get_running_loop()
        try:
            result = await asyncio.wait_for(
                main_loop.run_in_executor(None, future.result, timeout),
                timeout=timeout + 1,  # slight margin over the inner timeout
            )
            return result
        except asyncio.TimeoutError:
            # Recover the real exception on outer timeout: when an inner failure
            # (e.g. Playwright's 30s click timeout) fires at nearly the same moment
            # as wait_for, future.result() is never called and the error is lost.
            if future.done():
                try:
                    future.result()  # done already, so this does not block
                except Exception as real_error:
                    logger.debug(
                        f"Session {self.session_id}: run_coro outer timeout, "
                        f"but future had real exception: {type(real_error).__name__}: {real_error}"
                    )
                    raise real_error from None
            # Not finished: cancel to avoid "Future exception was never retrieved"
            future.cancel()
            raise


# Global sessions storage
# threading.Lock rather than asyncio.Lock: sessions is touched from several threads
sessions: dict[str, Session] = {}
sessions_lock = threading.Lock()
