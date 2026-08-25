Now write the project documentation. The source code produced in the previous step lives under ``/workspace/src/``. Read that code first — do not invent features that aren't actually implemented.

Create exactly these two files under ``/workspace/project_doc/`` (create the directory if it does not exist):

    /workspace/project_doc/
      ├── project_doc.md       # QA-focused project documentation
      └── meta_data.json       # Project metadata and deployment configuration

## ``project_doc/project_doc.md`` — QA-Focused Project Documentation

Write a comprehensive Markdown document targeting QA Engineers and Automation Testers who have not seen the code. Follow this structure EXACTLY:

```markdown
# Project Documentation for QA: [Project Name]

## 1. Project Overview
[Concise high-level summary of what the application is and its primary user value.]

## 2. Implemented Features
[Bullet-point list of all core functionalities, categorized logically.]

## 3. Technical Architecture & State Management
* **Tech Stack:** [frameworks, libraries, core technologies]
* **Core Logic:** [brief explanation of the main logic or rendering approach]
* **Key State Variables:** [list crucial variables QA should be aware of]

## 4. Interaction Methods & Event Flows
[Detail exactly how the user interacts with the page. Map user actions to system responses.]
* **Mouse/Touch:** [e.g., Clicking element X triggers function Y]
* **Keyboard:** [e.g., Key mappings]
* **Navigation/Routing:** [How the user moves between states or pages]

## 5. QA Automation Guide (DOM & Selectors)
[Key elements that QA will need to target for automation scripts.]
* **Static Elements:** [Important IDs or fixed classes]
* **Dynamic Elements:** [Elements generated via JS, with their container references]
* **Canvas/Special Nodes:** [Instructions for non-DOM visual elements if applicable]
```

Base every claim on the ACTUAL CODE you see under ``/workspace/src/``. Do not invent features that aren't implemented.

## ``project_doc/meta_data.json`` — Project Metadata

Write a JSON file with exactly these four fields:

```json
{
  "tech_stack": ["xxx", "xxx", "xxx"],
  "set_up_commands": ["...", "..."],
  "tear_down_commands": ["..."],
  "project_url": "..."
}
```

Field descriptions:

- ``tech_stack`` (string[]): Technologies used in the project (e.g., ``["React", "Vite", "TypeScript", "Tailwind CSS"]``).
- ``set_up_commands`` (string[]): Commands to launch the project in development mode (no code minification / obfuscation). Include dependency installation if needed.
- ``tear_down_commands`` (string[]): Commands to terminate the running dev server.
- ``project_url`` (string): URL to access the running page locally.

### Execution model you're targeting (READ FIRST)

The commands in ``set_up_commands`` are run **one by one on a fresh sandbox host**, each in its own subprocess. After the LAST command, the sandbox waits up to 30 s for ``project_url`` to respond with a 2xx/3xx. Because of that:

- The **last** command must be the long-running server (the one that keeps listening). Do not put anything after it.
- Every earlier command must **finish and return exit 0** before the next one starts. Do not use ``&`` to background them.
- Because each command runs in its own subprocess, **shell-variable ``export`` s do NOT persist across commands.** Working-directory changes (via ``cd``) ARE tracked by the sandbox and DO persist to the next command. So: if you need an env var for the final server, put both the ``export`` and the server in the SAME command joined with ``;``. A ``cd`` on its own line is fine.
- All commands start with cwd = ``/workspace`` (which contains ``src/`` and, after your writes, ``project_doc/``).

### Pick ONE of two flavors

Inspect the source you've read. Which flavor fits?

---

**Flavor A — Static HTML (no server needed)**

- Signal: an ``index.html`` (or a single top-level ``.html``) with all CSS/JS inline or via CDN, and NO ``package.json``. Or a ``package.json`` whose only script is ``python3 -m http.server …`` / ``node serve.js`` that just serves static assets. In either case there is nothing to compile.
- Preferred approach: **just open the file with ``file://`` — do not spin up a server**. The sandbox opens ``file://`` URLs natively.
- ``set_up_commands``: ``["echo 'Static file — no server'"]``
- ``tear_down_commands``: ``["echo 'No server to tear down'"]``
- ``project_url``: an absolute ``file://`` URI pointing at the HTML entry inside ``/workspace/src/``, e.g. ``"file:///workspace/src/index.html"`` (or ``file:///workspace/src/game.html`` if that's the entry, or ``file:///workspace/src/<subdir>/index.html`` for nested cases). Never emit a ``file://`` URL that omits the ``/workspace/src/`` prefix.

