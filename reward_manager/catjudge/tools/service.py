"""
CatJudge Tool Service -- Agent-facing tool layer.

Wraps catjudge_client APIs into a CatJudgeService class that internally manages
all non-functional state (server_url, timeout, session_id, task_name, etc.),
so that each tool method only exposes parameters the agent needs to decide on.

Usage:
    service = CatJudgeService()
    service.setup(task_name="my_task", html_file="game.html")

    service.playwright_click(selector="#btn")
    service.playwright_fill(selector="#name", value="hello")
    tree = service.a11y_tree()

    service.teardown()
"""

import json
from typing import Optional

from ..env import client


class CatJudgeService:
    """Agent-facing service that hides session / server plumbing.

    All tool methods only accept *functional* parameters -- the ones an agent
    must reason about (coordinates, selectors, text, etc.).  Infrastructure
    concerns (server_url, timeout, session_id) are managed internally.
    """

    def __init__(
        self,
        server_url: str = client.DEFAULT_SERVER_URL,
        timeout: int = client.DEFAULT_TIMEOUT,
        setup_timeout: int = client.DEFAULT_SETUP_TIMEOUT,
        use_scripts: bool = False,
    ):
        self.server_url = server_url
        self.timeout = timeout
        self.setup_timeout = setup_timeout
        self.session_id: Optional[str] = None
        self.task_name: Optional[str] = None
        self.use_scripts = use_scripts

        # ------------------------------------------------------------------
        # Lifecycle
        # ------------------------------------------------------------------

    def setup(
        self,
        task_name: str,
        html_file: Optional[str] = None,
        session_id: Optional[str] = None,
        enable_video: bool = False,
        video_framerate: int = 30,
        wait_time: float = 2.0,
        proxy_server: Optional[str] = None,
        project_url: Optional[str] = None,
        project_path: Optional[str] = None,
        set_up_commands: Optional[list[str]] = None,
        tear_down_commands: Optional[list[str]] = None,
    ) -> dict:
        """Create a session, open the browser, and be ready for tool calls.

        At least one of ``project_url`` and ``html_file`` must be given.

        Args:
            html_file: HTML file name or path. Optional when project_url is set.
            project_url: URL for the browser to open; takes precedence over
                html_file. Passed through to server-side browser_open.
            project_path: Absolute project directory, used as cwd for the
                set_up / tear_down commands. Passed through to browser_open and
                also stashed for teardown.
            set_up_commands: Startup commands the server runs in the display
                environment before opening the browser. Passed through to
                browser_open.
            tear_down_commands: Shutdown commands the server runs on close.
                Stashed on the service instance and passed to session_close by
                teardown().

        Returns the browser_open response dict.
        """
        self.task_name = task_name
        self._tear_down_commands = tear_down_commands
        self._project_path = project_path
        # Under high concurrency the server event loop can queue, so
        # session_create also uses setup_timeout.
        result = client.session_create(
            task_name=task_name,
            session_id=session_id,
            enable_video=enable_video,
            video_framerate=video_framerate,
            server_url=self.server_url,
            timeout=self.setup_timeout,
        )
        self.session_id = result["session_id"]
        # browser_open runs set_up_commands plus a health check, so it can take
        # far longer than an ordinary request.
        open_timeout = self.setup_timeout if set_up_commands else self.timeout
        try:
            result = client.browser_open(
                session_id=self.session_id,
                html_file=html_file,
                wait_time=wait_time,
                proxy_server=proxy_server,
                project_url=project_url,
                project_path=project_path,
                set_up_commands=set_up_commands,
                server_url=self.server_url,
                timeout=open_timeout,
            )
            # browser_open can return HTTP 200 with success=False, meaning the
            # browser never started. Without this check, later screenshots and
            # actions fail with "Browser not running".
            if not result.get("success"):
                error_msg = result.get("error") or result.get("message") or "unknown error"
                raise RuntimeError(f"browser_open returned success=False: {error_msg}")
            return result
        except Exception:
            # Drop the session we just created, or a retry gets 400
            # "already exists" from session_create.
            try:
                client.session_close(
                    session_id=self.session_id,
                    server_url=self.server_url,
                    timeout=self.timeout,
                )
            except Exception:
                pass
            self.session_id = None
            raise

    def teardown(self) -> dict:
        """Close the session (browser + recording + virtual display).

        Any ``tear_down_commands`` given to setup() are run server-side after the
        browser closes but before the display is released. ``project_path`` is
        passed through so those commands run in the right directory.
        """
        if self.session_id is None:
            return {"success": False, "message": "No active session"}
            # session_close can also be slow when it carries tear_down_commands.
        td_cmds = getattr(self, '_tear_down_commands', None)
        close_timeout = self.setup_timeout if td_cmds else self.timeout
        result = client.session_close(
            session_id=self.session_id,
            tear_down_commands=td_cmds,
            project_path=getattr(self, '_project_path', None),
            server_url=self.server_url,
            timeout=close_timeout,
        )
        self.session_id = None
        self.task_name = None
        self._tear_down_commands = None
        self._project_path = None
        return result

    @property
    def _sid(self) -> str:
        """Return session_id or raise if not set up."""
        if self.session_id is None:
            raise RuntimeError("CatJudgeService not set up. Call setup() first.")
        return self.session_id

        # ------------------------------------------------------------------
        # Script-mode helpers (used when use_scripts=True)
        # ------------------------------------------------------------------

    def _pyautogui_script(self, script: str) -> dict:
        """Execute a pyautogui script via the unified /pyautogui/execute endpoint."""
        return client.pyautogui_execute(
            session_id=self._sid, script=script,
            server_url=self.server_url, timeout=self.timeout,
        )

    def _playwright_script(self, script: str) -> dict:
        """Execute a playwright script via the unified /playwright/execute endpoint."""
        return client.playwright_execute(
            session_id=self._sid, script=script,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # PyAutoGUI operations
        # ==================================================================

    def pyautogui_screenshot(
        self, path: Optional[str] = None, region: Optional[tuple] = None,
    ) -> dict:
        """Take a screenshot via PyAutoGUI."""
        return client.pyautogui_screenshot(
            session_id=self._sid, path=path, region=region,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_execute(self, script: str, script_timeout: int = 60) -> dict:
        """Execute a PyAutoGUI script."""
        return client.pyautogui_execute(
            session_id=self._sid, script=script, script_timeout=script_timeout,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_locate(
        self,
        image_path: str,
        confidence: float = 0.9,
        grayscale: bool = False,
        region: Optional[tuple] = None,
    ) -> dict:
        """Locate an image on screen."""
        return client.pyautogui_locate(
            session_id=self._sid, image_path=image_path,
            confidence=confidence, grayscale=grayscale, region=region,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_locate_all(
        self,
        image_path: str,
        confidence: float = 0.9,
        grayscale: bool = False,
        region: Optional[tuple] = None,
    ) -> dict:
        """Locate all occurrences of an image on screen."""
        return client.pyautogui_locate_all(
            session_id=self._sid, image_path=image_path,
            confidence=confidence, grayscale=grayscale, region=region,
            server_url=self.server_url, timeout=self.timeout,
        )

    def recording_control(self, action: str, custom_path: Optional[str] = None) -> dict:
        """Start or stop screen recording ('start' / 'stop')."""
        return client.recording_control(
            session_id=self._sid, action=action,
            custom_path=custom_path,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # PyAutoGUI -- atomic mouse operations
        # ==================================================================

    def pyautogui_click(
        self, x: int, y: int, clicks: int = 1, button: str = "left",
    ) -> dict:
        """Click at coordinates via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.click(x={x}, y={y}, clicks={clicks}, button={button!r})"
            )
        return client.pyautogui_click(
            session_id=self._sid, x=x, y=y, clicks=clicks, button=button,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_double_click(self, x: int, y: int) -> dict:
        """Double click at coordinates via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.click(x={x}, y={y}, clicks=2, button='left')"
            )
        return client.pyautogui_double_click(
            session_id=self._sid, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_right_click(self, x: int, y: int) -> dict:
        """Right click at coordinates via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.click(x={x}, y={y}, clicks=1, button='right')"
            )
        return client.pyautogui_right_click(
            session_id=self._sid, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_move_to(self, x: int, y: int, duration: float = 0.0) -> dict:
        """Move mouse cursor to coordinates via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.moveTo(x={x}, y={y}, duration={duration})"
            )
        return client.pyautogui_move_to(
            session_id=self._sid, x=x, y=y, duration=duration,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_drag_to(
        self, x: int, y: int, duration: float = 0.5, button: str = "left",
    ) -> dict:
        """Drag mouse to target coordinates via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.dragTo(x={x}, y={y}, duration={duration}, button={button!r})"
            )
        return client.pyautogui_drag_to(
            session_id=self._sid, x=x, y=y, duration=duration, button=button,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_drag(
        self, x_offset: int, y_offset: int, duration: float = 0.5, button: str = "left",
    ) -> dict:
        """Relative drag by offset via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.drag(xOffset={x_offset}, yOffset={y_offset}, duration={duration}, button={button!r})"
            )
        return client.pyautogui_drag(
            session_id=self._sid, x_offset=x_offset, y_offset=y_offset,
            duration=duration, button=button,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_scroll(
        self, clicks: int, x: Optional[int] = None, y: Optional[int] = None,
    ) -> dict:
        """Scroll mouse wheel (positive=up, negative=down) via PyAutoGUI."""
        if self.use_scripts:
            parts = [f"import pyautogui; pyautogui.scroll({clicks}"]
            if x is not None:
                parts.append(f", x={x}")
            if y is not None:
                parts.append(f", y={y}")
            parts.append(")")
            return self._pyautogui_script("".join(parts))
        return client.pyautogui_scroll(
            session_id=self._sid, clicks=clicks, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # PyAutoGUI -- atomic keyboard operations
        # ==================================================================

    def pyautogui_type_text(self, text: str, interval: float = 0.0) -> dict:
        """Type text character by character via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.typewrite({text!r}, interval={interval})"
            )
        return client.pyautogui_type_text(
            session_id=self._sid, text=text, interval=interval,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_press(self, key: str, presses: int = 1) -> dict:
        """Press a key via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.press({key!r}, presses={presses})"
            )
        return client.pyautogui_press(
            session_id=self._sid, key=key, presses=presses,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_hotkey(self, keys: list) -> dict:
        """Press a key combination via PyAutoGUI (e.g. ["ctrl", "c"])."""
        if self.use_scripts:
            args = ", ".join(repr(k) for k in keys)
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.hotkey({args})"
            )
        return client.pyautogui_hotkey(
            session_id=self._sid, keys=keys,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_key_down(self, key: str) -> dict:
        """Hold down a key via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.keyDown({key!r})"
            )
        return client.pyautogui_key_down(
            session_id=self._sid, key=key,
            server_url=self.server_url, timeout=self.timeout,
        )

    def pyautogui_key_up(self, key: str) -> dict:
        """Release a key via PyAutoGUI."""
        if self.use_scripts:
            return self._pyautogui_script(
                f"import pyautogui; pyautogui.keyUp({key!r})"
            )
        return client.pyautogui_key_up(
            session_id=self._sid, key=key,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # Playwright -- script execution
        # ==================================================================

    def playwright_execute(self, script: str, script_timeout: int = 60) -> dict:
        """Execute an async Playwright Python script."""
        return client.playwright_execute(
            session_id=self._sid, script=script, script_timeout=script_timeout,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_execute_js(self, script: str, script_timeout: int = 30) -> dict:
        """Execute a Playwright JavaScript script via Node.js sidecar."""
        return client.playwright_execute_js(
            session_id=self._sid, script=script, script_timeout=script_timeout,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # Canvas -- state inspection tools
        # ==================================================================

        # The JS payload injected by inject_canvas_hooks / read_canvas_state.
        # Kept as a class-level constant so both methods share the same script
        # and it is easy to maintain in one place.
    _CANVAS_HOOK_JS = r"""
(function () {
    if (window.__TEST_HOOKS) return false;          // already injected

    window.__TEST_HOOKS = {
        canvasTexts: [],
        drawImageCalls: [],
        _version: 1
    };

    var proto = CanvasRenderingContext2D.prototype;

    // --- fillText / strokeText interception ---
    var origFillText = proto.fillText;
    proto.fillText = function (text, x, y) {
        window.__TEST_HOOKS.canvasTexts.push({
            text: String(text), x: Math.round(x), y: Math.round(y),
            method: 'fillText', ts: Date.now()
        });
        if (window.__TEST_HOOKS.canvasTexts.length > 500)
            window.__TEST_HOOKS.canvasTexts =
                window.__TEST_HOOKS.canvasTexts.slice(-200);
        return origFillText.apply(this, arguments);
    };

    var origStrokeText = proto.strokeText;
    proto.strokeText = function (text, x, y) {
        window.__TEST_HOOKS.canvasTexts.push({
            text: String(text), x: Math.round(x), y: Math.round(y),
            method: 'strokeText', ts: Date.now()
        });
        if (window.__TEST_HOOKS.canvasTexts.length > 500)
            window.__TEST_HOOKS.canvasTexts =
                window.__TEST_HOOKS.canvasTexts.slice(-200);
        return origStrokeText.apply(this, arguments);
    };

    // --- drawImage interception (lightweight: only record src & coords) ---
    var origDrawImage = proto.drawImage;
    proto.drawImage = function (img) {
        var entry = { ts: Date.now() };
        if (img && img.src) entry.src = img.src.slice(-80);
        if (arguments.length >= 5) {
            entry.dx = Math.round(arguments[1]);
            entry.dy = Math.round(arguments[2]);
            entry.dw = Math.round(arguments[3]);
            entry.dh = Math.round(arguments[4]);
        } else if (arguments.length >= 3) {
            entry.dx = Math.round(arguments[1]);
            entry.dy = Math.round(arguments[2]);
        }
        window.__TEST_HOOKS.drawImageCalls.push(entry);
        if (window.__TEST_HOOKS.drawImageCalls.length > 300)
            window.__TEST_HOOKS.drawImageCalls =
                window.__TEST_HOOKS.drawImageCalls.slice(-150);
        return origDrawImage.apply(this, arguments);
    };

    return true;                                    // freshly injected
})()
"""

    def inject_canvas_hooks(self) -> dict:
        """Inject Canvas rendering interception hooks into the current page.

        Patches CanvasRenderingContext2D.prototype so that subsequent
        fillText, strokeText and drawImage calls are recorded into
        ``window.__TEST_HOOKS``.  The injection is idempotent -- calling
        it multiple times (or after a page reload) is safe.

        Returns
        -------
        dict
            ``js_execute`` response with ``result`` being ``true`` (freshly
            injected) or ``false`` (already present).
        """
        return self.js_execute(script=self._CANVAS_HOOK_JS)

    def read_canvas_state(
        self,
        capture_pixels: bool = False,
        pixel_region: Optional[dict] = None,
    ) -> dict:
        """One-shot Canvas state reader.

        1. Ensures hooks are injected (idempotent).
        2. Waits one animation frame so freshly-injected hooks can capture
           at least one render pass.
        3. Collects:
           - ``canvasTexts``  - intercepted fillText / strokeText calls
           - ``drawImageCalls`` - intercepted drawImage calls
           - ``globalState``  - serialisable objects on ``window``
           - ``canvasInfo``   - metadata for every ``<canvas>`` element
           - (optional) ``pixelSamples`` - down-sampled RGBA pixel data

        Parameters
        ----------
        capture_pixels : bool
            When *True*, sample pixel colour data from the first canvas.
        pixel_region : dict, optional
            ``{"x": int, "y": int, "w": int, "h": int}`` in canvas
            coordinates.  Defaults to the top-left 100 x 100 area.
        """
        pixel_region_js = json.dumps(pixel_region) if pixel_region else "null"
        capture_pixels_js = "true" if capture_pixels else "false"

        script = (
            "("
            + self._CANVAS_HOOK_JS.rstrip().rstrip(";")  # inject (idempotent)
            + ");\n"
            + r"""
(async function () {
    var result = {};

    // If hooks were just injected, wait one frame so they can capture data
    if (!window.__TEST_HOOKS._hasRun) {
        window.__TEST_HOOKS._hasRun = true;
        await new Promise(function (resolve) {
            requestAnimationFrame(function () {
                requestAnimationFrame(resolve);  // two frames for safety
            });
        });
    }

    // --- Canvas metadata ---
    var canvases = document.querySelectorAll('canvas');
    result.canvasInfo = Array.from(canvases).map(function (c, i) {
        var ctxType = 'unknown';
        try { if (c.__webglContext || c.getContext('webgl') || c.getContext('webgl2')) ctxType = 'webgl'; } catch(e) {}
        try { if (ctxType === 'unknown' && c.getContext('2d')) ctxType = '2d'; } catch(e) {}
        return {
            index: i, width: c.width, height: c.height,
            id: c.id || null, className: c.className || null,
            contextType: ctxType
        };
    });

    // --- Intercepted Canvas text ---
    result.canvasTexts = (window.__TEST_HOOKS.canvasTexts || []).slice(-100);

    // --- Intercepted drawImage calls ---
    result.drawImageCalls = (window.__TEST_HOOKS.drawImageCalls || []).slice(-50);

    // --- Global state snapshot ---
    var SKIP = new Set([
        'chrome','document','window','self','top','parent','frames',
        'navigator','location','history','screen','performance',
        'localStorage','sessionStorage','indexedDB','caches',
        'cookieStore','crypto','fetch','alert','confirm','prompt',
        '__TEST_HOOKS','__coverage__','__REACT_DEVTOOLS_GLOBAL_HOOK__',
        'webkitRequestAnimationFrame','webkitCancelAnimationFrame'
    ]);
    var globalState = {};
    var keys = Object.keys(window);
    for (var ki = 0; ki < keys.length; ki++) {
        var key = keys[ki];
        if (SKIP.has(key) || key.startsWith('__') || key.startsWith('on')
            || key.startsWith('webkit')) continue;
        try {
            var val = window[key];
            if (val === null || val === undefined) continue;
            var t = typeof val;
            if (t === 'function' || t === 'symbol') continue;
            if (val instanceof HTMLElement || val instanceof Event
                || val instanceof Window || val instanceof Document) continue;
            if (t === 'object') {
                var s = JSON.stringify(val);
                if (s && s.length < 5000) globalState[key] = JSON.parse(s);
                else if (s) globalState[key] = '[Object too large: ' + s.length + ' chars]';
            } else {
                globalState[key] = val;
            }
        } catch(e) {}
    }
    result.globalState = globalState;

    // --- Optional pixel sampling ---
    var capturePixels = """
            + capture_pixels_js
            + r""";
    var pixelRegion = """
            + pixel_region_js
            + r""";

    if (capturePixels && canvases.length > 0) {
        try {
            var canvas = canvases[0];
            var ctx = canvas.getContext('2d');
            var r = pixelRegion || {
                x: 0, y: 0,
                w: Math.min(canvas.width, 100),
                h: Math.min(canvas.height, 100)
            };
            var imageData = ctx.getImageData(r.x, r.y, r.w, r.h);
            var step = Math.max(1, Math.floor(Math.sqrt(r.w * r.h / 200)));
            var samples = [];
            for (var py = 0; py < r.h; py += step) {
                for (var px = 0; px < r.w; px += step) {
                    var idx = (py * r.w + px) * 4;
                    samples.push({
                        x: r.x + px, y: r.y + py,
                        r: imageData.data[idx],
                        g: imageData.data[idx + 1],
                        b: imageData.data[idx + 2],
                        a: imageData.data[idx + 3]
                    });
                }
            }
            result.pixelSamples = samples;
        } catch(e) {
            result.pixelError = e.message;
        }
    }

    return result;
})()
"""
        )
        return self.js_execute(script=script)

        # ==================================================================
        # Playwright -- actions
        # ==================================================================

    def playwright_click(
        self,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        button: str = "left",
        click_count: int = 1,
        delay: float = 0,
    ) -> dict:
        """Click via Playwright (by selector or coordinates)."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.click({selector!r}, button={button!r}, click_count={click_count}, delay={delay})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.click({x}, {y}, button={button!r}, click_count={click_count}, delay={delay})"
                )
        return client.playwright_click(
            session_id=self._sid, selector=selector, x=x, y=y,
            button=button, click_count=click_count, delay=delay,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_dblclick(
        self,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        button: str = "left",
        delay: float = 0,
    ) -> dict:
        """Double-click via Playwright."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.dblclick({selector!r}, button={button!r}, delay={delay})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.dblclick({x}, {y}, button={button!r}, delay={delay})"
                )
        return client.playwright_dblclick(
            session_id=self._sid, selector=selector, x=x, y=y,
            button=button, delay=delay,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_fill(
        self,
        value: str,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> dict:
        """Fill an input field with text."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.fill({selector!r}, {value!r})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.click({x}, {y})\nawait page.keyboard.type({value!r})"
                )
        return client.playwright_fill(
            session_id=self._sid, value=value, selector=selector, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_type(
        self,
        text: str,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        delay: int = 50,
    ) -> dict:
        """Type text character by character."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.type({selector!r}, {text!r}, delay={delay})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.click({x}, {y})\nawait page.keyboard.type({text!r}, delay={delay})"
                )
            else:
                return self._playwright_script(
                    f"await page.keyboard.type({text!r}, delay={delay})"
                )
        return client.playwright_type(
            session_id=self._sid, text=text, selector=selector,
            x=x, y=y, delay=delay,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_select(self, selector: str, value: str) -> dict:
        """Select an option from a <select> element."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.select_option({selector!r}, {value!r})"
            )
        return client.playwright_select(
            session_id=self._sid, selector=selector, value=value,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_check(self, selector: str) -> dict:
        """Check a checkbox."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.check({selector!r})"
            )
        return client.playwright_check(
            session_id=self._sid, selector=selector,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_uncheck(self, selector: str) -> dict:
        """Uncheck a checkbox."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.uncheck({selector!r})"
            )
        return client.playwright_uncheck(
            session_id=self._sid, selector=selector,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_text(self, selector: str) -> dict:
        """Get text content of an element."""
        if self.use_scripts:
            return self._playwright_script(
                f"result_data['text'] = await page.text_content({selector!r})"
            )
        return client.playwright_text(
            session_id=self._sid, selector=selector,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_value(self, selector: str) -> dict:
        """Get the value of an input element."""
        if self.use_scripts:
            return self._playwright_script(
                f"result_data['value'] = await page.input_value({selector!r})"
            )
        return client.playwright_value(
            session_id=self._sid, selector=selector,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_screenshot(
        self, path: Optional[str] = None, full_page: bool = False,
    ) -> dict:
        """Take a screenshot via Playwright."""
        if self.use_scripts:
            if path:
                return self._playwright_script(
                    f"await page.screenshot(path={path!r}, full_page={full_page})"
                )
            else:
                return self._playwright_script(
                    f"import time as _t, os as _os\n"
                    f"_dir = _os.path.join('screenshots')\n"
                    f"_os.makedirs(_dir, exist_ok=True)\n"
                    f"_p = _os.path.join(_dir, f'pw_{{int(_t.time())}}.png')\n"
                    f"await page.screenshot(path=_p, full_page={full_page})\n"
                    f"result_data['path'] = _p"
                )
        return client.playwright_screenshot(
            session_id=self._sid, path=path, full_page=full_page,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_wait(
        self, selector: str, state: str = "visible", wait_timeout: int = 30000,
    ) -> dict:
        """Wait for an element to reach a given state."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.wait_for_selector({selector!r}, state={state!r}, timeout={wait_timeout})"
            )
        return client.playwright_wait(
            session_id=self._sid, selector=selector,
            state=state, wait_timeout=wait_timeout,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_wait_for_timeout(self, milliseconds: int = 1000) -> dict:
        """Wait for a fixed duration (in milliseconds).

        This is a simple sleep implemented via Playwright's
        ``page.wait_for_timeout``, useful for waiting on animations,
        debounced events, or other non-deterministic delays.

        Args:
            milliseconds: Duration to wait, in milliseconds (default 1000).
        """
        return self._playwright_script(
            f"await page.wait_for_timeout({milliseconds})"
        )

    def playwright_hover(
        self,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> dict:
        """Hover over an element or coordinates."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.hover({selector!r})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.move({x}, {y})"
                )
        return client.playwright_hover(
            session_id=self._sid, selector=selector, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_press(
        self,
        key: str,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> dict:
        """Press a keyboard key."""
        if self.use_scripts:
            if selector:
                return self._playwright_script(
                    f"await page.press({selector!r}, {key!r})"
                )
            elif x is not None and y is not None:
                return self._playwright_script(
                    f"await page.mouse.click({x}, {y})\nawait page.keyboard.press({key!r})"
                )
            else:
                return self._playwright_script(
                    f"await page.keyboard.press({key!r})"
                )
        return client.playwright_press(
            session_id=self._sid, key=key, selector=selector, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_drag(
        self,
        from_selector: Optional[str] = None,
        to_selector: Optional[str] = None,
        from_x: Optional[float] = None,
        from_y: Optional[float] = None,
        to_x: Optional[float] = None,
        to_y: Optional[float] = None,
        steps: int = 10,
    ) -> dict:
        """Drag from one element/position to another."""
        if self.use_scripts:
            if from_selector and to_selector:
                return self._playwright_script(
                    f"source = page.locator({from_selector!r})\n"
                    f"target = page.locator({to_selector!r})\n"
                    f"await source.drag_to(target)"
                )
            elif all(v is not None for v in [from_x, from_y, to_x, to_y]):
                return self._playwright_script(
                    f"await page.mouse.move({from_x}, {from_y})\n"
                    f"await page.mouse.down()\n"
                    f"await page.mouse.move({to_x}, {to_y}, steps={steps})\n"
                    f"await page.mouse.up()"
                )
        return client.playwright_drag(
            session_id=self._sid,
            from_selector=from_selector, to_selector=to_selector,
            from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y, steps=steps,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_scroll(
        self,
        delta_x: float = 0,
        delta_y: float = 0,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> dict:
        """Scroll the page."""
        if self.use_scripts:
            lines = []
            if x is not None and y is not None:
                lines.append(f"await page.mouse.move({x}, {y})")
            lines.append(f"await page.mouse.wheel({delta_x}, {delta_y})")
            return self._playwright_script("\n".join(lines))
        return client.playwright_scroll(
            session_id=self._sid, delta_x=delta_x, delta_y=delta_y, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_mouse_down(
        self,
        button: str = "left",
        click_count: int = 1,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> dict:
        """Press mouse button down."""
        if self.use_scripts:
            lines = []
            if x is not None and y is not None:
                lines.append(f"await page.mouse.move({x}, {y})")
            lines.append(f"await page.mouse.down(button={button!r}, click_count={click_count})")
            return self._playwright_script("\n".join(lines))
        return client.playwright_mouse_down(
            session_id=self._sid, button=button, click_count=click_count, x=x, y=y,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_mouse_up(
        self, button: str = "left", click_count: int = 1,
    ) -> dict:
        """Release mouse button."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.mouse.up(button={button!r}, click_count={click_count})"
            )
        return client.playwright_mouse_up(
            session_id=self._sid, button=button, click_count=click_count,
            server_url=self.server_url, timeout=self.timeout,
        )

    def playwright_mouse_move(
        self, x: float, y: float, steps: int = 1,
    ) -> dict:
        """Move mouse to position."""
        if self.use_scripts:
            return self._playwright_script(
                f"await page.mouse.move({x}, {y}, steps={steps})"
            )
        return client.playwright_mouse_move(
            session_id=self._sid, x=x, y=y, steps=steps,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # Accessibility (A11y)
        # ==================================================================

    def a11y_tree(self, current_viewport_only: bool = True) -> dict:
        """Get the raw accessibility tree."""
        return client.a11y_tree(
            session_id=self._sid, current_viewport_only=current_viewport_only,
            server_url=self.server_url, timeout=self.timeout,
        )

    def a11y_parsed(
        self, current_viewport_only: bool = True, clean_tree: bool = True,
    ) -> dict:
        """Get the parsed accessibility tree as a string."""
        return client.a11y_parsed(
            session_id=self._sid,
            current_viewport_only=current_viewport_only, clean_tree=clean_tree,
            server_url=self.server_url, timeout=self.timeout,
        )

    def cdp_execute(self, method: str, params: Optional[dict] = None) -> dict:
        """Execute a raw CDP (Chrome DevTools Protocol) command."""
        return client.cdp_execute(
            session_id=self._sid, method=method, params=params,
            server_url=self.server_url, timeout=self.timeout,
        )

    def js_execute(self, script: str) -> dict:
        """Execute JavaScript in the browser page."""
        return client.js_execute(
            session_id=self._sid, script=script,
            server_url=self.server_url, timeout=self.timeout,
        )

    def a11y_locate(
        self,
        node_id: Optional[str] = None,
        role: Optional[str] = None,
        name: Optional[str] = None,
        text: Optional[str] = None,
        exact_match: bool = False,
        index: int = 0,
        current_viewport_only: bool = True,
    ) -> dict:
        """Locate an element by accessibility attributes."""
        return client.a11y_locate(
            session_id=self._sid,
            node_id=node_id, role=role, name=name, text=text,
            exact_match=exact_match, index=index,
            current_viewport_only=current_viewport_only,
            server_url=self.server_url, timeout=self.timeout,
        )

    def a11y_locate_all(
        self,
        node_id: Optional[str] = None,
        role: Optional[str] = None,
        name: Optional[str] = None,
        text: Optional[str] = None,
        exact_match: bool = False,
        index: int = 0,
        current_viewport_only: bool = True,
    ) -> dict:
        """Locate all matching elements by accessibility attributes."""
        return client.a11y_locate_all(
            session_id=self._sid,
            node_id=node_id, role=role, name=name, text=text,
            exact_match=exact_match, index=index,
            current_viewport_only=current_viewport_only,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # Time control
        # ==================================================================

    def time_pause(self) -> dict:
        """Pause JS execution and virtual time."""
        return client.time_pause(
            session_id=self._sid,
            server_url=self.server_url, timeout=self.timeout,
        )

    def time_resume(self) -> dict:
        """Resume JS execution and virtual time."""
        return client.time_resume(
            session_id=self._sid,
            server_url=self.server_url, timeout=self.timeout,
        )

    def time_fast_forward(
        self, milliseconds: int, step: Optional[int] = None,
    ) -> dict:
        """Fast-forward virtual time by N milliseconds."""
        return client.time_fast_forward(
            session_id=self._sid, milliseconds=milliseconds, step=step,
            server_url=self.server_url, timeout=self.timeout,
        )

    def time_status(self) -> dict:
        """Get time-control status."""
        return client.time_status(
            session_id=self._sid,
            server_url=self.server_url, timeout=self.timeout,
        )

        # ==================================================================
        # Debug log control
        # ==================================================================

    def get_server_debug_log(self) -> dict:
        """Get the server-side debug log switch state."""
        return client.get_server_debug_log(
            server_url=self.server_url, timeout=self.timeout,
        )

    def set_server_debug_log(self, enabled: bool) -> dict:
        """Set the server-side debug log switch (both console and file)."""
        return client.set_server_debug_log(
            enabled=enabled,
            server_url=self.server_url, timeout=self.timeout,
        )

    def set_server_console_log(self, enabled: bool) -> dict:
        """Set only the server-side *console* debug log switch."""
        return client.set_server_console_log(
            enabled=enabled,
            server_url=self.server_url, timeout=self.timeout,
        )

    def set_server_file_log(self, enabled: bool) -> dict:
        """Set only the server-side *file* debug log switch."""
        return client.set_server_file_log(
            enabled=enabled,
            server_url=self.server_url, timeout=self.timeout,
        )

    @staticmethod
    def get_client_debug_log() -> dict:
        """Get the client-side debug log switch state."""
        return client.get_client_debug_log()

    @staticmethod
    def set_client_debug_log(enabled: bool = False) -> dict:
        """Set the client-side debug log switch (both console and file)."""
        return client.set_client_debug_log(enabled=enabled)

    @staticmethod
    def set_client_console_log(enabled: bool = False) -> dict:
        """Set only the client-side *console* debug log switch."""
        return client.set_client_console_log(enabled=enabled)

    @staticmethod
    def set_client_file_log(enabled: bool = False) -> dict:
        """Set only the client-side *file* debug log switch."""
        return client.set_client_file_log(enabled=enabled)

    @staticmethod
    def set_client_log_file(path: Optional[str]) -> dict:
        """Set the client log file path. None disables local logging."""
        return client.set_client_log_file(path=path)