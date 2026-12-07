"""
CatJudge Server - Playwright Browser Manager

Manages browser instances via Playwright; each instance is bound to a specific DISPLAY.
"""

import asyncio
import logging
import os
import shutil
import tempfile
import time as _time
from collections import deque
from typing import Optional, Any, Literal

from ..config import (
    DEFAULT_CHROME_PATH, DEFAULT_DISPLAY_WIDTH, DEFAULT_DISPLAY_HEIGHT,
    CDP_PORT_BASE, GPU_RENDERING_ENABLED,
    DIALOG_DEFAULT_POLICY, DIALOG_HISTORY_MAX,
)

from ..utils_a11y import (
    fetch_browser_info_async,
    fetch_accessibility_tree_async,
    parse_accessibility_tree,
    clean_accessibility_tree,
    BrowserInfo,
    AccessibilityTree,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Dialog Manager
# =============================================================================

class DialogManager:
    """
    Centralized handling of native browser dialogs (alert/confirm/prompt).

    Injected into the agent's Playwright script sandbox, so scripts can set the
    policy before triggering a dialog and inspect what happened afterwards:

        # Set the policy *before* the action that triggers the dialog
        dialog_manager.set_policy("accept")
        dialog_manager.set_policy("dismiss")
        dialog_manager.set_policy("accept", prompt_text="hello")  # accept and fill text

        await page.click("#clear-all-btn")

        # Inspect the most recent dialog, or the whole history
        last = dialog_manager.last
        result_data['dialog'] = last
        result_data['all_dialogs'] = dialog_manager.history
    """

    def __init__(self, default_policy: str = DIALOG_DEFAULT_POLICY, max_history: int = DIALOG_HISTORY_MAX):
        self._policy: str = default_policy
        self._prompt_text: str = ""
        self._history: deque = deque(maxlen=max_history)

    def set_policy(self, policy: str, prompt_text: str = ""):
        """
        Set the dialog handling policy.

        Args:
            policy: "accept" or "dismiss"
            prompt_text: Text auto-filled when policy="accept" and the dialog is a prompt
        """
        if policy not in ("accept", "dismiss"):
            raise ValueError(f"Invalid dialog policy: {policy!r}. Must be 'accept' or 'dismiss'.")
        self._policy = policy
        self._prompt_text = prompt_text

    @property
    def policy(self) -> str:
        """Current policy."""
        return self._policy

    @property
    def last(self) -> Optional[dict]:
        """Most recent dialog record, or None if there is none."""
        return self._history[-1] if self._history else None

    @property
    def history(self) -> list[dict]:
        """Full dialog history (only the most recent N records are kept)."""
        return list(self._history)

    def clear_history(self):
        """Clear the dialog history."""
        self._history.clear()

    async def _handle(self, dialog):
        """
        Internal handler wired to the page.on('dialog') event: accepts or
        dismisses per the current policy and records the event.
        """
        record = {
            "timestamp": _time.time(),
            "type": dialog.type,          # "alert" | "confirm" | "prompt"
            "message": dialog.message,
            "default_value": dialog.default_value or "",
            "policy": self._policy,
            "prompt_text": "",
            "url": dialog.page.url if dialog.page else "",
        }

        try:
            if self._policy == "accept":
                await dialog.accept(self._prompt_text)
                record["action"] = "accepted"
                record["prompt_text"] = self._prompt_text
            else:
                await dialog.dismiss()
                record["action"] = "dismissed"
        except Exception as e:
            # The dialog may already have been handled by another handler
            # (e.g. one the agent script registered itself).
            record["action"] = f"failed: {e}"
            logger.warning(f"Dialog handler failed on {dialog.type}('{dialog.message}'): {e}")

        self._history.append(record)
        logger.info(
            f"[Dialog] {record['type']}(\"{record['message']}\") → {record['action']} "
            f"(policy={self._policy})"
        )


class PlaywrightBrowserManager:
    """
    Manages browser instances via Playwright.

    Each instance is bound to a specific DISPLAY.
    """

    def __init__(
        self,
        display: str,
        chrome_path: str = DEFAULT_CHROME_PATH,
        width: int = DEFAULT_DISPLAY_WIDTH,
        height: int = DEFAULT_DISPLAY_HEIGHT,
        proxy_server: Optional[str] = None,
    ):
        self.display = display
        self.chrome_path = chrome_path
        self.width = width
        self.height = height
        self.proxy_server = proxy_server

        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._cdp_session = None
        self._user_data_dir = None

        # CDP remote debugging port (used by the Node.js sidecar to connect)
        display_num = int(display.lstrip(":"))
        self.cdp_port: int = CDP_PORT_BASE + display_num

        self.current_url: Optional[str] = None
        self._lock = asyncio.Lock()

        # Dialog handling
        self.dialog_manager = DialogManager()

        # Time control state
        self._time_paused: bool = False
        self._debugger_enabled: bool = False
        self._virtual_time_enabled: bool = False

    def _get_browser_args(self) -> list[str]:
        """Build the browser launch arguments."""
        args = [
            "--no-sandbox",
            f"--remote-debugging-port={self.cdp_port}",  # the Node.js sidecar connects here
            # config.GPU_RENDERING_ENABLED picks the backend: ANGLE + EGL (real GPU)
            # or ANGLE + SwiftShader (software). Must go through ANGLE -- plain
            # --use-gl=egl fails on Xvfb's software GLX. Never --disable-gpu: it kills 3D pages.
            "--enable-webgl",
            "--enable-webgl2",
            "--ignore-gpu-blocklist",
            "--enable-gpu-rasterization",
            *(
                [
                    # Critical: ANGLE + gl-egl backend, NOT plain --use-gl=egl,
                    # which fails to create a WebGL context inside an Xvfb container.
                    "--use-gl=angle",
                    "--use-angle=gl-egl",
                    # Disable Vulkan: ICD init fails on V100 inside the container.
                    "--disable-features=Vulkan,VulkanFromANGLE",
                    # Stability hardening for the GPU process inside a container
                    "--disable-gpu-sandbox",
                    "--use-cmd-decoder=passthrough",
                    "--enable-zero-copy",
                    "--ozone-platform=x11",
                ] if GPU_RENDERING_ENABLED else [
                    "--use-gl=angle",
                    "--use-angle=swiftshader",
                    "--enable-unsafe-swiftshader",
                    "--enable-features=Vulkan",
                    "--disable-vulkan-surface",
                ]
            ),
            "--disable-dev-shm-usage",
            "--kiosk",
            f"--window-size={self.width},{self.height}",
            "--start-maximized",
            "--start-fullscreen",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-extensions",
            "--disable-plugins",
            "--disable-plugins-discovery",
            "--disable-popup-blocking",
            "--disable-notifications",
            "--disable-infobars",
            "--disable-translate",
            "--disable-features=TranslateUI,Translate,PasswordGeneration,PasswordManagerOnboarding,PasswordLeakDetection",
            "--lang=en-US",
            "--disable-client-side-phishing-detection",
            "--disable-component-extensions-with-background-pages",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--password-store=basic",
            "--use-mock-keychain",
            "--disable-blink-features=AutomationControlled",
        ]
        if self.proxy_server:
            args.append(f"--proxy-server={self.proxy_server}")
        return args

    async def open(self, url: str, wait_time: float = 2.0) -> bool:
        """Open a URL."""
        async with self._lock:
            try:
                logger.info(f"Opening browser | rendering: {'GPU EGL' if GPU_RENDERING_ENABLED else 'SwiftShader CPU'} | display: {self.display}")
                await self._close_internal()

                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
                self._user_data_dir = tempfile.mkdtemp(prefix="playwright_chrome_")
                # Turn off Chrome's password manager so the "Save password?" bubble
                # never covers the page after the agent signs in to a project.
                try:
                    import json as _json
                    _default_dir = os.path.join(self._user_data_dir, "Default")
                    os.makedirs(_default_dir, exist_ok=True)
                    with open(os.path.join(_default_dir, "Preferences"), "w") as _f:
                        _json.dump({
                            "credentials_enable_service": False,
                            "credentials_enable_autosignin": False,
                            "profile": {"password_manager_enabled": False,
                                        "password_manager_leak_detection": False},
                        }, _f)
                except OSError as _e:
                    logger.warning(f"Could not write Chrome preferences: {_e}")

                # Playwright's `env` *replaces* the child environment instead of
                # appending: passing only {"DISPLAY": ...} would drop LD_LIBRARY_PATH,
                # so Chrome loses the system GL libs / Vulkan ICD and WebGL fails.
                browser_env = os.environ.copy()
                browser_env["DISPLAY"] = self.display

                # -- Rendering backend environment variables --
                if GPU_RENDERING_ENABLED:
                    # GPU mode: pin the EGL vendor to NVIDIA
                    nvidia_egl_vendor = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
                    if os.path.isfile(nvidia_egl_vendor):
                        browser_env["__EGL_VENDOR_LIBRARY_FILENAMES"] = nvidia_egl_vendor
                else:
                    # SwiftShader mode: point at Chrome's bundled SwiftShader Vulkan ICD
                    chrome_dir = os.path.dirname(self.chrome_path)
                    swiftshader_icd = os.path.join(chrome_dir, "vk_swiftshader_icd.json")
                    if os.path.isfile(swiftshader_icd):
                        browser_env["VK_ICD_FILENAMES"] = swiftshader_icd

                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=self._user_data_dir,
                    executable_path=self.chrome_path,
                    headless=False,
                    args=self._get_browser_args(),
                    no_viewport=True,
                    ignore_default_args=["--enable-automation"],
                    env=browser_env,
                    locale="en-US",
                    accept_downloads=False,
                )

                self._context.set_default_timeout(60000)

                if self._context.pages:
                    self._page = self._context.pages[0]
                else:
                    self._page = await self._context.new_page()

                # Auto-handle alert/confirm/prompt: an unhandled dialog blocks all
                # subsequent Playwright operations until they hit the 30s timeout.
                self._page.on(
                    "dialog",
                    lambda d: asyncio.ensure_future(self.dialog_manager._handle(d))
                )

                self._cdp_session = await self._context.new_cdp_session(self._page)

                # -- GPU rendering self-check --
                # Probe the real GL_RENDERER right after launch: Chrome silently
                # falls back to SwiftShader when GPU init fails, so we must ask.
                if GPU_RENDERING_ENABLED:
                    try:
                        gpu_check = await asyncio.wait_for(
                            self._page.evaluate("""() => {
                                const canvas = document.createElement('canvas');
                                const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
                                if (!gl) return { ok: false, reason: 'no_webgl_context' };
                                const dbg = gl.getExtension('WEBGL_debug_renderer_info');
                                return {
                                    ok: true,
                                    renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL)
                                                  : gl.getParameter(gl.RENDERER),
                                    vendor:   dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL)
                                                  : gl.getParameter(gl.VENDOR),
                                };
                            }"""),
                            timeout=5.0,
                        )
                        if gpu_check.get("ok"):
                            renderer = gpu_check.get("renderer", "")
                            vendor = gpu_check.get("vendor", "")
                            is_gpu = any(k in (renderer + vendor).lower()
                                         for k in ("nvidia", "tesla", "v100", "rtx", "geforce"))
                            is_software = any(k in renderer.lower()
                                              for k in ("swiftshader", "llvmpipe", "softpipe"))
                            if is_gpu:
                                logger.info(
                                    f"[GPU ✓] WebGL renderer: {vendor} | {renderer}"
                                )
                            elif is_software:
                                logger.warning(
                                    f"[GPU ✗] FELL BACK to software rendering: {renderer} "
                                    f"— GPU_RENDERING_ENABLED=True but GPU not hit. "
                                    f"Check: nvidia-container-toolkit, libnvidia-gl, EGL ICD."
                                )
                            else:
                                logger.warning(
                                    f"[GPU ?] Unknown renderer: {vendor} | {renderer}"
                                )
                        else:
                            logger.warning(f"[GPU ✗] WebGL context creation failed: {gpu_check.get('reason')}")
                    except Exception as e:
                        logger.warning(f"GPU self-check failed (non-fatal): {e}")

                await self._page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(wait_time)

                self.current_url = url
                logger.info(f"Playwright browser opened on {self.display}: {url}")
                return True

            except Exception as e:
                logger.error(f"Failed to open browser with Playwright: {e}", exc_info=True)
                await self._close_internal()
                return False

    async def _close_internal(self):
        """Internal teardown helper (caller must already hold the lock)."""
        try:
            if self._cdp_session:
                await self._cdp_session.detach()
                self._cdp_session = None
        except Exception:
            pass

        try:
            if self._context:
                await self._context.close()
                self._context = None
                self._page = None
        except Exception:
            pass

        try:
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

        # Clean up the temporary user data directory
        if self._user_data_dir and os.path.exists(self._user_data_dir):
            try:
                shutil.rmtree(self._user_data_dir, ignore_errors=True)
            except Exception:
                pass
            self._user_data_dir = None

        self.current_url = None

    async def close(self):
        """Close the browser."""
        async with self._lock:
            await self._close_internal()
            logger.info(f"Playwright browser closed on {self.display}")

    def is_running(self) -> bool:
        """Check whether the browser is running."""
        return self._page is not None and not self._page.is_closed()

    def get_status(self) -> dict:
        """Return the browser status."""
        return {
            "running": self.is_running(),
            "browser": "playwright-chromium",
            "current_url": self.current_url,
            "display": self.display
        }

    async def get_browser_info(self) -> Optional[BrowserInfo]:
        """Return browser info plus a DOM snapshot."""
        if not self._page or self._page.is_closed() or not self._cdp_session:
            return None
        try:
            return await fetch_browser_info_async(self._page, self._cdp_session)
        except Exception as e:
            logger.error(f"Failed to get browser info: {e}")
            return None

    async def get_accessibility_tree(
        self,
        current_viewport_only: bool = True,
        timeout: float = 30.0
    ) -> Optional[AccessibilityTree]:
        """Fetch the page's accessibility tree."""
        if not self._page or self._page.is_closed() or not self._cdp_session:
            return None
        try:
            async def _fetch():
                info = await fetch_browser_info_async(self._page, self._cdp_session)
                tree = await fetch_accessibility_tree_async(
                    self._page,
                    self._cdp_session,
                    info,
                    current_viewport_only
                )
                return tree
            return await asyncio.wait_for(_fetch(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(f"Timed out getting accessibility tree after {timeout}s on {self.display}")
            return None
        except Exception as e:
            logger.error(f"Failed to get accessibility tree: {e}")
            return None

    async def get_parsed_accessibility_tree(
        self,
        current_viewport_only: bool = True,
        clean_tree: bool = True
    ) -> tuple[str, dict[str, Any]]:
        """Fetch and parse the accessibility tree."""
        tree = await self.get_accessibility_tree(current_viewport_only)
        if not tree:
            return "", {}
        tree_str, obs_nodes_info = parse_accessibility_tree(tree)
        if clean_tree:
            tree_str = clean_accessibility_tree(tree_str)
        return tree_str, obs_nodes_info

    async def execute_cdp_cmd(self, method: str, params: dict = None) -> Optional[dict]:
        """Execute a CDP command."""
        if not self._cdp_session:
            logger.error("CDP session not available")
            return None
        try:
            result = await self._cdp_session.send(method, params or {})
            return result
        except Exception as e:
            logger.error(f"CDP command failed: {method}, error: {e}")
            return None

    async def execute_script(self, script: str, timeout: float = 30.0) -> Any:
        """Execute JavaScript in the page."""
        if not self._page or self._page.is_closed():
            return None
        try:
            if script.strip().startswith("return "):
                script = script.strip()[7:]
            result = await asyncio.wait_for(
                self._page.evaluate(script), timeout=timeout
            )
            return result
        except asyncio.TimeoutError:
            logger.error(f"Script execution timed out after {timeout}s on {self.display}")
            return None
        except Exception as e:
            logger.error(f"Script execution failed: {e}")
            return None

    async def get_window_size(self) -> dict:
        """Return the window size."""
        if not self._page or self._page.is_closed():
            return {"width": self.width, "height": self.height}
        viewport = self._page.viewport_size
        if viewport:
            return {"width": viewport["width"], "height": viewport["height"]}
        return {"width": self.width, "height": self.height}

    async def screenshot(self, path: str, full_page: bool = False) -> bool:
        """Take a screenshot via Playwright."""
        if not self._page or self._page.is_closed():
            return False
        try:
            await self._page.screenshot(path=path, full_page=full_page)
            return True
        except Exception as e:
            logger.error(f"Playwright screenshot failed: {e}")
            return False

    @property
    def page(self):
        """The Playwright page object."""
        return self._page

    @property
    def cdp_session(self):
        """The CDP session."""
        return self._cdp_session

    @property
    def cdp_url(self) -> str:
        """CDP remote debugging URL (used by the Node.js sidecar to connect)."""
        return f"http://127.0.0.1:{self.cdp_port}"

    # =========================================================================
    # Time Control Methods
    # =========================================================================

    async def pause_time(self) -> dict:
        """
        Pause page time (simple version, ignores server-side time).

        Combines Debugger.pause (halt JS immediately) with VirtualTimePolicy
        "pause" (stop timer callbacks piling up, freeze CSS animations, and make
        time APIs such as Date.now() return a frozen value).

        Returns:
            dict: {
                "success": bool,
                "paused": bool,
                "virtual_time_frozen": bool,
                "error": Optional[str]
            }
        """
        if not self._cdp_session:
            return {
                "success": False,
                "paused": False,
                "virtual_time_frozen": False,
                "error": "CDP session not available"
            }

        if self._time_paused:
            return {
                "success": True,
                "paused": True,
                "virtual_time_frozen": self._virtual_time_enabled,
                "error": None
            }

        paused = False
        virtual_time_frozen = False
        error = None

        try:
            # 1. Enable the debugger if it is not enabled yet
            if not self._debugger_enabled:
                await self._cdp_session.send("Debugger.enable")
                self._debugger_enabled = True

            # 2. Halt JS execution
            await self._cdp_session.send("Debugger.pause")
            paused = True

            # 3. Freeze virtual time so timer callbacks do not pile up
            try:
                await self._cdp_session.send("Emulation.setVirtualTimePolicy", {
                    "policy": "pause"
                })
                virtual_time_frozen = True
                self._virtual_time_enabled = True
            except Exception as e:
                # Not supported by some Chrome versions; carry on regardless.
                logger.warning(f"VirtualTimePolicy not supported: {e}")

            self._time_paused = True
            logger.info(f"Page time paused on {self.display}")

            return {
                "success": True,
                "paused": paused,
                "virtual_time_frozen": virtual_time_frozen,
                "error": None
            }

        except Exception as e:
            error = str(e)
            logger.error(f"Failed to pause time: {e}")
            # On Debugger.pause failure leave _time_paused untouched so the flag
            # stays consistent with the browser's real state.
            return {
                "success": False,
                "paused": paused,
                "virtual_time_frozen": virtual_time_frozen,
                "error": error
            }

        # Only client-side time freezes; server time keeps running, so long-lived
        # connections may drop on heartbeat timeout and in-flight requests still
        # fire, queueing their callbacks on resume. Front-end-only scenarios only.

    async def resume_time(self) -> dict:
        """
        Resume page time.

        Order matters: restore virtual time first, then resume JS execution, so
        that time APIs already behave normally once JS starts running again.

        Returns:
            dict: {"success": bool, "resumed": bool, "error": Optional[str]}
        """
        if not self._cdp_session:
            return {
                "success": False,
                "resumed": False,
                "error": "CDP session not available"
            }

        if not self._time_paused:
            return {
                "success": True,
                "resumed": False,
                "error": "Page is not paused"
            }

        error = None

        try:
            # 1. Restore virtual time first so time APIs work again
            if self._virtual_time_enabled:
                try:
                    await self._cdp_session.send("Emulation.setVirtualTimePolicy", {
                        "policy": "advance",
                        "budget": 0  # do not skip ahead; continue from the current point
                    })
                except Exception as e:
                    logger.warning(f"Failed to resume virtual time: {e}")

            # 2. Then resume JS execution
            try:
                await self._cdp_session.send("Debugger.resume")
            except Exception as e:
                # A failure here means the debugger was not actually paused (e.g.
                # fast_forward_time already let JS run via VirtualTimePolicy); we
                # still sync the flag below to keep pause/resume logic coherent.
                logger.warning(f"Debugger.resume failed (likely not paused): {e}")

            # Mark as not paused either way: if resume failed, it was not paused.
            self._time_paused = False
            logger.info(f"Page time resumed on {self.display}")

            return {
                "success": True,
                "resumed": True,
                "error": None
            }

        except Exception as e:
            error = str(e)
            logger.error(f"Failed to resume time: {e}")
            # Reset the flag even on failure to avoid drifting from reality.
            self._time_paused = False
            return {
                "success": False,
                "resumed": False,
                "error": error
            }

    async def fast_forward_time(self, milliseconds: int, step: Optional[int] = None) -> dict:
        """
        Fast forward time.

        This does not "skip" time: it rapidly runs everything that should have
        happened in that window -- due setTimeout/setInterval callbacks,
        requestAnimationFrame callbacks, and CSS animations up to that point.

        Args:
            milliseconds: Number of milliseconds to advance
            step: Step size in ms for stepwise advancing (None = advance in one go).
                  Stepwise advancing allows state checks between steps.

        Returns:
            dict: {
                "success": bool,
                "advanced_ms": int,
                "steps_executed": int,
                "error": Optional[str]
            }
        """
        if not self._cdp_session:
            return {
                "success": False,
                "advanced_ms": 0,
                "steps_executed": 0,
                "error": "CDP session not available"
            }

        if milliseconds <= 0:
            return {
                "success": False,
                "advanced_ms": 0,
                "steps_executed": 0,
                "error": "milliseconds must be positive"
            }

        # VirtualTimePolicy advance only drives virtual time; it does not undo a
        # Debugger.pause, so an explicit Debugger.resume is needed below.

        advanced_ms = 0
        steps_executed = 0

        try:
            if step is None or step >= milliseconds:
                # Advance in one go
                await self._cdp_session.send("Emulation.setVirtualTimePolicy", {
                    "policy": "advance",
                    "budget": milliseconds
                })
                advanced_ms = milliseconds
                steps_executed = 1
            else:
                # Advance step by step
                remaining = milliseconds
                while remaining > 0:
                    advance = min(remaining, step)
                    await self._cdp_session.send("Emulation.setVirtualTimePolicy", {
                        "policy": "advance",
                        "budget": advance
                    })
                    advanced_ms += advance
                    remaining -= advance
                    steps_executed += 1

            # After advancing, the virtual time policy reverts to normal mode
            self._virtual_time_enabled = False

            # advance does not resume the debugger: without an explicit
            # Debugger.resume, JS stays frozen, pause/resume nesting gets
            # unbalanced, and every JS-dependent operation times out.
            if self._time_paused:
                try:
                    await self._cdp_session.send("Debugger.resume")
                except Exception as e:
                    logger.warning(f"Debugger.resume after fast_forward failed (may already be resumed): {e}")

            self._time_paused = False

            logger.info(
                f"Fast forwarded {advanced_ms}ms in {steps_executed} step(s) on {self.display}"
            )

            return {
                "success": True,
                "advanced_ms": advanced_ms,
                "steps_executed": steps_executed,
                "error": None
            }

        except Exception as e:
            error = str(e)
            logger.error(f"Failed to fast forward time: {e}")
            return {
                "success": False,
                "advanced_ms": advanced_ms,
                "steps_executed": steps_executed,
                "error": error
            }

    def get_time_status(self) -> dict:
        """
        Return the time control state.

        Returns:
            dict: {"paused": bool, "virtual_time_enabled": bool}
        """
        return {
            "paused": self._time_paused,
            "virtual_time_enabled": self._virtual_time_enabled
        }
