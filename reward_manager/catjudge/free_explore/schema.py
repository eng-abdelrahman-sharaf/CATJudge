"""
catjudge.free_explore.schema -- Project / Task pydantic models

The server reaches a web project purely through ``Project`` fields
(``project_path`` / ``project_url`` / ``set_up_commands`` /
``tear_down_commands``), which are passed straight to ``/browser/open``. No
"default directory" is assumed anywhere.

``Task`` exists only for pickle-deserialization compatibility: free explore does
not use the task level, and ``Project.tasks`` is ignored once loaded.
"""

from typing import List ,Optional

from pydantic import BaseModel


class Task (BaseModel ):
    """Required to unpickle a Project, which carries tasks: List[Task].

    Free explore never uses Task; this exists only for pickle compatibility.
    """

    task_name :str
    test_case :str
    expected_result :Optional [str ]=None


class Project (BaseModel ):
    project_name :str
    project_path :str
    project_prompt :str
    project_url :Optional [str ]=None
    set_up_commands :Optional [List [str ]]=None
    tear_down_commands :Optional [List [str ]]=None
    tasks :Optional [List [Task ]]=None # present in the pickle, ignored after load
