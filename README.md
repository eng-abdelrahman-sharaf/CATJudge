# CatJudge

An automated evaluation toolkit for web projects. An LLM agent explores a running web
app on an isolated virtual display, finds bugs, and reports them in a structured form.

CatJudge ships three composable pieces:

| Module | What it does |
|---|---|
| `catjudge.env` | A FastAPI server managing parallel browser sessions on Xvfb virtual displays, exposing PyAutoGUI (OS-level input) and Playwright (DOM/CDP) over REST — plus a Python client and a process wrapper (`EnvServer`). |
| `catjudge.free_explore` | The free-exploration QA agent: an LLM drives one web project autonomously to discover bugs, with an optional second-round reproduction pass. |
| `catjudge.agent` | A general multi-turn tool-calling agent (`AssistantAgent`) with a six-tool code backend (glob / grep / read / edit / write / bash). |

## Requirements

- Python 3.12
- **System**: Xvfb (virtual displays), a Chromium/Chrome build, ffmpeg (screen recording),
  Node.js (for the CDP sidecar), and optionally ripgrep (the code tools fall back to a
  pure-Python implementation without it)
- **Python**: `fastapi`, `uvicorn`, `pydantic` (v2), `playwright`, `pyautogui`, `Pillow`,
  `requests`, `aiohttp`, `jinja2`, `pandas`, `tqdm`

There is no `setup.py` / `pyproject.toml` — this is a source-only package. Put the
repository root on `PYTHONPATH` and import it as `reward_manager.catjudge`.

### Container image

Assembling all of the above by hand is tedious, so [`Dockerfile`](Dockerfile) builds an
image with the full environment: Xvfb, Playwright's bundled Chromium, ffmpeg, Node 22,
Python 3.12 with every dependency, plus JDK 17 and .NET 8 for projects that need them.

```bash
docker build -t catjudge .
docker run --rm -it -v "$PWD:/workspace/catjudge" catjudge
# add --gpus all for hardware-accelerated rendering
```

The image provides the *environment*, not this package — mount or copy the source in,
as above, and set `PYTHONPATH` accordingly. `CATJUDGE_CHROME_PATH` should point at
`$DEFAULT_CHROME_PATH` (`/opt/.cache/ms-playwright/default-chrome`), a stable symlink
to the bundled Chromium.

## Quick start

```bash
# For Docker:
export PYTHONPATH=/workspace/catjudge:$PYTHONPATH
export CATJUDGE_CHROME_PATH=$DEFAULT_CHROME_PATH  # /opt/.cache/ms-playwright/default-chrome
export OPENAI_COMPATIBLE_URL=...                 # your LLM endpoint
export OPENAI_COMPATIBLE_API_KEY=...             # your API key

# For native (non-Docker):
export PYTHONPATH=/path/to/this/repo:$PYTHONPATH
export CATJUDGE_CHROME_PATH=/path/to/chrome      # required
export OPENAI_COMPATIBLE_URL=...                 # your LLM endpoint
export OPENAI_COMPATIBLE_API_KEY=...             # your API key
```

### 1. Generate the project documentation

The judge grades a project against its documentation, which it reads from
`<project_path>/project_doc/project_doc.md` on the first turn. Produce that (plus the
`meta_data.json` describing how to launch the project) with:

```bash
python -m tools.generate_project_doc \
    --src   /abs/path/to/project/src \
    --out   /abs/path/to/project/project_doc \
    --project-dir /abs/path/to/project \
    --model <model-name>
```

An agent reads the source with its own glob/grep/read tools and writes both files. The
spec it follows is [`tools/doc_generation_prompt.md`](tools/doc_generation_prompt.md) —
edit that file to change what the documentation must contain. Exit code 0 means both
deliverables were written and validated; 20 means one is missing or malformed (they are
never fabricated), 21 means the agent could not run.

You can skip this step and hand-write the two files instead.

### 2. Run the judge

```python
from reward_manager.catjudge import EnvServer, FreeExploreJudge

with EnvServer(port=7999) as srv:
    judge = FreeExploreJudge(
        session_id="demo0001",
        log_dir="/abs/path/logs/exp1",
        project_info={
            "project_name": "my-todo-app",
            "project_path": "/abs/path/to/project",
            "project_prompt": "A todo app with add/complete/delete.",
            "project_url": "http://localhost:5173",
            "set_up_commands": ["pnpm install", "pnpm run dev"],
            "tear_down_commands": ["pkill -f 'pnpm run dev'"],
        },
        model=YOUR_MODEL,
        server_url=srv.url,
        max_iter=30,
    )
    summary = judge.run()
    print(summary["test"]["result"])       # "PASS" | "NOT_PASS" | "Failed"
    print(summary["test"]["bug_report"])
```

The server can also be run directly:

