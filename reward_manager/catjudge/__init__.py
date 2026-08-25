"""
catjudge -- automated evaluation toolkit for web projects.

- ``catjudge.env``: env management (``EnvServer`` process wrapper, ``client``
  REST client, ``server`` FastAPI subpackage). Web projects are accessed purely
  through ``Project`` schema fields.
- ``catjudge.agent``: general multi-turn conversation agent plus code tool backends.
- ``catjudge.free_explore``: free-exploration QA agent; exports ``Project`` / ``Task``.
"""

from .env import EnvServer, client
from .free_explore import (
    FreeExploreJudge,
    FreeExploreManager,
    Project,
    Task,
    extract_bug_report,
)

__all__ = [
    "EnvServer",
    "client",
    "FreeExploreJudge",
    "FreeExploreManager",
    "Project",
    "Task",
    "extract_bug_report",
]
