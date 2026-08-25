"""
End-to-end smoke test:
- Read the first record from cattest.pkl. The dataset is distributed separately
  on HuggingFace, not in this repo; give its path as the first CLI argument or
  via the CATJUDGE_CATTEST_PKL env var.
- The pickled objects are the original project's pydantic Project (with a nested
  Task), so identically named schemas must exist before unpickling. The catjudge
  versions have identical fields and are reused directly.
- Start an EnvServer, run FreeExploreJudge once (max_iter=1, no bug confirm).
- Check that summary.json is written and structurally valid.

Never modifies any source pkl file.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import sys
import time
import uuid
from pathlib import Path

# Put the repo root on sys.path so reward_manager.catjudge is importable.
REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

# The pickled Project carries tasks: List[Task], so both classes must exist in
# this process. The catjudge ones have identical fields, so reuse them.
from reward_manager.catjudge import (
    EnvServer,
    FreeExploreJudge,
    Project,
    Task,
)

# pickle resolves classes by __module__ + qualname, and the pkl was written under
# the original project's ``free_explore`` module. Alias it in sys.modules so
# pickle.load finds the equivalent local schema.
import reward_manager.catjudge.free_explore.schema as _schema
sys.modules.setdefault("free_explore", _schema)
sys.modules.setdefault("__main__", sys.modules[__name__])
# Also expose the classes in this module's globals, in case the pkl was written
# with module == "__main__".
globals()["Project"] = Project
globals()["Task"] = Task


# The dataset ships separately on HuggingFace, so the caller supplies the path:
# CLI positional arg > CATJUDGE_CATTEST_PKL env var > in-repo data/dev/cattest.pkl.
PKL_ENV_VAR = "CATJUDGE_CATTEST_PKL"
DEFAULT_PKL_PATH = REPO_ROOT / "data" / "dev" / "cattest.pkl"


def resolve_pkl_path(argv: list[str] | None = None) -> Path:
    """Resolve the cattest pkl path from argv, env var, or the in-repo default."""
    argv = sys.argv[1:] if argv is None else argv
    positional = [a for a in argv if not a.startswith("-")]
    if positional:
        return Path(positional[0]).expanduser()
    env_value = os.environ.get(PKL_ENV_VAR)
    if env_value:
        return Path(env_value).expanduser()
    return DEFAULT_PKL_PATH


def load_first_project(pkl_path: Path) -> Project:
    if not pkl_path.is_file():
        raise FileNotFoundError(
            f"cattest pkl not found: {pkl_path}\n"
            f"The dataset is distributed separately (HuggingFace), not in this repo.\n"
            f"Point this test at it via:\n"
            f"  {PKL_ENV_VAR}=/path/to/cattest.pkl python -m "
            f"reward_manager.catjudge.tests.test_e2e_cattest_first\n"
            f"or pass the path as the first argument."
        )
    with open(pkl_path, "rb") as f:
        raw = pickle.load(f)
    assert isinstance(raw, list) and len(raw) > 0, "pkl should be a non-empty list"
    p = raw[0]
    # Rebuild instead of reusing the pkl object, to guarantee the local schema type.
    return Project(
        project_name=p.project_name,
        project_path=p.project_path,
        project_prompt=p.project_prompt,
        project_url=getattr(p, "project_url", None),
        set_up_commands=getattr(p, "set_up_commands", None),
        tear_down_commands=getattr(p, "tear_down_commands", None),
    )


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    log = logging.getLogger("e2e")

    pkl_path = resolve_pkl_path()
    log.info("Loading first project from %s", pkl_path)
    proj = load_first_project(pkl_path)
    log.info("Project: name=%s url=%s path=%s",
             proj.project_name, proj.project_url, proj.project_path)
    log.info("  set_up_commands=%s", proj.set_up_commands)
    log.info("  tear_down_commands=%s", proj.tear_down_commands)

    # project_doc/project_doc.md is what free_explore injects on the first turn.
    doc_path = os.path.join(proj.project_path, "project_doc", "project_doc.md")
    log.info("Project doc exists? %s (%s)", os.path.isfile(doc_path), doc_path)

    # Start the EnvServer.
    log_root = "/tmp/catjudge_e2e_test"
    os.makedirs(log_root, exist_ok=True)
    server_log = os.path.join(log_root, "server.log")
    log.info("Starting EnvServer (log=%s) ...", server_log)
    srv = EnvServer(host="127.0.0.1", port=17999, log_file=server_log)
    srv.start(wait_for_ready=True, ready_timeout=120.0)
    log.info("EnvServer healthy at %s", srv.url)
    log.info("  /health: %s", srv.health())

    try:
        session_id = uuid.uuid4().hex[:12]
        judge = FreeExploreJudge(
            session_id=session_id,
            log_dir=log_root,
            project_info={
                "project_name": proj.project_name,
                "project_path": proj.project_path,
                "project_prompt": proj.project_prompt,
                "project_url": proj.project_url,
                "set_up_commands": proj.set_up_commands,
                "tear_down_commands": proj.tear_down_commands,
            },
            model="aws.claude-opus-4.5",
            api_provider="openai_compatible",
            max_iter=1,  # e2e smoke: stop after one round
            tool_execution_interval=0.5,
            enable_time_control=False,
            enable_debug_log=False,
            enable_last_screenshot_only=True,
            server_url=srv.url,
            screenshot_backend="playwright",
            enable_bug_confirm=False,
        )

        log.info("[%s] Running FreeExploreJudge (max_iter=1) ...", proj.project_name)
        t0 = time.time()
        summary = judge.run()
        elapsed = time.time() - t0
        log.info("[%s] judge.run() returned in %.1fs", proj.project_name, elapsed)

        # Check the outputs.
        proj_log_dir = os.path.join(log_root, proj.project_name)
        summary_path = os.path.join(proj_log_dir, "summary.json")
        trajectory_path = os.path.join(proj_log_dir, "trajectory.json")
        assert os.path.isfile(summary_path), f"summary.json not written: {summary_path}"
        assert os.path.isfile(trajectory_path), f"trajectory.json not written: {trajectory_path}"

        with open(summary_path) as f:
            written = json.load(f)
        # Structural assertions.
        assert "test" in written and "cost" in written and "tools" in written
        assert "total_iter" in written["test"]

        print("\n========== Summary ==========")
        print(json.dumps({
            "project_name": proj.project_name,
            "test": {
                "result": summary["test"]["result"],
                "total_iter": summary["test"]["total_iter"],
                "summary_head": (summary["test"]["summary"] or "")[:200],
                "bug_count": summary["test"]["bug_count"],
            },
            "cost": summary["cost"],
            "tools_total_calls": summary["tools"]["total_calls"],
            "output_paths": {
                "summary": summary_path,
                "trajectory": trajectory_path,
                "media_dir": os.path.join(proj_log_dir, "media"),
            },
        }, indent=2, ensure_ascii=False))
        print("=============================\n")

        return 0

    finally:
        log.info("Stopping EnvServer ...")
        srv.stop(timeout=15.0)
        log.info("EnvServer stopped.")


if __name__ == "__main__":
    sys.exit(main())
