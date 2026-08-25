"""
CatJudge Server - Display Pool Manager

Pool of available DISPLAY numbers; each session gets a unique one.
"""

import logging
import threading
from typing import Optional

from ..config import DISPLAY_POOL_START, DISPLAY_POOL_SIZE

logger = logging.getLogger(__name__)


class DisplayPool:
    """
    Pool of available DISPLAY numbers.

    A unique number is allocated when a session is created and returned to
    the pool when the session closes.
    """

    def __init__(self, start: int = DISPLAY_POOL_START, size: int = DISPLAY_POOL_SIZE):
        self.start = start
        self.size = size
        self._available = set(range(start, start + size))
        self._in_use: dict[str, int] = {}  # session_id -> display_num
        self._lock = threading.Lock()

    def acquire(self, session_id: str) -> Optional[int]:
        """Allocate a DISPLAY number for the session."""
        with self._lock:
            if session_id in self._in_use:
                return self._in_use[session_id]

            if not self._available:
                return None

            display_num = self._available.pop()
            self._in_use[session_id] = display_num
            logger.info(f"Display :{display_num} allocated to session {session_id}")
            return display_num

    def release(self, session_id: str) -> Optional[int]:
        """Return the session's DISPLAY number to the pool."""
        with self._lock:
            if session_id not in self._in_use:
                return None

            display_num = self._in_use.pop(session_id)
            self._available.add(display_num)
            logger.info(f"Display :{display_num} released from session {session_id}")
            return display_num

    def get_display(self, session_id: str) -> Optional[int]:
        """Get the session's DISPLAY number."""
        with self._lock:
            return self._in_use.get(session_id)

    def available_count(self) -> int:
        """Number of DISPLAYs still available."""
        with self._lock:
            return len(self._available)

    def in_use_count(self) -> int:
        """Number of DISPLAYs currently in use."""
        with self._lock:
            return len(self._in_use)


# Global display pool instance
display_pool = DisplayPool()
