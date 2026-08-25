"""
catjudge.tools -- agent-facing tool layer

- ``CatJudgeService`` wraps every ``catjudge.env.client`` REST call as an
  agent-facing method, hiding plumbing such as session_id/server_url/timeout.
- ``PLAYWRIGHT_TOOLS`` is the list of OpenAI function-tool schemas matching
  ``CatJudgeService`` methods one-to-one, ready for LLM tool calling.
"""

from .service import CatJudgeService
from .tools import PLAYWRIGHT_TOOLS

__all__ =["CatJudgeService","PLAYWRIGHT_TOOLS"]
