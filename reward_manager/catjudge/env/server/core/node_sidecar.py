"""
CatJudge Server - Node.js Sidecar Manager

Lifecycle and communication for the Node.js sidecar subprocess. The sidecar
attaches over CDP to the Chromium instance Python manages and runs
LLM-generated JavaScript through Playwright's native JS API.

Protocol: HTTP JSON-RPC (POST /rpc on localhost)
"""

import asyncio
import logging
import uuid

import aiohttp

from ..config import NODE_SIDECAR_SCRIPT, PLAYWRIGHT_DRIVER_PATH, NODE_EXECUTABLE

logger = logging.getLogger(__name__)

# Sidecar startup timeout (seconds)
SIDECAR_START_TIMEOUT = 30.0
# Default timeout for a single RPC call (seconds)
DEFAULT_RPC_TIMEOUT = 65.0


class NodeSidecar:
    """
    Manages the Node.js sidecar process that executes Playwright JS scripts.

    Once started, the sidecar listens on an OS-assigned HTTP port on 127.0.0.1;
    Python sends JSON-RPC requests to it via aiohttp.

    Usage:
        sidecar = NodeSidecar()
        await sidecar.start()
        await sidecar.connect_session("s1", "http://127.0.0.1:9100")
        result = await sidecar.execute("s1", "const t = await page.title(); return {title: t};")
        await sidecar.disconnect_session("s1")
        await sidecar.stop()
    """

    def __init__(self):
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int | None = None
        self._http_session: aiohttp.ClientSession | None = None
        self._stderr_task: asyncio.Task | None = None
        self._started = False

    @property
    def is_running(self) -> bool:
        return (
            self._started
            and self._proc is not None
            and self._proc.returncode is None
            and self._port is not None
        )

    @property
    def _base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    async def start(self) -> None:
        """Start the Node.js sidecar subprocess."""
        if self.is_running:
            logger.warning("Node.js sidecar already running")
            return

        if not PLAYWRIGHT_DRIVER_PATH:
            logger.error("PLAYWRIGHT_DRIVER_PATH is not set, cannot start Node.js sidecar")
            return

        logger.info(f"Starting Node.js sidecar: {NODE_EXECUTABLE} {NODE_SIDECAR_SCRIPT}")
        logger.info(f"  Playwright driver: {PLAYWRIGHT_DRIVER_PATH}")

        try:
            self._proc = await asyncio.create_subprocess_exec(
                NODE_EXECUTABLE,
                NODE_SIDECAR_SCRIPT,
                PLAYWRIGHT_DRIVER_PATH,
                stdin=asyncio.subprocess.PIPE,     # kept open to signal graceful shutdown
                stdout=asyncio.subprocess.DEVNULL,  # unused in HTTP mode
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            logger.error(f"Node.js not found at '{NODE_EXECUTABLE}'. Install Node.js or set NODE_EXECUTABLE.")
            return
        except Exception as e:
            logger.error(f"Failed to start Node.js sidecar: {e}", exc_info=True)
            return

        # Wait for the sidecar's "SIDECAR_READY <port>" line
        try:
            ready_line = await asyncio.wait_for(
                self._proc.stderr.readline(),
                timeout=SIDECAR_START_TIMEOUT,
            )
            ready_msg = ready_line.decode().strip()

            if not ready_msg.startswith("SIDECAR_READY"):
                logger.error(f"Unexpected sidecar startup message: {ready_msg}")
                await self.stop()
                return

            parts = ready_msg.split()
            if len(parts) < 2:
                logger.error(f"SIDECAR_READY message missing port number: {ready_msg}")
                await self.stop()
                return

            try:
                self._port = int(parts[1])
            except ValueError:
                logger.error(f"Invalid port in SIDECAR_READY message: {parts[1]}")
                await self.stop()
                return

        except asyncio.TimeoutError:
            logger.error(f"Node.js sidecar did not become ready within {SIDECAR_START_TIMEOUT}s")
            await self.stop()
            return

        # HTTP connection pool
        self._http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None),  # per-call timeout handled by _call()
            connector=aiohttp.TCPConnector(limit=20),     # at most 20 concurrent connections
        )

        # Background task forwarding sidecar stderr
        self._stderr_task = asyncio.create_task(self._forward_stderr())

        self._started = True
        logger.info(f"Node.js sidecar started successfully on port {self._port}")

    async def stop(self) -> None:
        """Stop the sidecar process."""
        self._started = False
        self._port = None

        if self._http_session:
            await self._http_session.close()
            self._http_session = None

        if self._stderr_task:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None

        if self._proc:
            try:
                # Closing stdin is the sidecar's graceful-exit signal
                if self._proc.stdin:
                    self._proc.stdin.close()
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except (asyncio.TimeoutError, Exception):
                logger.warning("Force killing Node.js sidecar")
                self._proc.kill()
                try:
                    await self._proc.wait()
                except Exception:
                    pass
            self._proc = None

        logger.info("Node.js sidecar stopped")

    async def _forward_stderr(self) -> None:
        """Background task: forward sidecar stderr to the Python logger."""
        try:
            while self._proc and self._proc.returncode is None:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                msg = line.decode().rstrip()
                if msg:
                    logger.info(f"[Node.js sidecar] {msg}")
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _call(self, method: str, params: dict, timeout: float = DEFAULT_RPC_TIMEOUT) -> dict:
        """Send an HTTP JSON-RPC request and await the response."""
        if not self.is_running:
            raise RuntimeError("Node.js sidecar is not running")

        req_id = str(uuid.uuid4())
        payload = {"id": req_id, "method": method, "params": params}

        try:
            async with self._http_session.post(
                f"{self._base_url}/rpc",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise RuntimeError(f"Sidecar HTTP error {resp.status}: {text}")
                return await resp.json()

        except asyncio.TimeoutError:
            raise TimeoutError(f"Sidecar RPC '{method}' timed out after {timeout}s")
        except aiohttp.ClientError as e:
            raise RuntimeError(f"Sidecar HTTP request failed: {e}")

    # =========================================================================
    # Public API
    # =========================================================================

    async def connect_session(self, session_id: str, cdp_url: str) -> dict:
        """Attach the sidecar to the given session's browser instance."""
        logger.info(f"Connecting sidecar to session {session_id} at {cdp_url}")
        resp = await self._call("connect", {"session_id": session_id, "cdp_url": cdp_url}, timeout=15.0)
        if not resp.get("success"):
            raise RuntimeError(f"Sidecar connect failed: {resp.get('error', 'unknown error')}")
        logger.info(f"Sidecar connected to session {session_id}")
        return resp

    async def disconnect_session(self, session_id: str) -> dict:
        """Detach the sidecar from the given session."""
        if not self.is_running:
            return {"success": True, "message": "Sidecar not running"}
        logger.info(f"Disconnecting sidecar from session {session_id}")
        resp = await self._call("disconnect", {"session_id": session_id}, timeout=10.0)
        return resp

    async def execute(self, session_id: str, script: str, timeout: float = 30.0) -> dict:
        """
        Execute a Playwright JS script in the given session.

        Args:
            session_id: session ID
            script: Playwright JavaScript code
            timeout: script execution timeout in seconds

        Returns:
            dict: {"success": bool, "message": str, "result": dict|None, "execution_time": float}
        """
        resp = await self._call(
            "execute",
            {
                "session_id": session_id,
                "script": script,
                "timeout": int(timeout * 1000),  # sidecar expects milliseconds
            },
            timeout=timeout + 10,  # margin over the script timeout
        )
        return resp

    async def ping(self) -> dict:
        """Health check."""
        if not self.is_running:
            return {"success": False, "error": "Sidecar not running"}
        return await self._call("ping", {}, timeout=5.0)


# Global singleton
node_sidecar = NodeSidecar()
