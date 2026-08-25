"""
CatJudge Server - Core Components
"""

from .display_pool import DisplayPool, display_pool
from .port_pool import AppPortPool, app_port_pool
from .virtual_display import VirtualDisplayManager
from .screen_recorder import ScreenRecorder
from .browser_manager import PlaywrightBrowserManager
from .session import Session, sessions, sessions_lock
from .session_watchdog import run_watchdog
from .node_sidecar import NodeSidecar, node_sidecar

__all__ = [
    "DisplayPool",
    "display_pool",
    "AppPortPool",
    "app_port_pool",
    "VirtualDisplayManager",
    "ScreenRecorder",
    "PlaywrightBrowserManager",
    "Session",
    "sessions",
    "sessions_lock",
    "run_watchdog",
    "NodeSidecar",
    "node_sidecar",
]
