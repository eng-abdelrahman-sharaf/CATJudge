"""
Accessibility tree utilities (CDP version)

Fetches and processes accessibility trees over the Chrome DevTools Protocol,
talking to the browser through Playwright's CDP session.

Main entry points:
- fetch_browser_info_async: browser info plus a DOM snapshot
- fetch_accessibility_tree_async: full tree via CDP Accessibility.getFullAXTree
- parse_accessibility_tree: render the tree as text
- clean_accessibility_tree: clean up tree text
- get_element_in_viewport_ratio: visible fraction of an element in the viewport

Usage:
    # Option 1: the A11yHelper wrapper
    from utils_a11y import A11yHelper

    helper = A11yHelper(browser_manager)
    tree = await helper.get_accessibility_tree()
    tree_str, nodes_info = await helper.get_parsed_tree()

    # Option 2: the standalone async functions
    from utils_a11y import fetch_browser_info_async, fetch_accessibility_tree_async

    info = await fetch_browser_info_async(page, cdp_session)
    tree = await fetch_accessibility_tree_async(page, cdp_session, info)
"""

from typing import Any, TypedDict, Optional
from dataclasses import dataclass
import re


# =============================================================================
# Type Definitions
# =============================================================================
class AccessibilityTreeNode(TypedDict, total=False):
    """Type definition for an accessibility tree node."""
    nodeId: str
    ignored: bool
    role: dict[str, Any]
    chromeRole: dict[str, Any]
    name: dict[str, Any]
    properties: list[dict[str, Any]]
    childIds: list[str]
    parentId: str
    backendDOMNodeId: int
    frameId: str
    bound: list[float] | None
    union_bound: list[float] | None
    offsetrect_bound: list[float] | None


class BrowserConfig(TypedDict):
    """Type definition for the browser configuration."""
    win_top_bound: float
    win_left_bound: float
    win_width: float
    win_height: float
    win_right_bound: float
    win_lower_bound: float
    device_pixel_ratio: float


class BrowserInfo(TypedDict):
    """Type definition for the browser info payload."""
    DOMTree: dict[str, Any]
    config: BrowserConfig


AccessibilityTree = list[AccessibilityTreeNode]


# =============================================================================
# Constants
# =============================================================================
IGNORED_ACTREE_PROPERTIES = (
    "focusable",
    "editable",
    "readonly",
    "level",
    "settable",
    "multiline",
    "invalid",
)

IN_VIEWPORT_RATIO_THRESHOLD = 0.6


# =============================================================================
# Core Functions (Async - for Playwright)
# =============================================================================
async def fetch_browser_info_async(
    page,
    cdp_session,
    check_device_pixel_ratio: bool = False
) -> BrowserInfo:
    """
    Fetch browser info and a DOM snapshot (async, for Playwright).

    Args:
        page: Playwright page object
        cdp_session: CDP session object
        check_device_pixel_ratio: whether to assert devicePixelRatio == 1.0
            (off by default)

    Returns:
        A BrowserInfo dict.
    """
    tree = await cdp_session.send(
        "DOMSnapshot.captureSnapshot",
        {
            "computedStyles": [],
            "includeDOMRects": True,
            "includePaintOrder": True,
        },
    )

    viewport = page.viewport_size
    if viewport:
        window_width = viewport["width"]
        window_height = viewport["height"]
    else:
        window_width = await page.evaluate("window.innerWidth")
        window_height = await page.evaluate("window.innerHeight")

    # Rescale snapshot bounds: DOMSnapshot reports them in device pixels, so
    # divide by the observed ratio to get CSS pixels matching the viewport.
    bounds = tree["documents"][0]["layout"]["bounds"]
    if bounds and len(bounds) > 0:
        b = bounds[0]
        if b[2] > 0 and window_width > 0:
            n = b[2] / window_width
            bounds = [[x / n for x in bound] for bound in bounds]
            tree["documents"][0]["layout"]["bounds"] = bounds

    win_top_bound = await page.evaluate("window.pageYOffset")
    win_left_bound = await page.evaluate("window.pageXOffset")
    win_width = await page.evaluate("window.screen.width")
    win_height = await page.evaluate("window.screen.height")
    win_right_bound = win_left_bound + win_width
    win_lower_bound = win_top_bound + win_height
    device_pixel_ratio = await page.evaluate("window.devicePixelRatio")

    if check_device_pixel_ratio and device_pixel_ratio != 1.0:
        raise AssertionError(f"devicePixelRatio is {device_pixel_ratio}, not 1.0")

    config: BrowserConfig = {
        "win_top_bound": win_top_bound,
        "win_left_bound": win_left_bound,
        "win_width": win_width,
        "win_height": win_height,
        "win_right_bound": win_right_bound,
        "win_lower_bound": win_lower_bound,
        "device_pixel_ratio": device_pixel_ratio,
    }

    info: BrowserInfo = {"DOMTree": tree, "config": config}
    return info


