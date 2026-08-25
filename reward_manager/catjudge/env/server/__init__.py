"""
CatJudge Server - a PyAutoGUI server that runs tasks in parallel.

Evolved from pyautogui_server.py. Each session gets its own Xvfb virtual
display with a dynamically allocated DISPLAY number, so sessions can be created
and driven concurrently without interfering with each other.

Architecture:
- DisplayPool: hands out available DISPLAY numbers.
- Session: owns an independent VirtualDisplayManager.
- PyAutoGUI work runs on a ProcessPoolExecutor; every PyAutoGUI/Playwright
  action executes on its own session's DISPLAY.

Key design point: scripts run in subprocesses rather than threads because each
process gets its own environment block. A worker sets its own DISPLAY before
executing, which avoids the race a shared thread environment would have.
"""

from .main import app, create_app

__version__ = "2.0.0"
__all__ = ["app", "create_app"]
