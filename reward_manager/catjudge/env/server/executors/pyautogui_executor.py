"""
CatJudge Server - PyAutoGUI Executor

Subprocess entry points. These must be module-level top-level functions so they
can be pickled. They run on a ProcessPoolExecutor, which gives each worker its
own environment block.
"""

import logging
import multiprocessing
import os
import time
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Optional

from ..config import PYAUTOGUI_PROCESS_POOL_SIZE

_executor_lock = threading.Lock()
_logger = logging.getLogger(__name__)

# DISPLAY that pyautogui is currently bound to in this worker process.
_current_display: Optional[str] = None


def _wait_for_x11_socket(display_str: str, timeout: float = 2.0, poll_interval: float = 0.2):
    """Wait until the X11 socket file exists.

    VirtualDisplayManager.start already returns only once Xvfb is up and its
    socket is ready, so this guards the narrow window where Xvfb crashed after
    start() and was restarted by the router. The short timeout keeps a dead
    Xvfb from tying up a ProcessPoolExecutor worker.

    Args:
        display_str: DISPLAY value, e.g. ":128"
        timeout: maximum wait in seconds
        poll_interval: polling interval in seconds

    Raises:
        RuntimeError: the socket still does not exist after the timeout
    """
    display_num = display_str.lstrip(":")
    socket_path = f"/tmp/.X11-unix/X{display_num}"

    if os.path.exists(socket_path):
        return

    _pid = os.getpid()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(socket_path):
            return
        time.sleep(poll_interval)

    # Timed out; report something diagnosable.
    raise RuntimeError(
        f"[pid={_pid}] X11 socket {socket_path} not found after "
        f"{timeout}s — Xvfb for display {display_str} may have failed to start"
    )


def _ensure_display(display_str: str):
    """Point pyautogui's Xlib connection at the right DISPLAY.

    pyautogui (via mouseinfo) opens an Xlib connection at import time and caches
    it in a module global. When a worker is reused for a different DISPLAY the
    connection must be rebuilt, or calls block on the dead one. Wait for the
    X11 socket first so early requests do not hit DisplayConnectionError while
    Xvfb is still initializing.
    """
    global _current_display
    os.environ["DISPLAY"] = display_str

    if _current_display == display_str:
        return

    _wait_for_x11_socket(display_str)

    import importlib
    # mouseinfo builds _display = Display(os.environ['DISPLAY']) at module
    # level, so reloading it reopens the Xlib connection.
    import mouseinfo
    importlib.reload(mouseinfo)
    # pyautogui._pyautogui_x11 imported _display by value; its reference is now
    # stale, so reload that module too.
    import pyautogui._pyautogui_x11 as _x11_mod
    importlib.reload(_x11_mod)

    _current_display = display_str


# Global process pool
pyautogui_executor: Optional[ProcessPoolExecutor] = None


def _create_pool() -> ProcessPoolExecutor:
    """Create a new ProcessPoolExecutor. Callers must hold _executor_lock."""
    # Children inherit our $DISPLAY; if it names a nonexistent X server, their
    # mouseinfo import raises DisplayConnectionError and takes down the whole
    # pool. Clear it here -- _ensure_display() sets the real one per operation.
    _stale_display = os.environ.pop("DISPLAY", None)
    if _stale_display:
        _logger.info(
            "Cleared inherited $DISPLAY=%s before spawning process pool",
            _stale_display,
        )
    mp_context = multiprocessing.get_context('spawn')
    return ProcessPoolExecutor(
        max_workers=PYAUTOGUI_PROCESS_POOL_SIZE,
        mp_context=mp_context,
    )


def init_executor():
    """Initialize the process pool."""
    global pyautogui_executor
    with _executor_lock:
        if pyautogui_executor is None:
            pyautogui_executor = _create_pool()
    return pyautogui_executor


def get_executor() -> ProcessPoolExecutor:
    """Return the process pool, rebuilding it if it is in a broken state."""
    global pyautogui_executor
    executor = pyautogui_executor
    if executor is None:
        return init_executor()

    # After a BrokenProcessPool, executor._broken holds a description string
    # rather than False.
    if getattr(executor, '_broken', False):
        with _executor_lock:
            # Double-check: another coroutine may have rebuilt it already.
            if pyautogui_executor is executor:
                _logger.warning(
                    "ProcessPoolExecutor is broken (%s), rebuilding...",
                    getattr(executor, '_broken', 'unknown'),
                )
                try:
                    executor.shutdown(wait=False)
                except Exception:
                    pass
                pyautogui_executor = _create_pool()
                _logger.info("ProcessPoolExecutor rebuilt successfully")
        return pyautogui_executor

    return executor


def shutdown_executor():
    """Shut down the process pool."""
    global pyautogui_executor
    with _executor_lock:
        if pyautogui_executor:
            pyautogui_executor.shutdown(wait=True)
            pyautogui_executor = None


