"""
catjudge.free_explore -- free-exploration QA agent

Two public entry points:

- ``FreeExploreJudge``: runs one explore pass over a single project (plus an
  optional second bug-confirm round) and returns a structured summary dict.
- ``FreeExploreManager``: multi-project orchestrator supporting single-server
  concurrency, a multi-docker IP pool, and resume / rerun / try-until-success.
  Each project runs in its own ``FreeExploreJudge``.

Data models:

- ``Project``: project metadata. Every field is passed through the catjudge
  server's ``/browser/open`` and ``/session/close`` to the web project instance.
- ``Task``: pickle-deserialization compatibility placeholder only; free explore
  ignores the task level.
"""

from .judge import FreeExploreJudge, extract_bug_report
from .manager import FreeExploreManager
from .schema import Project, Task

__all__ = [
    "FreeExploreJudge",
    "FreeExploreManager",
    "Project",
    "Task",
    "extract_bug_report",
]
