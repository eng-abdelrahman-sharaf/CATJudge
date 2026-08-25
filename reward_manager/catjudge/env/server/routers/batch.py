"""
CatJudge Server - Batch Operations Router

API endpoints for creating and closing sessions in batches.
"""

import asyncio
import logging

from fastapi import APIRouter

from ..core import display_pool
from ..models import (
    BatchCreateRequest,
    BatchCreateResponse,
    BatchCloseRequest,
    BatchCloseResponse,
    CreateSessionRequest,
)
from .session import create_session, close_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/session/batch_create", response_model=BatchCreateResponse)
async def batch_create_sessions(req: BatchCreateRequest):
    """Create multiple sessions in parallel."""
    if len(req.task_names) > display_pool.available_count():
        return BatchCreateResponse(
            success=False,
            created=[],
            failed=[{"task_name": t, "error": "Not enough displays"} for t in req.task_names],
            message=f"Not enough displays. Available: {display_pool.available_count()}, Requested: {len(req.task_names)}"
        )

    created = []
    failed = []

    async def create_one(task_name: str, index: int):
        session_id = f"{req.session_id_prefix or 'batch'}_{index}"
        try:
            result = await create_session(CreateSessionRequest(
                task_name=task_name,
                session_id=session_id,
                enable_video=req.enable_video,
                video_framerate=req.video_framerate
            ))
            return {"success": True, "result": result}
        except Exception as e:
            return {"success": False, "task_name": task_name, "error": str(e)}

    tasks = [create_one(task_name, i) for i, task_name in enumerate(req.task_names)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for i, result in enumerate(results):
        if isinstance(result, Exception):
            failed.append({"task_name": req.task_names[i], "error": str(result)})
        elif result["success"]:
            created.append({
                "task_name": req.task_names[i],
                "session_id": result["result"].session_id,
                "display": result["result"].display
            })
        else:
            failed.append(result)

    return BatchCreateResponse(
        success=len(failed) == 0,
        created=created,
        failed=failed,
        message=f"Created {len(created)} sessions, {len(failed)} failed"
    )


@router.post("/session/batch_close", response_model=BatchCloseResponse)
async def batch_close_sessions(req: BatchCloseRequest):
    """Close multiple sessions."""
    closed = []
    failed = []

    async def close_one(session_id: str):
        try:
            await close_session(session_id)
            return {"success": True, "session_id": session_id}
        except Exception as e:
            return {"success": False, "session_id": session_id, "error": str(e)}

    tasks = [close_one(sid) for sid in req.session_ids]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for result in results:
        if isinstance(result, Exception):
            failed.append({"error": str(result)})
        elif result["success"]:
            closed.append(result["session_id"])
        else:
            failed.append(result)

    return BatchCloseResponse(
        success=len(failed) == 0,
        closed=closed,
        failed=failed,
        message=f"Closed {len(closed)} sessions, {len(failed)} failed"
    )
