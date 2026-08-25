"""
read -- File and directory reading tool.

Core functionality rewritten from src/tools/FileReadTool/FileReadTool.ts.
Supports: text files with offset/limit/line-numbering, directory listing,
binary detection, image/PDF base64 encoding, Jupyter notebook reading.
Staleness tracking (readFileState) and token budget compression are omitted.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
from typing import Any

DEFAULT_READ_LIMIT = 2000
MAX_LINE_LENGTH = 2000
MAX_LINE_SUFFIX = f"... (line truncated to {MAX_LINE_LENGTH} chars)"
MAX_BYTES = 50 * 1024  # 50 KB

BINARY_EXTENSIONS = frozenset({
    ".zip", ".tar", ".gz", ".exe", ".dll", ".so", ".class", ".jar", ".war",
    ".7z", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".odt", ".ods", ".odp", ".bin", ".dat", ".obj", ".o", ".a",
    ".lib", ".wasm", ".pyc", ".pyo",
})


def is_binary_file(filepath: str, file_size: int) -> bool:
    """Detect whether *filepath* is a binary file.

    Uses a two-step heuristic:
    1. Check extension against a known-binary list.
    2. Sample the first 4 KiB and look for null bytes or >30% non-printable.
    """
    ext = os.path.splitext(filepath)[1].lower()
    if ext in BINARY_EXTENSIONS:
        return True
    if file_size == 0:
        return False
    sample_size = min(4096, file_size)
    with open(filepath, "rb") as fh:
        data = fh.read(sample_size)
    if not data:
        return False
    if b"\x00" in data:
        return True
    non_printable = sum(1 for b in data if b < 9 or (13 < b < 32))
    return non_printable / len(data) > 0.3


def _suggest_similar(filepath: str) -> list[str]:
    """Return up to 3 filenames in the same directory that fuzzy-match."""
    dirname = os.path.dirname(filepath)
    basename = os.path.basename(filepath).lower()
    try:
        entries = os.listdir(dirname)
    except OSError:
        return []
    return [
        os.path.join(dirname, e)
        for e in entries
        if basename in e.lower() or e.lower() in basename
    ][:3]


def _read_notebook(filepath: str) -> dict[str, Any]:
    """Read a Jupyter notebook and return cells with outputs."""
    with open(filepath, encoding="utf-8") as f:
        nb = json.load(f)

    cells = nb.get("cells", [])
    output_parts: list[str] = []

    for i, cell in enumerate(cells):
        cell_type = cell.get("cell_type", "unknown")
        source = "".join(cell.get("source", []))
        cell_id = cell.get("id", str(i))

        output_parts.append(f"--- Cell {i} [{cell_type}] (id={cell_id}) ---")
        output_parts.append(source)

        # Include outputs for code cells
        outputs = cell.get("outputs", [])
        if outputs:
            output_parts.append("  [Output]:")
            for out in outputs:
                out_type = out.get("output_type", "")
                if out_type == "stream":
                    text = "".join(out.get("text", []))
                    output_parts.append(f"    {text.rstrip()}")
                elif out_type in ("execute_result", "display_data"):
                    data = out.get("data", {})
                    if "text/plain" in data:
                        text = "".join(data["text/plain"])
                        output_parts.append(f"    {text.rstrip()}")
                elif out_type == "error":
                    ename = out.get("ename", "Error")
                    evalue = out.get("evalue", "")
                    output_parts.append(f"    {ename}: {evalue}")

        output_parts.append("")

    return {
        "output": "\n".join(output_parts),
        "metadata": {"num_cells": len(cells)},
    }


def read_file(
    file_path: str,
    offset: int = 0,
    limit: int | None = None,
    pages: str | None = None,
    *,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Read a file or directory and return structured output.

    Parameters
    ----------
    file_path:
        Absolute or relative path.
    offset:
        Line number to start reading from (0-indexed).
    limit:
        Maximum number of lines to return.  Defaults to 2000.
    pages:
        PDF page range (e.g. "1-5").  Only for PDF files.
    project_dir:
        Base directory for resolving relative paths.

    Returns
    -------
    dict with ``output``, ``metadata``, and optionally ``attachments``.
    """
    if limit is None:
        limit = DEFAULT_READ_LIMIT

    base = project_dir or os.getcwd()
    if not os.path.isabs(file_path):
        file_path = os.path.join(base, file_path)
    file_path = os.path.normpath(file_path)

    # -- File does not exist --------------------------------------
    if not os.path.exists(file_path):
        suggestions = _suggest_similar(file_path)
        msg = f"File not found: {file_path}"
        if suggestions:
            msg += "\n\nDid you mean one of these?\n" + "\n".join(suggestions)
        raise FileNotFoundError(msg)

    # -- Directory mode -------------------------------------------
    if os.path.isdir(file_path):
        raw_entries: list[str] = []
        for entry in sorted(os.listdir(file_path)):
            full = os.path.join(file_path, entry)
            if os.path.isdir(full):
                raw_entries.append(entry + "/")
            else:
                raw_entries.append(entry)

        sliced = raw_entries[offset: offset + limit]
        truncated = offset + len(sliced) < len(raw_entries)

        output = "\n".join(sliced)
        if truncated:
            output += (
                f"\n\n(Showing {len(sliced)} of {len(raw_entries)} entries. "
                f"Use offset={offset + len(sliced)} to see more.)"
            )
        else:
            output += f"\n\n({len(raw_entries)} entries)"

        return {
            "output": output,
            "metadata": {"type": "directory", "truncated": truncated},
        }

    # -- Jupyter notebook -----------------------------------------
    if file_path.endswith(".ipynb"):
        nb_result = _read_notebook(file_path)
        return {
            "output": nb_result["output"],
            "metadata": {"type": "notebook", **nb_result["metadata"]},
        }

    # -- Image / PDF ----------------------------------------------
    mime, _ = mimetypes.guess_type(file_path)
    if mime is None:
        mime = "application/octet-stream"

    is_image = mime.startswith("image/") and mime not in (
        "image/svg+xml", "image/vnd.fastbidsheet",
    )
    is_pdf = mime == "application/pdf"

    if is_image or is_pdf:
        with open(file_path, "rb") as fh:
            data = base64.b64encode(fh.read()).decode("ascii")
        kind = "Image" if is_image else "PDF"
        return {
            "output": f"{kind} read successfully",
            "metadata": {"type": kind.lower(), "truncated": False},
            "attachments": [{
                "type": "file",
                "mime": mime,
                "url": f"data:{mime};base64,{data}",
            }],
        }

    # -- Binary guard ---------------------------------------------
    file_size = os.path.getsize(file_path)
    if is_binary_file(file_path, file_size):
        raise ValueError(f"Cannot read binary file: {file_path}")

    # -- Text file ------------------------------------------------
    raw: list[str] = []
    byte_count = 0
    total_lines = 0
    truncated_by_bytes = False
    has_more = False

    with open(file_path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            line = line.rstrip("\r\n")
            total_lines = i + 1
            if i < offset:
                continue
            if len(raw) >= limit:
                has_more = True
                continue
            if len(line) > MAX_LINE_LENGTH:
                line = line[:MAX_LINE_LENGTH] + MAX_LINE_SUFFIX
            size = len(line.encode("utf-8")) + (1 if raw else 0)
            if byte_count + size > MAX_BYTES:
                truncated_by_bytes = True
                has_more = True
                break
            raw.append(line)
            byte_count += size

    # Line-numbered output (cat -n format, 1-indexed)
    content = [f"{idx + offset + 1}\t{line}" for idx, line in enumerate(raw)]

    last_read_line = offset + len(raw)
    truncated = has_more or truncated_by_bytes

    output_parts = ["\n".join(content)]

    if truncated_by_bytes:
        output_parts.append(
            f"\n\n(Output capped at {MAX_BYTES // 1024} KB. "
            f"Showing lines {offset + 1}-{last_read_line}. "
            f"Use offset={last_read_line} to continue.)"
        )
    elif has_more:
        output_parts.append(
            f"\n\n(Showing lines {offset + 1}-{last_read_line} of "
            f"{total_lines}. Use offset={last_read_line} to continue.)"
        )
    else:
        output_parts.append(f"\n\n(End of file — total {total_lines} lines)")

    return {
        "output": "\n".join(output_parts),
        "metadata": {
            "type": "file",
            "total_lines": total_lines,
            "truncated": truncated,
        },
    }
