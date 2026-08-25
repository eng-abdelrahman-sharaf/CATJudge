"""
edit -- Surgical find-and-replace tool with multi-level fuzzy matching.

Core functionality rewritten from src/tools/FileEditTool/FileEditTool.ts.
Implements a replacement pipeline with progressively fuzzier strategies:
SimpleReplacer -> LineTrimmedReplacer -> BlockAnchorReplacer ->
WhitespaceNormalizedReplacer -> IndentationFlexibleReplacer ->
EscapeNormalizedReplacer -> TrimmedBoundaryReplacer ->
ContextAwareReplacer -> MultiOccurrenceReplacer.

Staleness checking (readFileState), file history tracking, and LSP
notification are omitted.
"""

from __future__ import annotations

import difflib
import os
import re
from typing import Any, Generator

SINGLE_CANDIDATE_THRESHOLD = 0.0
MULTIPLE_CANDIDATES_THRESHOLD = 0.3


# --- Levenshtein distance --------------------------------------------

def levenshtein(a: str, b: str) -> int:
    if not a or not b:
        return max(len(a), len(b))
    m, n = len(a), len(b)
    matrix = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        matrix[i][0] = i
    for j in range(n + 1):
        matrix[0][j] = j
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            matrix[i][j] = min(
                matrix[i - 1][j] + 1,
                matrix[i][j - 1] + 1,
                matrix[i - 1][j - 1] + cost,
            )
    return matrix[m][n]


# --- Replacer pipeline -----------------------------------------------

def simple_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 1: exact match."""
    yield find


def line_trimmed_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 2: match after trimming each line's whitespace."""
    original_lines = content.split("\n")
    search_lines = find.split("\n")
    if search_lines and search_lines[-1] == "":
        search_lines.pop()
    slen = len(search_lines)

    for i in range(len(original_lines) - slen + 1):
        match = True
        for j in range(slen):
            if original_lines[i + j].strip() != search_lines[j].strip():
                match = False
                break
        if match:
            start = sum(len(original_lines[k]) + 1 for k in range(i))
            end = start
            for k in range(slen):
                end += len(original_lines[i + k])
                if k < slen - 1:
                    end += 1
            yield content[start:end]


def block_anchor_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 3: first/last lines as anchors, Levenshtein on middle lines."""
    original_lines = content.split("\n")
    search_lines = find.split("\n")
    if len(search_lines) < 3:
        return
    if search_lines and search_lines[-1] == "":
        search_lines.pop()

    first_search = search_lines[0].strip()
    last_search = search_lines[-1].strip()
    block_size = len(search_lines)

    candidates: list[tuple[int, int]] = []
    for i, line in enumerate(original_lines):
        if line.strip() != first_search:
            continue
        for j in range(i + 2, len(original_lines)):
            if original_lines[j].strip() == last_search:
                candidates.append((i, j))
                break

    if not candidates:
        return

    def _extract(start: int, end: int) -> str:
        s = sum(len(original_lines[k]) + 1 for k in range(start))
        e = s
        for k in range(start, end + 1):
            e += len(original_lines[k])
            if k < end:
                e += 1
        return content[s:e]

    def _similarity(start: int, end: int) -> float:
        actual_size = end - start + 1
        lines_to_check = min(block_size - 2, actual_size - 2)
        if lines_to_check <= 0:
            return 1.0
        total = 0.0
        for j in range(1, min(block_size - 1, actual_size - 1)):
            ol = original_lines[start + j].strip()
            sl = search_lines[j].strip()
            max_len = max(len(ol), len(sl))
            if max_len == 0:
                continue
            total += 1 - levenshtein(ol, sl) / max_len
        return total / lines_to_check

    if len(candidates) == 1:
        s, e = candidates[0]
        if _similarity(s, e) >= SINGLE_CANDIDATE_THRESHOLD:
            yield _extract(s, e)
        return

    best, best_sim = None, -1.0
    for s, e in candidates:
        sim = _similarity(s, e)
        if sim > best_sim:
            best_sim = sim
            best = (s, e)
    if best_sim >= MULTIPLE_CANDIDATES_THRESHOLD and best:
        yield _extract(*best)


def whitespace_normalized_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 4: normalize whitespace to single spaces before matching."""
    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    normalized_find = norm(find)
    lines = content.split("\n")

    for line in lines:
        if norm(line) == normalized_find:
            yield line
        elif normalized_find in norm(line):
            words = find.strip().split()
            if words:
                pat = r"\s+".join(re.escape(w) for w in words)
                m = re.search(pat, line)
                if m:
                    yield m.group(0)

    find_lines = find.split("\n")
    if len(find_lines) > 1:
        for i in range(len(lines) - len(find_lines) + 1):
            block = "\n".join(lines[i: i + len(find_lines)])
            if norm(block) == normalized_find:
                yield block


