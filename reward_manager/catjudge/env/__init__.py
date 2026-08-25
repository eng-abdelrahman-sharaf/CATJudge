"""
catjudge.env - environment management.

Two public components:

1. ``EnvServer``: starts, monitors and stops the catjudge_server FastAPI service
   as a subprocess.
2. ``client``: re-export of the ``catjudge.env.client`` Python client module,
   covering the full REST surface (health, session, browser, pyautogui,
   playwright, a11y, time control, debug log).

The server itself lives in the ``catjudge.env.server`` subpackage and holds no
default output directory. Web projects are reached through the Project schema
fields (``project_url`` / ``project_path`` / ``set_up_commands`` /
``tear_down_commands``), passed through ``/browser/open``.
"""

from . import client
from .server_manager import EnvServer

__all__ = ["EnvServer", "client"]
