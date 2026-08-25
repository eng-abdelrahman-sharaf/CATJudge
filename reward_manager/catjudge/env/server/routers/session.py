"""
CatJudge Server - Session Router

API endpoints for creating, closing, and listing sessions. Each session starts a
dedicated event loop thread on creation; closing stops the thread and releases
its resources.
"""

import asyncio
import functools
import logging
import os
import time as _time
import uuid

from fastapi import APIRouter, HTTPException

from ..config import DISPLAY_POOL_SIZE

# When the virtual display fails to start, release the current display number and
# retry with a freshly allocated one. This works around display numbers that keep
# failing because of stale state.
SESSION_CREATE_DISPLAY_RETRIES = 2
from ..core import (
    display_pool,
    app_port_pool,
    VirtualDisplayManager,
    ScreenRecorder,
    Session,
    sessions,
    sessions_lock,
)
from ..models import (
    CreateSessionRequest,
    SessionCloseRequest,
    SessionResponse,
    PreCleanupRequest,
    PreCleanupResponse,
)
from ..utils import (
    run_commands_in_display,
    free_port,
    port_from_url,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/session/create", response_model=SessionResponse)
async def create_session(req: CreateSessionRequest):
    """Create a new session with its own virtual display and event loop thread.

    If the virtual display fails to start, the display number is released and a
    new one is tried, up to SESSION_CREATE_DISPLAY_RETRIES times. This works
    around display numbers that keep failing due to an Xvfb race condition.
    """
    t0 = _time.time()
    session_id = req.session_id or str(uuid.uuid4())[:8]

    with sessions_lock:
        if session_id in sessions:
            raise HTTPException(400, f"Session {session_id} already exists")

    # ---------- Acquire a display and start Xvfb (with retries) ----------
    display = None
    display_num = None
    last_failed_display = None

    for display_attempt in range(1, SESSION_CREATE_DISPLAY_RETRIES + 2):  # +2: first try + retries
        display_num = display_pool.acquire(session_id)
        if display_num is None:
            raise HTTPException(
                503,
                f"No available display slots. Max concurrent sessions: {DISPLAY_POOL_SIZE}"
            )

        display = VirtualDisplayManager(display_num=display_num)
        if await display.start():
            break

        # Failed to start: release this display number so the next round gets a new one.
        last_failed_display = display_num
        display_pool.release(session_id)
        display = None

        if display_attempt <= SESSION_CREATE_DISPLAY_RETRIES:
            logger.warning(
                f"Session {session_id}: display :{last_failed_display} failed to start "
                f"(display-retry {display_attempt}/{SESSION_CREATE_DISPLAY_RETRIES}), "
                f"trying a new display ..."
            )
        else:
            # All retries exhausted.
            elapsed = _time.time() - t0
            logger.error(
                f"[RES] POST /session/create -> 500 ({elapsed:.3f}s) "
                f"— all display retries exhausted for session {session_id}"
            )
            raise HTTPException(
                500,
                f"Failed to start virtual display after "
                f"{SESSION_CREATE_DISPLAY_RETRIES + 1} attempts "
                f"(last tried :{last_failed_display})"
            )

    # ---------- Display is up; continue creating the session ----------
    try:
        video_path = None
        recorder = None

        if req.enable_video:
            # Default recording path is LOG_DIR/recordings/<task>/<session>.mp4;
            # callers can override it entirely via custom_path on /recording/control.
            from ..config import LOG_DIR
            video_dir = os.path.join(LOG_DIR, "recordings", req.task_name)
            os.makedirs(video_dir, exist_ok=True)
            video_path = os.path.join(video_dir, f"{session_id}.mp4")
            recorder = ScreenRecorder(
                display=display.display_str,
                output_path=video_path,
                width=display.width,
                height=display.height,
                framerate=req.video_framerate
            )
            # recorder.start() does time.sleep(0.5) plus subprocess.Popen, so run
            # it in a thread pool to avoid blocking the event loop.
            loop = asyncio.get_running_loop()
            if not await loop.run_in_executor(None, recorder.start):
                logger.warning("Failed to start recording, continuing without video")
                recorder = None
                video_path = None

        app_port = app_port_pool.acquire(session_id)

        session = Session(
            session_id=session_id,
            display=display,
            task_name=req.task_name,
            recorder=recorder,
            video_path=video_path,
            app_port=app_port,
        )

        # Start the session's dedicated event loop thread.
        session.start_loop()

        with sessions_lock:
            sessions[session_id] = session

        logger.info(f"Session {session_id} created on display {display.display_str} for task: {req.task_name}")
        return SessionResponse(
            success=True,
            session_id=session_id,
            message="Session created with dedicated display and event loop",
            display=display.display_str,
            video_path=video_path
        )

    except HTTPException:
        raise
    except Exception as e:
        # Tear down the display that was already started.
        if display is not None:
            display.stop()
        display_pool.release(session_id)
        elapsed = _time.time() - t0
        logger.error(
            f"[RES] POST /session/create -> 500 ({elapsed:.3f}s) "
            f"— session {session_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, str(e))


@router.post("/session/close", response_model=SessionResponse)
async def close_session(
    session_id: str | None = None,
    req: SessionCloseRequest | None = None,
):
    """Close a session, stop recording, close browser, release display, and stop event loop.

    Two calling conventions are supported: the legacy query param
    ``POST /session/close?session_id=xxx`` and a JSON body
    ``{"session_id": "xxx", "tear_down_commands": [...]}``.

    When the body carries ``tear_down_commands``, they run in the session's
    virtual display after the browser is closed but before the display is freed.
    """
    # Prefer the JSON body, fall back to the query param.
    sid = (req.session_id if req else None) or session_id
    if not sid:
        raise HTTPException(400, "session_id is required (via query param or request body)")

    with sessions_lock:
        session = sessions.pop(sid, None)

    if not session:
        raise HTTPException(404, f"Session {sid} not found")

    # For both fields the request body wins over what the session recorded.
    tear_down_commands = (req.tear_down_commands if req else None) or session.tear_down_commands
    project_path = (req.project_path if req else None) or session.project_path

    video_path = None
    display_str = session.display.display_str if session.display else None

    try:
        # Disconnect the Node.js sidecar before closing the browser.
        from ..core import node_sidecar
        if node_sidecar.is_running:
            try:
                await node_sidecar.disconnect_session(sid)
            except Exception as e:
                logger.warning(f"Failed to disconnect sidecar for session {sid}: {e}")
        from .playwright import _sidecar_connected_sessions
        _sidecar_connected_sessions.discard(sid)

        # Clear storage first so leftover data cannot affect the next test run
        # against the same project.
        if session.browser and session.browser.is_running():
            try:
                await session.run_coro(
                    session.browser.execute_script("localStorage.clear(); sessionStorage.clear()")
                )
            except Exception as e:
                logger.warning(f"Failed to clear storage for session {sid}: {e}")

        # Close browser if running (on the session thread).
        if session.browser and session.browser.is_running():
            try:
                await session.run_coro(session.browser.close())
            except Exception as e:
                logger.warning(f"Error closing browser for session {sid}: {e}")

        # Stop recording if active
        if session.recorder and session.recorder.is_recording():
            video_path = session.recorder.stop()

        # ---------- Run tear_down_commands (browser closed, display still up) ----------
        if tear_down_commands and display_str:
            loop = asyncio.get_running_loop()
            ok, detail, _ = await loop.run_in_executor(
                None,
                functools.partial(
                    run_commands_in_display,
                    commands=tear_down_commands,
                    display=display_str,
                    cwd=project_path,
                ),
            )
            if not ok:
                logger.warning(f"Session {sid}: tear_down_commands failed: {detail}")
            else:
                logger.info(f"Session {sid}: tear_down_commands executed successfully")

        # ---------- Last-resort cleanup of the dev server background process ----------
        # Clients are expected to supply a kill command in tear_down_commands;
        # this is the safety net that guarantees no process is left behind.
        session.kill_bg_process()

        session.stop_loop()

        # Stop virtual display
        if session.display and session.display.is_running():
            session.display.stop()

        # Release display number and app port back to pool
        display_pool.release(sid)
        app_port_pool.release(sid)

        logger.info(f"Session {sid} closed, display {display_str} released")
        return SessionResponse(
            success=True,
            session_id=sid,
            message=f"Session closed, display {display_str} released",
            display=display_str,
            video_path=video_path
        )

    except Exception as e:
        logger.error(f"Error closing session {sid}: {e}", exc_info=True)
        # Still try to stop the loop and release the display
        try:
            session.stop_loop()
        except Exception:
            pass
        display_pool.release(sid)
        app_port_pool.release(sid)
        return SessionResponse(
            success=False,
            session_id=sid,
            message=f"Error closing session: {e}",
            display=display_str
        )


@router.post("/env/precleanup", response_model=PreCleanupResponse)
async def env_precleanup(req: PreCleanupRequest):
    """Kill service processes left over by upstream stages, before the first setup.

    Session-independent. Background: a coding agent may start a server with
    ``nohup node server.js &`` for self-testing and forget the final kill, so the
    process still listens on the target port after its turn ends. The first
    ``free_explore`` setup then hits ``EADDRINUSE``, and setup retries cannot
    recover -- they only clean up processes they started themselves.

    Two fallback steps: run the project's own ``tear_down_commands`` (usually
    ``kill $(lsof -t -i:PORT)``), then parse the port from ``project_url`` and
    force-kill with ``fuser -k``, polling until it is free. The second step
    covers missing, wrong, or incomplete tear_down commands.

    Always returns ``success=True``: nothing to clean and a non-zero tear_down are
    both normal and must not block setup. See ``tear_down_ok`` / ``port_freed``.
    """
    parts: list[str] = []
    tear_down_ok = None

    # ---------- Step 1: run the project's own tear_down_commands ----------
    if req.tear_down_commands:
        loop = asyncio.get_running_loop()
        try:
            ok, detail, _ = await loop.run_in_executor(
                None,
                functools.partial(
                    run_commands_in_display,
                    commands=req.tear_down_commands,
                    display=os.environ.get("DISPLAY", ":0"),
                    cwd=req.project_path,
                ),
            )
            tear_down_ok = bool(ok)
            parts.append(f"tear_down={'ok' if ok else 'failed'}")
            if not ok:
                # Expected: if the project never started, kill returns non-zero.
                logger.info("precleanup: tear_down_commands non-zero (expected if nothing running): %s", detail)
        except Exception as e:
            tear_down_ok = False
            parts.append(f"tear_down=error({e})")
            logger.warning("precleanup: tear_down_commands raised: %s", e)
    else:
        parts.append("tear_down=skipped(none provided)")

    # ---------- Step 2: force-kill by port as a fallback ----------
    port = port_from_url(req.project_url)
    port_freed = None
    if port is None:
        parts.append("port=unknown(no project_url)")
    else:
        loop = asyncio.get_running_loop()
        try:
            port_freed = await loop.run_in_executor(None, functools.partial(free_port, port))
            parts.append(f"port {port}={'free' if port_freed else 'STILL OCCUPIED'}")
        except Exception as e:
            port_freed = False
            parts.append(f"port {port}=error({e})")
            logger.warning("precleanup: free_port(%d) raised: %s", port, e)

    detail = "; ".join(parts)
    logger.info("precleanup: %s", detail)
    return PreCleanupResponse(
        success=True,
        tear_down_ok=tear_down_ok,
        port=port,
        port_freed=port_freed,
        detail=detail,
    )


@router.get("/sessions")
async def list_sessions():
    """List all active sessions with their display info."""
    session_list = []
    with sessions_lock:
        items = list(sessions.items())

    for sid, session in items:
        session_list.append({
            "session_id": sid,
            "task_name": session.task_name,
            "display": session.display.display_str if session.display else None,
            "display_running": session.display.is_running() if session.display else False,
            "html_file": session.html_file,
            "project_url": session.project_url,
            "created_at": session.created_at,
            "last_activity": session.last_activity,
            "idle_seconds": round(session.idle_seconds(), 1),
            "script_execution_count": session.script_execution_count,
            "is_recording": session.recorder.is_recording() if session.recorder else False,
            "browser_running": session.browser.is_running() if session.browser else False,
            "video_path": session.video_path,
            "event_loop_alive": (
                session._thread is not None and session._thread.is_alive()
            ),
        })
    return {
        "sessions": session_list,
        "count": len(session_list),
        "available_displays": display_pool.available_count(),
        "max_concurrent": DISPLAY_POOL_SIZE
    }


# The /clear endpoint was removed: the server no longer owns default
# SCREENSHOT_DIR / VIDEO_DIR directories, so callers must clean up their own
# paths (for example inside the manager's try-until-success retry logic).
