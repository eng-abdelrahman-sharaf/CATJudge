"""
CatJudge Server - App Port Pool Manager

Pool of application ports; each session gets a unique port, injected via the
PORT env var into the web app started by set_up_commands so that concurrent
sessions do not collide.
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

APP_PORT_START = 15000
APP_PORT_POOL_SIZE = 50


class AppPortPool:
    """
    Pool of available application ports.

    A unique port is allocated when a session is created and returned to the
    pool when the session closes.
    """

    def __init__(self, start: int = APP_PORT_START, size: int = APP_PORT_POOL_SIZE):
        self.start = start
        self.size = size
        self._available = set(range(start, start + size))
        self._in_use: dict[str, int] = {}  # session_id -> port
        self._lock = threading.Lock()

    def acquire(self, session_id: str) -> Optional[int]:
        """Allocate an application port for the session."""
        with self._lock:
            if session_id in self._in_use:
                return self._in_use[session_id]

            if not self._available:
                return None

            port = min(self._available)  # lowest free port, easier to debug
            self._available.discard(port)
            self._in_use[session_id] = port
            logger.info(f"App port {port} allocated to session {session_id}")
            return port

    def release(self, session_id: str) -> Optional[int]:
        """Return the session's application port to the pool."""
        with self._lock:
            port = self._in_use.pop(session_id, None)
            if port is not None:
                self._available.add(port)
                logger.info(f"App port {port} released from session {session_id}")
            return port

    def get_port(self, session_id: str) -> Optional[int]:
        """Get the session's application port."""
        with self._lock:
            return self._in_use.get(session_id)

    def available_count(self) -> int:
        """Number of ports still available."""
        with self._lock:
            return len(self._available)

    def in_use_count(self) -> int:
        """Number of ports currently in use."""
        with self._lock:
            return len(self._in_use)


# Global app port pool instance
app_port_pool = AppPortPool()
