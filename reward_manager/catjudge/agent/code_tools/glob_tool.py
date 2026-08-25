"""
glob - File pattern matching tool (ripgrep-based, with a pure-Python fallback).

Uses ``rg --files`` with glob filters, results sorted by modification time
(most recent first).

ripgrep fallback
----------------
When ``rg`` is missing we do not raise; we use ``pathlib.Path.rglob`` + ``fnmatch``
instead. A missing external dependency should only make the tool slower, not
unavailable -- otherwise the error is wrapped as ``{"success": false}`` by the tool
executor and the model just sees "the tool is broken", not "a dependency is absent".
The fallback matches ``rg --glob`` semantics closely enough to be useful
(``**/*.ext`` / ``src/**/*.py`` / ``*.js``) and skips ``.git/`` the same way.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

MAX_RESULTS = 100

logger = logging.getLogger(__name__)

# Warn only on the first downgrade, so multi-turn agent runs do not spam the log.
_warned_no_rg = False


def _find_rg() -> str | None:
    """Locate the ``rg`` (ripgrep) binary on ``$PATH``.

    Returns ``None`` (rather than raising, as upstream does) when ripgrep is
    absent, so callers can fall back to the pure-Python implementation.
    """
    global _warned_no_rg
    rg = shutil.which("rg")
    if rg:
        return rg
    if not _warned_no_rg:
        _warned_no_rg = True
        logger.warning(
            "ripgrep (rg) not found on $PATH — falling back to the pure-Python "
            "glob implementation. This is slower on large trees. Install "
            "ripgrep in the image (see Dockerfile_sandbox) to avoid it."
        )
    return None


def _iter_files_python(search: str) -> list[str]:
    """Yield every file under *search* as a path relative to it, skipping
    ``.git/``. Mirrors ``rg --files --hidden --glob=!.git/*``.
    """
    root = Path(search)
    out: list[str] = []
    for p in root.rglob("*"):
        # ``rglob`` yields dirs too; rg --files lists only files.
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel.startswith(".git/") or "/.git/" in rel:
            continue
        out.append(rel)
    return out


def _match_glob(rel_path: str, pattern: str) -> bool:
    """Approximate ripgrep's ``--glob`` semantics with fnmatch.

    ``fnmatch`` treats ``*`` as matching ``/`` too, which makes ``**/*.py``
    and ``*.py`` behave subtly differently from rg. Two adjustments:

      * A leading ``**/`` is optional in rg (``**/*.py`` also matches a
        top-level ``a.py``), so try the pattern with that prefix stripped.
      * A bare pattern with no ``/`` (e.g. ``*.py``) should match at any
        depth, which is how rg behaves; so also test the basename.
    """
    candidates = [pattern]
    if pattern.startswith("**/"):
        candidates.append(pattern[3:])
    for pat in candidates:
        if fnmatch.fnmatch(rel_path, pat):
            return True
    if "/" not in pattern:
        return fnmatch.fnmatch(os.path.basename(rel_path), pattern)
    return False


def glob_files(
    pattern: str,
    path: str | None = None,
    *,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Find files matching *pattern* using ripgrep's ``--files`` mode.

    Parameters
    ----------
    pattern:
        Glob pattern, e.g. ``"**/*.ts"``, ``"src/**/*.py"``.
    path:
        Directory to search in.  Defaults to *project_dir* or cwd.
    project_dir:
        Base directory for resolving relative paths.

    Returns
    -------
    dict with ``output``, ``num_files``, ``truncated``.
    """
    base = project_dir or os.getcwd()
    search = path or base
    if not os.path.isabs(search):
        search = os.path.join(base, search)

    rg = _find_rg()
    if rg is not None:
        # The ``**/`` prefix is load-bearing: ripgrep anchors a bare ``!.git/*``
        # per path component, so it only excludes a ``.git`` at the search root.
        # Combined with ``--hidden``, that would leak git internals into results.
        args = [rg, "--files", "--hidden", "--glob=!**/.git/*", f"--glob={pattern}"]
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            cwd=search,
            timeout=120,
        )
        rel_paths = [ln for ln in result.stdout.strip().split("\n") if ln]
    else:
        # Pure-Python fallback - see the module docstring for why.
        rel_paths = [
            rel for rel in _iter_files_python(search)
            if _match_glob(rel, pattern)
        ]

    files: list[dict[str, Any]] = []
    for line in rel_paths:
        full = os.path.join(search, line)
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            mtime = 0.0
        files.append({"path": full, "mtime": mtime})

    # Sort by modification time (most recent first).
    files.sort(key=lambda f: f["mtime"], reverse=True)

    truncated = len(files) > MAX_RESULTS
    final = files[:MAX_RESULTS]

    # Convert to relative paths for output
    output_parts: list[str] = []
    if not final:
        output_parts.append("No files found")
    else:
        for f in final:
            try:
                rel = os.path.relpath(f["path"], base)
            except ValueError:
                rel = f["path"]
            output_parts.append(rel)
        if truncated:
            output_parts += [
                "",
                f"(Results truncated. Showing first {MAX_RESULTS} of "
                f"{len(files)} files. Use a more specific path or pattern.)",
            ]

    return {
        "output": "\n".join(output_parts),
        "num_files": len(final),
        "truncated": truncated,
    }
