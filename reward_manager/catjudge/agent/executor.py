"""
CODE_TOOLS Executor - local execution of the six code tools: glob_files / grep / read_file / edit_file / write_file / bash.

Wraps the low-level implementations in ``agent/code_tools/`` as methods, usable two ways:

1. Call the methods directly (arguments are passed straight through, matching
   debug.py's getattr + **kwargs style):

    executor = CodeToolsExecutor(project_dir="/path/to/project")
    result = executor.glob_files(pattern="**/*.py")
    result = executor.grep(pattern="def main", file_type="py")
    result = executor.read_file(file_path="src/app.py", limit=100)

2. Use create_code_tool_executor() to build a callback for AssistantAgent:

    from reward_manager.catjudge.agent import create_code_tool_executor

    agent = AssistantAgent(
        tools=CODE_READ_TOOLS + CODE_WRITE_TOOLS,
        tool_executor=create_code_tool_executor(project_dir="/path/to/project"),
        ...
    )

The low-level implementations all live in ``agent/code_tools/`` with a ``_tool``
suffix so plain relative imports work: otherwise ``glob`` / ``grep`` would shadow
the stdlib modules and have to be loaded by file path.
"""

import json
import os
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Low-level tool implementations (plain relative imports, see module docstring).
# ---------------------------------------------------------------------------
from .code_tools.bash_tool import run_command as _fn_run_command
from .code_tools.edit_tool import edit_file as _fn_edit_file
from .code_tools.glob_tool import glob_files as _fn_glob_files
from .code_tools.grep_tool import grep as _fn_grep
from .code_tools.read_tool import read_file as _fn_read_file
from .code_tools.write_tool import write_file as _fn_write_file


# ---------------------------------------------------------------------------
# Executor - one method per tool
# ---------------------------------------------------------------------------

