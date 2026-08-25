# catjudge

面向 web 项目的自动化评测软件包。

当前包含两个 feature 模块：

- **`catjudge.env`** — env 管理模块。封装 FastAPI 服务端（虚拟显示池 + Playwright 浏览器隔离 + PyAutoGUI/Playwright 工具）以及 Python REST 客户端，对 web 项目的访问完全通过 `Project` schema 字段透传。
- **`catjudge.free_explore`** — 自由探索式 QA 代理。在单个 web 项目上由 LLM 自主探索发现 bug，可选二轮 bug confirm 复现验证。

---

## 安装与依赖

包以 `reward_manager.catjudge` 导入，需把仓库根目录加到 `PYTHONPATH`（或在仓库根目录下执行）。

运行时依赖：

| 用途 | 依赖 |
|---|---|
| 服务端 | `fastapi`, `uvicorn`, `pydantic`, `playwright`, `pyautogui`, `Pillow`, `requests` |
| 客户端 | `requests` |
| 服务端虚拟显示 | 系统装好 `xvfb`, `ffmpeg`, `chrome`（浏览器路径由 `CATJUDGE_CHROME_PATH` 指定） |
| Playwright JS sidecar | `node` ≥ 18，Playwright 内置的 JS driver |
| free_explore | `tqdm`, `jinja2`, `pandas`（来自 `llm/openai_compatible_utils.py`） |

---

## 顶层 API 一览

```python
from reward_manager.catjudge import (
    EnvServer,            # 进程级服务器管理
    client,               # REST 客户端模块
    FreeExploreJudge,     # 单 project 探索代理
    FreeExploreManager,   # 多 project 编排
    Project, Task,        # 数据模型
)
```

---

## Feature 1: env 管理模块

### 1.1 一行起服务

```python
from reward_manager.catjudge import EnvServer, client

with EnvServer(host="0.0.0.0", port=7999) as srv:
    # 进程已起、/health 已就绪
    print(srv.health())
    # 后续操作通过 client 调用，server_url 用 srv.url
    client.session_create(task_name="demo", server_url=srv.url)
    ...
# with 退出时自动 SIGTERM 关闭子进程
```

手动控制版本：

```python
srv = EnvServer(port=7999, log_file="/tmp/catjudge_server.log")
srv.start(wait_for_ready=True, ready_timeout=60.0)
try:
    ...
finally:
    srv.stop(timeout=10.0)
```

### 1.2 `EnvServer` 构造参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `host` | `"0.0.0.0"` | uvicorn bind 地址 |
| `port` | `7999` | uvicorn bind 端口 |
| `log_file` | `None` | 服务端日志路径；传 `""` 完全禁用文件日志（仅 stderr）；`None` 走默认 `<LOG_DIR>/server.log` |
| `workers` | `1` | uvicorn workers。**注意：必须保持 1**（display pool / session 注册表是进程内状态，不跨 worker 共享） |
| `python_executable` | `sys.executable` | 拉起子进程使用的 Python |
| `extra_env` | `None` | 额外环境变量字典 |

### 1.3 接口方法

```python
srv.start(wait_for_ready=True, ready_timeout=60.0, ready_poll_interval=0.5)
srv.stop(timeout=10.0)
srv.wait_for_ready(timeout=60.0, interval=0.5)
srv.health()              # 单次 /health（不轮询）
srv.is_running()          # bool
srv.url                   # http://<host>:<port>，host 为 0.0.0.0 时返回 127.0.0.1
```

### 1.4 client 模块

`reward_manager.catjudge.env.client` 涵盖服务端全部 REST 接口，所有函数都接收 `server_url=` 和 `timeout=` 关键字参数。常用入口：

