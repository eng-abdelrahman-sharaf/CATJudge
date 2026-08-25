"""
EnvServer - process-level CatJudge server management.

A convenience wrapper to start, health-check and stop the
``catjudge.env.server`` FastAPI service, so callers (the free_explore manager,
the reward manager) do not have to manage a uvicorn process themselves.

Typical usage::

    from reward_manager.catjudge.env import EnvServer, client

    with EnvServer(port=7999) as srv:
        client.health(server_url=srv.url)
        client.session_create(task_name="demo", server_url=srv.url)
        ...

Or drive it manually::

    srv = EnvServer(port=7999)
    srv.start()
    try:
        ...
    finally:
        srv.stop()
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from typing import Optional

from . import client as _client

logger = logging.getLogger(__name__)


class EnvServer:
    """Manage a local ``catjudge.env.server`` uvicorn process.

    Parameters
    ----------
    host : str
        Bind address passed to uvicorn. Defaults to ``"0.0.0.0"``.
    port : int
        Bind port passed to uvicorn. Defaults to ``7999``.
    log_file : str, optional
        If provided, set the server's ``SERVER_LOG_FILE`` via env var before
        spawning. Pass ``""`` (empty string) to disable file logging entirely.
    workers : int
        Uvicorn workers. Defaults to ``1`` (the in-process state - display
        pool, session registry - is **not** shared across workers).
    python_executable : str, optional
        Override the python interpreter used to spawn uvicorn. Defaults to
        ``sys.executable``.
    extra_env : dict, optional
        Additional environment variables for the server process.
    """

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 7999,
        log_file: Optional[str] = None,
        workers: int = 1,
        python_executable: Optional[str] = None,
        extra_env: Optional[dict] = None,
    ):
        self.host = host
        self.port = port
        self.log_file = log_file
        self.workers = workers
        self.python_executable = python_executable or sys.executable
        self.extra_env = dict(extra_env or {})
        self._proc: Optional[subprocess.Popen] = None

    # ------------------------------------------------------------------ url
    @property
    def url(self) -> str:
        host_for_url = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        return f"http://{host_for_url}:{self.port}"

    # -------------------------------------------------------------- lifecycle
    def start(
        self,
        wait_for_ready: bool = True,
        ready_timeout: float = 60.0,
        ready_poll_interval: float = 0.5,
    ) -> "EnvServer":
        """Spawn the uvicorn server process.

        Parameters
        ----------
        wait_for_ready : bool
            If ``True``, block until ``/health`` responds OK or
            ``ready_timeout`` seconds elapse.
        ready_timeout : float
            Max seconds to wait for the server to become healthy.
        ready_poll_interval : float
            Health-check poll interval in seconds.
        """
        if self._proc is not None and self._proc.poll() is None:
            logger.warning("EnvServer already running on %s (pid=%d)", self.url, self._proc.pid)
            return self

        env = os.environ.copy()
        env.update(self.extra_env)
        # Pass our log path down to the subprocess; None or "" disables file logging.
        if self.log_file is not None:
            env["CATJUDGE_SERVER_LOG_FILE"] = self.log_file

        cmd = [
            self.python_executable,
            "-m", "uvicorn",
            "reward_manager.catjudge.env.server.main:app",
            "--host", self.host,
            "--port", str(self.port),
            "--workers", str(self.workers),
        ]

        logger.info("Starting EnvServer: %s", " ".join(cmd))
        self._proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=os.setsid,
        )

        if wait_for_ready:
            self.wait_for_ready(timeout=ready_timeout, interval=ready_poll_interval)
        return self

    def wait_for_ready(self, timeout: float = 60.0, interval: float = 0.5) -> None:
        """Poll ``/health`` until OK or timeout."""
        deadline = time.time() + timeout
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(
                    f"EnvServer process exited prematurely with code {self._proc.returncode}"
                )
            try:
                resp = _client.health(server_url=self.url, timeout=int(interval * 2 + 1))
                if resp.get("status") == "healthy":
                    logger.info("EnvServer healthy at %s", self.url)
                    return
            except Exception as e:  # connection refused / timeout / etc.
                last_err = e
            time.sleep(interval)
        raise TimeoutError(
            f"EnvServer at {self.url} not healthy after {timeout}s "
            f"(last error: {last_err})"
        )

    def health(self) -> dict:
        """Single /health call (does not poll)."""
        return _client.health(server_url=self.url)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self, timeout: float = 10.0) -> None:
        """SIGTERM the server, then SIGKILL if it doesn't exit in time."""
        if self._proc is None:
            return
        if self._proc.poll() is not None:
            self._proc = None
            return
        try:
            pgid = os.getpgid(self._proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            self._proc = None
            return

        try:
            self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("EnvServer (pid=%d) did not stop in %.1fs, killing", self._proc.pid, timeout)
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                self._proc.wait(timeout=2.0)
            except Exception:
                pass
        finally:
            self._proc = None

    # -------------------------------------------------------------- context
    def __enter__(self) -> "EnvServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
