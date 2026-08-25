"""
CatJudge Server - Request Models
"""

from typing import Optional
from pydantic import BaseModel


class CreateSessionRequest(BaseModel):
    task_name: str
    session_id: Optional[str] = None
    enable_video: bool = False
    video_framerate: int = 30


class ScreenshotRequest(BaseModel):
    session_id: str
    path: Optional[str] = None  # custom save path including filename; used when not None
    region: Optional[tuple[int, int, int, int]] = None


class ExecuteRequest(BaseModel):
    session_id: str
    script: str
    timeout: int = 60


class RecordingControlRequest(BaseModel):
    session_id: str
    action: str  # "start" or "stop"
    custom_path: Optional[str] = None  # custom video path including filename; used when not None


class BrowserOpenRequest(BaseModel):
    session_id: str
    html_file: Optional[str] = None  # HTML filename or path; optional when project_url is set
    wait_time: float = 2.0
    proxy_server: Optional[str] = None  # optional, overrides the global proxy config
    project_url: Optional[str] = None  # URL to open, takes precedence over html_file
    project_path: Optional[str] = None  # absolute project dir, cwd for set_up/tear_down commands
    set_up_commands: Optional[list[str]] = None  # startup commands run in the session display before opening the browser
    health_check_timeout: float = 30.0  # seconds to wait for project_url after set_up_commands
    health_check_interval: float = 0.5  # health check poll interval, in seconds


class SessionCloseRequest(BaseModel):
    """Session close request, with optional tear_down_commands."""
    session_id: str
    tear_down_commands: Optional[list[str]] = None  # stop commands run after closing the browser, before freeing the display
    project_path: Optional[str] = None  # optional, overrides the project dir recorded on the session


class PreCleanupRequest(BaseModel):
    """Environment pre-cleanup request, independent of any session.

    Called before the first ``free_explore`` setup to kill service processes left
    behind by upstream stages (coding agent, doc-gen agent). Those processes
    belong to no catjudge session, so session-level cleanup never reaches them;
    left alone they make the first setup hit ``EADDRINUSE``, which setup retries
    can never recover from.
    """
    tear_down_commands: Optional[list[str]] = None  # the project's own stop commands, tried first
    project_path: Optional[str] = None              # cwd for the tear_down commands
    project_url: Optional[str] = None               # port is parsed from this for fallback cleanup


class BrowserCloseRequest(BaseModel):
    session_id: str


class A11yTreeRequest(BaseModel):
    session_id: str
    current_viewport_only: bool = True


class A11yParsedTreeRequest(BaseModel):
    session_id: str
    current_viewport_only: bool = True
    clean_tree: bool = True


class CDPCommandRequest(BaseModel):
    session_id: str
    method: str
    params: Optional[dict] = None


class JSExecuteRequest(BaseModel):
    session_id: str
    script: str


class PlaywrightScriptRequest(BaseModel):
    session_id: str
    script: str
    timeout: int = 60


class PlaywrightJSRequest(BaseModel):
    """Request to execute a Playwright JS script via the Node.js sidecar."""
    session_id: str
    script: str
    timeout: int = 30  # seconds


class BatchCreateRequest(BaseModel):
    """Batch session creation request."""
    task_names: list[str]
    session_id_prefix: Optional[str] = None
    enable_video: bool = False
    video_framerate: int = 30


class BatchCloseRequest(BaseModel):
    """Batch session close request."""
    session_ids: list[str]


class OneShopExecuteRequest(BaseModel):
    task_name: str
    script: str
    task_id: str
    timeout: int = 60
    enable_video: bool = False


# =============================================================================
# Time Control Requests
# =============================================================================
class TimePauseRequest(BaseModel):
    """Page time pause request."""
    session_id: str


class TimeResumeRequest(BaseModel):
    """Page time resume request."""
    session_id: str


class TimeFastForwardRequest(BaseModel):
    """Time fast-forward request."""
    session_id: str
    milliseconds: int  # milliseconds to advance
    step: Optional[int] = None  # step size; None advances in one go


# =============================================================================
# Image Location Requests
# =============================================================================
class LocateOnScreenRequest(BaseModel):
    """Image location request."""
    session_id: str
    image_path: str  # path to the target image, local to the server
    confidence: float = 0.9  # match confidence, 0-1
    grayscale: bool = False  # grayscale matching: faster, slightly less accurate
    region: Optional[tuple[int, int, int, int]] = None  # limit the search area to (x, y, width, height)


class LocateAllOnScreenRequest(BaseModel):
    """Image location request that returns all matches."""
    session_id: str
    image_path: str
    confidence: float = 0.9
    grayscale: bool = False
    region: Optional[tuple[int, int, int, int]] = None


# =============================================================================
# A11y Element Location Requests
# =============================================================================
class A11yLocateRequest(BaseModel):
    """
    Request to locate an element via the a11y tree.

    Match by ``node_id`` (taken from the parsed tree's nodes_info), by ``role``
    ("button", "link", "textbox", ...), by ``name`` (exact or substring), or by
    ``text`` (searches the node's text field). Criteria can be combined.
    """
    session_id: str
    node_id: Optional[str] = None  # match this node ID directly
    role: Optional[str] = None  # filter by role
    name: Optional[str] = None  # filter by name
    text: Optional[str] = None  # filter by text content
    exact_match: bool = False  # exact match; defaults to substring matching
    index: int = 0  # which match to return, 0-indexed
    current_viewport_only: bool = True  # only search elements in the viewport