```python
from reward_manager.catjudge import client

# Health
client.health(server_url=URL)

# Session
client.session_create(task_name="demo", session_id="sess-001", server_url=URL)
client.session_close(session_id="sess-001", tear_down_commands=[...], server_url=URL)
client.sessions_list(server_url=URL)
client.session_batch_create(task_names=[...], server_url=URL)
client.session_batch_close(session_ids=[...], server_url=URL)

# Browser（通过 Project schema 字段透传打开项目）
client.browser_open(
    session_id="sess-001",
    project_url="http://localhost:3000",      # 优先于 html_file
    project_path="/abs/path/to/project",      # set_up/tear_down 命令的 cwd
    set_up_commands=["pnpm install", "pnpm run dev"],
    proxy_server="http://proxy:8080",         # 可选
    server_url=URL,
)
client.browser_close(session_id="sess-001", server_url=URL)
client.browser_status(session_id="sess-001", server_url=URL)

# Playwright 原子操作
client.playwright_click(session_id, selector="#btn", server_url=URL)
client.playwright_fill(session_id, value="hello", selector="#name", server_url=URL)
client.playwright_screenshot(session_id, path="/abs/path/shot.png", server_url=URL)
# ... type / select / check / hover / press / drag / scroll / mouse_* / wait / etc.

# PyAutoGUI 原子操作
client.pyautogui_screenshot(session_id, path="/abs/path/shot.png", server_url=URL)
client.pyautogui_click(session_id, x=100, y=200, server_url=URL)
# ... move_to / drag_to / scroll / type_text / press / hotkey / key_down / key_up

# 录像
client.recording_control(session_id, "start", custom_path="/abs/path/clip.mp4", server_url=URL)
client.recording_control(session_id, "stop", server_url=URL)

# A11y
client.a11y_tree(session_id, server_url=URL)
client.a11y_parsed(session_id, clean_tree=True, server_url=URL)
client.a11y_locate(session_id, role="button", name="Submit", server_url=URL)
client.cdp_execute(session_id, method="DOM.getDocument", server_url=URL)
client.js_execute(session_id, script="return document.title", server_url=URL)

# Time control
client.time_pause(session_id, server_url=URL)
client.time_resume(session_id, server_url=URL)
client.time_fast_forward(session_id, milliseconds=5000, server_url=URL)

# Debug log（服务端 / 客户端 双向控制）
client.set_server_debug_log(True, server_url=URL)
client.set_client_debug_log(True)
client.set_client_log_file("/abs/path/client.log")
```

默认 `server_url` 来自 `client.DEFAULT_SERVER_URL`（`http://${CATJUDGE_SERVER_IP:-127.0.0.1}:${CATJUDGE_SERVER_PORT:-7999}`，也可通过环境变量覆盖）。

### 1.5 web 项目访问约定

服务器**不再持有任何"默认目录"**（历史的 `BASE_DIR / SCREENSHOT_DIR / VIDEO_DIR / HTML_DIR` 已删除）。要打开一个 web 项目：

1. 用 `Project` schema 描述项目元数据（见下文 §2.2）
2. 把 `project_url / project_path / set_up_commands / tear_down_commands` 透传给 `browser_open`
3. 服务端会：在 session display 环境下执行 `set_up_commands`（dev server 类命令自动后台化）→ 轮询 `project_url` health check → Playwright 打开 URL
4. `session_close` 时同样在 display 环境下执行 `tear_down_commands`

截图 / 录像的 `path` / `custom_path` 必须**显式由调用方提供绝对路径**——服务器不再编造默认保存位置。

### 1.6 直接用 CatJudgeService（不走 REST 包装层）

想在自己的 agent 代码里更方便地调工具，可以直接用 `CatJudgeService`（free_explore 内部也用它）：

```python
from reward_manager.catjudge.tools import CatJudgeService, PLAYWRIGHT_TOOLS

svc = CatJudgeService(server_url="http://127.0.0.1:7999")
svc.setup(
    task_name="demo",
    project_url="http://localhost:3000",
    project_path="/abs/path/to/project",
    set_up_commands=["npm install", "npm run dev"],
    tear_down_commands=["pkill -f 'npm run dev'"],
)
try:
    svc.playwright_click(selector="#btn")
    svc.playwright_fill(value="hello", selector="#name")
    svc.playwright_screenshot(path="/abs/path/after_fill.png")
    state = svc.read_canvas_state(capture_pixels=False)
finally:
    svc.teardown()
```