def get_element_in_viewport_ratio(
    elem_left_bound: float,
    elem_top_bound: float,
    width: float,
    height: float,
    config: BrowserConfig,
) -> float:
    """
    Compute the fraction of an element that is visible in the viewport.

    Args:
        elem_left_bound: element left edge
        elem_top_bound: element top edge
        width: element width
        height: element height
        config: browser configuration

    Returns:
        Visible ratio in the range 0.0 - 1.0.
    """
    if width <= 0 or height <= 0:
        return 0.0

    elem_right_bound = elem_left_bound + width
    elem_lower_bound = elem_top_bound + height

    win_left_bound = 0
    win_right_bound = config["win_width"]
    win_top_bound = 0
    win_lower_bound = config["win_height"]

    overlap_width = max(
        0,
        min(elem_right_bound, win_right_bound)
        - max(elem_left_bound, win_left_bound),
    )
    overlap_height = max(
        0,
        min(elem_lower_bound, win_lower_bound)
        - max(elem_top_bound, win_top_bound),
    )

    elem_area = width * height
    overlap_area = overlap_width * overlap_height
    ratio = overlap_area / elem_area if elem_area > 0 else 0

    return ratio


async def get_bounding_client_rect_async(
    cdp_session,
    backend_node_id: int
) -> dict[str, Any]:
    """
    Get an element's bounding client rect (async).

    Text nodes have no getBoundingClientRect, so a Range is used for them.

    Args:
        cdp_session: CDP session object
        backend_node_id: backend DOM node ID

    Returns:
        The CDP response holding the bounding rect.
    """
    try:
        remote_object = await cdp_session.send(
            "DOM.resolveNode", {"backendNodeId": backend_node_id}
        )
        remote_object_id = remote_object["object"]["objectId"]
        response = await cdp_session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": remote_object_id,
                "functionDeclaration": """
                    function() {
                        if (this.nodeType == 3) {
                            var range = document.createRange();
                            range.selectNode(this);
                            var rect = range.getBoundingClientRect().toJSON();
                            range.detach();
                            return rect;
                        } else {
                            return this.getBoundingClientRect().toJSON();
                        }
                    }
                """,
                "returnByValue": True,
            },
        )
        return response
    except Exception:
        return {"result": {"subtype": "error"}}


