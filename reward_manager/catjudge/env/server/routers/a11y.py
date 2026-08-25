"""
CatJudge Server - Accessibility Tree Router

API endpoints for the accessibility tree, CDP commands, and JavaScript execution.
All browser operations are dispatched to the session's dedicated thread via
session.run_coro().
"""

import logging

from fastapi import APIRouter, HTTPException

from ..core import sessions
from ..models import (
    A11yTreeRequest,
    A11yTreeResponse,
    A11yParsedTreeRequest,
    A11yParsedTreeResponse,
    CDPCommandRequest,
    CDPCommandResponse,
    JSExecuteRequest,
    JSExecuteResponse,
    A11yLocateRequest,
    A11yLocateResponse,
    A11yLocateAllResponse,
    A11yElementInfo,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/a11y/tree", response_model=A11yTreeResponse)
async def get_accessibility_tree_endpoint(req: A11yTreeRequest):
    """Get the page's accessibility tree."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return A11yTreeResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        tree = await session.run_coro(
            session.browser.get_accessibility_tree(req.current_viewport_only)
        )
        if tree:
            return A11yTreeResponse(success=True, tree=tree)
        else:
            return A11yTreeResponse(success=False, error="Failed to get accessibility tree")
    except Exception as e:
        logger.error(f"Failed to get accessibility tree: {e}", exc_info=True)
        return A11yTreeResponse(success=False, error=str(e))


@router.post("/a11y/parsed", response_model=A11yParsedTreeResponse)
async def get_parsed_accessibility_tree_endpoint(req: A11yParsedTreeRequest):
    """Get and parse the page's accessibility tree."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return A11yParsedTreeResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        tree_str, nodes_info = await session.run_coro(
            session.browser.get_parsed_accessibility_tree(
                current_viewport_only=req.current_viewport_only,
                clean_tree=req.clean_tree
            )
        )
        return A11yParsedTreeResponse(
            success=True,
            tree_str=tree_str,
            nodes_info=nodes_info
        )
    except Exception as e:
        logger.error(f"Failed to get parsed accessibility tree: {e}", exc_info=True)
        return A11yParsedTreeResponse(success=False, error=str(e))


@router.post("/a11y/cdp", response_model=CDPCommandResponse)
async def execute_cdp_command(req: CDPCommandRequest):
    """Execute a CDP command."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return CDPCommandResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        result = await session.run_coro(
            session.browser.execute_cdp_cmd(req.method, req.params)
        )
        if result is not None:
            return CDPCommandResponse(success=True, result=result)
        else:
            return CDPCommandResponse(success=False, error="CDP command failed")
    except Exception as e:
        logger.error(f"CDP command failed: {e}", exc_info=True)
        return CDPCommandResponse(success=False, error=str(e))


@router.post("/a11y/eval", response_model=JSExecuteResponse)
async def execute_javascript(req: JSExecuteRequest):
    """Execute JavaScript code and return the result."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return JSExecuteResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        result = await session.run_coro(
            session.browser.execute_script(req.script)
        )
        return JSExecuteResponse(success=True, result=result)
    except Exception as e:
        logger.error(f"JavaScript execution failed: {e}", exc_info=True)
        return JSExecuteResponse(success=False, error=str(e))


def _parse_node_text(text: str) -> tuple[str, str]:
    """
    Parse the role and name out of a node's text.

    Node text looks like "[node_id] role 'name' properties...", for example
    "[abc123] button 'Submit' focused: true".

    Returns:
        (role, name)
    """
    import re
    # Matches [id] role 'name' or [id] role "name".
    match = re.match(r"\[[\w-]+\]\s+(\w+)\s+['\"](.*)['\"](.*)?$", text)
    if match:
        return match.group(1), match.group(2)
    # Fallback: match the role only.
    match = re.match(r"\[[\w-]+\]\s+(\w+)", text)
    if match:
        return match.group(1), ""
    return "", ""


def _match_element(
    node_id: str,
    node_info: dict,
    role_filter: str | None,
    name_filter: str | None,
    text_filter: str | None,
    exact_match: bool
) -> bool:
    """Check whether a node matches the filter criteria."""
    node_text = node_info.get("text", "")
    role, name = _parse_node_text(node_text)

    if role_filter:
        if exact_match:
            if role.lower() != role_filter.lower():
                return False
        else:
            if role_filter.lower() not in role.lower():
                return False

    if name_filter:
        if exact_match:
            if name != name_filter:
                return False
        else:
            if name_filter.lower() not in name.lower():
                return False

    if text_filter:
        if exact_match:
            if text_filter not in node_text:
                return False
        else:
            if text_filter.lower() not in node_text.lower():
                return False

    return True


