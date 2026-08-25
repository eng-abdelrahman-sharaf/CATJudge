"""
CatJudge Server - PyAutoGUI Router

API endpoints for PyAutoGUI screenshots, script execution, and recording control.
"""

import asyncio
import logging
import os
import time
from typing import Optional

from fastapi import APIRouter, HTTPException

from ..core import sessions, ScreenRecorder
from ..models import (
    ScreenshotRequest,
    ScreenshotResponse,
    ExecuteRequest,
    ExecuteResponse,
    RecordingControlRequest,
    RecordingControlResponse,
    OneShopExecuteRequest,
    OneShopExecuteResponse,
    CreateSessionRequest,
    LocateOnScreenRequest,
    LocateOnScreenResponse,
    LocateAllOnScreenRequest,
    LocateAllOnScreenResponse,
    LocationBox,
)
from .. import config
from ..executors import (
    subprocess_take_screenshot,
    subprocess_execute_script,
    subprocess_locate_on_screen,
    subprocess_locate_all_on_screen,
    # Atomic operations
    subprocess_click,
    subprocess_move_to,
    subprocess_drag_to,
    subprocess_drag_rel,
    subprocess_scroll,
    subprocess_type_text,
    subprocess_press,
    subprocess_hotkey,
    subprocess_key_down,
    subprocess_key_up,
    get_executor,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/pyautogui/screenshot", response_model=ScreenshotResponse)
async def pyautogui_screenshot(req: ScreenshotRequest):
    """Take a screenshot with PyAutoGUI on the session's dedicated DISPLAY."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")
    session.touch()

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    # Defensive check: Xvfb may crash mid-session, and process.poll() can still
    # return None (zombie not yet reaped) even though the X11 socket is gone, so
    # fall back to checking whether the socket file exists.
    if not session.display.is_socket_alive():
        logger.warning(
            f"X11 socket for {session.display.display_str} missing "
            f"(session {req.session_id}), attempting Xvfb restart"
        )
        if not await session.display.restart():
            return ScreenshotResponse(
                success=False,
                error=f"Xvfb restart failed for display {session.display.display_str}"
            )
        logger.info(
            f"Xvfb restarted successfully on {session.display.display_str} "
            f"for session {req.session_id}"
        )

    try:
        if req.path is None:
            return ScreenshotResponse(
                success=False,
                error="`path` is required: server no longer provides a default screenshot directory.",
            )
        path = req.path
        os.makedirs(os.path.dirname(path), exist_ok=True)

        loop = asyncio.get_event_loop()
        # Capture in a separate subprocess via ProcessPoolExecutor.
        success = await loop.run_in_executor(
            get_executor(),
            subprocess_take_screenshot,
            session.display.display_str,
            path,
            req.region,
            True,  # include_cursor
            config.CONSOLE_LOG_ENABLED,  # debug_log (subprocess print)
        )

        if success:
            logger.info(f"Screenshot saved: {path}")
            return ScreenshotResponse(success=True, path=path)
        else:
            return ScreenshotResponse(success=False, error="Failed to capture screenshot")

    except Exception as e:
        logger.error(f"Screenshot failed: {e}", exc_info=True)
        return ScreenshotResponse(success=False, error=str(e))


@router.post("/recording/control", response_model=RecordingControlResponse)
async def control_recording(req: RecordingControlRequest):
    """Start or stop recording for a session."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")
    session.touch()

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    try:
        if req.action == "start":
            if session.recorder and session.recorder.is_recording():
                return RecordingControlResponse(
                    success=False,
                    message="Recording already in progress",
                    video_path=session.video_path
                )

            if req.custom_path is None:
                return RecordingControlResponse(
                    success=False,
                    message="`custom_path` is required: server no longer provides a default recording directory.",
                )
            video_path = req.custom_path
            os.makedirs(os.path.dirname(video_path), exist_ok=True)

            session.recorder = ScreenRecorder(
                display=session.display.display_str,
                output_path=video_path,
                width=session.display.width,
                height=session.display.height
            )

            if session.recorder.start():
                session.video_path = video_path
                return RecordingControlResponse(
                    success=True,
                    message="Recording started",
                    video_path=video_path
                )
            else:
                return RecordingControlResponse(
                    success=False,
                    message="Failed to start recording"
                )

        elif req.action == "stop":
            if not session.recorder or not session.recorder.is_recording():
                return RecordingControlResponse(
                    success=False,
                    message="No active recording"
                )

            video_path = session.recorder.stop()
            return RecordingControlResponse(
                success=True,
                message="Recording stopped",
                video_path=video_path
            )

        else:
            return RecordingControlResponse(
                success=False,
                message=f"Unknown action: {req.action}"
            )

    except Exception as e:
        logger.error(f"Recording control failed: {e}", exc_info=True)
        return RecordingControlResponse(
            success=False,
            message="Recording control failed",
            error=str(e)
        )


