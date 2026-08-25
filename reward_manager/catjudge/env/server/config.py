"""
CatJudge Server - global configuration.
"""

import os
from typing import Optional

# =============================================================================
# Log Directory
# =============================================================================
# Defaults to ./log inside this package; callers may override before startup.
# Screenshot/recording/HTML paths have no defaults -- callers supply them
# explicitly via the Project schema or the API.
SERVER_ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_DIR: str = os.path.join(SERVER_ROOT, "log")
XVFB_LOG_DIR: str = os.path.join(LOG_DIR, "xvfb")

# =============================================================================
# Virtual Display Settings
# =============================================================================
DEFAULT_DISPLAY_WIDTH = 1920
DEFAULT_DISPLAY_HEIGHT = 1080
DEFAULT_DISPLAY_DEPTH = 24

# =============================================================================
# Display Pool Settings - number of concurrent sessions supported
# =============================================================================
DISPLAY_POOL_START =100 # first DISPLAY number
DISPLAY_POOL_SIZE =50 # max concurrent sessions

# =============================================================================
# Browser Settings
# =============================================================================
# Chromium/Chrome executable path; set CATJUDGE_CHROME_PATH or override here.
DEFAULT_CHROME_PATH =os .environ .get ("CATJUDGE_CHROME_PATH","chrome")

# GPU rendering: True picks the EGL backend (needs a graphics-capable GPU),
# False picks SwiftShader CPU rendering, which works everywhere. Both route
# through ANGLE -- plain --use-gl=egl fails against Xvfb's software GLX.
GPU_RENDERING_ENABLED :bool =os .environ .get ("CATJUDGE_GPU_RENDERING","").lower ()in ("1","true","yes")

# Outbound proxy, e.g. "http://proxy.example.com:8080". Unset means direct connection.
DEFAULT_PROXY_SERVER :Optional [str ]=os .environ .get ("CATJUDGE_PROXY_SERVER")or None

# =============================================================================
# CDP Remote Debugging Port (for Node.js sidecar)
# =============================================================================
# Chrome exposes CDP remote debugging on this base plus the display number,
# e.g. display :100 -> port 9100, display :101 -> port 9101, ...
CDP_PORT_BASE = 9000

# =============================================================================
# Node.js Sidecar Settings
# =============================================================================
# Path to the sidecar.js script (sits alongside this package).
NODE_SIDECAR_SCRIPT: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sidecar.js")

# Playwright's bundled JS driver package, shipped with the Python playwright
# package -- no npm install needed.
PLAYWRIGHT_DRIVER_PATH: str = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
"..","..","..",# walking up to the miniconda envs level is unreliable
)
# Resolve dynamically instead, from the installed playwright package location.
try:
    import playwright as _pw
    PLAYWRIGHT_DRIVER_PATH = os.path.join(os.path.dirname(_pw.__file__), "driver", "package")
except ImportError:
    PLAYWRIGHT_DRIVER_PATH = ""

    # Node.js executable; defaults to whatever "node" is on PATH.
NODE_EXECUTABLE: str = os.environ.get("NODE_EXECUTABLE", "node")

# Inject the port_pool-assigned app_port into set_up_commands via PORT. True
# avoids sessions fighting over ports, but project_url's port must be rewritten
# to match or the health check fails. False lets the project use its own port.
INJECT_APP_PORT_ENV: bool = False

# =============================================================================
# Process Pool Settings
# =============================================================================
PYAUTOGUI_PROCESS_POOL_SIZE = 20

# =============================================================================
# Session Watchdog Settings
# =============================================================================
SESSION_WATCHDOG_INTERVAL = 60  # seconds between health checks
SESSION_IDLE_TIMEOUT = 600      # seconds; sessions idle longer than this are auto-closed by watchdog

# =============================================================================
# Dialog Handling Settings
# =============================================================================
DIALOG_DEFAULT_POLICY ="accept"# "accept" | "dismiss" - default auto-handling policy
DIALOG_HISTORY_MAX =50 # max dialog events recorded per session

# =============================================================================
# Debug Log Settings (console & file are independent)
# =============================================================================
DEBUG_LOG_ENABLED :bool =False # back-compat alias for CONSOLE_LOG_ENABLED
CONSOLE_LOG_ENABLED :bool =False # emit [REQ]/[RES] debug logs to the console
FILE_LOG_ENABLED :bool =True # write [REQ]/[RES] debug logs to file

# Server log file path; None means log to stderr only. Defaults to
# <LOG_DIR>/server.log and can be overridden with CATJUDGE_SERVER_LOG_FILE.
# Setting that variable to "" disables file logging.
_env_log_file = os.environ.get("CATJUDGE_SERVER_LOG_FILE")
if _env_log_file is None:
    SERVER_LOG_FILE: Optional[str] = os.path.join(LOG_DIR, "server.log")
elif _env_log_file == "":
    SERVER_LOG_FILE: Optional[str] = None
else:
    SERVER_LOG_FILE: Optional[str] = _env_log_file
