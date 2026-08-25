"""
CatJudge Client - Python client for CatJudge Server REST API.

Wraps all endpoints of the CatJudge Server into convenient Python functions
that can be called from any client application.
"""

import logging
import os
import time as _time
import requests
from typing import Optional, Any

_logger = logging.getLogger("catjudge_client")

# ---------------------------------------------------------------------------
# Global configuration
# ---------------------------------------------------------------------------
# Default server address: override via the CATJUDGE_SERVER_IP /
# CATJUDGE_SERVER_PORT environment variables, or per call via server_url.
SERVER_IP: str = os.environ.get("CATJUDGE_SERVER_IP", "127.0.0.1")
SERVER_PORT: int = int(os.environ.get("CATJUDGE_SERVER_PORT", "7999"))
DEFAULT_SERVER_URL = f"http://{SERVER_IP}:{SERVER_PORT}"
DEFAULT_TIMEOUT = 60
# browser_open runs set_up_commands (pnpm install / build / pm2 start) and waits
# for a health check; under high concurrency on a shared FS this can take minutes.
DEFAULT_SETUP_TIMEOUT = 300

# ---------------------------------------------------------------------------
# Client-side debug log switches (console & file are independent)
# ---------------------------------------------------------------------------
DEBUG_LOG_ENABLED: bool = False        # Backward-compatible alias of CONSOLE_LOG_ENABLED
CONSOLE_LOG_ENABLED: bool = False      # Emit client debug logs to the console
FILE_LOG_ENABLED: bool = True         # Emit client debug logs to a file

# ---------------------------------------------------------------------------
# Client-side log file path (None = do not write to a local file)
# ---------------------------------------------------------------------------
# Off by default; callers enable it via set_client_log_file(path) after import.
CLIENT_LOG_FILE: Optional[str] = None

# ---------------------------------------------------------------------------
# Internal references to handlers (for dynamic enable/disable)
# ---------------------------------------------------------------------------
_stream_handler: Optional[logging.StreamHandler] = None
_file_handler: Optional[logging.FileHandler] = None


def setup_client_logging():
    """Attach a FileHandler to _logger according to CLIENT_LOG_FILE.

    Call this after setting CLIENT_LOG_FILE to apply the change. It may be
    called repeatedly; each call drops the previous FileHandler first.
    """
    global _stream_handler, _file_handler

    # ---- FileHandler ----
    # Remove any FileHandler added previously.
    for h in _logger.handlers[:]:
        if isinstance(h, logging.FileHandler):
            h.close()
            _logger.removeHandler(h)
    _file_handler = None

    if CLIENT_LOG_FILE is not None:
        os.makedirs(os.path.dirname(CLIENT_LOG_FILE), exist_ok=True)
        _file_handler = logging.FileHandler(CLIENT_LOG_FILE, encoding="utf-8")
        _file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        _logger.addHandler(_file_handler)

    # ---- StreamHandler ----
    # Ensure _logger has exactly one StreamHandler, reusing an existing one.
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
               for h in _logger.handlers):
        _stream_handler = logging.StreamHandler()
        _stream_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        _logger.addHandler(_stream_handler)
    elif _stream_handler is None:
        # Record a reference to the pre-existing StreamHandler.
        for h in _logger.handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                _stream_handler = h
                break

    _logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _log_debug(msg: str) -> None:
    """Emit to console and/or file per CONSOLE_LOG_ENABLED / FILE_LOG_ENABLED."""
    if CONSOLE_LOG_ENABLED and _stream_handler is not None:
        _stream_handler.emit(
            logging.LogRecord("catjudge_client", logging.INFO, "", 0, msg, (), None)
        )
    if FILE_LOG_ENABLED and _file_handler is not None:
        _file_handler.emit(
            logging.LogRecord("catjudge_client", logging.INFO, "", 0, msg, (), None)
        )