`PLAYWRIGHT_TOOLS` 是与 `CatJudgeService` 方法一一对应的 OpenAI function tool schema 列表，可直接喂给 LLM 做 tool calling。

---

## Feature 2: free_explore 自由探索

### 2.1 概念

- **单个 project = 一次探索**：无 task 层级、无 test case、无 expected result
- Agent 拿到 `project_path/project_doc/project_doc.md` 的项目文档后自主探索网页
- 最终输出结构化 bug report（JSON）+ PASS / NOT_PASS 二元判定
- 可选 **bug confirm 二轮**：第二个 agent 在 fresh session 上按 steps_to_reproduce 复现每个 bug，给出 confirmed / rejected

### 2.2 数据模型

```python
from reward_manager.catjudge import Project, Task

p = Project(
    project_name="my-todo-app",
    project_path="/abs/path/to/project",          # set_up/tear_down cwd
    project_prompt="A simple todo app...",        # 备用文本，free_explore 实际读取 project_doc/project_doc.md
    project_url="http://localhost:3000",          # 若为 None 则尝试 <project_name>.html 静态文件
    set_up_commands=["pnpm install", "pnpm run dev"],
    tear_down_commands=["pkill -f 'pnpm run dev'"],
)

# Task 仅 pickle 反序列化兼容性占位，free_explore 不使用
```

### 2.3 跑单个 project（FreeExploreJudge）

适合调试、单测、或自己写编排逻辑的场景：

```python
from reward_manager.catjudge import EnvServer, FreeExploreJudge

with EnvServer(port=7999) as srv:
    judge = FreeExploreJudge(
        session_id="abc123",
        log_dir="/abs/path/logs/exp1",            # 输出到 <log_dir>/<project_name>/
        project_info={
            "project_name": "my-todo-app",
            "project_path": "/abs/path/to/project",
            "project_prompt": "...",
            "project_url": "http://localhost:3000",
            "set_up_commands": ["pnpm install", "pnpm run dev"],
            "tear_down_commands": ["pkill -f 'pnpm run dev'"],
        },
        model="aws.claude-opus-4.5",
        api_provider="openai_compatible",                    # "openai_compatible" 或 "vllm"
        max_iter=30,
        screenshot_backend="playwright",          # "playwright" 或 "pyautogui"
        server_url=srv.url,
        enable_bug_confirm=False,                 # 是否跑二轮 bug confirm
    )
    summary = judge.run()                         # 返回 dict
    print(summary["test"]["result"])              # "PASS" | "NOT_PASS" | "Failed"
    print(summary["test"]["bug_count"])
```

输出结构：

```
<log_dir>/<project_name>/
├── trajectory.json              完整对话轨迹 + stats（图片以路径占位）
├── summary.json                 _get_summary() 输出，机器可读
├── media/
│   ├── test_<sid>_initial.png
│   ├── test_<sid>_1.png ...
│   └── test_<sid>.mp4
└── (bug_confirm 开启时)
    ├── trajectory_confirm.json
    └── media_confirm/
```

`summary` 字典结构：