def indentation_flexible_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 5: strip common indentation before matching."""
    def remove_indent(text: str) -> str:
        text_lines = text.split("\n")
        non_empty = [l for l in text_lines if l.strip()]
        if not non_empty:
            return text
        min_indent = min(len(l) - len(l.lstrip()) for l in non_empty)
        return "\n".join(
            l if not l.strip() else l[min_indent:]
            for l in text_lines
        )

    normalized_find = remove_indent(find)
    content_lines = content.split("\n")
    find_lines = find.split("\n")

    for i in range(len(content_lines) - len(find_lines) + 1):
        block = "\n".join(content_lines[i: i + len(find_lines)])
        if remove_indent(block) == normalized_find:
            yield block


def escape_normalized_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 6: handle escape character differences."""
    _escape_map = {
        "n": "\n", "t": "\t", "r": "\r",
        "'": "'", '"': '"', "`": "`",
        "\\": "\\", "\n": "\n", "$": "$",
    }

    def unescape(s: str) -> str:
        def repl(m: re.Match) -> str:
            return _escape_map.get(m.group(1), m.group(0))
        return re.sub(r"\\([ntr'\"`\\\n$])", repl, s)

    unescaped_find = unescape(find)
    if unescaped_find in content:
        yield unescaped_find

    lines = content.split("\n")
    find_lines = unescaped_find.split("\n")
    for i in range(len(lines) - len(find_lines) + 1):
        block = "\n".join(lines[i: i + len(find_lines)])
        if unescape(block) == unescaped_find:
            yield block


def trimmed_boundary_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 7: try trimmed version of the search string."""
    trimmed = find.strip()
    if trimmed == find:
        return
    if trimmed in content:
        yield trimmed

    lines = content.split("\n")
    find_lines = find.split("\n")
    for i in range(len(lines) - len(find_lines) + 1):
        block = "\n".join(lines[i: i + len(find_lines)])
        if block.strip() == trimmed:
            yield block


def context_aware_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 8: first/last lines as context anchors with 50% similarity."""
    find_lines = find.split("\n")
    if len(find_lines) < 3:
        return
    if find_lines and find_lines[-1] == "":
        find_lines.pop()

    content_lines = content.split("\n")
    first_line = find_lines[0].strip()
    last_line = find_lines[-1].strip()

    for i, cl in enumerate(content_lines):
        if cl.strip() != first_line:
            continue
        for j in range(i + 2, len(content_lines)):
            if content_lines[j].strip() != last_line:
                continue
            block_lines = content_lines[i: j + 1]
            if len(block_lines) != len(find_lines):
                break
            matching = 0
            total_non_empty = 0
            for k in range(1, len(block_lines) - 1):
                bl = block_lines[k].strip()
                fl = find_lines[k].strip()
                if bl or fl:
                    total_non_empty += 1
                    if bl == fl:
                        matching += 1
            if total_non_empty == 0 or matching / total_non_empty >= 0.5:
                yield "\n".join(block_lines)
            break


def multi_occurrence_replacer(content: str, find: str) -> Generator[str, None, None]:
    """Pass 9: yield all exact occurrences (for replace_all)."""
    start = 0
    while True:
        idx = content.find(find, start)
        if idx == -1:
            break
        yield find
        start = idx + len(find)