async def fetch_accessibility_tree_async(
    page,
    cdp_session,
    info: BrowserInfo,
    current_viewport_only: bool = True,
) -> AccessibilityTree:
    """
    Fetch the page accessibility tree (async, via CDP).

    Args:
        page: Playwright page object
        cdp_session: CDP session object
        info: browser info
        current_viewport_only: keep only elements inside the viewport

    Returns:
        The accessibility tree as a list of nodes.
    """
    result = await cdp_session.send("Accessibility.getFullAXTree", {})
    accessibility_tree: AccessibilityTree = result["nodes"]

    # Drop duplicate nodeIds, keeping the first occurrence.
    seen_ids = set()
    _accessibility_tree = []
    for node in accessibility_tree:
        if node["nodeId"] not in seen_ids:
            _accessibility_tree.append(node)
            seen_ids.add(node["nodeId"])
    accessibility_tree = _accessibility_tree

    # Index nodes by id and attach each one's bounding box.
    nodeid_to_cursor = {}
    for cursor, node in enumerate(accessibility_tree):
        nodeid_to_cursor[node["nodeId"]] = cursor

        if "backendDOMNodeId" not in node:
            node["union_bound"] = None
            continue

        backend_node_id = node["backendDOMNodeId"]

        if node["role"]["value"] == "RootWebArea":
            node["union_bound"] = [0.0, 0.0, 10.0, 10.0]
        else:
            response = await get_bounding_client_rect_async(cdp_session, backend_node_id)
            if response.get("result", {}).get("subtype", "") == "error":
                node["union_bound"] = None
            else:
                try:
                    x = response["result"]["value"]["x"]
                    y = response["result"]["value"]["y"]
                    width = response["result"]["value"]["width"]
                    height = response["result"]["value"]["height"]
                    node["union_bound"] = [x, y, width, height]
                except (KeyError, TypeError):
                    node["union_bound"] = None

    # Prune nodes outside the viewport, splicing their children into the
    # parent so the remaining tree stays connected.
    if current_viewport_only:
        def remove_node_in_graph(node: AccessibilityTreeNode) -> None:
            nodeid = node["nodeId"]
            node_cursor = nodeid_to_cursor[nodeid]
            parent_nodeid = node.get("parentId")
            children_nodeids = node.get("childIds", [])

            if parent_nodeid and parent_nodeid in nodeid_to_cursor:
                parent_cursor = nodeid_to_cursor[parent_nodeid]

                if accessibility_tree[parent_cursor].get("parentId", "Root") is not None:
                    if nodeid in accessibility_tree[parent_cursor].get("childIds", []):
                        index = accessibility_tree[parent_cursor]["childIds"].index(nodeid)
                        accessibility_tree[parent_cursor]["childIds"].pop(index)

                        for child_nodeid in children_nodeids:
                            accessibility_tree[parent_cursor]["childIds"].insert(index, child_nodeid)
                            index += 1

                        for child_nodeid in children_nodeids:
                            if child_nodeid in nodeid_to_cursor:
                                child_cursor = nodeid_to_cursor[child_nodeid]
                                accessibility_tree[child_cursor]["parentId"] = parent_nodeid

            accessibility_tree[node_cursor]["parentId"] = "[REMOVED]"

        config = info["config"]
        for node in accessibility_tree:
            if not node.get("union_bound"):
                remove_node_in_graph(node)
                continue

            x, y, width, height = node["union_bound"]

            if width == 0 or height == 0:
                remove_node_in_graph(node)
                continue

            in_viewport_ratio = get_element_in_viewport_ratio(
                elem_left_bound=float(x),
                elem_top_bound=float(y),
                width=float(width),
                height=float(height),
                config=config,
            )

            if in_viewport_ratio < IN_VIEWPORT_RATIO_THRESHOLD:
                remove_node_in_graph(node)

        accessibility_tree = [
            node
            for node in accessibility_tree
            if node.get("parentId", "Root") != "[REMOVED]"
        ]

    return accessibility_tree


def parse_accessibility_tree(
    accessibility_tree: AccessibilityTree,
) -> tuple[str, dict[str, Any]]:
    """
    Render the accessibility tree as indented text.

    Args:
        accessibility_tree: the accessibility tree node list

    Returns:
        (text representation of the tree, dict of node info keyed by node id)
    """
    if not accessibility_tree:
        return "", {}

    node_id_to_idx = {}
    for idx, node in enumerate(accessibility_tree):
        node_id_to_idx[node["nodeId"]] = idx

    obs_nodes_info = {}

    def dfs(idx: int, obs_node_id: str, depth: int) -> str:
        tree_str = ""
        node = accessibility_tree[idx]
        indent = "\t" * depth
        valid_node = True

        try:
            role = node["role"]["value"]
            name = node["name"]["value"]
            node_str = f"[{obs_node_id}] {role} {repr(name)}"
            properties = []

            for property in node.get("properties", []):
                try:
                    if property["name"] in IGNORED_ACTREE_PROPERTIES:
                        continue
                    properties.append(
                        f'{property["name"]}: {property["value"]["value"]}'
                    )
                except KeyError:
                    pass

            if properties:
                node_str += " " + " ".join(properties)

            if not node_str.strip():
                valid_node = False

            if not name.strip():
                if not properties:
                    if role in [
                        "generic",
                        "img",
                        "list",
                        "strong",
                        "paragraph",
                        "banner",
                        "navigation",
                        "Section",
                        "LabelText",
                        "Legend",
                        "listitem",
                    ]:
                        valid_node = False
                elif role in ["listitem"]:
                    valid_node = False

            if valid_node:
                tree_str += f"{indent}{node_str}"
                obs_nodes_info[obs_node_id] = {
                    "backend_id": node.get("backendDOMNodeId"),
                    "union_bound": node.get("union_bound"),
                    "text": node_str,
                }

        except Exception:
            valid_node = False

        for child_node_id in node.get("childIds", []):
            if child_node_id not in node_id_to_idx:
                continue
            child_depth = depth + 1 if valid_node else depth
            child_str = dfs(
                node_id_to_idx[child_node_id], child_node_id, child_depth
            )
            if child_str.strip():
                if tree_str.strip():
                    tree_str += "\n"
                tree_str += child_str

        return tree_str

    tree_str = dfs(0, accessibility_tree[0]["nodeId"], 0)
    return tree_str, obs_nodes_info