```python
{
    "test": {
        "total_iter": "12/30",
        "summary": "...(含 ```json bug_report 代码块)",
        "result": "NOT_PASS",
        "bug_report": {"exploration_summary": "...", "bugs": [...]},
        "bug_count": 3,
        # 仅 enable_bug_confirm 时存在：
        "bug_confirm_report": {...},
        "confirmed_bug_count": 2,
    },
    "cost": {
        "total_requests": {"ideal": 12, "actual": 13},
        "total_tokens": {...},
        "total_time": {"total_time": 245.3, "agent_workflow_time": 230.1},
        "rpm": 3.2,
    },
    "tools": {
        "total_calls": 24,
        "tool_frequency": {"playwright_click": 8, ...},
    },
}
```

### 2.4 `FreeExploreJudge` 构造参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `session_id` | — | 必填，CatJudge session 标识（推荐 `uuid.uuid4().hex[:12]`） |
| `log_dir` | — | 必填，输出根目录；judge 在其下创建 `<project_name>/` 子目录 |
| `project_info` | — | 必填，dict，至少含 `project_name` / `project_path` / `project_prompt`，可选 `project_url` / `set_up_commands` / `tear_down_commands` |
| `model` | `"aws.claude-opus-4.5"` | LLM 模型 |
| `api_provider` | `"openai_compatible"` | `"openai_compatible"` 或 `"vllm"` |
| `vllm_base_url` | `None` | 仅 vllm 后端生效 |
| `max_iter` | `30` | agent 最大迭代次数；`-1` 表示无限 |
| `max_snapshots` | `1` | snapshot 池大小（用于 read-timeout 重试时回滚） |
| `tool_execution_interval` | `0.1` | 每次 tool 调用后强制等待秒数（防截图抢拍） |
| `enable_time_control` | `False` | 是否启用 CDP 虚拟时间暂停/快进 |
| `enable_debug_log` | `True` | 服务端/客户端 debug 日志开关 |
| `enable_readtimeout_handle` | `True` | read timeout 时回滚 snapshot 并重试 |
| `enable_last_screenshot_only` | `False` | 仅保留最后一张截图（节省 token） |
| `generation_kwargs` | `None` | 透传给 LLM 请求函数的额外 kwargs |
| `server_url` | `None` | catjudge 服务地址；`None` 走 `client.DEFAULT_SERVER_URL` |
| `screenshot_backend` | `"playwright"` | `"playwright"` 或 `"pyautogui"` |
| `enable_bug_confirm` | `False` | 跑完探索后是否再起 fresh session 复现每个 bug |
| `bug_confirm_max_iter` | `20` | bug confirm 阶段的最大迭代 |
| `bug_confirm_model` | `None` | bug confirm agent 用的模型；`None` 复用 `model` |

### 2.5 跑多个 project（FreeExploreManager）

适合批量评测：

```python
from reward_manager.catjudge import (
    EnvServer, FreeExploreManager, Project,
)

projects = [
    Project(project_name="app-a", project_path="/abs/a", project_prompt="...",
            project_url="http://localhost:3000",
            set_up_commands=["pnpm i", "pnpm run dev"]),
    Project(project_name="app-b", project_path="/abs/b", project_prompt="...",
            project_url="http://localhost:3001",
            set_up_commands=["pnpm i", "pnpm run dev"]),
    # ...
]

with EnvServer(port=7999) as srv:
    mgr = FreeExploreManager(
        log_dir="/abs/path/logs/exp1",
        max_workers=4,                            # 单服务器模式下的并发数
        model="aws.claude-opus-4.5",
        api_provider="openai_compatible",
        max_iter=30,
        server_url=srv.url,
        resume_from_checkpoint=True,              # 复用已有 summary.json
        rerun_failed=True,                        # 把"Failed"结果重跑
        try_until_success=False,                  # 多轮重试可重试失败
        enable_bug_confirm=False,
    )
    mgr.load_projects(project_list=projects)
    results = mgr.run_all()                       # {project_name: summary}

print(mgr.statistics)                             # 已写入 manager_statistics_report.json
```

输出根目录结构：

```
<log_dir>/
├── manager_detailed_report.json     每个 project 的简表
├── manager_statistics_report.json   汇总统计（pass_rate / bug_distribution / cost / rpm）
└── <project_name_1>/
    ├── trajectory.json
    ├── summary.json
    └── media/
        └── ...
