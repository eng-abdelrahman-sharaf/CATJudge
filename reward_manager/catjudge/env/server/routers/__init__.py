"""
CatJudge Server - API Routers
"""

from .session import router as session_router
from .pyautogui import router as pyautogui_router
from .browser import router as browser_router
from .a11y import router as a11y_router
from .playwright import router as playwright_router
from .batch import router as batch_router
from .time_control import router as time_control_router
from .debug import router as debug_router

__all__ = [
    "session_router",
    "pyautogui_router",
    "browser_router",
    "a11y_router",
    "playwright_router",
    "batch_router",
    "time_control_router",
    "debug_router",
]