def clean_accessibility_tree(tree_str: str) -> str:
    """
    Clean up accessibility tree text by removing redundant StaticText lines.

    A StaticText line is dropped when its text already appears in one of the
    three preceding lines.

    Args:
        tree_str: accessibility tree text

    Returns:
        The cleaned text.
    """
    clean_lines: list[str] = []

    for line in tree_str.split("\n"):
        if "statictext" in line.lower():
            prev_lines = clean_lines[-3:]
            pattern = r"\[\d+\] StaticText '([^']+)'"

            match = re.search(pattern, line)
            if match:
                static_text = match.group(1)
                if all(
                    static_text not in prev_line
                    for prev_line in prev_lines
                ):
                    clean_lines.append(line)
        else:
            clean_lines.append(line)

    return "\n".join(clean_lines)


# =============================================================================
# Helper Class
# =============================================================================
class A11yHelper:
    """
    Accessibility tree helper.

    Wraps the a11y operations of a PlaywrightBrowserManager, always fetching
    the accessibility tree through CDP (Chrome DevTools Protocol).
    """

    def __init__(self, browser_manager):
        """
        Initialize the helper.

        Args:
            browser_manager: a PlaywrightBrowserManager instance
        """
        self.browser = browser_manager

    async def get_accessibility_tree(
        self,
        current_viewport_only: bool = True
    ) -> Optional[AccessibilityTree]:
        """
        Fetch the accessibility tree via CDP.

        Args:
            current_viewport_only: keep only elements inside the viewport

        Returns:
            An AccessibilityTree, or None if the page/CDP session is missing
            or the fetch fails.
        """
        if not self.browser.page or not self.browser.cdp_session:
            return None

        try:
            info = await fetch_browser_info_async(
                self.browser.page,
                self.browser.cdp_session
            )
            tree = await fetch_accessibility_tree_async(
                self.browser.page,
                self.browser.cdp_session,
                info,
                current_viewport_only
            )
            return tree
        except Exception:
            return None

    async def get_parsed_tree(
        self,
        current_viewport_only: bool = True,
        clean_tree: bool = True
    ) -> tuple[str, dict[str, Any]]:
        """
        Fetch and parse the accessibility tree.

        Args:
            current_viewport_only: keep only elements inside the viewport
            clean_tree: whether to drop redundant StaticText lines

        Returns:
            (text representation of the tree, dict of node info keyed by node id)
        """
        tree = await self.get_accessibility_tree(current_viewport_only)
        if not tree:
            return "", {}

        tree_str, obs_nodes_info = parse_accessibility_tree(tree)

        if clean_tree:
            tree_str = clean_accessibility_tree(tree_str)

        return tree_str, obs_nodes_info

    async def get_browser_info(self) -> Optional[BrowserInfo]:
        """
        Fetch browser info.

        Returns:
            A BrowserInfo dict, or None if the page/CDP session is missing or
            the fetch fails.
        """
        if not self.browser.page or not self.browser.cdp_session:
            return None

        try:
            return await fetch_browser_info_async(
                self.browser.page,
                self.browser.cdp_session
            )
        except Exception:
            return None

    async def execute_cdp(self, method: str, params: dict = None) -> Optional[dict]:
        """
        Execute a CDP command.

        Args:
            method: CDP method name
            params: parameter dict

        Returns:
            The result returned by the CDP command.
        """
        return await self.browser.execute_cdp_cmd(method, params)


# =============================================================================
# Backward Compatibility Aliases
# =============================================================================
clean_accesibility_tree = clean_accessibility_tree  # legacy misspelling, kept for compatibility
