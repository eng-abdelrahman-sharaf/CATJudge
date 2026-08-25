"""
CatJudge Server - Main Entry Point

FastAPI application entry point and lifespan management.
"""

import asyncio
import concurrent.futures
import logging
import os
import time as _time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from . import config
from .config import (
    DISPLAY_POOL_SIZE,
    SESSION_WATCHDOG_INTERVAL,
    SESSION_IDLE_TIMEOUT,
)
from .core import sessions, display_pool, run_watchdog, node_sidecar
from .executors import init_executor, shutdown_executor
from .routers import (
    session_router,
    pyautogui_router,
    browser_router,
    a11y_router,
    playwright_router,
    batch_router,
    time_control_router,
    debug_router,
)

# =============================================================================
# Logging Setup
# =============================================================================
_log_fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")

# stderr output is always kept.
_stream_handler = logging.StreamHandler()
_stream_handler.setFormatter(_log_fmt)

_handlers: list[logging.Handler] = [_stream_handler]

# Also write to a local file when a log path is configured.
_file_handler: logging.FileHandler | None = None
if config.SERVER_LOG_FILE is not None:
    os.makedirs(os.path.dirname(config.SERVER_LOG_FILE), exist_ok=True)
    _file_handler = logging.FileHandler(config.SERVER_LOG_FILE, encoding="utf-8")
    _file_handler.setFormatter(_log_fmt)
    _handlers.append(_file_handler)

logging.basicConfig(level=logging.INFO, handlers=_handlers)
logger = logging.getLogger(__name__)


def _log_debug(msg: str) -> None:
    """Emit to console and/or file according to CONSOLE_LOG_ENABLED / FILE_LOG_ENABLED."""
    record = logging.LogRecord(__name__, logging.INFO, "", 0, msg, (), None)
    if config.CONSOLE_LOG_ENABLED:
        _stream_handler.emit(record)
    if config.FILE_LOG_ENABLED and _file_handler is not None:
        _file_handler.emit(record)


# =============================================================================
# Lifespan Management
# =============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Enlarge the default thread pool: run_in_executor carries blocking calls
    # like run_commands_in_display, _cleanup_stale, _probe_url_once and
    # recorder.start/stop. The default min(32, cpu+4) starves at 50 sessions.
    loop = asyncio.get_running_loop()
    loop.set_default_executor(
        concurrent.futures.ThreadPoolExecutor(max_workers=DISPLAY_POOL_SIZE + 20)
    )

    # Create process pool for PyAutoGUI operations
    init_executor()

    # Start Node.js sidecar for Playwright JS script execution
    await node_sidecar.start()

    # Start session watchdog (detects dead Xvfb processes and cleans up)
    watchdog_task = asyncio.create_task(run_watchdog(SESSION_WATCHDOG_INTERVAL))

    logger.info(
        f"CatJudge Server started (parallel mode with thread-per-session isolation, "
        f"max {DISPLAY_POOL_SIZE} concurrent sessions)"
    )
    yield

    # Stop watchdog
    watchdog_task.cancel()
    try:
        await watchdog_task
    except asyncio.CancelledError:
        pass

    # Cleanup sessions
    from .core.session import sessions_lock
    with sessions_lock:
        all_sessions = list(sessions.values())
        sessions.clear()

    for session in all_sessions:
        try:
            if session.browser and session.browser.is_running():
                try:
                    await session.run_coro(session.browser.close(), timeout=10)
                except Exception:
                    pass
            if session.recorder and session.recorder.is_recording():
                session.recorder.stop()
            # Stop the session's event loop thread.
            session.stop_loop()
            if session.display and session.display.is_running():
                session.display.stop()
            display_pool.release(session.session_id)
        except Exception as e:
            logger.warning(f"Error cleaning up session {session.session_id}: {e}")

    # Stop Node.js sidecar
    await node_sidecar.stop()

    # Shutdown process pool
    shutdown_executor()

    logger.info("CatJudge Server stopped")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="CatJudge Server (Parallel Execution)",
        lifespan=lifespan
    )

    # Request logging middleware (also updates session last_activity)
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        t0 = _time.time()
        _log_debug(f"[REQ] {request.method} {request.url.path} received")

        # --- touch session last_activity ---
        # Try to extract session_id from query params, URL path segments,
        # or JSON request body, covering all endpoint conventions.
        sid = request.query_params.get("session_id")
        if not sid:
            parts = [p for p in request.url.path.split("/") if p]
            if len(parts) >= 3 and parts[-2] == "status":
                sid = parts[-1]
        if not sid and request.method in ("POST", "PUT", "PATCH"):
            try:
                body_bytes = await request.body()
                import json as _json
                body_json = _json.loads(body_bytes)
                if isinstance(body_json, dict):
                    sid = body_json.get("session_id")
            except Exception:
                pass
        if sid and sid in sessions:
            sessions[sid].touch()

        try:
            response = await call_next(request)
        except Exception as e:
            elapsed = _time.time() - t0
            logger.error(
                f"[RES] {request.method} {request.url.path} -> UNHANDLED EXCEPTION ({elapsed:.3f}s): "
                f"{type(e).__name__}: {e}",
                exc_info=True
            )
            raise
        elapsed = _time.time() - t0
        _log_debug(f"[RES] {request.method} {request.url.path} -> {response.status_code} ({elapsed:.3f}s)")
        return response

    # Include routers
    app.include_router(session_router)
    app.include_router(pyautogui_router)
    app.include_router(browser_router)
    app.include_router(a11y_router)
    app.include_router(playwright_router)
    app.include_router(batch_router)
    app.include_router(time_control_router)
    app.include_router(debug_router)

    # Health check endpoint
    @app.get("/health")
    async def health_check():
        """Health check endpoint."""
        return {
            "status": "healthy",
            "mode": "parallel",
            "active_sessions": len(sessions),
            "available_displays": display_pool.available_count(),
            "in_use_displays": display_pool.in_use_count(),
            "max_concurrent_sessions": DISPLAY_POOL_SIZE,
            "session_idle_timeout": SESSION_IDLE_TIMEOUT,
            "browser_backend": "playwright",
        }

    return app


# Create the default app instance
app = create_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=7999)
