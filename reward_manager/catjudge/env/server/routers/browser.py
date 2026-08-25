"""
CatJudge Server - Browser Router

API endpoints for opening/closing the browser and querying its status.
All Playwright operations are dispatched to the session's dedicated thread via
session.run_coro().
"""

import asyncio
import functools
import logging

from fastapi import APIRouter, HTTPException

from ..config import DEFAULT_PROXY_SERVER
from ..core import sessions, PlaywrightBrowserManager, node_sidecar
from ..models import (
    BrowserOpenRequest,
    BrowserOpenResponse,
    BrowserCloseRequest,
    BrowserCloseResponse,
    BrowserStatusResponse,
)
from ..utils import (
    resolve_html_url,
    run_commands_in_display,
    kill_background_process,
    read_background_output,
    wait_for_url_reachable,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/browser/open", response_model=BrowserOpenResponse)
async def open_browser(req: BrowserOpenRequest):
    """Open a web page in browser on the session's dedicated display.

    Two modes: legacy, where ``html_file`` is resolved to a ``file://`` URI, and
    project, where ``set_up_commands`` starts the web app and ``project_url`` is
    opened directly. ``project_url`` wins when non-empty.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.display or not session.display.is_running():
        raise HTTPException(500, f"Display not available for session {req.session_id}")

    # Must be recorded before set_up_commands: on setup failure, session_close's
    # ensure_port_free() needs the port parsed from project_url to kill leftover
    # processes, otherwise a setup retry is guaranteed to hit EADDRINUSE.
    if req.project_url:
        session.project_url = req.project_url
    if req.project_path:
        session.project_path = req.project_path

    try:
        # run_commands_in_display is synchronous and blocking, so it must go to a
        # thread pool or it stalls the event loop and queues every concurrent
        # request. A trailing dev-server command is backgrounded automatically.
        if req.set_up_commands:
            loop = asyncio.get_running_loop()
            ok, detail, bg_proc = await loop.run_in_executor(
                None,  # default thread pool
                functools.partial(
                    run_commands_in_display,
                    commands=req.set_up_commands,
                    display=session.display.display_str,
                    cwd=req.project_path,
                    app_port=session.app_port,
                    project_url=req.project_url,
                ),
            )
            if not ok:
                if bg_proc:
                    kill_background_process(bg_proc)
                # Also sweep by port: on mid-sequence failure an earlier command
                # may already have started a listener (or detached to another
                # process group) that killpg does not reach.
                await asyncio.get_running_loop().run_in_executor(
                    None, session.ensure_port_free,
                )
                return BrowserOpenResponse(
                    success=False,
                    message=f"set_up_commands failed: {detail}",
                    error=detail,
                )
            # Record on the session so teardown can clean up as a last resort.
            if bg_proc:
                session.bg_process = bg_proc
            session.set_up_commands = req.set_up_commands
            logger.info(f"Session {req.session_id}: set_up_commands executed successfully")
        # Teardown may need project_path whether or not set_up_commands ran.
        if req.project_path:
            session.project_path = req.project_path

        # ---------- Determine the URL to open ----------
        if req.project_url:
            url = req.project_url
            session.project_url = req.project_url
        elif req.html_file:
            url, error = resolve_html_url(req.html_file)
            if error:
                return BrowserOpenResponse(success=False, message=error, error=error)
        else:
            return BrowserOpenResponse(
                success=False,
                message="Either project_url or html_file must be provided",
                error="missing project_url and html_file",
            )

        # ---------- Health check: wait until project_url is reachable ----------
        if req.project_url and req.set_up_commands:
            reachable, hc_detail = await wait_for_url_reachable(
                url,
                timeout=req.health_check_timeout,
                interval=req.health_check_interval,
            )
            if not reachable:
                # Attach the dev server's own output: "not reachable" alone is
                # undebuggable (crashed? bound to another port/host? still
                # compiling?), but the process output distinguishes these.
                detail = hc_detail
                if session.bg_process is not None:
                    bg_out = read_background_output(session.bg_process)
                    if bg_out:
                        detail = f"{hc_detail}\ndev server output:\n{bg_out}"
                # Unreachable means this session is unusable; clear leftover
                # processes and the port, else a caller's setup retry collides
                # with the half-dead service left by the previous attempt.
                session.kill_bg_process()
                return BrowserOpenResponse(
                    success=False,
                    message=f"project_url not reachable after set_up_commands: {detail}",
                    error=detail,
                )
            logger.info(f"Session {req.session_id}: health check passed — {hc_detail}")

        # tear_down_commands are not run here, only recorded for session_close.

        proxy = req.proxy_server or DEFAULT_PROXY_SERVER

        # If browser exists but proxy changed, close old browser first
        if session.browser is not None and session.browser.proxy_server != proxy:
            logger.info(
                f"Session {req.session_id}: Proxy changed from "
                f"{session.browser.proxy_server!r} to {proxy!r}, recreating browser"
            )
            await session.run_coro(session.browser.close())
            session.browser = None

        if session.browser is None:
            session.browser = PlaywrightBrowserManager(
                display=session.display.display_str,
                width=session.display.width,
                height=session.display.height,
                proxy_server=proxy,
            )

        success = await session.run_coro(session.browser.open(url, req.wait_time))

        if success:
            session.html_file = req.html_file
            logger.info(f"Session {req.session_id}: Browser opened {url} on {session.display.display_str}")
            return BrowserOpenResponse(
                success=True,
                message=f"Browser opened on {session.display.display_str}",
                url=url,
                project_url=req.project_url,
            )
        else:
            return BrowserOpenResponse(
                success=False,
                message="Failed to open browser",
                error="Playwright browser failed to start"
            )

    except Exception as e:
        logger.error(f"Failed to open browser: {e}", exc_info=True)
        return BrowserOpenResponse(
            success=False,
            message="Failed to open browser",
            error=str(e)
        )


@router.post("/browser/close", response_model=BrowserCloseResponse)
async def close_browser(req: BrowserCloseRequest):
    """Close browser in a session."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    try:
        # Disconnect the Node.js sidecar from this session.
        if node_sidecar.is_running:
            try:
                await node_sidecar.disconnect_session(req.session_id)
            except Exception as e:
                logger.warning(f"Failed to disconnect sidecar for {req.session_id}: {e}")
            # Clear the lazy-connect state held by the playwright router.
            from .playwright import _sidecar_connected_sessions
            _sidecar_connected_sessions.discard(req.session_id)

        if session.browser:
            # Clear storage before closing so leftover data cannot affect later tests.
            if session.browser.is_running():
                try:
                    await session.run_coro(
                        session.browser.execute_script("localStorage.clear(); sessionStorage.clear()")
                    )
                except Exception as e:
                    logger.warning(f"Failed to clear storage for {req.session_id}: {e}")
            await session.run_coro(session.browser.close())
            session.html_file = None
            return BrowserCloseResponse(success=True, message="Browser closed")
        else:
            return BrowserCloseResponse(success=True, message="No browser to close")

    except Exception as e:
        logger.error(f"Failed to close browser: {e}", exc_info=True)
        return BrowserCloseResponse(success=False, message=f"Error: {e}")


@router.get("/browser/status/{session_id}", response_model=BrowserStatusResponse)
async def get_browser_status(session_id: str):
    """Get browser status for a session."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")

    if session.browser:
        # get_status() is synchronous, so run_coro is unnecessary.
        status = session.browser.get_status()
        return BrowserStatusResponse(
            running=status["running"],
            browser=status["browser"],
            current_url=status["current_url"],
            display=status.get("display")
        )
    else:
        return BrowserStatusResponse(
            running=False,
            display=session.display.display_str if session.display else None
        )