def _post(endpoint: str, json: Optional[dict] = None, params: Optional[dict] = None,
          server_url: str = DEFAULT_SERVER_URL, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Send a POST request and return the JSON response."""
    url = f"{server_url}{endpoint}"
    t0 = _time.time()
    _log_debug(f"[CLIENT-REQ] POST {endpoint} sending...")
    resp = requests.post(url, json=json, params=params, timeout=timeout)
    elapsed = _time.time() - t0
    _log_debug(f"[CLIENT-RES] POST {endpoint} -> {resp.status_code} ({elapsed:.3f}s)")
    if resp.status_code >= 400:
        # Log the response body before raising, to aid troubleshooting.
        try:
            body = resp.json()
        except Exception:
            body = resp.text[:500]
        _log_debug(f"[CLIENT-ERR] POST {endpoint} body: {body}")
    resp.raise_for_status()
    return resp.json()


def _get(endpoint: str, params: Optional[dict] = None,
         server_url: str = DEFAULT_SERVER_URL, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Send a GET request and return the JSON response."""
    url = f"{server_url}{endpoint}"
    t0 = _time.time()
    _log_debug(f"[CLIENT-REQ] GET {endpoint} sending...")
    resp = requests.get(url, params=params, timeout=timeout)
    elapsed = _time.time() - t0
    _log_debug(f"[CLIENT-RES] GET {endpoint} -> {resp.status_code} ({elapsed:.3f}s)")
    resp.raise_for_status()
    return resp.json()


# ===========================================================================
# Health
# ===========================================================================

def health(server_url: str = DEFAULT_SERVER_URL, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """GET /health - Check server health and resource status."""
    return _get("/health", server_url=server_url, timeout=timeout)


# ===========================================================================
# Session management
# ===========================================================================

def session_create(
    task_name: str,
    session_id: Optional[str] = None,
    enable_video: bool = False,
    video_framerate: int = 30,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /session/create - Create a new session with a virtual display."""
    body = {
        "task_name": task_name,
        "enable_video": enable_video,
        "video_framerate": video_framerate,
    }
    if session_id is not None:
        body["session_id"] = session_id
    return _post("/session/create", json=body, server_url=server_url, timeout=timeout)


def session_close(
    session_id: str,
    tear_down_commands: Optional[list[str]] = None,
    project_path: Optional[str] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /session/close - Close an existing session.

    Args:
        tear_down_commands: Shutdown commands run in the session display
            environment after closing the browser but before releasing the
            display. None means no extra commands are run.
        project_path: Absolute project directory path; overrides the
            project_path recorded on the session (optional).
    """
    if tear_down_commands is not None or project_path is not None:
        # New style: JSON body.
        body: dict = {"session_id": session_id}
        if tear_down_commands is not None:
            body["tear_down_commands"] = tear_down_commands
        if project_path is not None:
            body["project_path"] = project_path
        return _post("/session/close", json=body, server_url=server_url, timeout=timeout)
    # Old style: query param (kept for backward compatibility).
    return _post("/session/close", params={"session_id": session_id},
                 server_url=server_url, timeout=timeout)


def env_precleanup(
    tear_down_commands: Optional[list[str]] = None,
    project_path: Optional[str] = None,
    project_url: Optional[str] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /env/precleanup - Clean up leftover service processes (session-free).

    Call this before the first setup. An upstream coding / doc-gen agent may
    leave a process still listening on the target port (typically
    ``nohup node server.js &`` that was never killed). Such a process belongs to
    no session, so session-level cleanup misses it and the very first setup hits
    ``EADDRINUSE`` with no chance of recovery on retry.

    Args:
        tear_down_commands: The project's own shutdown commands, run first.
        project_path: The cwd for the tear_down commands.
        project_url: Port is parsed from this, used as a fuser -k fallback kill.

    Returns:
        ``{"success": True, "tear_down_ok": ..., "port": ..., "port_freed": ...,
        "detail": ...}``. The server always returns success=True: precleanup is
        best-effort and must not block setup.
    """
    body: dict = {}
    if tear_down_commands is not None:
        body["tear_down_commands"] = tear_down_commands
    if project_path is not None:
        body["project_path"] = project_path
    if project_url is not None:
        body["project_url"] = project_url
    return _post("/env/precleanup", json=body, server_url=server_url, timeout=timeout)


def sessions_list(
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /sessions - List all active sessions."""
    return _get("/sessions", server_url=server_url, timeout=timeout)


# The /clear endpoint was removed server-side (the server no longer owns default
# screenshot/recording directories), so the old clear(task_name) function is gone
# too. Callers must manage their own output directories.


# ===========================================================================
# Batch session management
# ===========================================================================

def session_batch_create(
    task_names: list,
    session_id_prefix: Optional[str] = None,
    enable_video: bool = False,
    video_framerate: int = 30,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /session/batch_create - Create multiple sessions at once."""
    body = {
        "task_names": task_names,
        "enable_video": enable_video,
        "video_framerate": video_framerate,
    }
    if session_id_prefix is not None:
        body["session_id_prefix"] = session_id_prefix
    return _post("/session/batch_create", json=body, server_url=server_url, timeout=timeout)


def session_batch_close(
    session_ids: list,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /session/batch_close - Close multiple sessions at once."""
    return _post("/session/batch_close", json={"session_ids": session_ids},
                 server_url=server_url, timeout=timeout)


# ===========================================================================
# Browser management
# ===========================================================================

def browser_open(
    session_id: str,
    html_file: Optional[str] = None,
    wait_time: float = 2.0,
    proxy_server: Optional[str] = None,
    project_url: Optional[str] = None,
    project_path: Optional[str] = None,
    set_up_commands: Optional[list[str]] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /browser/open - Open a browser with the specified HTML file or URL.

    At least one of ``project_url`` and ``html_file`` must be provided. When
    ``project_url`` is present it takes precedence and ``html_file`` is ignored.

    Args:
        html_file: HTML file name or path, used by the classic single-file mode.
            May be omitted when project_url is given.
        project_url: The URL for the browser to open (takes precedence over
            html_file).
        project_path: Absolute project directory path, used as the cwd when
            running the set_up / tear_down commands.
        set_up_commands: Startup commands run in the session display environment
            before opening the browser.
    """
    body: dict = {
        "session_id": session_id,
        "wait_time": wait_time,
    }
    if html_file is not None:
        body["html_file"] = html_file
    if proxy_server is not None:
        body["proxy_server"] = proxy_server
    if project_url is not None:
        body["project_url"] = project_url
    if project_path is not None:
        body["project_path"] = project_path
    if set_up_commands is not None:
        body["set_up_commands"] = set_up_commands
    return _post("/browser/open", json=body, server_url=server_url, timeout=timeout)


def browser_close(
    session_id: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /browser/close - Close the browser in a session."""
    return _post("/browser/close", json={"session_id": session_id},
                 server_url=server_url, timeout=timeout)


def browser_status(
    session_id: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /browser/status/{session_id} - Get browser running status."""
    return _get(f"/browser/status/{session_id}", server_url=server_url, timeout=timeout)


# ===========================================================================
# PyAutoGUI operations
# ===========================================================================

def pyautogui_screenshot(
    session_id: str,
    path: Optional[str] = None,
    region: Optional[tuple] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/screenshot - Take a screenshot via PyAutoGUI.

    Args:
        path: Custom save path including the file name; when not None it takes
            precedence over the default location.
    """
    body = {"session_id": session_id}
    if path is not None:
        body["path"] = path
    if region is not None:
        body["region"] = region
    return _post("/pyautogui/screenshot", json=body, server_url=server_url, timeout=timeout)


def pyautogui_execute(
    session_id: str,
    script: str,
    script_timeout: int = 60,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/execute - Execute a PyAutoGUI script in the session."""
    body = {
        "session_id": session_id,
        "script": script,
        "timeout": script_timeout,
    }
    return _post("/pyautogui/execute", json=body, server_url=server_url, timeout=timeout)


def pyautogui_run(
    task_name: str,
    script: str,
    task_id: str,
    script_timeout: int = 60,
    enable_video: bool = False,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/run - One-shot: create session, execute script, close session."""
    body = {
        "task_name": task_name,
        "script": script,
        "task_id": task_id,
        "timeout": script_timeout,
        "enable_video": enable_video,
    }
    return _post("/pyautogui/run", json=body, server_url=server_url, timeout=timeout)


def pyautogui_locate(
    session_id: str,
    image_path: str,
    confidence: float = 0.9,
    grayscale: bool = False,
    region: Optional[tuple] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/locate - Locate an image on screen."""
    body = {
        "session_id": session_id,
        "image_path": image_path,
        "confidence": confidence,
        "grayscale": grayscale,
    }
    if region is not None:
        body["region"] = region
    return _post("/pyautogui/locate", json=body, server_url=server_url, timeout=timeout)


def pyautogui_locate_all(
    session_id: str,
    image_path: str,
    confidence: float = 0.9,
    grayscale: bool = False,
    region: Optional[tuple] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/locate_all - Locate all occurrences of an image on screen."""
    body = {
        "session_id": session_id,
        "image_path": image_path,
        "confidence": confidence,
        "grayscale": grayscale,
    }
    if region is not None:
        body["region"] = region
    return _post("/pyautogui/locate_all", json=body, server_url=server_url, timeout=timeout)


# ===========================================================================
# PyAutoGUI atomic mouse operations
# ===========================================================================

def pyautogui_click(
    session_id: str,
    x: int,
    y: int,
    clicks: int = 1,
    button: str = "left",
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/click - Click at coordinates via PyAutoGUI."""
    params = {"session_id": session_id, "x": x, "y": y,
              "clicks": clicks, "button": button}
    return _post("/pyautogui/click", params=params, server_url=server_url, timeout=timeout)


def pyautogui_double_click(
    session_id: str,
    x: int,
    y: int,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/double_click - Double click at coordinates via PyAutoGUI."""
    params = {"session_id": session_id, "x": x, "y": y}
    return _post("/pyautogui/double_click", params=params, server_url=server_url, timeout=timeout)


def pyautogui_right_click(
    session_id: str,
    x: int,
    y: int,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/right_click - Right click at coordinates via PyAutoGUI."""
    params = {"session_id": session_id, "x": x, "y": y}
    return _post("/pyautogui/right_click", params=params, server_url=server_url, timeout=timeout)


def pyautogui_move_to(
    session_id: str,
    x: int,
    y: int,
    duration: float = 0.0,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/move_to - Move mouse cursor to coordinates."""
    params = {"session_id": session_id, "x": x, "y": y, "duration": duration}
    return _post("/pyautogui/move_to", params=params, server_url=server_url, timeout=timeout)


def pyautogui_drag_to(
    session_id: str,
    x: int,
    y: int,
    duration: float = 0.5,
    button: str = "left",
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/drag_to - Drag mouse to target coordinates."""
    params = {"session_id": session_id, "x": x, "y": y,
              "duration": duration, "button": button}
    return _post("/pyautogui/drag_to", params=params, server_url=server_url, timeout=timeout)


def pyautogui_drag(
    session_id: str,
    x_offset: int,
    y_offset: int,
    duration: float = 0.5,
    button: str = "left",
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/drag - Relative drag by offset."""
    params = {"session_id": session_id, "x_offset": x_offset, "y_offset": y_offset,
              "duration": duration, "button": button}
    return _post("/pyautogui/drag", params=params, server_url=server_url, timeout=timeout)


def pyautogui_scroll(
    session_id: str,
    clicks: int,
    x: Optional[int] = None,
    y: Optional[int] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/scroll - Scroll mouse wheel (positive=up, negative=down)."""
    params: dict = {"session_id": session_id, "clicks": clicks}
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/pyautogui/scroll", params=params, server_url=server_url, timeout=timeout)


# ===========================================================================
# PyAutoGUI atomic keyboard operations
# ===========================================================================

def pyautogui_type_text(
    session_id: str,
    text: str,
    interval: float = 0.0,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/type_text - Type text character by character."""
    params = {"session_id": session_id, "text": text, "interval": interval}
    return _post("/pyautogui/type_text", params=params, server_url=server_url, timeout=timeout)


def pyautogui_press(
    session_id: str,
    key: str,
    presses: int = 1,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/press - Press a key."""
    params = {"session_id": session_id, "key": key, "presses": presses}
    return _post("/pyautogui/press", params=params, server_url=server_url, timeout=timeout)


def pyautogui_hotkey(
    session_id: str,
    keys: list,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/hotkey - Press a key combination (e.g. ["ctrl", "c"])."""
    return _post("/pyautogui/hotkey", params={"session_id": session_id},
                 json=keys, server_url=server_url, timeout=timeout)


def pyautogui_key_down(
    session_id: str,
    key: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/key_down - Hold down a key."""
    params = {"session_id": session_id, "key": key}
    return _post("/pyautogui/key_down", params=params, server_url=server_url, timeout=timeout)


def pyautogui_key_up(
    session_id: str,
    key: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /pyautogui/key_up - Release a key."""
    params = {"session_id": session_id, "key": key}
    return _post("/pyautogui/key_up", params=params, server_url=server_url, timeout=timeout)


def recording_control(
    session_id: str,
    action: str,
    custom_path: Optional[str] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /recording/control - Start or stop screen recording ('start'/'stop').

    Args:
        custom_path: Custom video save path including the file name; when not
            None it takes precedence (only meaningful for 'start').
    """
    body = {
        "session_id": session_id,
        "action": action,
    }
    if custom_path is not None:
        body["custom_path"] = custom_path
    return _post("/recording/control", json=body, server_url=server_url, timeout=timeout)


# ===========================================================================
# Playwright script execution
# ===========================================================================

def playwright_execute(
    session_id: str,
    script: str,
    script_timeout: int = 60,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/execute - Execute an async Playwright script."""
    body = {
        "session_id": session_id,
        "script": script,
        "timeout": script_timeout,
    }
    return _post("/playwright/execute", json=body, server_url=server_url, timeout=timeout)


def playwright_execute_js(
    session_id: str,
    script: str,
    script_timeout: int = 30,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/execute_js - Execute a Playwright JS script via Node.js sidecar."""
    body = {
        "session_id": session_id,
        "script": script,
        "timeout": script_timeout,
    }
    return _post("/playwright/execute_js", json=body, server_url=server_url, timeout=timeout)


# ===========================================================================
# Playwright actions
# ===========================================================================

def playwright_click(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    button: str = "left",
    click_count: int = 1,
    delay: float = 0,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/click - Click via Playwright (by selector or coordinates)."""
    params = {"session_id": session_id, "button": button,
              "click_count": click_count, "delay": delay}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/click", params=params, server_url=server_url, timeout=timeout)


def playwright_dblclick(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    button: str = "left",
    delay: float = 0,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/dblclick - Double-click via Playwright."""
    params = {"session_id": session_id, "button": button, "delay": delay}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/dblclick", params=params, server_url=server_url, timeout=timeout)


def playwright_fill(
    session_id: str,
    value: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/fill - Fill an input field with text."""
    params = {"session_id": session_id, "value": value}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/fill", params=params, server_url=server_url, timeout=timeout)


def playwright_type(
    session_id: str,
    text: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    delay: int = 50,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/type - Type text character by character."""
    params = {"session_id": session_id, "text": text, "delay": delay}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/type", params=params, server_url=server_url, timeout=timeout)


def playwright_select(
    session_id: str,
    selector: str,
    value: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/select - Select an option from a <select> element."""
    params = {"session_id": session_id, "selector": selector, "value": value}
    return _post("/playwright/select", params=params, server_url=server_url, timeout=timeout)


def playwright_check(
    session_id: str,
    selector: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/check - Check a checkbox."""
    params = {"session_id": session_id, "selector": selector}
    return _post("/playwright/check", params=params, server_url=server_url, timeout=timeout)


def playwright_uncheck(
    session_id: str,
    selector: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/uncheck - Uncheck a checkbox."""
    params = {"session_id": session_id, "selector": selector}
    return _post("/playwright/uncheck", params=params, server_url=server_url, timeout=timeout)


def playwright_text(
    session_id: str,
    selector: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /playwright/text - Get text content of an element."""
    params = {"session_id": session_id, "selector": selector}
    return _get("/playwright/text", params=params, server_url=server_url, timeout=timeout)


def playwright_value(
    session_id: str,
    selector: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /playwright/value - Get the value of an input element."""
    params = {"session_id": session_id, "selector": selector}
    return _get("/playwright/value", params=params, server_url=server_url, timeout=timeout)


def playwright_screenshot(
    session_id: str,
    path: Optional[str] = None,
    full_page: bool = False,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/screenshot - Take a screenshot via Playwright."""
    params = {"session_id": session_id, "full_page": full_page}
    if path is not None:
        params["path"] = path
    return _post("/playwright/screenshot", params=params, server_url=server_url, timeout=timeout)


def playwright_wait(
    session_id: str,
    selector: str,
    state: str = "visible",
    wait_timeout: int = 30000,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/wait - Wait for an element to reach a given state."""
    params = {"session_id": session_id, "selector": selector,
              "state": state, "timeout": wait_timeout}
    return _post("/playwright/wait", params=params, server_url=server_url, timeout=timeout)


def playwright_hover(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/hover - Hover over an element or coordinates."""
    params = {"session_id": session_id}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/hover", params=params, server_url=server_url, timeout=timeout)


def playwright_press(
    session_id: str,
    key: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/press - Press a keyboard key."""
    params = {"session_id": session_id, "key": key}
    if selector is not None:
        params["selector"] = selector
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/press", params=params, server_url=server_url, timeout=timeout)


def playwright_drag(
    session_id: str,
    from_selector: Optional[str] = None,
    to_selector: Optional[str] = None,
    from_x: Optional[float] = None,
    from_y: Optional[float] = None,
    to_x: Optional[float] = None,
    to_y: Optional[float] = None,
    steps: int = 10,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/drag - Drag from one element/position to another."""
    params = {"session_id": session_id, "steps": steps}
    if from_selector is not None:
        params["from_selector"] = from_selector
    if to_selector is not None:
        params["to_selector"] = to_selector
    if from_x is not None:
        params["from_x"] = from_x
    if from_y is not None:
        params["from_y"] = from_y
    if to_x is not None:
        params["to_x"] = to_x
    if to_y is not None:
        params["to_y"] = to_y
    return _post("/playwright/drag", params=params, server_url=server_url, timeout=timeout)


def playwright_scroll(
    session_id: str,
    delta_x: float = 0,
    delta_y: float = 0,
    x: Optional[float] = None,
    y: Optional[float] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/scroll - Scroll the page."""
    params = {"session_id": session_id, "delta_x": delta_x, "delta_y": delta_y}
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/scroll", params=params, server_url=server_url, timeout=timeout)


def playwright_mouse_down(
    session_id: str,
    button: str = "left",
    click_count: int = 1,
    x: Optional[float] = None,
    y: Optional[float] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/mouse/down - Press mouse button down."""
    params = {"session_id": session_id, "button": button, "click_count": click_count}
    if x is not None:
        params["x"] = x
    if y is not None:
        params["y"] = y
    return _post("/playwright/mouse/down", params=params, server_url=server_url, timeout=timeout)


def playwright_mouse_up(
    session_id: str,
    button: str = "left",
    click_count: int = 1,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/mouse/up - Release mouse button."""
    params = {"session_id": session_id, "button": button, "click_count": click_count}
    return _post("/playwright/mouse/up", params=params, server_url=server_url, timeout=timeout)


def playwright_mouse_move(
    session_id: str,
    x: float,
    y: float,
    steps: int = 1,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /playwright/mouse/move - Move mouse to position."""
    params = {"session_id": session_id, "x": x, "y": y, "steps": steps}
    return _post("/playwright/mouse/move", params=params, server_url=server_url, timeout=timeout)


# ===========================================================================
# Accessibility (A11y)
# ===========================================================================

def a11y_tree(
    session_id: str,
    current_viewport_only: bool = True,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/tree - Get the raw accessibility tree."""
    body = {
        "session_id": session_id,
        "current_viewport_only": current_viewport_only,
    }
    return _post("/a11y/tree", json=body, server_url=server_url, timeout=timeout)


def a11y_parsed(
    session_id: str,
    current_viewport_only: bool = True,
    clean_tree: bool = True,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/parsed - Get the parsed accessibility tree as a string."""
    body = {
        "session_id": session_id,
        "current_viewport_only": current_viewport_only,
        "clean_tree": clean_tree,
    }
    return _post("/a11y/parsed", json=body, server_url=server_url, timeout=timeout)


def cdp_execute(
    session_id: str,
    method: str,
    params: Optional[dict] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/cdp - Execute a raw CDP (Chrome DevTools Protocol) command."""
    body = {
        "session_id": session_id,
        "method": method,
    }
    if params is not None:
        body["params"] = params
    return _post("/a11y/cdp", json=body, server_url=server_url, timeout=timeout)


def js_execute(
    session_id: str,
    script: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/eval - Execute JavaScript in the browser page."""
    body = {
        "session_id": session_id,
        "script": script,
    }
    return _post("/a11y/eval", json=body, server_url=server_url, timeout=timeout)


def a11y_locate(
    session_id: str,
    node_id: Optional[str] = None,
    role: Optional[str] = None,
    name: Optional[str] = None,
    text: Optional[str] = None,
    exact_match: bool = False,
    index: int = 0,
    current_viewport_only: bool = True,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/locate - Locate an element by accessibility attributes."""
    body = {
        "session_id": session_id,
        "exact_match": exact_match,
        "index": index,
        "current_viewport_only": current_viewport_only,
    }
    if node_id is not None:
        body["node_id"] = node_id
    if role is not None:
        body["role"] = role
    if name is not None:
        body["name"] = name
    if text is not None:
        body["text"] = text
    return _post("/a11y/locate", json=body, server_url=server_url, timeout=timeout)


def a11y_locate_all(
    session_id: str,
    node_id: Optional[str] = None,
    role: Optional[str] = None,
    name: Optional[str] = None,
    text: Optional[str] = None,
    exact_match: bool = False,
    index: int = 0,
    current_viewport_only: bool = True,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /a11y/locate_all - Locate all matching elements by accessibility attributes."""
    body = {
        "session_id": session_id,
        "exact_match": exact_match,
        "index": index,
        "current_viewport_only": current_viewport_only,
    }
    if node_id is not None:
        body["node_id"] = node_id
    if role is not None:
        body["role"] = role
    if name is not None:
        body["name"] = name
    if text is not None:
        body["text"] = text
    return _post("/a11y/locate_all", json=body, server_url=server_url, timeout=timeout)


# ===========================================================================
# Time control
# ===========================================================================

def time_pause(
    session_id: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /time/pause - Pause JS execution and virtual time."""
    return _post("/time/pause", json={"session_id": session_id},
                 server_url=server_url, timeout=timeout)


def time_resume(
    session_id: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /time/resume - Resume JS execution and virtual time."""
    return _post("/time/resume", json={"session_id": session_id},
                 server_url=server_url, timeout=timeout)


def time_fast_forward(
    session_id: str,
    milliseconds: int,
    step: Optional[int] = None,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /time/fast_forward - Fast-forward virtual time by N milliseconds."""
    body = {
        "session_id": session_id,
        "milliseconds": milliseconds,
    }
    if step is not None:
        body["step"] = step
    return _post("/time/fast_forward", json=body, server_url=server_url, timeout=timeout)


def time_status(
    session_id: str,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /time/status/{session_id} - Get time-control status."""
    return _get(f"/time/status/{session_id}", server_url=server_url, timeout=timeout)


# ===========================================================================
# Server debug log control
# ===========================================================================

def get_server_debug_log(
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """GET /debug/log - Query the server-side debug log switch state."""
    return _get("/debug/log", server_url=server_url, timeout=timeout)


def set_server_debug_log(
    enabled: bool,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /debug/log?enabled=true/false - Set the server debug log switch (console and file at once)."""
    return _post("/debug/log", params={"enabled": enabled},
                 server_url=server_url, timeout=timeout)


def set_server_console_log(
    enabled: bool = False,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /debug/log/console?enabled=true/false - Set only the server *console* debug log switch."""
    return _post("/debug/log/console", params={"enabled": enabled},
                 server_url=server_url, timeout=timeout)


def set_server_file_log(
    enabled: bool = True,
    server_url: str = DEFAULT_SERVER_URL,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """POST /debug/log/file?enabled=true/false - Set only the server *file* debug log switch."""
    return _post("/debug/log/file", params={"enabled": enabled},
                 server_url=server_url, timeout=timeout)


# ===========================================================================
# Client debug log control
# ===========================================================================

def get_client_debug_log() -> dict:
    """Query the client-side debug log switch state."""
    return {
        "console_log_enabled": CONSOLE_LOG_ENABLED,
        "file_log_enabled": FILE_LOG_ENABLED,
        "client_log_file": CLIENT_LOG_FILE,
        # Backward compatible: "enabled" if either switch is True.
        "debug_log_enabled": CONSOLE_LOG_ENABLED or FILE_LOG_ENABLED,
    }


def set_client_debug_log(enabled: bool) -> dict:
    """Set the client debug log switch (console and file at once; backward compatible)."""
    global DEBUG_LOG_ENABLED, CONSOLE_LOG_ENABLED, FILE_LOG_ENABLED
    DEBUG_LOG_ENABLED = enabled
    CONSOLE_LOG_ENABLED = enabled
    FILE_LOG_ENABLED = enabled
    return get_client_debug_log()


def set_client_console_log(enabled: bool) -> dict:
    """Set only the client *console* debug log switch."""
    global DEBUG_LOG_ENABLED, CONSOLE_LOG_ENABLED
    CONSOLE_LOG_ENABLED = enabled
    # Keep the backward-compatible alias in sync.
    DEBUG_LOG_ENABLED = CONSOLE_LOG_ENABLED or FILE_LOG_ENABLED
    return get_client_debug_log()


def set_client_file_log(enabled: bool) -> dict:
    """Set only the client *file* debug log switch."""
    global DEBUG_LOG_ENABLED, FILE_LOG_ENABLED
    FILE_LOG_ENABLED = enabled
    DEBUG_LOG_ENABLED = CONSOLE_LOG_ENABLED or FILE_LOG_ENABLED
    return get_client_debug_log()


def set_client_log_file(path: Optional[str]) -> dict:
    """Set the client log file path; setup_client_logging() is called to apply it.

    Args:
        path: Absolute log file path; None means do not write to a local file.
    """
    global CLIENT_LOG_FILE
    CLIENT_LOG_FILE = path
    setup_client_logging()
    return get_client_debug_log()
