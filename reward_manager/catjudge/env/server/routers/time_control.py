"""
CatJudge Server - Time Control Router

API endpoints for page time control: pause, resume, and fast-forward.
All time control operations are dispatched to the session's dedicated thread via
session.run_coro().
"""

import logging

from fastapi import APIRouter, HTTPException

from ..core import sessions
from ..models import (
    TimePauseRequest,
    TimePauseResponse,
    TimeResumeRequest,
    TimeResumeResponse,
    TimeFastForwardRequest,
    TimeFastForwardResponse,
    TimeStatusResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/time/pause", response_model=TimePauseResponse)
async def pause_time(req: TimePauseRequest):
    """
    Pause page time.

    While paused, JS execution stops, timers do not pile up, CSS animations
    freeze, and Date.now() and friends return frozen values. Note: this does not
    address server time synchronization; it suits standalone/offline scenarios.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return TimePauseResponse(
            success=False,
            message="Browser not running",
            error="Browser not running. Open a browser first."
        )

    try:
        result = await session.run_coro(session.browser.pause_time())

        if result["success"]:
            return TimePauseResponse(
                success=True,
                message="Page time paused",
                paused=result["paused"],
                virtual_time_frozen=result["virtual_time_frozen"]
            )
        else:
            return TimePauseResponse(
                success=False,
                message="Failed to pause time",
                paused=result["paused"],
                virtual_time_frozen=result["virtual_time_frozen"],
                error=result.get("error")
            )

    except Exception as e:
        logger.error(f"Failed to pause time: {e}", exc_info=True)
        return TimePauseResponse(
            success=False,
            message="Failed to pause time",
            error=str(e)
        )


@router.post("/time/resume", response_model=TimeResumeResponse)
async def resume_time(req: TimeResumeRequest):
    """
    Resume page time.

    The page continues executing normally, with time picking up where it paused.
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return TimeResumeResponse(
            success=False,
            message="Browser not running",
            error="Browser not running. Open a browser first."
        )

    try:
        result = await session.run_coro(session.browser.resume_time())

        if result["success"]:
            return TimeResumeResponse(
                success=True,
                message="Page time resumed" if result["resumed"] else "Page was not paused",
                resumed=result["resumed"]
            )
        else:
            return TimeResumeResponse(
                success=False,
                message="Failed to resume time",
                resumed=False,
                error=result.get("error")
            )

    except Exception as e:
        logger.error(f"Failed to resume time: {e}", exc_info=True)
        return TimeResumeResponse(
            success=False,
            message="Failed to resume time",
            error=str(e)
        )


@router.post("/time/fast_forward", response_model=TimeFastForwardResponse)
async def fast_forward_time(req: TimeFastForwardRequest):
    """
    Fast-forward page time.

    Rapidly runs everything due in the given interval: setTimeout/setInterval
    callbacks, requestAnimationFrame callbacks, and CSS animations.

    Args:
        milliseconds: how many milliseconds to advance
        step: optional step size, to allow state checks while fast-forwarding
    """
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, f"Session {req.session_id} not found")

    if not session.browser or not session.browser.is_running():
        return TimeFastForwardResponse(
            success=False,
            message="Browser not running",
            error="Browser not running. Open a browser first."
        )

    try:
        result = await session.run_coro(
            session.browser.fast_forward_time(
                milliseconds=req.milliseconds,
                step=req.step
            )
        )

        if result["success"]:
            return TimeFastForwardResponse(
                success=True,
                message=f"Fast forwarded {result['advanced_ms']}ms",
                advanced_ms=result["advanced_ms"],
                steps_executed=result["steps_executed"]
            )
        else:
            return TimeFastForwardResponse(
                success=False,
                message="Failed to fast forward time",
                advanced_ms=result["advanced_ms"],
                steps_executed=result["steps_executed"],
                error=result.get("error")
            )

    except Exception as e:
        logger.error(f"Failed to fast forward time: {e}", exc_info=True)
        return TimeFastForwardResponse(
            success=False,
            message="Failed to fast forward time",
            error=str(e)
        )


@router.get("/time/status/{session_id}", response_model=TimeStatusResponse)
async def get_time_status(session_id: str):
    """Get the time control status."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, f"Session {session_id} not found")

    if not session.browser or not session.browser.is_running():
        return TimeStatusResponse(
            success=False,
            error="Browser not running"
        )

    try:
        # get_time_status() is synchronous, so run_coro is unnecessary.
        status = session.browser.get_time_status()
        return TimeStatusResponse(
            success=True,
            paused=status["paused"],
            virtual_time_enabled=status["virtual_time_enabled"]
        )

    except Exception as e:
        logger.error(f"Failed to get time status: {e}", exc_info=True)
        return TimeStatusResponse(
            success=False,
            error=str(e)
        )
