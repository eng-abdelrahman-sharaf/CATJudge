"""
write -- File writing tool.

Core functionality rewritten from src/tools/FileWriteTool/FileWriteTool.ts.
Creates or overwrites a file, generating a unified diff of changes.
Staleness checking and LSP notification are omitted.
"""

from __future__ import annotations

import difflib
import os
from typing import Any


def write_file(
    file_path: str,
    content: str,
    *,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Write *content* to *file_path*, creating parent directories as needed.

    Parameters
    ----------
    file_path:
        Absolute or relative path.
    content:
        Full file content to write.
    project_dir:
        Base directory for resolving relative paths.

    Returns
    -------
    dict with ``output``, ``diff``, ``existed``.
    """
    base = project_dir or os.getcwd()
    if not os.path.isabs(file_path):
        file_path = os.path.join(base, file_path)
    file_path = os.path.normpath(file_path)

    existed = os.path.exists(file_path)
    content_old = ""
    if existed:
        with open(file_path, encoding="utf-8", errors="replace") as f:
            content_old = f.read()

    # Generate diff
    old_lines = content_old.replace("\r\n", "\n").splitlines(keepends=True)
    new_lines = content.replace("\r\n", "\n").splitlines(keepends=True)
    diff = "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile=file_path, tofile=file_path
    ))

    # Write
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content)

    if existed:
        msg = f"The file {file_path} has been updated successfully."
    else:
        msg = f"File created successfully at: {file_path}"

    return {
        "output": msg,
        "diff": diff,
        "existed": existed,
    }