```bash
python -m uvicorn reward_manager.catjudge.env.server.main:app --host 0.0.0.0 --port 7999
curl http://localhost:7999/health
```

## Configuration

All configuration is environment-driven; nothing is hardcoded to a particular host.

| Variable | Default | Purpose |
|---|---|---|
| `CATJUDGE_CHROME_PATH` | `chrome` | Chromium/Chrome executable. Set this. |
| `CATJUDGE_GPU_RENDERING` | off | `1`/`true` enables GPU rendering (ANGLE + EGL); otherwise SwiftShader software rendering. |
| `CATJUDGE_PROXY_SERVER` | — | Browser egress proxy. Unset means direct connection. |
| `CATJUDGE_INSTALL_PROXY` | — | Proxy injected into dependency-install commands only. |
| `CATJUDGE_SERVER_IP` | `127.0.0.1` | Default server host used by the client. |
| `CATJUDGE_SERVER_PORT` | `7999` | Default server port used by the client. |
| `CATJUDGE_SERVER_LOG_FILE` | — | Server log file. Unset/empty disables file logging. |
| `NODE_EXECUTABLE` | `node` | Node binary for the CDP sidecar. |
| `OPENAI_COMPATIBLE_URL` | — | Chat-completions endpoint of the LLM gateway. |
| `OPENAI_COMPATIBLE_API_KEY` | — | Bearer token for that endpoint. |
| `CATJUDGE_VLLM_BASE_URL` | `http://localhost:8000` | Self-hosted vLLM serve endpoint (`api_provider="vllm"`). |
| `CATJUDGE_TEMP_BATCH_DIR` | system temp | Checkpoint directory for batched LLM requests. |
| `CATJUDGE_CATTEST_PKL` | `data/dev/cattest.pkl` | Test dataset for the e2e smoke test. |

### LLM backends

Any OpenAI-compatible chat-completions endpoint works. Pick one per run with
`api_provider`:

| `api_provider` | Reads | Notes |
|---|---|---|
| `"openai_compatible"` (default) | `OPENAI_COMPATIBLE_URL`, `OPENAI_COMPATIBLE_API_KEY` | Any OpenAI-compatible gateway or vendor API. |
| `"vllm"` | `CATJUDGE_VLLM_BASE_URL` (or the `vllm_base_url` argument) | Self-hosted vLLM serve. |

Both paths return identical usage accounting — prompt, completion, cache-read and
cache-write tokens are tracked separately, so cached input is not silently dropped
from cost totals.

## Layout

```
reward_manager/catjudge/
├── env/                  Environment management
│   ├── client.py           REST client covering every endpoint
│   ├── server_manager.py   EnvServer — spawn / health-check / stop
│   └── server/             FastAPI app
│       ├── core/             display pool, Xvfb, sessions, browser, recorder, watchdog
│       ├── routers/          session, batch, browser, pyautogui, playwright, a11y,
│       │                     time_control, debug
│       ├── executors/        ProcessPoolExecutor isolation for PyAutoGUI
│       └── models/           Pydantic v2 request/response models
├── free_explore/         QA agent: judge, manager, prompts, schema
├── agent/                AssistantAgent + code_tools/ (six tools)
├── llm/                  openai_compatible_utils · vllm_serve_api_utils
├── tools/                Agent-facing tool surface and OpenAI tool schemas
└── tests/                End-to-end smoke test

tools/
├── generate_project_doc.py     doc-generation driver (step 1 above)
└── doc_generation_prompt.md    the spec it feeds to the model
```

Per-module details, the full endpoint reference, and the bug-report schema live in
[`reward_manager/catjudge/README.md`](reward_manager/catjudge/README.md).

> **Note:** the time-control functionality is not usable in practice. The
> endpoints and client methods are present and documented, but do not rely on
> them — treat that part of the surface as unsupported.

## Design notes

**Session isolation.** Each session owns an Xvfb display (`:100`–`:149` by default), a
daemon thread with its own asyncio event loop, and optionally a private Playwright
browser and ffmpeg recorder — so sessions run genuinely in parallel.

**Two automation backends.** PyAutoGUI runs in a `ProcessPoolExecutor` because it reads
`DISPLAY` at process level and caches Xlib connections in module state; Playwright
operations are dispatched onto each session's own event loop so one session cannot block
another.

**No implicit paths.** The server holds no default screenshot/recording/HTML
directories. Every path is supplied explicitly, either through `Project` fields
(`project_path`, `project_url`, `set_up_commands`, `tear_down_commands`) or per-request
parameters.

## Dataset

Evaluation datasets are distributed separately on [HuggingFace](https://huggingface.co/datasets/Aisaka013/CATTest) and are not tracked in
this repository. Point the smoke test at one with `CATJUDGE_CATTEST_PKL`, or drop it at
`data/dev/cattest.pkl`.
