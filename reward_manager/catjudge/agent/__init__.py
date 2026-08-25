"""
catjudge.agent - general-purpose multi-turn conversation agent and its code-tool backend.

``AssistantAgent`` talks to the LLM gateway directly (``OPENAI_COMPATIBLE_URL``);
retries and backoff are owned by ``llm/openai_compatible_utils``. Tool schemas are
reused from ``catjudge.tools.tools`` (``CODE_READ_TOOLS`` / ``CODE_WRITE_TOOLS``)
rather than redefined here.

For doc generation, the external prompt file (.md) is the single source of truth for
the documentation spec; the system prompt in ``prompts.py`` only sets the role.
"""

from .assistant import AssistantAgent
from .executor import CodeToolsExecutor, create_code_tool_executor
from .prompts import DOC_GEN_SYSTEM_PROMPT, SYSTEM_PROMPT_V1

__all__ = [
    "AssistantAgent",
    "CodeToolsExecutor",
    "create_code_tool_executor",
    "DOC_GEN_SYSTEM_PROMPT",
    "SYSTEM_PROMPT_V1",
]
