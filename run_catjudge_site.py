from reward_manager.catjudge import EnvServer, FreeExploreJudge

SITE = "/workspace/catjudge/reward_manager/catjudge/250-ghazal-hr"

with EnvServer(port=7999) as srv:
    judge = FreeExploreJudge(
        session_id="site2501",
        log_dir="/workspace/catjudge/catjudge_logs/site250",
        project_info={
            "project_name": "250-ghazal-hr",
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
        model="nvidia/nemotron-3.5-super-vl",
        server_url=srv.url,
        max_iter=-1,
    )
    summary = judge.run()
    print(summary["test"]["result"])       # "PASS" | "NOT_PASS" | "Failed"
    print(summary["test"]["bug_report"])