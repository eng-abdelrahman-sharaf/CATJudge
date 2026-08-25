"""
CatJudge Server - Debug Log Control Router

Endpoints for toggling server debug logging at runtime, with console and file
output controlled independently.
"""

from typing import Optional

from fastapi import APIRouter

from .. import config

router = APIRouter(prefix="/debug", tags=["debug"])


def _state() -> dict:
    """Return the current state of every debug logging switch."""
    return {
        "console_log_enabled": config.CONSOLE_LOG_ENABLED,
        "file_log_enabled": config.FILE_LOG_ENABLED,
        "server_log_file": config.SERVER_LOG_FILE,
        # Backward compatible: "enabled" overall if either switch is True.
        "debug_log_enabled": config.CONSOLE_LOG_ENABLED or config.FILE_LOG_ENABLED,
    }


@router.get("/log")
async def get_debug_log():
    """GET /debug/log - query the current debug logging switches."""
    return _state()


@router.post("/log")
async def set_debug_log(enabled: bool):
    """POST /debug/log?enabled=true/false - set both console and file debug logging (backward compatible)."""
    config.DEBUG_LOG_ENABLED = enabled
    config.CONSOLE_LOG_ENABLED = enabled
    config.FILE_LOG_ENABLED = enabled
    return _state()


@router.post("/log/console")
async def set_console_log(enabled: bool):
    """POST /debug/log/console?enabled=true/false - set console debug logging only."""
    config.CONSOLE_LOG_ENABLED = enabled
    config.DEBUG_LOG_ENABLED = config.CONSOLE_LOG_ENABLED or config.FILE_LOG_ENABLED
    return _state()


@router.post("/log/file")
async def set_file_log(enabled: bool):
    """POST /debug/log/file?enabled=true/false - set file debug logging only."""
    config.FILE_LOG_ENABLED = enabled
    config.DEBUG_LOG_ENABLED = config.CONSOLE_LOG_ENABLED or config.FILE_LOG_ENABLED
    return _state()