```

#### 多 docker 池模式

如果你有多台/多容器跑着 catjudge 服务，可以传 `server_urls` 列表自动做 IP-pool 调度（每个 project 抢一个 server，跑完归还）：

```python
mgr = FreeExploreManager(
    log_dir="...",
    server_urls=[
        "http://10.0.0.1:7999",
        "http://10.0.0.2:7999",
        "http://10.0.0.3:7999",
    ],
    # max_workers 在多 docker 模式下被忽略；并发度 = len(server_urls)
    ...
)
```

`max_workers` 仅在单服务器模式（只设 `server_url`）下生效，控制 `ThreadPoolExecutor` 并发度。

### 2.6 `FreeExploreManager` 构造参数

除复用 `FreeExploreJudge` 的同名参数外：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `log_dir` | `"./logs"` | 输出根目录 |
| `max_workers` | `4` | 单服务器模式下的并发数 |
| `server_url` | `None` | 单服务器模式 URL |
| `server_urls` | `None` | 多 docker 模式 URL 列表；非空时优先于 `server_url` |
| `resume_from_checkpoint` | `False` | 跳过已有 `summary.json` 且 `result` 非空的 project |
| `rerun_failed` | `False` | 只把 `result == "Failed"` 的项目重跑（与 `resume_from_checkpoint` 互补） |
| `try_until_success` | `False` | 一轮跑完后把可重试的 Failed 再跑一轮，最多 5 轮 |

### 2.7 Bug Report 结构

`summary["test"]["bug_report"]` 由 agent 输出的 ```json``` 代码块解析而来，schema：

```jsonc
{
  "exploration_summary": "Brief narrative of what was explored and overall findings.",
  "verified_features": ["Feature A", "Feature B"],
  "bugs": [
    {
      "id": 1,
      "severity": "critical|major|minor|cosmetic",
      "category": "functionality|interaction|layout|console_error|performance",
      "title": "Concise bug title",
      "description": "Detailed description of the defect.",
      "steps_to_reproduce": ["Step 1", "Step 2", "Step 3"],
      "expected_behavior": "What should happen.",
      "actual_behavior": "What actually happened."
    }
  ]
}
```

启用 `enable_bug_confirm=True` 时，`summary["test"]["bug_confirm_report"]` 多一份：

```jsonc
{
  "confirmation_summary": "...",
  "results": [
    {"bug_id": 1, "title": "...", "verdict": "confirmed|rejected", "evidence": "..."}
  ],
  "confirmed_bugs": [ /* 与 bugs 结构相同，但只保留 verdict==confirmed 的 */ ]
}
```

辅助函数：

```python
from reward_manager.catjudge import extract_bug_report
bug_report = extract_bug_report(summary["test"]["summary"])
# 从任意含 ```json 代码块的字符串里解析 bug report，找不到时返回 None
```

---

## 完整端到端示例

```python
"""跑 3 个项目，启用 bug confirm，把结果写到 ./logs/v1/"""
from reward_manager.catjudge import (
    EnvServer, FreeExploreManager, Project,
)

projects = [
    Project(
        project_name=f"app-{i}",
        project_path=f"/abs/path/to/app-{i}",
        project_prompt="see project_doc/project_doc.md",
        project_url=f"http://localhost:{3000 + i}",
        set_up_commands=["pnpm install", "pnpm run dev"],
        tear_down_commands=["pkill -f 'pnpm run dev'"],
    )
    for i in range(3)
]

with EnvServer(port=7999, log_file="/tmp/catjudge_server.log") as srv:
    mgr = FreeExploreManager(
        log_dir="./logs/v1",
        max_workers=3,
        model="aws.claude-opus-4.5",
        api_provider="openai_compatible",
        max_iter=30,
        screenshot_backend="playwright",
        server_url=srv.url,
        enable_bug_confirm=True,
        bug_confirm_model="aws.claude-opus-4.5",
    )
    mgr.load_projects(project_list=projects)
    results = mgr.run_all()

