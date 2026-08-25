# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Package overview

`catjudge` is a Python package for automated evaluation of web projects. It exposes two top-level features:

- **`catjudge.env`** — env management: a FastAPI server (virtual display pool + Playwright browser isolation + PyAutoGUI/Playwright atomic tools) plus a Python REST client. Web-project access is fully driven by `Project` schema fields passed through `/browser/open`.
- **`catjudge.free_explore`** — free-exploration QA agent: an LLM autonomously explores a single web project to discover bugs, with an optional second-round bug-confirm reproduction pass.

Import this package as `reward_manager.catjudge` — the repository root must be on `PYTHONPATH`. There is no `setup.py` / `pyproject.toml`; this is a source-only package.

## Module layout (the parts that matter)

```
catjudge/
├── env/
│   ├── server_manager.py   EnvServer: subprocess wrapper that starts/stops uvicorn
│   ├── client.py           REST client; every function takes server_url=, timeout=
│   └── server/             FastAPI app
│       ├── main.py         app factory
│       ├── config.py       module-level config (override BEFORE importing server)
│       ├── core/           display pool / session / browser manager / sidecar / recorder
│       ├── executors/      PyAutoGUI ProcessPoolExecutor (PyAutoGUI must run per-display)
│       ├── routers/        session / browser / pyautogui / playwright / a11y / batch / time / debug
│       ├── sidecar.js      Node Playwright JS driver
│       └── utils/          run_commands_in_display, wait_for_url_reachable, etc.
├── free_explore/
│   ├── judge.py            FreeExploreJudge (single project run)
│   ├── manager.py          FreeExploreManager (multi-project orchestration)
│   ├── schema.py           Project / Task pydantic models
│   ├── prompts.py          FREE_EXPLORE_PROMPT, BUG_CONFIRM_PROMPT
│   └── _internal_dispatch.py  runtime dispatch between openai_compatible and vllm v2 protocols
├── tools/
│   ├── service.py          CatJudgeService — convenience wrapper over client.*
│   └── tools.py            PLAYWRIGHT_TOOLS — OpenAI function-tool schemas mirroring service methods
└── llm/
    ├── openai_compatible_utils.py     OpenAI-compatible gateway backend
    └── vllm_serve_api_utils.py  vLLM serve backend
```

## Architecture: how the pieces fit together

The system is layered, top-down:

1. **`FreeExploreManager`** (multi-project) → spawns one **`FreeExploreJudge`** per project. Two concurrency modes:
   - Single-server: `server_url=` + `max_workers` ThreadPoolExecutor.
   - Multi-docker pool: `server_urls=[...]`; each project leases one server, concurrency equals pool size. `max_workers` is ignored in this mode.
2. **`FreeExploreJudge`** drives one LLM conversation against one `session_id`. It uses **`CatJudgeService`** (`tools/service.py`) as the agent-facing tool surface, and feeds the LLM with **`PLAYWRIGHT_TOOLS`** schemas (`tools/tools.py`) for tool-calling.
3. **`CatJudgeService`** wraps the **`client`** REST module (`env/client.py`) — every method becomes an HTTP call.
4. **`EnvServer`** is the subprocess wrapper that runs the FastAPI server (`env/server/main.py`) under uvicorn. **`workers` MUST stay at 1**: display pool and session registry are per-process state and are not shared across uvicorn workers.
5. The server's session model: each session owns a virtual display (Xvfb) from the display pool, an isolated Playwright browser context (via a Node sidecar), and a PyAutoGUI executor bound to that display. `set_up_commands` / `tear_down_commands` from `Project` run inside the session's display environment with `cwd=project_path`.

LLM backend selection is via `api_provider`: `"openai_compatible"` → `llm/openai_compatible_utils.py`, `"vllm"` → `llm/vllm_serve_api_utils.py` (the latter needs `vllm_base_url`). `_internal_dispatch.py` is the v2 protocol dispatcher used inside the judge.

## Conventions that bite if you forget them

- **No default paths on the server.** Historical `BASE_DIR` / `SCREENSHOT_DIR` / `VIDEO_DIR` / `HTML_DIR` are deleted. Screenshot / recording / `html_file` calls must pass **absolute paths**; the server does not fabricate save locations. The `/clear` endpoint and the client `clear()` function are also gone.
- **Web-project access is `Project`-only.** Pass `project_url` / `project_path` / `set_up_commands` / `tear_down_commands` and the server transparently brings the project up. Dev-server-style commands are auto-backgrounded; the server then polls `project_url` for reachability before Playwright opens it.
- **`html_file` mode**: only absolute paths or `http(s)://` / `file://` URLs. No relative-to-`HTML_DIR` resolution.
- **`FreeExploreManager.load_projects(project_list=[...])` is mandatory** — there is no pickle / argparse CLI loader anymore.
- **`enable_last_screenshot_only=True`** drops history screenshots to save tokens; default keeps them.
- **`enable_readtimeout_handle=True`** rolls back via the snapshot pool (size `max_snapshots`) and retries on read-timeout.

## Server config overrides

Two ways to override `env/server/config.py` values:

1. Mutate the module **before importing the server** (or before `EnvServer.start()` spawns it):
   ```python
   from reward_manager.catjudge.env.server import config
   config.DISPLAY_POOL_SIZE = 100
   config.GPU_RENDERING_ENABLED = True
   ```
2. Environment variables (subset):
   - `CATJUDGE_SERVER_LOG_FILE` — server log path; `""` disables file logging (stderr only).
   - `NODE_EXECUTABLE` — custom Node.js path for the Playwright sidecar.
   - `CATJUDGE_SERVER_IP` / `CATJUDGE_SERVER_PORT` — client-side defaults for `server_url` (default `127.0.0.1:7999`).

## System dependencies

Server host needs: `xvfb`, `ffmpeg`, `chrome` (path in `env/server/config.py::DEFAULT_CHROME_PATH`), `node` ≥ 18 (for the Playwright JS sidecar).

Python deps:
- Server: `fastapi`, `uvicorn`, `pydantic`, `playwright`, `pyautogui`, `Pillow`, `requests`
- Client: `requests`
- `free_explore`: `tqdm`, `jinja2`, `pandas` (via `llm/openai_compatible_utils.py`)

## Output layout produced by the judge

```
<log_dir>/<project_name>/
├── trajectory.json     full conversation trajectory + stats (images as path placeholders)
├── summary.json        machine-readable _get_summary() output
├── media/              test_<sid>_*.png, test_<sid>.mp4
└── (with bug_confirm) trajectory_confirm.json, media_confirm/
```

`FreeExploreManager` additionally writes `manager_detailed_report.json` and `manager_statistics_report.json` at `log_dir/`.

`summary["test"]["result"]` is one of `"PASS"` / `"NOT_PASS"` / `"Failed"`. `"Failed"` is the only retriable state (`rerun_failed=True` / `try_until_success=True`, max 5 rounds). `resume_from_checkpoint=True` skips projects whose `summary.json` already has a non-empty `result`.

## Bug report contract

`summary["test"]["bug_report"]` is parsed from a ```json``` fenced block in the agent's final message. Use `extract_bug_report(text)` (exported from the top-level package) to pull it out of any string. Schema and the `bug_confirm_report` schema are documented in `README.md` §2.7 — re-read that section before touching `prompts.py` or anything that consumes bug reports.

## Design constraints

The server holds no default output directories. Screenshot/recording/playwright routers require an explicit `path`; `html_file` accepts only absolute paths or `http(s)://` / `file://` URLs. Thread paths through `Project` fields or explicit absolute paths.
