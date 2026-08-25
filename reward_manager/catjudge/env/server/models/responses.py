"""
CatJudge Server - Response Models
"""

from typing import Optional, Any
from pydantic import BaseModel


class SessionResponse(BaseModel):
    success: bool
    session_id: str
    message: str
    display: Optional[str] = None
    video_path: Optional[str] = None


class ScreenshotResponse(BaseModel):
    success: bool
    path: Optional[str] = None
    error: Optional[str] = None


class ExecuteResponse(BaseModel):
    success: bool
    message: str
    error: Optional[str] = None
    data: Optional[dict] = None
    execution_time: Optional[float] = None


class RecordingControlResponse(BaseModel):
    success: bool
    message: str
    video_path: Optional[str] = None
    error: Optional[str] = None


class BrowserOpenResponse(BaseModel):
    success: bool
    message: str
    url: Optional[str] = None
    project_url: Optional[str] = None  # the project_url actually used, if any
    error: Optional[str] = None


class BrowserCloseResponse(BaseModel):
    success: bool
    message: str


class PreCleanupResponse(BaseModel):
    """Environment pre-cleanup result.

    ``success`` is always True: pre-cleanup is a best-effort fallback, and neither
    "nothing to clean" nor a non-zero tear_down command should block setup. See
    ``tear_down_ok`` / ``port_freed`` / ``detail`` for what actually happened.
    """
    success: bool = True
    tear_down_ok: Optional[bool] = None   # None = no tear_down_commands provided
    port: Optional[int] = None            # port parsed from project_url
    port_freed: Optional[bool] = None     # whether the port was confirmed free afterwards
    detail: str = ""


class BrowserStatusResponse(BaseModel):
    running: bool
    browser: Optional[str] = None
    current_url: Optional[str] = None
    display: Optional[str] = None


class A11yTreeResponse(BaseModel):
    success: bool
    tree: Optional[list] = None
    error: Optional[str] = None


class A11yParsedTreeResponse(BaseModel):
    success: bool
    tree_str: Optional[str] = None
    nodes_info: Optional[dict] = None
    error: Optional[str] = None


class CDPCommandResponse(BaseModel):
    success: bool
    result: Optional[dict] = None
    error: Optional[str] = None


class JSExecuteResponse(BaseModel):
    success: bool
    result: Optional[Any] = None
    error: Optional[str] = None


class PlaywrightScriptResponse(BaseModel):
    success: bool
    message: str
    result: Optional[Any] = None
    error: Optional[str] = None
    execution_time: Optional[float] = None


class BatchCreateResponse(BaseModel):
    """Batch session creation response."""
    success: bool
    created: list[dict]
    failed: list[dict]
    message: str


class BatchCloseResponse(BaseModel):
    """Batch session close response."""
    success: bool
    closed: list[str]
    failed: list[dict]
    message: str


class OneShopExecuteResponse(BaseModel):
    success: bool
    message: str
    task_id: str
    display: Optional[str] = None
    video_path: Optional[str] = None
    error: Optional[str] = None
    execution_time: Optional[float] = None


# =============================================================================
# Time Control Responses
# =============================================================================
class TimePauseResponse(BaseModel):
    """Page time pause response."""
    success: bool
    message: str
    paused: bool = False
    virtual_time_frozen: bool = False
    error: Optional[str] = None


class TimeResumeResponse(BaseModel):
    """Page time resume response."""
    success: bool
    message: str
    resumed: bool = False
    error: Optional[str] = None


class TimeFastForwardResponse(BaseModel):
    """Time fast-forward response."""
    success: bool
    message: str
    advanced_ms: int = 0  # milliseconds actually advanced
    steps_executed: int = 0  # number of steps executed, when stepping
    error: Optional[str] = None


class TimeStatusResponse(BaseModel):
    """Time control status response."""
    success: bool
    paused: bool = False
    virtual_time_enabled: bool = False
    error: Optional[str] = None


# =============================================================================
# Image Location Responses
# =============================================================================
class LocationBox(BaseModel):
    """Bounding box of a location result."""
    left: int
    top: int
    width: int
    height: int
    center_x: int  # center x, ready to click
    center_y: int  # center y


class LocateOnScreenResponse(BaseModel):
    """Image location response."""
    success: bool
    found: bool = False
    location: Optional[LocationBox] = None
    error: Optional[str] = None


class LocateAllOnScreenResponse(BaseModel):
    """Image location response with all matches."""
    success: bool
    found: bool = False
    count: int = 0
    locations: list[LocationBox] = []
    error: Optional[str] = None


# =============================================================================
# A11y Element Location Responses
# =============================================================================
class A11yElementInfo(BaseModel):
    """Information about an a11y element."""
    node_id: str  # node ID
    role: str  # role (button, link, textbox, ...)
    name: str  # name
    text: str  # full node text description
    # Bounding box
    left: float
    top: float
    width: float
    height: float
    center_x: float  # center x
    center_y: float  # center y
    backend_id: Optional[int] = None  # DOM backend node ID


class A11yLocateResponse(BaseModel):
    """A11y element location response."""
    success: bool
    found: bool = False
    element: Optional[A11yElementInfo] = None
    error: Optional[str] = None


class A11yLocateAllResponse(BaseModel):
    """A11y element location response with all matches."""
    success: bool
    found: bool = False
    count: int = 0
    elements: list[A11yElementInfo] = []
    error: Optional[str] = None