def _build_element_info(node_id: str, node_info: dict) -> A11yElementInfo | None:
    """Build an A11yElementInfo from raw node info."""
    union_bound = node_info.get("union_bound")
    if not union_bound or len(union_bound) < 4:
        return None

    x, y, width, height = union_bound
    if width <= 0 or height <= 0:
        return None

    node_text = node_info.get("text", "")
    role, name = _parse_node_text(node_text)

    return A11yElementInfo(
        node_id=node_id,
        role=role,
        name=name,
        text=node_text,
        left=x,
        top=y,
        width=width,
        height=height,
        center_x=x + width / 2,
        center_y=y + height / 2,
        backend_id=node_info.get("backend_id")
    )


@router.post("/a11y/locate", response_model=A11yLocateResponse)
async def locate_a11y_element(req: A11yLocateRequest):
    """
    Locate an element via the a11y tree and return its coordinates.

    Match by ``node_id`` directly, or filter by ``role`` (button, link, textbox,
    ...), ``name``, or full ``text`` content. Returns the element's bounding box
    and center point, usable directly with Playwright's mouse.click().
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return A11yLocateResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        # Fetch the parsed accessibility tree on the session thread.
        tree_str, nodes_info = await session.run_coro(
            session.browser.get_parsed_accessibility_tree(
                current_viewport_only=req.current_viewport_only,
                clean_tree=True
            )
        )

        if not nodes_info:
            return A11yLocateResponse(
                success=True,
                found=False,
                error="No accessible elements found"
            )

        # The rest is pure CPU work, so run_coro is unnecessary.
        if req.node_id:
            if req.node_id in nodes_info:
                element = _build_element_info(req.node_id, nodes_info[req.node_id])
                if element:
                    return A11yLocateResponse(success=True, found=True, element=element)
            return A11yLocateResponse(
                success=True,
                found=False,
                error=f"Node {req.node_id} not found"
            )

        # Otherwise search by the given criteria.
        if not req.role and not req.name and not req.text:
            return A11yLocateResponse(
                success=False,
                error="At least one of node_id, role, name, or text must be specified"
            )

        matched = []
        for node_id, node_info in nodes_info.items():
            if _match_element(node_id, node_info, req.role, req.name, req.text, req.exact_match):
                element = _build_element_info(node_id, node_info)
                if element:
                    matched.append(element)

        if not matched:
            return A11yLocateResponse(success=True, found=False)

        # Return the element at the requested index.
        if req.index < len(matched):
            return A11yLocateResponse(success=True, found=True, element=matched[req.index])
        else:
            return A11yLocateResponse(
                success=True,
                found=False,
                error=f"Index {req.index} out of range, only {len(matched)} elements found"
            )

    except Exception as e:
        logger.error(f"A11y locate failed: {e}", exc_info=True)
        return A11yLocateResponse(success=False, error=str(e))


@router.post("/a11y/locate_all", response_model=A11yLocateAllResponse)
async def locate_all_a11y_elements(req: A11yLocateRequest):
    """
    Locate every element matching the criteria via the a11y tree.

    Like /a11y/locate, but returns the full list of matches.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return A11yLocateAllResponse(
            success=False,
            error="Browser not running. Open a browser first."
        )

    try:
        tree_str, nodes_info = await session.run_coro(
            session.browser.get_parsed_accessibility_tree(
                current_viewport_only=req.current_viewport_only,
                clean_tree=True
            )
        )

        if not nodes_info:
            return A11yLocateAllResponse(success=True, found=False, count=0)

        # The rest is pure CPU work, so run_coro is unnecessary.
        if req.node_id:
            if req.node_id in nodes_info:
                element = _build_element_info(req.node_id, nodes_info[req.node_id])
                if element:
                    return A11yLocateAllResponse(
                        success=True, found=True, count=1, elements=[element]
                    )
            return A11yLocateAllResponse(success=True, found=False, count=0)

        # Collect every element matching the criteria.
        matched = []
        for node_id, node_info in nodes_info.items():
            if _match_element(node_id, node_info, req.role, req.name, req.text, req.exact_match):
                element = _build_element_info(node_id, node_info)
                if element:
                    matched.append(element)

        return A11yLocateAllResponse(
            success=True,
            found=len(matched) > 0,
            count=len(matched),
            elements=matched
        )

    except Exception as e:
        logger.error(f"A11y locate_all failed: {e}", exc_info=True)
        return A11yLocateAllResponse(success=False, error=str(e))