@router.post("/pyautogui/execute", response_model=ExecuteResponse)
async def pyautogui_execute(req: ExecuteRequest):
    """Execute a PyAutoGUI script in a subprocess on the session's dedicated DISPLAY."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")
    session.touch()

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    start_time = time.time()

    try:
        display_str = session.display.display_str

        loop = asyncio.get_event_loop()

        # Run the script in a separate subprocess via ProcessPoolExecutor: each
        # child has its own environment variable space, avoiding races entirely.
        # Scripts saving screenshots must use absolute paths (no default dir).
        result = await asyncio.wait_for(
            loop.run_in_executor(
                get_executor(),
                subprocess_execute_script,
                display_str,
                req.script,
                req.session_id,
            ),
            timeout=req.timeout
        )

        session.script_execution_count += 1
        execution_time = time.time() - start_time

        if result["success"]:
            return ExecuteResponse(
                success=True,
                message=f"Script executed successfully on {display_str}",
                data=result["result_data"] if result["result_data"] else None,
                execution_time=execution_time
            )
        else:
            return ExecuteResponse(
                success=False,
                message="Script execution failed",
                error=result["error"],
                execution_time=execution_time
            )

    except asyncio.TimeoutError:
        return ExecuteResponse(
            success=False,
            message="Script execution timed out",
            error=f"Timeout after {req.timeout} seconds",
            execution_time=time.time() - start_time
        )
    except Exception as e:
        logger.error(f"Script execution failed: {e}", exc_info=True)
        return ExecuteResponse(
            success=False,
            message="Execution failed",
            error=str(e),
            execution_time=time.time() - start_time
        )


@router.post("/pyautogui/run", response_model=OneShopExecuteResponse)
async def pyautogui_run(request: OneShopExecuteRequest):
    """Run a PyAutoGUI script one-shot: create a session, execute, then close it."""
    from .session import create_session, close_session

    start_time = time.time()

    create_resp = await create_session(CreateSessionRequest(
        task_name=request.task_name,
        session_id=request.task_id,
        enable_video=request.enable_video
    ))

    if not create_resp.success:
        return OneShopExecuteResponse(
            success=False,
            message="Failed to create session",
            task_id=request.task_id,
            error=create_resp.message
        )

    exec_resp = await pyautogui_execute(ExecuteRequest(
        session_id=request.task_id,
        script=request.script,
        timeout=request.timeout
    ))

    close_resp = await close_session(request.task_id)

    return OneShopExecuteResponse(
        success=exec_resp.success,
        message=exec_resp.message,
        task_id=request.task_id,
        display=create_resp.display,
        video_path=close_resp.video_path,
        error=exec_resp.error,
        execution_time=time.time() - start_time
    )


@router.post("/pyautogui/locate", response_model=LocateOnScreenResponse)
async def pyautogui_locate(req: LocateOnScreenRequest):
    """
    Locate an image on screen, returning the first match.

    Uses PyAutoGUI's locateOnScreen on the session's virtual display and returns
    the match's bounding box plus its center point, ready to click.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")
    session.touch()

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    try:
        loop = asyncio.get_event_loop()

        result = await loop.run_in_executor(
            get_executor(),
            subprocess_locate_on_screen,
            session.display.display_str,
            req.image_path,
            req.confidence,
            req.grayscale,
            req.region
        )

        if not result["success"]:
            return LocateOnScreenResponse(
                success=False,
                found=False,
                error=result["error"]
            )

        if result["found"]:
            return LocateOnScreenResponse(
                success=True,
                found=True,
                location=LocationBox(**result["location"])
            )
        else:
            return LocateOnScreenResponse(
                success=True,
                found=False
            )

    except Exception as e:
        logger.error(f"Locate on screen failed: {e}", exc_info=True)
        return LocateOnScreenResponse(
            success=False,
            found=False,
            error=str(e)
        )


@router.post("/pyautogui/locate_all", response_model=LocateAllOnScreenResponse)
async def pyautogui_locate_all(req: LocateAllOnScreenRequest):
    """
    Locate an image on screen, returning every match.

    Uses PyAutoGUI's locateAllOnScreen on the session's virtual display and
    returns the bounding box plus center point of each match.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")
    session.touch()

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    try:
        loop = asyncio.get_event_loop()

        result = await loop.run_in_executor(
            get_executor(),
            subprocess_locate_all_on_screen,
            session.display.display_str,
            req.image_path,
            req.confidence,
            req.grayscale,
            req.region
        )

        if not result["success"]:
            return LocateAllOnScreenResponse(
                success=False,
                found=False,
                error=result["error"]
            )

        if result["found"]:
            return LocateAllOnScreenResponse(
                success=True,
                found=True,
                count=len(result["locations"]),
                locations=[LocationBox(**loc) for loc in result["locations"]]
            )
        else:
            return LocateAllOnScreenResponse(
                success=True,
                found=False,
                count=0
            )

    except Exception as e:
        logger.error(f"Locate all on screen failed: {e}", exc_info=True)
        return LocateAllOnScreenResponse(
            success=False,
            found=False,
            error=str(e)
        )


# =============================================================================
# PyAutoGUI Atomic Operations
# One endpoint per atomic mouse or keyboard operation.
# =============================================================================

def _get_display_str(session_id: str) -> str:
    """Return the session's display string, raising HTTPException if it is invalid."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    session.touch()
    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {session_id}")
    return session.display.display_str


