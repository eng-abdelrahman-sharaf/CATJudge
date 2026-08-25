"""
grep - Regex content search tool (ripgrep-based, with a pure-Python fallback).

Spawns ``rg`` with various modes: files_with_matches, content, count.
Results sorted by file modification time in files_with_matches mode.

ripgrep fallback
----------------
Same rationale as ``glob_tool.py``: without ``rg`` we scan file by file with ``re``.
The fallback only emits raw_lines in ripgrep's format and reuses the shared
downstream formatting, so all three output_modes produce identical output.

Coverage and trade-offs:
  * ``pattern`` / ``case_insensitive`` / ``multiline`` / ``glob``
    / ``context_before/after/context`` -> supported
  * ``file_type`` (rg aliases such as ``--type js``) -> approximated via a table of
    common extensions; unknown types degrade to "no filter" and warn once
  * binary files are skipped by a NUL-byte heuristic, matching rg's default
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

DEFAULT_HEAD_LIMIT = 250
MAX_COLUMNS = 500

logger = logging.getLogger(__name__)

# Warn only on the first downgrade, so multi-turn agent runs do not spam the log.
_warned_no_rg = False
_warned_file_type: set[str] = set()

# Approximation of ``rg --type <name>``, covering only the types web projects
# actually use. Fallback path only; with rg present its own full type table wins.
_FILE_TYPE_EXTS: dict[str, tuple[str, ...]] = {
    "js": (".js", ".jsx", ".mjs", ".cjs", ".vue"),
    "ts": (".ts", ".tsx", ".mts", ".cts"),
    "py": (".py", ".pyi"),
    "html": (".html", ".htm"),
    "css": (".css", ".scss", ".sass", ".less"),
    "json": (".json",),
    "yaml": (".yaml", ".yml"),
    "md": (".md", ".markdown"),
    "sh": (".sh", ".bash", ".zsh"),
    "go": (".go",),
    "rust": (".rs",),
    "java": (".java",),
    "c": (".c", ".h"),
    "cpp": (".cc", ".cpp", ".cxx", ".hpp", ".hh"),
    "cs": (".cs",),
    "php": (".php",),
    "rb": (".rb",),
    "svelte": (".svelte",),
    "xml": (".xml", ".svg"),
    "toml": (".toml",),
}

# Kept in sync with the VCS dirs rg excludes by default (the three --glob=! in args).
_SKIP_DIR_PARTS = (".git", ".svn", ".hg")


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
            "grep implementation. This is slower on large trees. Install "
            "ripgrep in the image (see Dockerfile_sandbox) to avoid it."
        )
    return None


def _looks_binary(path: Path) -> bool:
    """NUL-byte heuristic, matching ripgrep's default binary detection."""
    try:
        with path.open("rb") as fh:
            return b"\0" in fh.read(8192)
    except OSError:
        return True


def _candidate_files(
    search_path: str,
    glob_filter: str | None,
    file_type: str | None,
) -> list[Path]:
    """Enumerate files under *search_path* honouring glob / file_type filters."""
    root = Path(search_path)
    if root.is_file():
        return [root]

    exts: tuple[str, ...] | None = None
    if file_type:
        exts = _FILE_TYPE_EXTS.get(file_type.lower())
        if exts is None and file_type not in _warned_file_type:
            _warned_file_type.add(file_type)
            logger.warning(
                "grep fallback: unknown file_type %r (no ripgrep available to "
                "resolve it) — searching all files instead.", file_type,
            )

    out: list[Path] = []
    for p in root.rglob("*"):
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        if any(part in _SKIP_DIR_PARTS for part in p.parts):
            continue
        if exts is not None and p.suffix.lower() not in exts:
            continue
        if glob_filter and not fnmatch.fnmatch(p.name, glob_filter):
            continue
        out.append(p)
    return out


