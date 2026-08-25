"""
catjudge.agent.code_tools - low-level implementations of the six code tools.

    glob_tool.py    file pattern matching (ripgrep --files, pure-Python fallback)
    grep_tool.py    regex content search (ripgrep, pure-Python fallback)
    read_tool.py    reading files/directories/notebooks/images/PDFs
    edit_tool.py    exact find-and-replace (with tiered fuzzy matching)
    write_tool.py   file creation / overwriting
    bash_tool.py    shell command execution (own session + process-tree cleanup)

The ``_tool`` suffix keeps ``glob`` / ``grep`` from shadowing the stdlib modules of
the same name. Nothing is re-exported here; callers go through ``agent/executor.py``.
"""
