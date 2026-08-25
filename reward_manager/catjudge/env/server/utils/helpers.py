"""
CatJudge Server - Helper Functions

Collection of utility functions.
"""

import asyncio
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from ..config import INJECT_APP_PORT_ENV

logger = logging.getLogger(__name__)


# conda's activate script exports HOST as a GNU toolchain triplet, not a hostname;
# a Node dev server binding to process.env.HOST then dies with getaddrinfo ENOTFOUND.
# This service never reads HOST, so stripping it is safe. HOSTNAME is real; keep it.
_POISON_ENV_VARS = ("HOST",)


def _prepare_child_env() -> dict:
    """Return an env dict for spawned children, minus known-poisonous vars.

    See notes above for why HOST is stripped. Callers may further mutate the
    returned dict (add DISPLAY, CI, PORT, http_proxy, ...).
    """
    env = os.environ.copy()
    for k in _POISON_ENV_VARS:
        env.pop(k, None)
    return env


def resolve_html_url(html_file: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve an HTML file reference to a URL the browser can navigate to.

    HTML_DIR-relative names are no longer accepted. Supported inputs:
    - an existing ``http(s)://`` / ``file://`` URL, passed through as-is
    - an absolute file path, converted to a ``file://`` URI
    Anything else returns (None, error).
    """
    if html_file.startswith(("http://", "https://", "file://")):
        return html_file, None
    if os.path.isabs(html_file):
        p = Path(html_file)
        if p.exists() and p.is_file():
            return p.as_uri(), None
        return None, f"HTML file not found: {html_file}"
    return None, (
        f"html_file must be an absolute path or http(s)/file:// URL "
        f"(legacy HTML_DIR-relative names are no longer supported): {html_file}"
    )


_CWD_SENTINEL = "__CATJUDGE_CWD__"

# Outbound proxy for dependency-install commands; unset means direct connection.
_INSTALL_PROXY = os.environ.get("CATJUDGE_INSTALL_PROXY") or None

# Matches install commands needing the proxy, including inside && compound commands.
_INSTALL_CMD_PATTERN = re.compile(
    r"\b(?:npm\s+(?:install|i|ci)|pnpm\s+(?:install|i|add)|yarn\s+(?:install|add)|npx\s+)"
)

# npm install -g is not concurrency-safe (parallel sessions writing node_modules hit
# ENOTEMPTY), so it is always skipped at runtime; global packages are baked into the
# image. This matches a standalone global install: npm install -g xxx / npm i -g xxx.
_GLOBAL_INSTALL_PATTERN = re.compile(
    r"^\s*npm\s+(?:install|i)\s+-g\s+([\w@/\-\.\s]+)$"
)

# Matches a global-install segment inside an && chain.
_GLOBAL_INSTALL_SEGMENT = re.compile(
    r"npm\s+(?:install|i)\s+-g\s+([\w@/\-\.\s]+)"
)


def _strip_global_install(cmd: str) -> str | None:
    """Always skip ``npm install -g`` commands.

    Global packages (pnpm, pm2, serve, playwright, ...) are preinstalled into
    /usr/local/bin by the Dockerfile. Reinstalling is also unsafe: concurrent
    sessions writing /usr/local/lib/node_modules race and fail with ENOTEMPTY.
    """
    if _GLOBAL_INSTALL_PATTERN.match(cmd):
        return None

    # Compound command: drop the global-install segments, keep the rest.
    if "&&" in cmd and _GLOBAL_INSTALL_SEGMENT.search(cmd):
        parts = [p.strip() for p in cmd.split("&&")]
        filtered = [p for p in parts if not _GLOBAL_INSTALL_PATTERN.match(p)]
        if not filtered:
            return None
        return " && ".join(filtered)

    return cmd


def _is_install_command(cmd: str) -> bool:
    """Return True if the shell command contains a dependency-install step."""
    return bool(_INSTALL_CMD_PATTERN.search(cmd))


# Package-manager auto-correction: rewrite npm to pnpm when the project is pnpm-based
# but set_up_commands says npm. Matches local npm install / npm ci only (excludes -g).
_NPM_LOCAL_INSTALL = re.compile(r"\bnpm\s+(install|i|ci)\b(?!\s+-g)")

# Flags that already opt out of npm's peer-dependency resolver. If the command
# carries one of these, do not add --legacy-peer-deps on top (--force implies it,
# and stacking both is redundant noise in the logs).
_PEER_OPT_OUT = re.compile(r"--legacy-peer-deps\b|--force\b")


def _add_legacy_peer_deps(cmd: str) -> str:
    """Append ``--legacy-peer-deps`` to local npm install commands.

    WHY THIS IS NEEDED
    ------------------
    npm 7+ auto-installs *and validates* optional peer dependencies. A project
    declaring only ``react`` + ``@react-three/fiber`` is dragged into a conflict
    it never asked for:

        @react-three/fiber  declares  peerOptional expo
        expo@57             requires  peer react@"*"

    npm cannot satisfy that graph and aborts the whole install with ERESOLVE,
    even though ``expo`` is a React-Native tool that these pure-Web projects
    (next + three) never load at runtime. The generated code is fine -- one
    observed task scored ``10 passed, 4 errors`` where the 4 errors were purely
    the browser failing to open because node_modules was never populated.

    ``--legacy-peer-deps`` restores npm 6 behaviour: only explicitly declared
    dependencies are installed, peers are neither auto-installed nor validated,
    so ``expo`` never enters the graph and the conflict cannot form. It does not
    change the resolved version of anything the project actually declares.

    Empirical note: tasks that happened to ship a ``package-lock.json`` were
    already immune (npm installs the locked tree without re-solving the peer
    graph), which is what proves this is an environment-side strictness issue
    rather than a bad dependency set from the model under test.

    NOT APPLIED TO PNPM: pnpm does not auto-install peers and rejects the flag.
    """
    if not _NPM_LOCAL_INSTALL.search(cmd) or _PEER_OPT_OUT.search(cmd):
        return cmd
    return _NPM_LOCAL_INSTALL.sub(
        lambda m: f"npm {m.group(1)} --legacy-peer-deps", cmd, count=1
    )


def _fix_package_manager(cmd: str, project_cwd: str | None) -> str:
    """Normalise a local npm install command.

    Two independent corrections, in order:

    1. ``npm`` -> ``pnpm`` when pnpm-lock.yaml is present. npm's arborist cannot
       parse pnpm's symlinked node_modules layout and fails with
       ``Cannot read properties of null (reading 'matches')``.
    2. Otherwise, add ``--legacy-peer-deps`` so npm 7+'s optional-peer
       validation cannot abort the install (see _add_legacy_peer_deps).

    These are mutually exclusive: once rewritten to pnpm the flag is neither
    needed nor accepted.
    """
    if not _NPM_LOCAL_INSTALL.search(cmd):
        return cmd

    if project_cwd is not None:
        pnpm_lock = os.path.join(project_cwd, "pnpm-lock.yaml")
        if os.path.isfile(pnpm_lock):
            # npm install -> pnpm install, npm ci -> pnpm install --frozen-lockfile
            return _NPM_LOCAL_INSTALL.sub(
                lambda m: "pnpm install --frozen-lockfile"
                if m.group(1) == "ci"
                else "pnpm install",
                cmd,
            )

    # Still npm: shield it from the optional-peer resolver. Note this applies
    # even when project_cwd is None -- the ERESOLVE failure does not depend on
    # knowing the project directory.
    return _add_legacy_peer_deps(cmd)


# Dev-server detection deliberately over-matches: a missed detection means a guaranteed
# subprocess.run timeout with the port already bound, so setup retries hit EADDRINUSE
# and all fail. A false positive is cheap - the exit-0 fallback below absorbs it.
_DEV_SERVER_PATTERN = re.compile(
    r"\b(?:"
    # --- Node ecosystem ---
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:dev|start|serve|preview)"
    r"|npx\s+(?:vite|serve|http-server|next|nuxt)"
    r"|next\s+dev|next\s+start"
    r"|vite(?:\s|$)"
    r"|nuxt\s+dev"
    r"|react-scripts\s+start"
    r"|vue-cli-service\s+serve"
    r"|webpack\s+serve"
    r"|http-server"
    r"|node\s+\S+\.(?:js|mjs|cjs|ts)"
    r"|(?:tsx|ts-node)\s+\S+"
    # --- Python ecosystem ---
    # `python app.py` / `python3 run.py` / `python src/main.py` /
    # `python manage.py runserver` - the main historical source of missed detections.
    r"|python3?\s+(?:-u\s+)?\S+\.py"
    r"|python3?\s+-m\s+(?:http\.server|flask|uvicorn|gunicorn|hypercorn|waitress)"
    r"|flask\s+run"
    r"|(?:uvicorn|gunicorn|hypercorn|waitress-serve|daphne)\s"
    r"|streamlit\s+run"
    # --- .NET / other ---
    # `dotnet run` is long-running (ASP.NET Core Kestrel); restore/build/publish exit
    # on their own and must stay excluded or they get wrongly backgrounded.
    r"|dotnet\s+(?:run|watch)"
    r"|php\s+-S"
    r"|ruby\s+\S+\.rb"
    r"|(?:deno\s+(?:run|task)|go\s+run)\s"
    r"|caddy\s+run"
    r"|serve\s"
    r")"
)

# Grace period after backgrounding used to decide whether the process died at once.
# Exit code 0 means it was not a long-running server (false positive) - treat as a
# normal successful command; any other code means startup genuinely failed.
_DEV_SERVER_EXIT0_GRACE = 1.5


def _is_dev_server_command(cmd: str) -> bool:
    """Return True if the command is a long-running dev server (never self-exits)."""
    return bool(_DEV_SERVER_PATTERN.search(cmd))


def read_background_output(proc: subprocess.Popen, limit: int = 2000) -> str:
    """Read back a background process's merged output file written by
    ``start_background_command``.

    Exit codes carry almost no diagnostic value when a dev server fails to start
    (uvicorn and vite both crash with 1 or 3); the real cause is in the traceback.
    Hence output goes to a file rather than DEVNULL.

    Returns:
        The tail of the output (at most ``limit`` chars), or "" if unavailable.
    """
    path = getattr(proc, "_cj_output_path", None)
    if not path:
        return ""
    try:
        with open(path, "r", errors="replace") as fh:
            data = fh.read()
    except OSError:
        return ""
    data = data.strip()
    if len(data) > limit:
        data = "...(truncated)...\n" + data[-limit:]
    return data


def start_background_command(
    command: str,
    display: str,
    cwd: Optional[str] = None,
    app_port: Optional[int] = None,
) -> subprocess.Popen:
    """Start a long-running command in its own process group and return the Popen.

    ``os.setsid`` makes the child a group leader so teardown can killpg the whole
    group. stdout/stderr are merged into a temp file instead of DEVNULL: this avoids
    PIPE-buffer deadlock and keeps the startup traceback. The path is stored on
    ``proc._cj_output_path``; read it via ``read_background_output()``.

    The env drops conda's leaked ``HOST`` (see ``_prepare_child_env``) so Node dev
    servers do not try to bind a GNU triplet as a hostname and crash instantly.
    """
    env = _prepare_child_env()
    env["DISPLAY"] = display
    env["CI"] = "true"
    if app_port is not None and INJECT_APP_PORT_ENV:
        env["PORT"] = str(app_port)

    # File instead of DEVNULL so a crash leaves a readable traceback. delete=False:
    # cleanup is left to the container lifecycle (each evaluation is a throwaway one).
    log_fh = tempfile.NamedTemporaryFile(
        mode="w", prefix="cj_devserver_", suffix=".log", delete=False,
    )
    proc = subprocess.Popen(
        command,
        shell=True,
        env=env,
        cwd=cwd,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,
    )
    proc._cj_output_path = log_fh.name  # type: ignore[attr-defined]
    log_fh.close()
    logger.info("start_background_command: pid=%d cmd=%r cwd=%s display=%s log=%s",
                proc.pid, command, cwd, display, proc._cj_output_path)
    return proc


def kill_background_process(proc: subprocess.Popen) -> None:
    """Terminate a background process and its whole group: SIGTERM, then SIGKILL."""
    if proc.poll() is not None:
        return  # already exited
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        proc.wait(timeout=5)
        logger.info("kill_background_process: pid=%d terminated gracefully", proc.pid)
    except ProcessLookupError:
        pass  # process already gone
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            logger.warning("kill_background_process: pid=%d force killed", proc.pid)
        except ProcessLookupError:
            pass
    except Exception as e:
        logger.warning("kill_background_process: pid=%d error: %s", proc.pid, e)


def port_from_url(url: Optional[str]) -> Optional[int]:
    """Parse the port from a URL, defaulting by scheme: http=80, https=443."""
    if not url:
        return None
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.port:
            return parsed.port
        if parsed.scheme == "http":
            return 80
        if parsed.scheme == "https":
            return 443
    except Exception:
        pass
    return None


def pids_listening_on(port: int) -> set[int]:
    """Find PIDs listening on ``port`` in pure Python - no fuser / lsof / ss.

    Needed because the image may lack both ``fuser`` (psmisc) and ``lsof``; a past bug
    had both cleanup paths silently no-op on command-not-found, so ports were never
    freed. Reading ``/proc`` removes that external dependency:

    1. In ``/proc/net/tcp`` and ``tcp6``, take the inode of rows with st==0A (LISTEN)
       whose local port matches.
    2. Scan ``/proc/<pid>/fd/*`` symlinks; a hit on ``socket:[inode]`` gives the pid.
    """
    target_inodes: set[str] = set()
    for proc_file in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc_file) as fh:
                next(fh, None)  # skip header row
                for line in fh:
                    cols = line.split()
                    if len(cols) < 10:
                        continue
                    local, state, inode = cols[1], cols[3], cols[9]
                    if state != "0A":  # 0A = TCP_LISTEN
                        continue
                    try:
                        if int(local.rsplit(":", 1)[1], 16) == port:
                            target_inodes.add(inode)
                    except (ValueError, IndexError):
                        continue
        except OSError:
            continue

    if not target_inodes:
        return set()

    pids: set[int] = set()
    wanted = {f"socket:[{i}]" for i in target_inodes}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    if os.readlink(f"{fd_dir}/{fd}") in wanted:
                        pids.add(int(entry))
                        break
                except OSError:
                    continue
        except OSError:
            continue  # process exited, or no permission
    return pids


def free_port(port: int, wait_seconds: float = 3.0) -> bool:
    """Force-kill everything holding ``port``, then poll until the port is free.

    Same idea as ``Session.ensure_port_free`` but session-independent, so it can clean
    up server processes leaked by upstream stages (coding agent / doc-gen agent) that
    belong to no session.

    Cleanup paths, most to least reliable:
    1. Locate PIDs via ``/proc`` and ``os.kill`` (no external command needed).
    2. ``fuser -k`` (only if psmisc is installed).
    3. Poll between rounds so TIME_WAIT is not mistaken for an occupied port.

    Returns:
        True if the port is free (or already was); False if still held after timeout.
    """
    import socket as _socket

    def _is_free() -> bool:
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.settimeout(0.05)
            return s.connect_ex(("127.0.0.1", port)) != 0

    if _is_free():
        return True

    def _wait(seconds: float, how: str) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if _is_free():
                logger.info("free_port: port %d freed (via %s)", port, how)
                return True
            time.sleep(0.1)
        return False

    # Path 1: locate PIDs via /proc, then os.kill single PIDs only - never killpg: a
    # `nohup ... & disown` child shares the parent shell's process group, so killpg
    # would kill the evaluation harness itself. Grandchildren: rescanned below.
    my_pid = os.getpid()
    my_pgid = os.getpgid(0)
    for sig, name in ((signal.SIGTERM, "SIGTERM"), (signal.SIGKILL, "SIGKILL")):
        pids = pids_listening_on(port)
        if not pids:
            break
        for pid in pids:
            if pid == my_pid:
                logger.warning(
                    "free_port: port %d is held by THIS process (pid=%d) — refusing to kill self",
                    port, pid,
                )
                continue
            try:
                # If the target is our own process group leader it is an ancestor
                # shell, not a leaked dev server - skip rather than commit suicide.
                if pid == my_pgid:
                    logger.warning(
                        "free_port: pid=%d is this process group's leader — skipping to avoid self-kill",
                        pid,
                    )
                    continue
                os.kill(pid, sig)
                logger.info("free_port: kill(%d, %s) for port %d", pid, name, port)
            except ProcessLookupError:
                pass
            except PermissionError as e:
                logger.warning("free_port: no permission to kill pid=%d: %s", pid, e)
            except Exception as e:
                logger.warning("free_port: kill pid=%d failed: %s", pid, e)
        if _wait(wait_seconds / 2, f"/proc+{name}"):
            return True

    # ---- Path 2: fuser fallback (only works if psmisc is installed) ----
    if _is_free():
        return True
    for sig_flag in ("-TERM", "-KILL"):
        try:
            r = subprocess.run(
                f"fuser -k {sig_flag} {port}/tcp",
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            # 127 = fuser missing. Log it explicitly instead of silently no-op'ing.
            if r.returncode == 127:
                logger.warning(
                    "free_port: `fuser` not installed (psmisc missing) — "
                    "relying on /proc-based kill only",
                )
                break
        except Exception as e:
            logger.debug("free_port: fuser -k %s %d/tcp: %s", sig_flag, port, e)
        if _wait(wait_seconds / 2, f"fuser {sig_flag}"):
            return True

    still = pids_listening_on(port)
    logger.warning(
        "free_port: port %d still occupied after %.1fs (listening pids=%s)",
        port, wait_seconds, sorted(still) or "unknown",
    )
    return False


def _run_in_process_group(
    command: str,
    env: dict,
    cwd: Optional[str],
    timeout: int,
) -> subprocess.CompletedProcess:
    """Run one command synchronously, killing the *entire process group* on timeout.

    Equivalent to ``subprocess.run(shell=True, capture_output=True, timeout=...)`` minus
    its process leak: on timeout that only kills the direct child (``sh -c``), leaving
    the forked grandchild (the web server actually holding the port) alive, so setup
    retries hit ``[Errno 98] Address already in use``.

    ``os.setsid`` makes the child a group leader; on timeout the group gets SIGTERM,
    a grace period, then SIGKILL, guaranteeing the port is released.

    Raises:
        subprocess.TimeoutExpired: on timeout, re-raised after group cleanup.
    """
    proc = subprocess.Popen(
        command,
        shell=True,
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=os.setsid,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Clean up the group before re-raising so the port is always released.
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.error(
                        "_run_in_process_group: pgid=%d survived SIGKILL", pgid,
                    )
            logger.warning(
                "_run_in_process_group: timeout after %ss, killed process group %d: %r",
                timeout, pgid, command,
            )
        except ProcessLookupError:
            pass
        except Exception as e:  # noqa: BLE001 - best-effort cleanup must not mask timeout
            logger.warning("_run_in_process_group: cleanup error: %s", e)
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def run_commands_in_display(
    commands: list[str],
    display: str,
    cwd: Optional[str] = None,
    timeout: int = 120,
    app_port: Optional[int] = None,
    project_url: Optional[str] = None,
) -> tuple[bool, str, Optional[subprocess.Popen]]:
    """Run shell commands in order under a given DISPLAY.

    Each command runs in its own subprocess with ``DISPLAY`` injected so GUI apps land
    on the right virtual screen.

    Working-directory changes (``cd``) propagate across commands: after each success a
    sentinel line reveals the child's cwd, which becomes the next command's ``cwd``.

    Install commands (npm/pnpm install, ...) get HTTP/HTTPS proxy vars set just for
    their own execution, so downloads reach the internet without affecting later local
    steps such as starting pm2.

    If the last command looks like a dev server (e.g. ``npm run dev``) and
    ``project_url`` is set, it is started via ``Popen`` in the background instead of
    being waited on; readiness is confirmed by the subsequent health check.

    Args:
        commands: Shell commands to execute, in order.
        display: Xvfb screen identifier (e.g. ``:100``).
        cwd: Working directory; ``None`` means the current directory.
        timeout: Per-command timeout in seconds.
        app_port: Optional app port; injected as the ``PORT`` env var when set.
        project_url: Project URL; enables dev-server auto-detection when set.

    Returns:
        ``(success, detail, bg_process)``. ``success=True`` with a summary ``detail``
        if every command succeeded, otherwise ``False`` with failure details.
        ``bg_process`` is the backgrounded dev server process, else ``None``.
    """
    env = _prepare_child_env()
    env["DISPLAY"] = display
    # CI=true makes pnpm skip its "remove modules directory" TTY confirmation
    env["CI"] = "true"
    if app_port is not None and INJECT_APP_PORT_ENV:
        env["PORT"] = str(app_port)

    bg_process: Optional[subprocess.Popen] = None
    last_idx = len(commands) - 1

    for idx, cmd in enumerate(commands):
        # Skip npm install -g: the packages are preinstalled, and it is not
        # concurrency-safe when several sessions write the global directory at once.
        original_cmd = cmd
        cmd = _strip_global_install(cmd)
        if cmd is None:
            logger.info("run_commands_in_display [%d/%d] SKIP (already installed): %r",
                         idx + 1, len(commands), original_cmd)
            continue
        if cmd != original_cmd:
            logger.info("run_commands_in_display [%d/%d] stripped installed packages: %r -> %r",
                         idx + 1, len(commands), original_cmd, cmd)

        # Auto-correct npm install to pnpm for pnpm-based projects
        before_fix = cmd
        cmd = _fix_package_manager(cmd, cwd)
        if cmd != before_fix:
            logger.info("run_commands_in_display [%d/%d] pkg manager fix: %r -> %r",
                         idx + 1, len(commands), before_fix, cmd)

        # ----- Dev-server auto-detection -----
        # Last command + project_url present + matches the dev-server pattern:
        # launch with Popen in the background instead of waiting for it to exit.
        is_last_cmd = (idx == last_idx)
        if is_last_cmd and project_url and _is_dev_server_command(cmd):
            logger.info(
                "run_commands_in_display [%d/%d] detected dev server cmd, "
                "launching in background: %r cwd=%s",
                idx + 1, len(commands), cmd, cwd,
            )
            try:
                bg_process = start_background_command(
                    command=cmd, display=display, cwd=cwd, app_port=app_port,
                )
                # Brief wait to confirm the process did not crash immediately
                import time
                time.sleep(_DEV_SERVER_EXIT0_GRACE)
                if bg_process.poll() is not None:
                    rc = bg_process.returncode
                    if rc == 0:
                        # Exit 0: the command really does terminate on its own (pattern
                        # false positive, e.g. `python build.py`, `node scripts/gen.js`).
                        # Treat it as a normal successful command, not a dev server.
                        logger.info(
                            "run_commands_in_display [%d/%d] cmd exited 0 within %.1fs — "
                            "not a dev server after all, treating as a normal command: %r",
                            idx + 1, len(commands), _DEV_SERVER_EXIT0_GRACE, cmd,
                        )
                        bg_process = None
                        return True, (
                            f"All {len(commands)} command(s) executed successfully "
                            f"(last cmd exited 0)"
                        ), None
                    # Include the process output: the exit code alone says nothing,
                    # the real cause (ModuleNotFoundError, EADDRINUSE, missing
                    # dependency) is in the traceback.
                    output = read_background_output(bg_process)
                    msg = (f"Dev server exited immediately with code {rc} "
                           f"(step {idx + 1}/{len(commands)}): {cmd!r}")
                    if output:
                        msg += f"\noutput:\n{output}"
                    logger.error(msg)
                    return False, msg, None
            except Exception as e:
                msg = (f"Failed to start dev server "
                       f"(step {idx + 1}/{len(commands)}): {cmd!r} — {e}")
                logger.error(msg)
                return False, msg, None
            # Dev server is running in the background; skip the subprocess.run path
            return True, f"All {len(commands)} command(s) executed successfully (last cmd backgrounded)", bg_process

        # Inject proxy env vars for install commands (only when a proxy is configured)
        needs_proxy = _INSTALL_PROXY is not None and _is_install_command(cmd)
        if needs_proxy:
            env["http_proxy"] = _INSTALL_PROXY
            env["https_proxy"] = _INSTALL_PROXY
            logger.info("run_commands_in_display [%d/%d] proxy ON (%s) for install cmd",
                         idx + 1, len(commands), _INSTALL_PROXY)

        logger.info("run_commands_in_display [%d/%d] display=%s cmd=%r cwd=%s",
                     idx + 1, len(commands), display, cmd, cwd)

        # On success, echo a sentinel plus the cwd so directory changes can be tracked
        wrapped_cmd = f'{cmd} && echo "{_CWD_SENTINEL}$(pwd)"'

        try:
            # subprocess.run(timeout=...) is unusable: on timeout it only kills the
            # direct child (`sh -c`), orphaning the grandchild that holds the port.
            # Popen + setsid gives an own process group that killpg can clear.
            result = _run_in_process_group(
                wrapped_cmd, env=env, cwd=cwd, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            msg = (f"Command timed out after {timeout}s "
                   f"(step {idx + 1}/{len(commands)}): {cmd!r} "
                   f"(process group killed)")
            logger.error(msg)
            return False, msg, None
        except Exception as e:
            msg = (f"Command execution error "
                   f"(step {idx + 1}/{len(commands)}): {cmd!r} — {e}")
            logger.error(msg)
            return False, msg, None
        finally:
            # Drop the proxy right after the install so later local commands (pm2, ...)
            # are unaffected
            if needs_proxy:
                env.pop("http_proxy", None)
                env.pop("https_proxy", None)
                logger.info("run_commands_in_display [%d/%d] proxy OFF",
                             idx + 1, len(commands))

        if result.returncode != 0:
            msg = (f"Command failed with exit code {result.returncode} "
                   f"(step {idx + 1}/{len(commands)}): {cmd!r}\n"
                   f"stdout: {result.stdout[:500]}\n"
                   f"stderr: {result.stderr[:500]}")
            logger.error(msg)
            return False, msg, None

        # Parse the trailing sentinel line to pick up the new cwd
        stdout_text = result.stdout.rstrip("\n")
        if stdout_text:
            stdout_lines = stdout_text.split("\n")
            if stdout_lines[-1].startswith(_CWD_SENTINEL):
                new_cwd = stdout_lines[-1][len(_CWD_SENTINEL):]
                # Strip the sentinel line to restore clean stdout
                clean_stdout = "\n".join(stdout_lines[:-1])
                if clean_stdout:
                    clean_stdout += "\n"
                result = subprocess.CompletedProcess(
                    result.args, result.returncode,
                    clean_stdout, result.stderr,
                )
                if os.path.isdir(new_cwd):
                    cwd = new_cwd
                    logger.info("run_commands_in_display cwd updated to %s", cwd)

        logger.info("run_commands_in_display [%d/%d] succeeded (exit 0)",
                     idx + 1, len(commands))

    return True, f"All {len(commands)} command(s) executed successfully", None


def _probe_url_once(url: str, probe_timeout: float) -> tuple[bool, int | None, str]:
    """Probe a URL once, synchronously.

    Returns (reachable, http_status_or_None, error_msg). Meant to be called via
    run_in_executor so the event loop is not blocked.
    """
    try:
        req = urllib.request.Request(url, method="HEAD")
        resp = urllib.request.urlopen(req, timeout=probe_timeout)
        status = resp.status
        resp.close()
        return True, status, ""
    except urllib.error.HTTPError as e:
        # An HTTP error (4xx/5xx) still means the service is up
        return True, e.code, ""
    except (urllib.error.URLError, OSError) as e:
        return False, None, str(e)
    except Exception as e:
        return False, None, str(e)


async def wait_for_url_reachable(
    url: str,
    timeout: float = 30.0,
    interval: float = 0.5,
) -> tuple[bool, str]:
    """Poll a URL until it is reachable or the timeout expires.

    Used between ``set_up_commands`` and browser navigation to confirm the web service
    is ready; any HTTP response (including 4xx/5xx) counts as up. The blocking HTTP
    probe runs in a thread pool via ``run_in_executor`` to keep the event loop free.

    Args:
        url: URL to probe.
        timeout: Maximum wait in seconds.
        interval: Poll interval in seconds.

    Returns:
        ``(success, detail)``.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_error = ""
    attempt = 0
    probe_timeout = min(5.0, interval * 2)

    while loop.time() < deadline:
        attempt += 1
        reachable, status, err = await loop.run_in_executor(
            None, _probe_url_once, url, probe_timeout,
        )
        if reachable:
            logger.info(
                "wait_for_url_reachable: %s reachable (HTTP %d) after %d attempts",
                url, status, attempt,
            )
            return True, f"reachable (HTTP {status}) after {attempt} attempt(s)"
        if err:
            last_error = err

        await asyncio.sleep(interval)

    logger.warning(
        "wait_for_url_reachable: %s NOT reachable after %.1fs (%d attempts): %s",
        url, timeout, attempt, last_error,
    )
    return False, f"not reachable after {timeout}s ({attempt} attempts): {last_error}"