# 全局统计
stats = mgr.statistics
print(f"Pass rate: {stats['project_level']['pass_rate']}")
print(f"Total bugs found: {stats['bug_statistics']['total_bugs']}")
print(f"Severity dist: {stats['bug_statistics']['severity_distribution']}")
```

---

## 配置覆盖

### 服务端配置

`env/server/config.py` 暴露了模块级配置变量，导入服务端模块之前直接覆写即可：

```python
from reward_manager.catjudge.env.server import config
config.DISPLAY_POOL_SIZE = 100
config.DEFAULT_PROXY_SERVER = None
config.GPU_RENDERING_ENABLED = True
# 然后再起 EnvServer / import server.main
```

也有部分支持环境变量：

| 环境变量 | 作用 |
|---|---|
| `CATJUDGE_SERVER_LOG_FILE` | 覆盖服务端日志路径；`""` = 禁用文件日志（仅 stderr） |
| `NODE_EXECUTABLE` | 自定义 Node.js 可执行文件路径 |
| `CATJUDGE_CHROME_PATH` | Chromium/Chrome 可执行文件路径（必填） |
| `CATJUDGE_GPU_RENDERING` | `1`/`true` 启用 GPU 渲染，否则走 SwiftShader 软件渲染 |
| `CATJUDGE_PROXY_SERVER` | 浏览器出网代理；未设置则直连 |
| `CATJUDGE_INSTALL_PROXY` | 仅注入到依赖安装命令的代理 |

### LLM 后端配置

| 环境变量 | 作用 |
|---|---|
| `OPENAI_COMPATIBLE_URL` | 网关的 chat-completions 端点（`api_provider="openai_compatible"`） |
| `OPENAI_COMPATIBLE_API_KEY` | 该端点的 bearer token |
| `CATJUDGE_VLLM_BASE_URL` | 自托管 vLLM serve 地址（`api_provider="vllm"`） |
| `CATJUDGE_TEMP_BATCH_DIR` | 分批请求的断点续传目录 |

### 客户端配置

| 环境变量 | 作用 |
|---|---|
| `CATJUDGE_SERVER_IP` | 默认服务端 IP（不传 `server_url` 时使用），默认 `127.0.0.1` |
| `CATJUDGE_SERVER_PORT` | 默认服务端端口，默认 `7999` |

---

## 包结构

```
catjudge/
├── env/                          feature 1: env 管理
│   ├── server_manager.py         EnvServer 进程封装
│   ├── client.py                 REST 客户端
│   └── server/                   FastAPI 服务端子包
│       ├── main.py               FastAPI app
│       ├── config.py             配置（已删除历史 BASE_DIR / SCREENSHOT_DIR / VIDEO_DIR / HTML_DIR）
│       ├── core/                 display pool / session / browser manager / sidecar / recorder
│       ├── executors/            PyAutoGUI ProcessPoolExecutor
│       ├── models/               pydantic 请求 / 响应模型
│       ├── routers/              session / browser / pyautogui / playwright / a11y / batch / time / debug
│       └── utils/                helpers（run_commands_in_display, wait_for_url_reachable, …）
├── free_explore/                 feature 2: 自由探索
│   ├── judge.py                  FreeExploreJudge
│   ├── manager.py                FreeExploreManager
│   ├── schema.py                 Project / Task
│   ├── prompts.py                FREE_EXPLORE_PROMPT, BUG_CONFIRM_PROMPT
│   └── _internal_dispatch.py     openai_compatible / vllm v2 协议运行时分派
├── tools/                        agent-facing 工具层
│   ├── service.py                CatJudgeService（包装 client.*）
│   └── tools.py                  PLAYWRIGHT_TOOLS（function tool schema）
└── llm/
    ├── openai_compatible_utils.py           OpenAI-compatible gateway 后端
    └── vllm_serve_api_utils.py   vLLM serve 后端
```

---

## 设计约束

服务端不持有任何默认输出目录 —— 所有路径必须由调用方显式给出：

- **截图 / 录像 / playwright 截图**：必须传 `path`，无默认目录可回退
- **`html_file`**：仅接受绝对路径或 `http(s)://` / `file://` URL
- **`SERVER_IP` / `SERVER_PORT`**：由环境变量驱动，默认 `127.0.0.1:7999`
- **`FreeExploreManager`**：通过 `load_projects(project_list=[...])` 显式传入项目

web 项目对服务端的接入统一收敛到 `Project` schema 字段。