async def _run_atomic(func, *args) -> dict:
    """Run an atomic operation in the process pool and return its result."""
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(get_executor(), func, *args)
        if result["success"]:
            return {"success": True, "message": "OK"}
        else:
            return {"success": False, "error": result["error"]}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Mouse operations
# ---------------------------------------------------------------------------

@router.post("/pyautogui/click")
async def pyautogui_click(
    session_id: str,
    x: int,
    y: int,
    clicks: int = 1,
    button: str = "left",
):
    """
    Click the mouse.

    Args:
        x, y: click coordinates
        clicks: number of clicks (1=single, 2=double)
        button: mouse button ("left", "right", "middle")
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_click, display_str, x, y, clicks, button)


@router.post("/pyautogui/double_click")
async def pyautogui_double_click(
    session_id: str,
    x: int,
    y: int,
):
    """Double-click."""
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_click, display_str, x, y, 2, "left")


@router.post("/pyautogui/right_click")
async def pyautogui_right_click(
    session_id: str,
    x: int,
    y: int,
):
    """Right-click."""
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_click, display_str, x, y, 1, "right")


@router.post("/pyautogui/move_to")
async def pyautogui_move_to(
    session_id: str,
    x: int,
    y: int,
    duration: float = 0.0,
):
    """
    Move the mouse to the given coordinates.

    Args:
        duration: movement duration in seconds; 0 jumps instantly
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_move_to, display_str, x, y, duration)


@router.post("/pyautogui/drag_to")
async def pyautogui_drag_to(
    session_id: str,
    x: int,
    y: int,
    duration: float = 0.5,
    button: str = "left",
):
    """
    Drag the mouse to the given coordinates.

    Args:
        duration: drag duration in seconds
        button: mouse button held during the drag
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_drag_to, display_str, x, y, duration, button)


@router.post("/pyautogui/drag")
async def pyautogui_drag(
    session_id: str,
    x_offset: int,
    y_offset: int,
    duration: float = 0.5,
    button: str = "left",
):
    """
    Drag the mouse by a relative offset.

    Args:
        x_offset, y_offset: relative offset
        duration: drag duration in seconds
        button: mouse button held during the drag
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_drag_rel, display_str, x_offset, y_offset, duration, button)


@router.post("/pyautogui/scroll")
async def pyautogui_scroll(
    session_id: str,
    clicks: int,
    x: Optional[int] = None,
    y: Optional[int] = None,
):
    """
    Scroll the mouse wheel.

    Args:
        clicks: scroll amount (positive scrolls up, negative scrolls down)
        x, y: optional, move to these coordinates before scrolling
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_scroll, display_str, clicks, x, y)


# ---------------------------------------------------------------------------
# Keyboard operations
# ---------------------------------------------------------------------------

@router.post("/pyautogui/type_text")
async def pyautogui_type_text(
    session_id: str,
    text: str,
    interval: float = 0.0,
):
    """
    Type text character by character.

    Args:
        text: the text to type
        interval: delay between characters, in seconds
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_type_text, display_str, text, interval)


@router.post("/pyautogui/press")
async def pyautogui_press_key(
    session_id: str,
    key: str,
    presses: int = 1,
):
    """
    Press and release a single key.

    Args:
        key: key name (for example "enter", "tab", "space", "a")
        presses: number of key presses
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_press, display_str, key, presses)


@router.post("/pyautogui/hotkey")
async def pyautogui_hotkey(
    session_id: str,
    keys: list[str],
):
    """
    Press a key combination.

    Args:
        keys: list of key names, for example ["ctrl", "c"] for Ctrl+C
    """
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_hotkey, display_str, keys)


@router.post("/pyautogui/key_down")
async def pyautogui_key_down(
    session_id: str,
    key: str,
):
    """Hold a key down."""
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_key_down, display_str, key)


@router.post("/pyautogui/key_up")
async def pyautogui_key_up(
    session_id: str,
    key: str,
):
    """Release a key."""
    display_str = _get_display_str(session_id)
    return await _run_atomic(subprocess_key_up, display_str, key)