---

**Flavor B — npm / bundler project (needs a dev server)**

- Signal: a ``package.json`` under ``/workspace/src/`` (or a named subdirectory of it) with real scripts (``dev``, ``start``, ``build``) and framework dependencies (Vite, Next.js, Vue, Express, Fastify, etc.). Node is required to actually run the app.

- ``tech_stack``: real stack picked from the code, e.g. ``["React", "Vite", "TypeScript", "Tailwind CSS"]``.

- ``set_up_commands`` — build them in this order, one command per array element (NO ``&&`` chaining except where noted):

    1. **``cd src``** — always start with this so subsequent ``npm`` commands see the project files. If ``package.json`` sits in a named subdirectory of ``src/`` (common for Next.js templates: ``src/<app-name>/package.json``), use ``cd src/<app-name>`` instead. Never emit ``cd src/<subdir>`` unless you actually see ``src/<subdir>/package.json``.
    2. **``rm -rf node_modules package-lock.json``** — always start clean. A ``node_modules/`` copied from another host has broken bin symlinks (e.g. ``.bin/vite`` → nonexistent path) and node will crash with ``ERR_MODULE_NOT_FOUND`` when the server tries to spawn its own children.
    3. **``npm install --no-audit --no-fund``** — as its own command. Do not chain ``&&`` with anything else: the sandbox auto-injects an install proxy only for install commands, and chaining leaks that state to the next step. Also, ``npm install -g …`` is stripped by the sandbox (concurrency-unsafe global install), so never use ``-g`` — required globals are pre-installed in the image.
    4. **``npm run build``** — only if the project needs a build step *before* the server can start. Signals: ``dev`` script is missing but ``start`` runs a compiled artifact (``node dist/…``), OR ``start`` itself contains ``npm run build && …``. If the project has a working ``dev`` script (Vite, Next.js dev mode, esbuild watch) that compiles on demand, SKIP this step.
    5. **Final long-running command** — choose the one that actually keeps listening:
       - Prefer ``npm run dev`` if the project has a ``dev`` script AND that script starts a persistent watcher/server.
       - Otherwise ``npm run start`` (compiled artifact).
       - Otherwise ``npx <tool> …`` (e.g. ``npx vite``, ``npx next dev``).
       - Bind to ``0.0.0.0`` when the run tool accepts it (``vite --host 0.0.0.0``, ``next dev -H 0.0.0.0``) — otherwise leave it alone; do not fabricate flags that the script does not accept.

- ``project_url``: ``"http://localhost:<port>"``. Pick ``<port>`` by inspecting the actual code, in this order of trust:
  1. ``PORT``/``port`` in the server source file (``server.js``, ``src/server.ts``, ``dist/server/index.js``, ``serve.js``, ``next.config.*``, etc.). Look for ``process.env.PORT ?? <n>``, ``.listen(<n>``, ``PORT = <n>``. Whatever ``<n>`` is when the env var is absent, THAT is the port.
  2. Explicit ``--port <n>`` inside a script line in ``package.json``.
  3. Framework default only if nothing above is found: Vite=5173, Next.js=3000, Express/Fastify unspecified=3000.
  Never guess 5173 for a random Node/Express project — read the code.

- ``tear_down_commands``: ``["kill $(lsof -t -i:<port>) 2>/dev/null || true"]`` using the SAME port as ``project_url``.

### General rules (both flavors)

- Every element of ``set_up_commands`` / ``tear_down_commands`` is one shell command. Prefer one command per array element; only chain with ``;`` or ``&&`` when a later step depends on an env var set by the earlier step in the SAME command.
- Use ``localhost`` or ``127.0.0.1``, never remote IPs.
- Do not emit ``sudo``. Do not emit ``npm install -g``. Do not emit ``python3 -m http.server`` (banned by the sandbox — use ``file://`` instead).
- All commands assume cwd starts at ``/workspace``.

## Task-specific constraints

- Do NOT modify any source files under ``/workspace/src/`` in this round — only write the two documentation files described above under ``/workspace/project_doc/``.
- Prefer ``npm`` for any tooling referenced in ``set_up_commands`` / ``tear_down_commands``. Do NOT use ``python -m http.server`` or any other Python-based serving command.
