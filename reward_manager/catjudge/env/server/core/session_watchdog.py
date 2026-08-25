"""
CatJudge Server - Session Watchdog

Periodically health-checks every active session:
1. Xvfb liveness - clean up sessions whose Xvfb has exited.
2. Idle timeout (no API requests for a long time) - clean up and release the
   display. This reclaims sessions leaked by clients that died without
   calling /session/close.
"""

import asyncio
import logging
import time

from ..config import SESSION_IDLE_TIMEOUT
from .session import sessions, sessions_lock
from .display_pool import display_pool
from .port_pool import app_port_pool
from ..utils import run_commands_in_display

logger = logging.getLogger(__name__)


async def _cleanup_session(sid: str, session, reason: str):
    """Release all resources held by a single session.

    The session must already have been popped from the sessions dict.
    """
    logger.warning(
        "[Watchdog] %s — session %s (display %s, task %s), cleaning up",
        reason,
        sid,
        session.display.display_str if session.display else "?",
        session.task_name,
    )

    # Detach the Node.js sidecar from this session
    try:
        from .node_sidecar import node_sidecar
        if node_sidecar.is_running:
            await node_sidecar.disconnect_session(sid)
    except Exception as e:
        logger.warning("[Watchdog] Error disconnecting sidecar for session %s: %s", sid, e)
    try:
        from ..routers.playwright import _sidecar_connected_sessions
        _sidecar_connected_sessions.discard(sid)
    except Exception:
        pass

    try:
        if session.browser and session.browser.is_running():
            try:
                await session.run_coro(session.browser.close())
            except Exception as e:
                logger.warning("[Watchdog] Error closing browser via run_coro for session %s: %s", sid, e)
    except Exception as e:
        logger.warning("[Watchdog] Error closing browser for session %s: %s", sid, e)

    try:
        if session.recorder and session.recorder.is_recording():
            session.recorder.stop()
    except Exception as e:
        logger.warning("[Watchdog] Error stopping recorder for session %s: %s", sid, e)

    # Run tear_down_commands while the display is still alive.
    # run_in_executor keeps the blocking calls off the event loop.
    if session.tear_down_commands and session.display:
        try:
            import functools
            loop = asyncio.get_running_loop()
            ok, detail = await loop.run_in_executor(
                None,
                functools.partial(
                    run_commands_in_display,
                    commands=session.tear_down_commands,
                    display=session.display.display_str,
                    cwd=session.project_path,
                ),
            )
            if not ok:
                logger.warning("[Watchdog] Session %s: tear_down_commands failed: %s", sid, detail)
            else:
                logger.info("[Watchdog] Session %s: tear_down_commands executed", sid)
        except Exception as e:
            logger.warning("[Watchdog] Session %s: tear_down_commands error: %s", sid, e)

    try:
        session.stop_loop()
    except Exception as e:
        logger.warning("[Watchdog] Error stopping event loop for session %s: %s", sid, e)

    try:
        if session.display:
            session.display.stop()
    except Exception as e:
        logger.warning("[Watchdog] Error stopping display for session %s: %s", sid, e)

    display_pool.release(sid)
    app_port_pool.release(sid)
    logger.info("[Watchdog] Session %s cleaned up successfully", sid)


async def _check_sessions_once():
    """Scan all sessions once, cleaning up dead-Xvfb and idle-timeout ones."""
    now = time.time()

    # Collect victims first; mutating the dict while iterating it would raise.
    dead_session_ids: list[str] = []
    idle_session_ids: list[str] = []

    with sessions_lock:
        for sid, session in sessions.items():
            if session.display and not session.display.is_running():
                dead_session_ids.append(sid)
            elif SESSION_IDLE_TIMEOUT > 0 and (now - session.last_activity) > SESSION_IDLE_TIMEOUT:
                idle_session_ids.append(sid)

    # --- Sessions whose Xvfb has exited ---
    for sid in dead_session_ids:
        with sessions_lock:
            session = sessions.pop(sid, None)
        if session is None:
            continue
        await _cleanup_session(sid, session, "Xvfb process has died")

    # --- Sessions past the idle timeout ---
    for sid in idle_session_ids:
        with sessions_lock:
            # Re-check: the session may have been touched since the scan.
            session = sessions.get(sid)
            if session is None:
                continue
            if (now - session.last_activity) <= SESSION_IDLE_TIMEOUT:
                continue  # touched while we were checking; leave it alone
            session = sessions.pop(sid)

        idle_secs = now - session.last_activity
        await _cleanup_session(
            sid, session,
            f"Idle timeout ({idle_secs:.0f}s > {SESSION_IDLE_TIMEOUT}s)",
        )


async def run_watchdog(interval: float):
    """Background coroutine: health-check sessions every `interval` seconds."""
    logger.info(
        "[Watchdog] Started (interval=%ss, idle_timeout=%ss)",
        interval, SESSION_IDLE_TIMEOUT,
    )
    while True:
        await asyncio.sleep(interval)
        try:
            await _check_sessions_once()
        except Exception as e:
            logger.error("[Watchdog] Unexpected error during health check: %s", e, exc_info=True)