class CodeToolsExecutor:
    """Local code-tool executor.

    Each tool has an identically named method that passes arguments straight to the
    underlying function, injecting project_dir. A single execute(tool_name,
    arguments) entry point dispatches by name.

    Attributes:
        project_dir: base directory for tool execution, used to resolve relative paths.
    """

    def __init__(self, project_dir: Optional[str] = None):
        self.project_dir = project_dir or os.getcwd()

    # ------------------------------------------------------------------
    # Tool name -> method name (bound lazily via getattr in execute()).
    # ------------------------------------------------------------------
    _TOOL_METHOD_NAMES = {
        "glob_files": "glob_files",
        "grep": "grep",
        "read_file": "read_file",
        "edit_file": "edit_file",
        "write_file": "write_file",
        "bash": "bash",
    }

    # ------------------------------------------------------------------
    # Per-tool methods - pass arguments through, inject project_dir
    # ------------------------------------------------------------------

    def glob_files(self, **kwargs) -> dict[str, Any]:
        """File pattern matching (glob). Passed through to the underlying glob_files()."""
        return _fn_glob_files(**kwargs, project_dir=self.project_dir)

    def grep(self, **kwargs) -> dict[str, Any]:
        """Regex content search (grep). Passed through to the underlying grep()."""
        return _fn_grep(**kwargs, project_dir=self.project_dir)

    def read_file(self, **kwargs) -> dict[str, Any]:
        """File reading. Passed through to the underlying read_file()."""
        return _fn_read_file(**kwargs, project_dir=self.project_dir)

    def edit_file(self, **kwargs) -> dict[str, Any]:
        """File editing (find-and-replace). Passed through to the underlying edit_file()."""
        return _fn_edit_file(**kwargs, project_dir=self.project_dir)

    def write_file(self, **kwargs) -> dict[str, Any]:
        """File writing (create or overwrite). Passed through to the underlying write_file()."""
        return _fn_write_file(**kwargs, project_dir=self.project_dir)

    def bash(self, **kwargs) -> dict[str, Any]:
        """Shell command execution. Passed through to the underlying run_command()."""
        return _fn_run_command(**kwargs, project_dir=self.project_dir)

    # ------------------------------------------------------------------
    # Unified dispatch - the getattr pattern used in debug.py
    # ------------------------------------------------------------------

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute the named tool and return its result.

        Looks up the identically named method via getattr and forwards arguments as
        **kwargs. Errors come back in two flavours, neither of which raises:
          (1) unknown tool -> {"success": False, "message": "Unknown Tool: ..."}
          (2) execution error -> {"success": False, "message": "<tool_name> got an <error>"}

        Args:
            tool_name: tool name (glob_files / grep / read_file / edit_file / write_file / bash).
            arguments: tool arguments, keyed as in the CODE_TOOLS schema properties.

        Returns:
            On success, the underlying tool function's raw dict.
            On failure, ``{"success": False, "message": "..."}``.
        """
        method_name = self._TOOL_METHOD_NAMES.get(tool_name)
        if method_name is None:
            return {
                "success": False,
                "message": f"Unknown Tool: {tool_name!r}. "
                           f"Available: {sorted(self._TOOL_METHOD_NAMES.keys())}",
            }

        try:
            real_tool = getattr(self, method_name)
        except AttributeError:
            return {"success": False, "message": f"Unknown Tool: {tool_name!r}."}

        try:
            result = real_tool(**arguments)
        except Exception as e:
            return {
                "success": False,
                "message": f"{tool_name} got an {type(e).__name__}: {e}",
            }

        return result


# ---------------------------------------------------------------------------
# Factory - build a tool_executor callback for AssistantAgent
# ---------------------------------------------------------------------------

def _simplify_output(result: Any) -> Any:
    """Post-process a tool result, lifting out the text an LLM actually reads.

    Every low-level tool returns a dict with an "output" key. That text carries the
    real information, so extracting it removes a layer of JSON nesting and makes the
    result easier for the model to consume.

    Rules:
      - dict containing "output" -> return that value (usually a string)
      - anything else -> returned unchanged
    """
    if isinstance(result, dict) and "output" in result:
        return result["output"]
    return result


def create_code_tool_executor(
    project_dir: Optional[str] = None,
) -> callable:
    """Create a callback conforming to the AssistantAgent tool_executor protocol.

    The returned function has signature ``(tool_name: str, tool_arguments: dict) -> Any``
    and can be handed straight to ``AssistantAgent(tool_executor=...)``.

    Supports the six code tools defined in CODE_READ_TOOLS + CODE_WRITE_TOOLS
    (glob_files / grep / read_file / edit_file / write_file / bash).

    Design principles (following the tool-execution style in debug.py):
      - **Pass-through arguments**: the arguments from the model's tool_call reach the
        underlying function as ``**kwargs`` with no intermediate destructuring, so no
        argument is ever dropped.
      - **Tiered error handling**:
        (1) unknown tool -> ``{"success": False, "message": "Unknown Tool: ..."}``
        (2) execution error -> ``{"success": False, "message": "<tool_name> got an <error>"}``
        Neither raises, letting the LLM decide what to do from the error text.
      - **Simplified results**: the "output" text is lifted out of the raw return
        value, reducing JSON nesting for the model.

    Args:
        project_dir: base directory for code-tool execution, used to resolve relative
                     paths. Defaults to the current working directory.

    Returns:
        A tool_executor callback for AssistantAgent.

    Usage::

        from reward_manager.catjudge.agent import (
            AssistantAgent, create_code_tool_executor,
        )
        from reward_manager.catjudge.tools.tools import (
            CODE_READ_TOOLS, CODE_WRITE_TOOLS,
        )

        agent = AssistantAgent(
            tools=CODE_READ_TOOLS + CODE_WRITE_TOOLS,
            tool_executor=create_code_tool_executor(project_dir="/path/to/project"),
            system_prompt="You are a coding assistant.",
            model="gemini-3-flash-preview",
        )

        result = agent.run(user_message="Read main.py and summarize what it does.")
    """
    executor = CodeToolsExecutor(project_dir=project_dir)

    # submit is AssistantAgent's built-in stop tool, short-circuited by the agent in
    # _execute_one_tool_call, so it never reaches tool_executor. Defensive fallback.
    _PASSTHROUGH_TOOLS = {"submit"}

    def _tool_executor(tool_name: str, tool_arguments: dict) -> Any:
        """Execute a single code tool and return its result.

        The tool_call arguments reach the underlying function unchanged through a
        CodeToolsExecutor method (**kwargs), with only project_dir injected. On
        success the output text is extracted; on failure a dict with message.
        """
        if tool_name in _PASSTHROUGH_TOOLS:
            return tool_arguments

        result = executor.execute(tool_name, tool_arguments)

        # execute() already wraps errors, so pass them through untouched.
        if isinstance(result, dict) and result.get("success") is False:
            return result

        return _simplify_output(result)

    return _tool_executor


# ---------------------------------------------------------------------------
# CLI - for standalone debugging
# ---------------------------------------------------------------------------
def main():
    """Command-line entry point taking a tool call in JSON form.

    This module imports ``code_tools/`` relatively, so it must be run with ``-m``;
    plain ``python executor.py`` fails with ``ImportError: attempted relative import
    with no known parent package``. In the sandbox ``/tests`` is already on sys.path:

        cd /tests && python -m reward_manager.catjudge.agent.executor \\
            glob_files '{"pattern": "**/*.py"}' --project-dir /workspace

    More examples (drop the ``python -m reward_manager.catjudge.agent.executor`` prefix):

        grep       '{"pattern": "def main", "file_type": "py"}'
        read_file  '{"file_path": "src/app.py", "limit": 50}'
        edit_file  '{"file_path": "src/app.py", "old_string": "old", "new_string": "new"}'
        bash       '{"command": "ls -la"}'
        write_file '{"file_path": "new.py", "content": "print(1)"}'
    """
    import argparse

    parser = argparse.ArgumentParser(description="CODE_TOOLS Executor CLI")
    parser.add_argument("tool_name", help="Tool name: glob_files / grep / read_file / edit_file / write_file / bash")
    parser.add_argument("arguments", help="Tool arguments as JSON string")
    parser.add_argument("--project-dir", default=None, help="Base directory for relative paths")
    args = parser.parse_args()

    arguments = json.loads(args.arguments)
    executor = CodeToolsExecutor(project_dir=args.project_dir)
    result = executor.execute(args.tool_name, arguments)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
