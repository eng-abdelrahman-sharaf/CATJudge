import random
import uuid
from pathlib import Path

from reward_manager.catjudge import EnvServer, FreeExploreJudge


def new_log_dir(base):
    """Return base with a UUID suffix for concurrent execution."""
    base = Path(base)
    while True:
        unique_id = uuid.uuid4().hex[:8]
        path = base.with_name(f"{base.name}_{unique_id}")
        if not path.exists():
            path.mkdir(parents=True)
            return path


SAMPLES_DIR = Path("/workspace/catjudge/samples")
samples = sorted([p for p in SAMPLES_DIR.iterdir() if p.is_dir() and "clean" not in p.name])
if not samples:
    raise RuntimeError(f"No buggy sample directories found in {SAMPLES_DIR}")

selected = random.choice(samples)
SITE = str(selected)
sample_name = selected.name

log_dir = new_log_dir(f"/workspace/catjudge/catjudge_logs/{sample_name}")
session_id = log_dir.name.replace("_", "")
print(f"Selected sample: {sample_name}")
print(f"Logs: {log_dir}")

with EnvServer(port=7999) as srv:
    judge = FreeExploreJudge(
        session_id=session_id,
        log_dir=str(log_dir),
        project_info={
            "project_name": sample_name,
            "project_path": SITE,
            "project_prompt": (
                "Ghazal HR is a web HR portal for a university faculty. Employees sign in with a "
                "14-digit national ID and a password or one-time code, request leave and permits, "
                "and follow their attendance. Managers and HR approve requests through multi-stage "
                "approval paths and manage employees and departments; administrators manage users, "
                "roles and the audit trail. Arabic first with an English switch. "
                "Test accounts and the expected behaviour are in project_doc/project_doc.md."
            ),
            "project_url": "http://localhost:9550",
            "set_up_commands": [
                f"cd {SITE} && (python3 -m pip install -q -r source/requirements.txt || python3 -m pip install -q --break-system-packages -r source/requirements.txt)",
                "rm -rf /tmp/ghazal_hr_data && mkdir -p /tmp/ghazal_hr_data",
                f"DATA_DIR=/tmp/ghazal_hr_data python3 -m gunicorn --daemon --chdir {SITE}/source --workers 1 --bind 0.0.0.0:9550 --error-logfile /tmp/ghazal_hr.log app:app",
                "for i in $(seq 1 90); do python3 -c \"import urllib.request as u; u.urlopen('http://127.0.0.1:9550/health', timeout=2)\" 2>/dev/null && break; sleep 1; done",
            ],
            "tear_down_commands": [
                "pkill -f 'bind 0.0.0.0:[9]550' || true",
                "rm -rf /tmp/ghazal_hr_data",
            ],
        },
        model="google/gemini-3.1-flash-lite",
        server_url=srv.url,
        max_iter=-1,
    )
    summary = judge.run()
    print(summary["test"]["result"])       # "PASS" | "NOT_PASS" | "Failed"
    print(summary["test"]["bug_report"])