def subprocess_take_screenshot(
    display_str: str,
    path: str,
    region: Optional[tuple] = None,
    include_cursor: bool = True,
    debug_log: bool = True,
) -> bool:
    """
    Take a screenshot in a subprocess.

    Each subprocess has its own environment block, so setting DISPLAY here does
    not affect any other process.
    """
    import sys
    _pid = os.getpid()

    _ensure_display(display_str)
    if debug_log:
        print(f"[SCREENSHOT pid={_pid}] DISPLAY={display_str} path={path}", flush=True)

    try:
        import pyautogui
        from PIL import Image, ImageDraw

        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1

        if debug_log:
            print(f"[SCREENSHOT pid={_pid}] calling pyautogui.screenshot()...", flush=True)
        if region:
            screenshot = pyautogui.screenshot(region=region)
        else:
            screenshot = pyautogui.screenshot()
        if debug_log:
            print(f"[SCREENSHOT pid={_pid}] pyautogui.screenshot() returned", flush=True)

        if include_cursor:
            try:
                if debug_log:
                    print(f"[SCREENSHOT pid={_pid}] calling pyautogui.position()...", flush=True)
                mouse_x, mouse_y = pyautogui.position()
                if debug_log:
                    print(f"[SCREENSHOT pid={_pid}] pyautogui.position() returned ({mouse_x}, {mouse_y})", flush=True)

                if region:
                    region_x, region_y, region_w, region_h = region
                    if (region_x <= mouse_x < region_x + region_w and
                        region_y <= mouse_y < region_y + region_h):
                        cursor_x = mouse_x - region_x
                        cursor_y = mouse_y - region_y
                    else:
                        cursor_x, cursor_y = None, None
                else:
                    cursor_x, cursor_y = mouse_x, mouse_y

                if cursor_x is not None and cursor_y is not None:
                    if screenshot.mode != 'RGBA':
                        screenshot = screenshot.convert('RGBA')

                    # Build the cursor image inline to avoid a cross-process call.
                    cursor_size = 24
                    cursor_img = Image.new('RGBA', (cursor_size, cursor_size), (0, 0, 0, 0))
                    draw = ImageDraw.Draw(cursor_img)
                    arrow_points = [
                        (0, 0), (0, 18), (5, 14), (8, 21),
                        (11, 20), (8, 13), (14, 13), (0, 0),
                    ]
                    draw.polygon(arrow_points, fill=(255, 255, 255, 255))
                    draw.line(arrow_points, fill=(0, 0, 0, 255), width=1)

                    screenshot.paste(cursor_img, (int(cursor_x), int(cursor_y)), cursor_img)
                    screenshot = screenshot.convert('RGB')

            except Exception as e:
                if debug_log:
                    print(f"[SCREENSHOT pid={_pid}] cursor overlay failed: {e}", flush=True)

        if debug_log:
            print(f"[SCREENSHOT pid={_pid}] saving to {path}...", flush=True)
        screenshot.save(path)
        if debug_log:
            print(f"[SCREENSHOT pid={_pid}] save done", flush=True)
        return True

    except Exception as e:
        if debug_log:
            print(f"[SCREENSHOT pid={_pid}] FAILED on {display_str}: {e}", flush=True)
        return False


def subprocess_execute_script(
    display_str: str,
    script: str,
    session_id: str,
) -> dict:
    """
    Execute a PyAutoGUI script in a subprocess.

    Each subprocess has its own environment block, so setting DISPLAY here does
    not affect any other process. The ``screenshot(path)`` helper exposed to the
    script requires an absolute path, since the server holds no default
    screenshot directory.

    Returns:
        dict: {"success": bool, "result_data": dict, "error": Optional[str]}
    """
    _ensure_display(display_str)

    try:
        import pyautogui
        from PIL import Image
        import time as time_module
        import os as os_module

        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1

        result_data = {}

        def script_screenshot(path: str, region: Optional[tuple] = None, include_cursor: bool = True) -> str:
            """Screenshot helper callable from scripts; ``path`` must be absolute."""
            if not os_module.path.isabs(path):
                raise ValueError("screenshot(path=...) requires an absolute path")
            subprocess_take_screenshot(display_str, path, region, include_cursor)
            return path

        exec_globals = {
            "pyautogui": pyautogui,
            "Image": Image,
            "time": time_module,
            "os": os_module,
            "screenshot": script_screenshot,
            "result_data": result_data,
            "session_id": session_id,
            "display": display_str,
        }

        exec(compile(script, "<script>", "exec"), exec_globals)
        if "main" in exec_globals and callable(exec_globals["main"]):
            exec_globals["main"]()
        elif "test" in exec_globals and callable(exec_globals["test"]):
            exec_globals["test"]()

        return {"success": True, "result_data": result_data, "error": None}

    except Exception as e:
        return {"success": False, "result_data": {}, "error": str(e)}