REPLACERS = [
    simple_replacer,
    line_trimmed_replacer,
    block_anchor_replacer,
    whitespace_normalized_replacer,
    indentation_flexible_replacer,
    escape_normalized_replacer,
    trimmed_boundary_replacer,
    context_aware_replacer,
    multi_occurrence_replacer,
]


def replace(content: str, old_string: str, new_string: str,
            replace_all: bool = False) -> str:
    """Replace *old_string* with *new_string* in *content*.

    Tries 9 progressively fuzzier strategies until one succeeds.
    Unless *replace_all* is True, the match must be unique.
    """
    if old_string == new_string:
        raise ValueError("No changes: old_string and new_string are identical.")

    not_found = True
    for replacer in REPLACERS:
        for search in replacer(content, old_string):
            idx = content.find(search)
            if idx == -1:
                continue
            not_found = False
            if replace_all:
                return content.replace(search, new_string)
            last_idx = content.rfind(search)
            if idx != last_idx:
                continue  # multiple matches -- try next replacer
            return content[:idx] + new_string + content[idx + len(search):]

    if not_found:
        raise ValueError(
            "Could not find old_string in the file. "
            "It must match exactly, including whitespace and indentation."
        )
    raise ValueError(
        "Found multiple matches for old_string. "
        "Provide more surrounding context to make the match unique."
    )


# --- Diff helpers ----------------------------------------------------

def make_diff(filepath: str, old_content: str, new_content: str) -> str:
    """Generate a unified diff between *old_content* and *new_content*."""
    old_lines = old_content.replace("\r\n", "\n").splitlines(keepends=True)
    new_lines = new_content.replace("\r\n", "\n").splitlines(keepends=True)
    return "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile=filepath, tofile=filepath
    ))


def count_changes(old_content: str, new_content: str) -> tuple[int, int]:
    """Return ``(additions, deletions)`` line counts."""
    old_lines = old_content.splitlines(keepends=True)
    new_lines = new_content.splitlines(keepends=True)
    additions = deletions = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, old_lines, new_lines
    ).get_opcodes():
        if tag == "replace":
            deletions += i2 - i1
            additions += j2 - j1
        elif tag == "delete":
            deletions += i2 - i1
        elif tag == "insert":
            additions += j2 - j1
    return additions, deletions


# --- Line ending utilities -------------------------------------------

def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n")


def _detect_line_ending(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _convert_line_ending(text: str, ending: str) -> str:
    if ending == "\n":
        return text
    return text.replace("\n", "\r\n")


# --- Main entry point -----------------------------------------------

def edit_file(
    file_path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
    *,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Apply a find-and-replace edit to *file_path*.

    If *old_string* is empty, creates the file with *new_string* as content.

    Returns
    -------
    dict with ``output``, ``diff``, ``additions``, ``deletions``.
    """
    if old_string == new_string:
        raise ValueError("No changes: old_string and new_string are identical.")

    base = project_dir or os.getcwd()
    if not os.path.isabs(file_path):
        file_path = os.path.join(base, file_path)
    file_path = os.path.normpath(file_path)

    # -- Create new file --
    if old_string == "":
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_string)
        diff = make_diff(file_path, "", new_string)
        additions, deletions = count_changes("", new_string)
        return {
            "output": f"File created successfully at: {file_path}",
            "diff": diff,
            "additions": additions,
            "deletions": deletions,
        }

    # -- Edit existing file --
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"File {file_path} not found")

    with open(file_path, encoding="utf-8") as f:
        content_old = f.read()

    ending = _detect_line_ending(content_old)
    old = _convert_line_ending(_normalize_line_endings(old_string), ending)
    new = _convert_line_ending(_normalize_line_endings(new_string), ending)

    content_new = replace(content_old, old, new, replace_all)

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content_new)

    diff = make_diff(file_path, content_old, content_new)
    additions, deletions = count_changes(content_old, content_new)

    return {
        "output": f"The file {file_path} has been updated successfully.",
        "diff": diff,
        "additions": additions,
        "deletions": deletions,
    }
