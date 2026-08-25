"""
CatJudge Server - Playwright Router

API endpoints for Playwright script execution and helper actions.
All Playwright operations are dispatched to the session's dedicated thread via
session.run_coro(), fully isolating sessions so that one cannot block the server.
"""

import asyncio
import logging
import os
import time
from typing import Optional

from fastapi import APIRouter, HTTPException

from ..core import sessions, node_sidecar
from ..models import (
    PlaywrightScriptRequest,
    PlaywrightJSRequest,
    PlaywrightScriptResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Server-side Playwright operation timeout, in seconds. Prevents a single op from
# blocking the event loop forever when the page's JS is frozen.
PLAYWRIGHT_OP_TIMEOUT = 60.0


@router.post("/playwright/execute", response_model=PlaywrightScriptResponse)
async def execute_playwright_script(req: PlaywrightScriptRequest):
    """Execute a Playwright Python script on the server."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return PlaywrightScriptResponse(
            success=False,
            message="Browser not running",
            error="Browser not running. Open a browser first with /browser/open"
        )

    start_time = time.time()

    try:
        page = session.browser.page
        context = session.browser._context
        cdp_session = session.browser.cdp_session

        if not page or page.is_closed():
            return PlaywrightScriptResponse(
                success=False,
                message="Page not available",
                error="Playwright page is not available or closed"
            )

        # Diagnostics: record browser/CDP connection state before execution.
        try:
            browser_obj = session.browser._browser if hasattr(session.browser, '_browser') else None
            is_connected = browser_obj.is_connected() if browser_obj else "N/A (no _browser)"
            page_closed = page.is_closed()
            cdp_ok = cdp_session is not None
            logger.info(
                f"[DIAG] Before script exec for session {req.session_id}: "
                f"page.is_closed()={page_closed}, "
                f"browser.is_connected()={is_connected}, "
                f"cdp_session_exists={cdp_ok}, "
                f"context_exists={context is not None}"
            )
        except Exception as diag_err:
            logger.warning(f"[DIAG] Failed to collect pre-exec diagnostics: {diag_err}")

        result_data = {}

        exec_globals = {
            "page": page,
            "context": context,
            "cdp_session": cdp_session,
            "result_data": result_data,
            "asyncio": asyncio,
            "session_id": req.session_id,
            "time": time,
            "os": os,
            "logger": logger,
            "dialog_manager": session.browser.dialog_manager,
        }

        wrapped_script = f"""
async def __playwright_script__():
{chr(10).join('    ' + line if line.strip() else '' for line in req.script.split(chr(10)))}
"""
        exec(compile(wrapped_script, "<playwright_script>", "exec"), exec_globals)

        # The script runs on the session thread.
        script_result = await session.run_coro(
            asyncio.wait_for(
                exec_globals["__playwright_script__"](),
                timeout=req.timeout
            ),
            timeout=req.timeout + 5,  # 5s of slack for the outer run_coro
        )

        if script_result is not None:
            if isinstance(script_result, dict):
                result_data.update(script_result)
            else:
                result_data["return_value"] = script_result

        execution_time = time.time() - start_time

        if result_data:
            msg = "Playwright script executed successfully."
        else:
            msg = ("Playwright script executed successfully, but result_data is empty. "
                   "To return data, use result_data['key'] = value (mutation) instead of "
                   "result_data = {...} (reassignment), or use return {…}.")

        # Append hints for dialog events triggered during this run.
        dm = session.browser.dialog_manager
        dialogs_this_run = [d for d in dm.history if d["timestamp"] >= start_time]
        if dialogs_this_run:
            dialog_hints = []
            for d in dialogs_this_run:
                dialog_hints.append(
                    f'[Dialog] A {d["type"]}("{d["message"]}") was auto-{d["action"]}.'
                )
            dialog_hints.append(
                "Tip: To change dialog behavior, call "
                'dialog_manager.set_policy("dismiss") or '
                'dialog_manager.set_policy("accept") before the triggering action.'
            )
            msg += "\n" + "\n".join(dialog_hints)

        return PlaywrightScriptResponse(
            success=True,
            message=msg,
            result=result_data if result_data else None,
            execution_time=execution_time
        )

    except asyncio.TimeoutError:
        return PlaywrightScriptResponse(
            success=False,
            message="Script execution timed out",
            error=f"Timeout after {req.timeout} seconds",
            execution_time=time.time() - start_time
        )
    except Exception as e:
        # Diagnostics: record browser/CDP connection state on failure.
        try:
            post_page = session.browser.page if session.browser else None
            post_page_closed = post_page.is_closed() if post_page else "N/A (page is None)"
            post_browser_obj = session.browser._browser if (session.browser and hasattr(session.browser, '_browser')) else None
            post_connected = post_browser_obj.is_connected() if post_browser_obj else "N/A (no _browser)"
            post_session_exists = req.session_id in sessions
            logger.error(
                f"[DIAG] After script exec FAILED for session {req.session_id}: "
                f"page.is_closed()={post_page_closed}, "
                f"browser.is_connected()={post_connected}, "
                f"session_still_in_dict={post_session_exists}, "
                f"error_type={type(e).__name__}"
            )
        except Exception as diag_err:
            logger.warning(f"[DIAG] Failed to collect post-exec diagnostics: {diag_err}")

        logger.error(f"Playwright script execution failed: {e}", exc_info=True)
        return PlaywrightScriptResponse(
            success=False,
            message="Execution failed",
            error=str(e),
            execution_time=time.time() - start_time
        )


# =============================================================================
# Playwright JS Execution (via Node.js sidecar)
# =============================================================================

# Sessions already connected to the sidecar (lazily connected on first execute_js).
_sidecar_connected_sessions: set[str] = set()


@router.post("/playwright/execute_js", response_model=PlaywrightScriptResponse)
async def execute_playwright_js(req: PlaywrightJSRequest):
    """Execute a Playwright JavaScript script via the Node.js sidecar.

    LLM-generated JS runs in the Node.js process through vm.runInContext(), with
    the full native Playwright JS API available (page.click, page.locator, etc).
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return PlaywrightScriptResponse(
            success=False,
            message="Browser not running",
            error="Browser not running. Open a browser first with /browser/open"
        )

    if not node_sidecar.is_running:
        return PlaywrightScriptResponse(
            success=False,
            message="Node.js sidecar not running",
            error="Node.js sidecar is not available. Check server logs."
        )

    start_time = time.time()

    try:
        # Lazy connect: on first call, attach the sidecar to this session's
        # browser over CDP.
        if req.session_id not in _sidecar_connected_sessions:
            cdp_url = session.browser.cdp_url
            await node_sidecar.connect_session(req.session_id, cdp_url)
            _sidecar_connected_sessions.add(req.session_id)

        resp = await node_sidecar.execute(req.session_id, req.script, timeout=req.timeout)

        execution_time = time.time() - start_time

        if resp.get("success"):
            return PlaywrightScriptResponse(
                success=True,
                message=resp.get("message", "Playwright JS script executed successfully"),
                result=resp.get("result"),
                execution_time=resp.get("execution_time", execution_time),
            )
        else:
            return PlaywrightScriptResponse(
                success=False,
                message="JS script execution failed",
                error=resp.get("error", "Unknown error"),
                execution_time=execution_time,
            )

    except TimeoutError as e:
        # The connection may be dead after a timeout; clear it to force a reconnect.
        _sidecar_connected_sessions.discard(req.session_id)
        return PlaywrightScriptResponse(
            success=False,
            message="Script execution timed out",
            error=str(e),
            execution_time=time.time() - start_time,
        )
    except Exception as e:
        logger.error(f"Playwright JS execution failed: {e}", exc_info=True)
        # The connection may be dead; clear it to force a reconnect next time.
        _sidecar_connected_sessions.discard(req.session_id)
        return PlaywrightScriptResponse(
            success=False,
            message="JS execution failed",
            error=str(e),
            execution_time=time.time() - start_time,
        )


# =============================================================================
# Playwright Helper Endpoints
# Targets can be given as a CSS selector or as (x, y) coordinates.
# All operations are dispatched to the session's dedicated thread via run_coro().
# =============================================================================
@router.post("/playwright/click")
async def playwright_click(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    button: str = "left",
    click_count: int = 1,
    delay: float = 0
):
    """
    Click, targeted by either ``selector`` (CSS) or ``x``/``y`` coordinates.

    Args:
        button: mouse button ("left", "right", "middle")
        click_count: number of clicks (1=single, 2=double)
        delay: delay between press and release, in milliseconds
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if selector:
            await session.run_coro(
                asyncio.wait_for(
                    page.click(selector, button=button, click_count=click_count, delay=delay),
                    timeout=PLAYWRIGHT_OP_TIMEOUT
                )
            )
            return {"success": True, "message": f"Clicked: {selector}"}
        elif x is not None and y is not None:
            await session.run_coro(
                asyncio.wait_for(
                    page.mouse.click(x, y, button=button, click_count=click_count, delay=delay),
                    timeout=PLAYWRIGHT_OP_TIMEOUT
                )
            )
            return {"success": True, "message": f"Clicked at ({x}, {y})"}
        else:
            return {"success": False, "error": "Must provide either 'selector' or both 'x' and 'y'"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Click timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/dblclick")
async def playwright_dblclick(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    button: str = "left",
    delay: float = 0
):
    """Double-click, targeted by either ``selector`` (CSS) or ``x``/``y`` coordinates."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if selector:
            await session.run_coro(
                asyncio.wait_for(page.dblclick(selector, button=button, delay=delay), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Double-clicked: {selector}"}
        elif x is not None and y is not None:
            await session.run_coro(
                asyncio.wait_for(page.mouse.dblclick(x, y, button=button, delay=delay), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Double-clicked at ({x}, {y})"}
        else:
            return {"success": False, "error": "Must provide either 'selector' or both 'x' and 'y'"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Double-click timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/fill")
async def playwright_fill(
    session_id: str,
    value: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None
):
    """
    Fill an input, targeted by either ``selector`` (CSS) or ``x``/``y``
    coordinates, which are clicked before typing (useful for canvas and similar).
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if selector:
            await session.run_coro(
                asyncio.wait_for(page.fill(selector, value), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Filled '{selector}' with '{value}'"}
        elif x is not None and y is not None:
            async def _click_and_type():
                await page.mouse.click(x, y)
                await page.keyboard.type(value)
            await session.run_coro(
                asyncio.wait_for(_click_and_type(), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Clicked ({x}, {y}) and typed '{value}'"}
        else:
            return {"success": False, "error": "Must provide either 'selector' or both 'x' and 'y'"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Fill timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/type")
async def playwright_type(
    session_id: str,
    text: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None,
    delay: int = 50
):
    """
    Type text character by character. Target with ``selector`` (CSS), with
    ``x``/``y`` coordinates that are clicked first, or with neither to type at
    the current focus.
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        # Typing many characters one by one needs a longer timeout.
        type_timeout = max(PLAYWRIGHT_OP_TIMEOUT, len(text) * delay / 1000 + 10)
        if selector:
            await session.run_coro(
                asyncio.wait_for(page.type(selector, text, delay=delay), timeout=type_timeout),
                timeout=type_timeout + 5,
            )
            return {"success": True, "message": f"Typed '{text}' into '{selector}'"}
        elif x is not None and y is not None:
            async def _click_and_type():
                await page.mouse.click(x, y)
                await page.keyboard.type(text, delay=delay)
            await session.run_coro(
                asyncio.wait_for(_click_and_type(), timeout=type_timeout),
                timeout=type_timeout + 5,
            )
            return {"success": True, "message": f"Clicked ({x}, {y}) and typed '{text}'"}
        else:
            await session.run_coro(
                asyncio.wait_for(page.keyboard.type(text, delay=delay), timeout=type_timeout),
                timeout=type_timeout + 5,
            )
            return {"success": True, "message": f"Typed '{text}' at current focus"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Type timed out"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/select")
async def playwright_select(session_id: str, selector: str, value: str):
    """Select a dropdown option."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        await session.run_coro(
            asyncio.wait_for(session.browser.page.select_option(selector, value), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "message": f"Selected '{value}' in '{selector}'"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Select timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/check")
async def playwright_check(session_id: str, selector: str):
    """Check a checkbox."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        await session.run_coro(
            asyncio.wait_for(session.browser.page.check(selector), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "message": f"Checked: {selector}"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Check timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/uncheck")
async def playwright_uncheck(session_id: str, selector: str):
    """Uncheck a checkbox."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        await session.run_coro(
            asyncio.wait_for(session.browser.page.uncheck(selector), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "message": f"Unchecked: {selector}"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Uncheck timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.get("/playwright/text")
async def playwright_get_text(session_id: str, selector: str):
    """Get an element's text content."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        text = await session.run_coro(
            asyncio.wait_for(session.browser.page.text_content(selector), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "text": text}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Get text timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.get("/playwright/value")
async def playwright_get_value(session_id: str, selector: str):
    """Get an input's value."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        value = await session.run_coro(
            asyncio.wait_for(session.browser.page.input_value(selector), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "value": value}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Get value timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/screenshot")
async def playwright_screenshot(session_id: str, path: Optional[str] = None, full_page: bool = False):
    """Take a screenshot with Playwright."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        if path is None:
            return {"success": False, "error": "`path` is required: server no longer provides a default screenshot directory."}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        await session.run_coro(
            asyncio.wait_for(session.browser.page.screenshot(path=path, full_page=full_page), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "path": path}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Screenshot timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/wait")
async def playwright_wait(session_id: str, selector: str, state: str = "visible", timeout: int = 30000):
    """Wait for an element to reach the given state."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        timeout_sec = timeout / 1000 + 5  # Playwright uses ms; outer layer uses s, plus slack
        await session.run_coro(
            session.browser.page.wait_for_selector(selector, state=state, timeout=timeout),
            timeout=timeout_sec,
        )
        return {"success": True, "message": f"Element '{selector}' is {state}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/hover")
async def playwright_hover(
    session_id: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None
):
    """Hover, targeted by either ``selector`` (CSS) or ``x``/``y`` coordinates."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if selector:
            await session.run_coro(
                asyncio.wait_for(page.hover(selector), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Hovered: {selector}"}
        elif x is not None and y is not None:
            await session.run_coro(
                asyncio.wait_for(page.mouse.move(x, y), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Hovered at ({x}, {y})"}
        else:
            return {"success": False, "error": "Must provide either 'selector' or both 'x' and 'y'"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Hover timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/press")
async def playwright_press(
    session_id: str,
    key: str,
    selector: Optional[str] = None,
    x: Optional[float] = None,
    y: Optional[float] = None
):
    """
    Press a key. Target with ``selector`` to press on that element, with
    ``x``/``y`` coordinates that are clicked first, or with neither for a global
    key press.
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if selector:
            await session.run_coro(
                asyncio.wait_for(page.press(selector, key), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Pressed '{key}' on '{selector}'"}
        elif x is not None and y is not None:
            async def _click_and_press():
                await page.mouse.click(x, y)
                await page.keyboard.press(key)
            await session.run_coro(
                asyncio.wait_for(_click_and_press(), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Clicked ({x}, {y}) and pressed '{key}'"}
        else:
            await session.run_coro(
                asyncio.wait_for(page.keyboard.press(key), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Pressed: {key}"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Press timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/drag")
async def playwright_drag(
    session_id: str,
    from_selector: Optional[str] = None,
    to_selector: Optional[str] = None,
    from_x: Optional[float] = None,
    from_y: Optional[float] = None,
    to_x: Optional[float] = None,
    to_y: Optional[float] = None,
    steps: int = 10
):
    """
    Drag between two elements (``from_selector`` + ``to_selector``) or between two
    coordinate pairs (``from_x``/``from_y`` + ``to_x``/``to_y``).

    Args:
        steps: number of drag steps (higher is smoother)
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        if from_selector and to_selector:
            source = page.locator(from_selector)
            target = page.locator(to_selector)
            await session.run_coro(
                asyncio.wait_for(source.drag_to(target), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Dragged from '{from_selector}' to '{to_selector}'"}
        elif all(v is not None for v in [from_x, from_y, to_x, to_y]):
            async def _drag():
                mouse = page.mouse
                await mouse.move(from_x, from_y)
                await mouse.down()
                await mouse.move(to_x, to_y, steps=steps)
                await mouse.up()
            await session.run_coro(
                asyncio.wait_for(_drag(), timeout=PLAYWRIGHT_OP_TIMEOUT)
            )
            return {"success": True, "message": f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})"}
        else:
            return {"success": False, "error": "Must provide either (from_selector, to_selector) or (from_x, from_y, to_x, to_y)"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Drag timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/scroll")
async def playwright_scroll(
    session_id: str,
    delta_x: float = 0,
    delta_y: float = 0,
    x: Optional[float] = None,
    y: Optional[float] = None
):
    """
    Scroll the page.

    Args:
        delta_x: horizontal scroll amount (positive scrolls right)
        delta_y: vertical scroll amount (positive scrolls down)
        x, y: optional, move to these coordinates before scrolling
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}

    try:
        page = session.browser.page
        async def _scroll():
            if x is not None and y is not None:
                await page.mouse.move(x, y)
            await page.mouse.wheel(delta_x, delta_y)
        await session.run_coro(
            asyncio.wait_for(_scroll(), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "message": f"Scrolled ({delta_x}, {delta_y})"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Scroll timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/mouse/down")
async def playwright_mouse_down(
    session_id: str,
    button: str = "left",
    click_count: int = 1,
    x: Optional[float] = None,
    y: Optional[float] = None
):
    """
    Press a mouse button without releasing it.

    Args:
        x, y: optional, move to these coordinates before pressing
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        page = session.browser.page
        async def _mouse_down():
            if x is not None and y is not None:
                await page.mouse.move(x, y)
            await page.mouse.down(button=button, click_count=click_count)
        await session.run_coro(
            asyncio.wait_for(_mouse_down(), timeout=PLAYWRIGHT_OP_TIMEOUT)
        )
        return {"success": True, "message": f"Mouse {button} button down"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Mouse down timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/mouse/up")
async def playwright_mouse_up(
    session_id: str,
    button: str = "left",
    click_count: int = 1
):
    """Release a mouse button."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        await session.run_coro(
            asyncio.wait_for(
                session.browser.page.mouse.up(button=button, click_count=click_count),
                timeout=PLAYWRIGHT_OP_TIMEOUT
            )
        )
        return {"success": True, "message": f"Mouse {button} button up"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Mouse up timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/playwright/mouse/move")
async def playwright_mouse_move(
    session_id: str,
    x: float,
    y: float,
    steps: int = 1
):
    """
    Move the mouse to the given coordinates.

    Args:
        steps: number of movement steps (higher is smoother)
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")
    if not session.browser or not session.browser.is_running():
        return {"success": False, "error": "Browser not running"}
    try:
        await session.run_coro(
            asyncio.wait_for(
                session.browser.page.mouse.move(x, y, steps=steps),
                timeout=PLAYWRIGHT_OP_TIMEOUT
            )
        )
        return {"success": True, "message": f"Moved to ({x}, {y})"}
    except asyncio.TimeoutError:
        return {"success": False, "error": f"Mouse move timed out after {PLAYWRIGHT_OP_TIMEOUT}s"}
    except Exception as e:
        return {"success": False, "error": str(e)}