def _grep_python(
    pattern: str,
    search_path: str,
    *,
    glob_filter: str | None,
    file_type: str | None,
    output_mode: str,
    case_insensitive: bool,
    multiline: bool,
    show_line_numbers: bool,
    context_before: int | None,
    context_after: int | None,
    context: int | None,
) -> list[str]:
    """Pure-Python stand-in for ``rg``, emitting ripgrep-shaped raw lines.

    Output format per mode (so downstream formatting is backend-agnostic):
      * files_with_matches -> ``<abs_path>``
      * count              -> ``<abs_path>:<n>``
      * content            -> ``<abs_path>:<lineno>:<line>`` (or without the
                             lineno when ``show_line_numbers`` is False)
    """
    flags = re.MULTILINE
    if case_insensitive:
        flags |= re.IGNORECASE
    if multiline:
        # rg pairs -U with --multiline-dotall; DOTALL is the equivalent.
        flags |= re.DOTALL
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        raise ValueError(f"invalid regex {pattern!r}: {e}") from e

    before = context if context is not None else (context_before or 0)
    after = context if context is not None else (context_after or 0)

    raw: list[str] = []
    for path in _candidate_files(search_path, glob_filter, file_type):
        if _looks_binary(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        abs_path = str(path)

        if multiline:
            # Whole-file match semantics; line numbers are not meaningful for
            # a span, so report the line the match starts on.
            hits = list(rx.finditer(text))
            if not hits:
                continue
            if output_mode == "files_with_matches":
                raw.append(abs_path)
            elif output_mode == "count":
                raw.append(f"{abs_path}:{len(hits)}")
            else:
                for m in hits:
                    lineno = text.count("\n", 0, m.start()) + 1
                    snippet = m.group(0).replace("\n", "\\n")[:MAX_COLUMNS]
                    raw.append(
                        f"{abs_path}:{lineno}:{snippet}"
                        if show_line_numbers else f"{abs_path}:{snippet}"
                    )
            continue

        lines = text.splitlines()
        match_idxs = [i for i, ln in enumerate(lines) if rx.search(ln)]
        if not match_idxs:
            continue

        if output_mode == "files_with_matches":
            raw.append(abs_path)
        elif output_mode == "count":
            raw.append(f"{abs_path}:{len(match_idxs)}")
        else:
            # Expand context windows and merge overlaps so a line is never
            # emitted twice (rg does the same).
            wanted: set[int] = set()
            for i in match_idxs:
                wanted.update(range(max(0, i - before), min(len(lines), i + after + 1)))
            for i in sorted(wanted):
                body = lines[i][:MAX_COLUMNS]
                raw.append(
                    f"{abs_path}:{i + 1}:{body}"
                    if show_line_numbers else f"{abs_path}:{body}"
                )
    return raw


def grep(
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    file_type: str | None = None,
    output_mode: Literal["content", "files_with_matches", "count"] = "files_with_matches",
    case_insensitive: bool = False,
    multiline: bool = False,
    context_before: int | None = None,
    context_after: int | None = None,
    context: int | None = None,
    show_line_numbers: bool = True,
    head_limit: int | None = None,
    offset: int = 0,
    *,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Search file contents for *pattern* using ripgrep.

    Parameters
    ----------
    pattern:
        Regular expression to search for.
    path:
        File or directory to search in.  Defaults to *project_dir* or cwd.
    glob:
        Glob filter for filenames, e.g. ``"*.js"``, ``"*.{ts,tsx}"``.
    file_type:
        File type filter (rg --type), e.g. ``"js"``, ``"py"``, ``"rust"``.
    output_mode:
        ``"content"`` shows matching lines, ``"files_with_matches"`` shows
        file paths (default), ``"count"`` shows match counts.
    case_insensitive:
        Case-insensitive search.
    multiline:
        Enable multiline matching (patterns can span lines).
    context_before:
        Lines to show before each match (content mode only).
    context_after:
        Lines to show after each match (content mode only).
    context:
        Lines to show before and after each match (content mode only).
    show_line_numbers:
        Show line numbers in content mode output (default True).
    head_limit:
        Limit output entries. Default 250, pass 0 for unlimited.
    offset:
        Skip first N entries before applying head_limit.
    project_dir:
        Base directory for resolving relative paths.

    Returns
    -------
    dict with ``output``, ``match_count``, ``truncated``.
    """
    if not pattern:
        raise ValueError("pattern is required")

    base = project_dir or os.getcwd()
    search_path = path or base
    if not os.path.isabs(search_path):
        search_path = os.path.join(base, search_path)

    rg = _find_rg()
    limit = head_limit if head_limit is not None else DEFAULT_HEAD_LIMIT

    # Pure-Python fallback (no ripgrep): emits raw_lines in ripgrep's own format
    # and falls through to the shared formatting below, so the visible output is
    # identical either way.
    if rg is None:
        raw_lines = _grep_python(
            pattern,
            search_path,
            glob_filter=glob,
            file_type=file_type,
            output_mode=output_mode,
            case_insensitive=case_insensitive,
            multiline=multiline,
            show_line_numbers=show_line_numbers,
            context_before=context_before,
            context_after=context_after,
            context=context,
        )
        if not raw_lines:
            return {
                "output": "No files found",
                "match_count": 0,
                "truncated": False,
            }
        return _format_result(
            raw_lines,
            base=base,
            output_mode=output_mode,
            offset=offset,
            limit=limit,
        )

    # Build ripgrep args
    args = [
        rg,
        "--hidden",
        f"--max-columns={MAX_COLUMNS}",
        "--no-messages",
        # Exclude VCS directories. The ``**/`` prefix is load-bearing: ripgrep
        # anchors a bare ``!.git/*`` per path component, so it would only exclude
        # a ``.git`` at the search root and (with ``--hidden``) leak git internals.
        "--glob=!**/.git/*",
        "--glob=!**/.svn/*",
        "--glob=!**/.hg/*",
    ]

    # Output mode flags
    if output_mode == "files_with_matches":
        args.append("-l")
    elif output_mode == "count":
        args.append("-c")
    else:
        # content mode
        if show_line_numbers:
            args.append("-n")
        if context_before is not None:
            args += ["-B", str(context_before)]
        if context_after is not None:
            args += ["-A", str(context_after)]
        if context is not None:
            args += ["-C", str(context)]

    if case_insensitive:
        args.append("-i")

    if multiline:
        args += ["-U", "--multiline-dotall"]

    if glob:
        args += ["--glob", glob]

    if file_type:
        args += ["--type", file_type]

    args += ["--regexp", pattern, search_path]

    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=120,
    )

    # ripgrep exit codes: 0 = matches, 1 = no matches, 2 = errors
    if result.returncode == 1 or (
        result.returncode == 2 and not result.stdout.strip()
    ):
        return {
            "output": "No files found",
            "match_count": 0,
            "truncated": False,
        }

    if result.returncode not in (0, 2):
        raise RuntimeError(f"ripgrep failed: {result.stderr}")

    raw_lines = result.stdout.strip().split("\n")
    raw_lines = [l for l in raw_lines if l]

    return _format_result(
        raw_lines,
        base=base,
        output_mode=output_mode,
        offset=offset,
        limit=limit,
    )


def _format_result(
    raw_lines: list[str],
    *,
    base: str,
    output_mode: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """Format ripgrep-shaped ``raw_lines`` into the tool's return dict.

    Split out of :func:`grep` so the ripgrep path and the pure-Python
    fallback produce byte-identical output - the fallback's only job is to
    emit ``raw_lines`` in rg's format, and this function owns everything
    downstream (mtime sort, offset/limit, path relativization, headers).
    """
    # -- files_with_matches mode ----------------------------------
    if output_mode == "files_with_matches":
        # Stat files and sort by mtime (most recent first)
        file_entries: list[tuple[str, float]] = []
        for fpath in raw_lines:
            try:
                mtime = os.path.getmtime(fpath)
            except OSError:
                mtime = 0.0
            file_entries.append((fpath, mtime))

        file_entries.sort(key=lambda x: x[1], reverse=True)
        total = len(file_entries)

        # Apply offset + limit
        sliced = file_entries[offset:]
        truncated = False
        if limit > 0 and len(sliced) > limit:
            sliced = sliced[:limit]
            truncated = True

        output_lines = []
        for fpath, _ in sliced:
            try:
                rel = os.path.relpath(fpath, base)
            except ValueError:
                rel = fpath
            output_lines.append(rel)

        header = f"Found {total} files"
        if truncated:
            header += f" (showing {len(sliced)})"

        return {
            "output": header + "\n" + "\n".join(output_lines),
            "match_count": total,
            "truncated": truncated,
        }

    # -- count mode -----------------------------------------------
    if output_mode == "count":
        total_count = 0
        count_lines = []
        for line in raw_lines:
            parts = line.rsplit(":", 1)
            if len(parts) == 2:
                try:
                    c = int(parts[1])
                    total_count += c
                    try:
                        rel = os.path.relpath(parts[0], base)
                    except ValueError:
                        rel = parts[0]
                    count_lines.append(f"{rel}: {c}")
                except ValueError:
                    continue

        # Apply offset + limit
        sliced_counts = count_lines[offset:]
        truncated = False
        if limit > 0 and len(sliced_counts) > limit:
            sliced_counts = sliced_counts[:limit]
            truncated = True

        output = "\n".join(sliced_counts)
        output += f"\n\nTotal matches: {total_count}"

        return {
            "output": output,
            "match_count": total_count,
            "truncated": truncated,
        }

    # -- content mode ---------------------------------------------
    # Apply offset + limit to output lines
    content_lines = raw_lines[offset:]
    truncated = False
    if limit > 0 and len(content_lines) > limit:
        content_lines = content_lines[:limit]
        truncated = True

    # Relativize file paths in content output
    output_lines = []
    for line in content_lines:
        # ripgrep content lines: /abs/path:linenum:content
        colon_idx = line.find(":")
        if colon_idx > 0:
            potential_path = line[:colon_idx]
            if os.path.isabs(potential_path):
                try:
                    rel = os.path.relpath(potential_path, base)
                    line = rel + line[colon_idx:]
                except ValueError:
                    pass
        output_lines.append(line)

    return {
        "output": "\n".join(output_lines),
        "match_count": len(raw_lines),
        "truncated": truncated,
    }