# =============================================================================
# Atomic mouse operations
# =============================================================================

def subprocess_click(
    display_str: str,
    x: int,
    y: int,
    clicks: int = 1,
    button: str = "left",
) -> dict:
    """Click the mouse in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.click(x=x, y=y, clicks=clicks, button=button)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_move_to(
    display_str: str,
    x: int,
    y: int,
    duration: float = 0.0,
) -> dict:
    """Move the mouse to the given coordinates in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.moveTo(x=x, y=y, duration=duration)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_drag_to(
    display_str: str,
    x: int,
    y: int,
    duration: float = 0.5,
    button: str = "left",
) -> dict:
    """Drag the mouse to the given coordinates in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.dragTo(x=x, y=y, duration=duration, button=button)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_drag_rel(
    display_str: str,
    x_offset: int,
    y_offset: int,
    duration: float = 0.5,
    button: str = "left",
) -> dict:
    """Drag the mouse by a relative offset in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.drag(xOffset=x_offset, yOffset=y_offset, duration=duration, button=button)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_scroll(
    display_str: str,
    clicks: int,
    x: Optional[int] = None,
    y: Optional[int] = None,
) -> dict:
    """Scroll the mouse wheel in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.scroll(clicks=clicks, x=x, y=y)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =============================================================================
# Atomic keyboard operations
# =============================================================================

def subprocess_type_text(
    display_str: str,
    text: str,
    interval: float = 0.0,
) -> dict:
    """Type text character by character in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.typewrite(text, interval=interval)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_press(
    display_str: str,
    key: str,
    presses: int = 1,
) -> dict:
    """Press and release a key in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.press(key, presses=presses)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_hotkey(
    display_str: str,
    keys: list,
) -> dict:
    """Send a hotkey combination in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.hotkey(*keys)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_key_down(
    display_str: str,
    key: str,
) -> dict:
    """Hold a key down in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.keyDown(key)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


def subprocess_key_up(
    display_str: str,
    key: str,
) -> dict:
    """Release a key in a subprocess."""
    _ensure_display(display_str)
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1
        pyautogui.keyUp(key)
        return {"success": True, "error": None}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =============================================================================
# Image location operations
# =============================================================================

def subprocess_locate_on_screen(
    display_str: str,
    image_path: str,
    confidence: float = 0.9,
    grayscale: bool = False,
    region: Optional[tuple] = None
) -> dict:
    """
    Locate an image on screen in a subprocess.

    Returns:
        dict: {"success": bool, "found": bool, "location": Optional[dict], "error": Optional[str]}
    """
    _ensure_display(display_str)

    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1

        # Bail out early if the reference image is missing.
        if not os.path.exists(image_path):
            return {"success": False, "found": False, "location": None, "error": f"Image file not found: {image_path}"}

        location = pyautogui.locateOnScreen(
            image_path,
            confidence=confidence,
            grayscale=grayscale,
            region=region
        )

        if location:
            return {
                "success": True,
                "found": True,
                "location": {
                    "left": location.left,
                    "top": location.top,
                    "width": location.width,
                    "height": location.height,
                    "center_x": location.left + location.width // 2,
                    "center_y": location.top + location.height // 2
                },
                "error": None
            }
        else:
            return {"success": True, "found": False, "location": None, "error": None}

    except Exception as e:
        return {"success": False, "found": False, "location": None, "error": str(e)}


def subprocess_locate_all_on_screen(
    display_str: str,
    image_path: str,
    confidence: float = 0.9,
    grayscale: bool = False,
    region: Optional[tuple] = None
) -> dict:
    """
    Locate every match of an image on screen in a subprocess.

    Returns:
        dict: {"success": bool, "found": bool, "locations": list[dict], "error": Optional[str]}
    """
    _ensure_display(display_str)

    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.1

        if not os.path.exists(image_path):
            return {"success": False, "found": False, "locations": [], "error": f"Image file not found: {image_path}"}

        locations = list(pyautogui.locateAllOnScreen(
            image_path,
            confidence=confidence,
            grayscale=grayscale,
            region=region
        ))

        if locations:
            return {
                "success": True,
                "found": True,
                "locations": [
                    {
                        "left": loc.left,
                        "top": loc.top,
                        "width": loc.width,
                        "height": loc.height,
                        "center_x": loc.left + loc.width // 2,
                        "center_y": loc.top + loc.height // 2
                    }
                    for loc in locations
                ],
                "error": None
            }
        else:
            return {"success": True, "found": False, "locations": [], "error": None}

    except Exception as e:
        return {"success": False, "found": False, "locations": [], "error": str(e)}
