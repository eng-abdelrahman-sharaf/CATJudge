# =============================================================================
# CatJudge sandbox image
# =============================================================================
# A headless GUI automation environment: Xvfb virtual displays, Playwright's
# bundled Chromium, PyAutoGUI, and the runtimes a web project under evaluation
# is likely to need (Node 22, Python 3.12, JDK 17, .NET 8).
#
# GPU passthrough is optional; add --gpus all (NVIDIA Container Toolkit) at
# `docker run` time to get hardware-accelerated rendering instead of
# SwiftShader software rendering.
#
# NOTE: package mirrors default to upstream. If you build from mainland China,
# see the "CN mirror" comments next to each ENV for faster alternatives.
# =============================================================================

# Ubuntu 24.04 migrated to 64-bit time_t, so many older packages were renamed
# with a t64 suffix (libasound2 -> libasound2t64), and some legacy Mesa packages
# (libgl1-mesa-glx, libegl1-mesa) are gone in favour of libglx-mesa0 /
# libegl-mesa0. Both quirks are handled in the apt block below.
FROM ubuntu:24.04

# nvm is a bash function, so sh cannot source it.
SHELL ["/bin/bash", "-c"]

# PIP_NO_USER is explicitly cleared: some base images preset it, which makes
# pip default to --user installs and scatters packages outside the conda prefix.
ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    XDG_RUNTIME_DIR=/tmp/runtime-root \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=all \
    PIP_NO_USER=

# nvm goes to /opt/nvm rather than /root/.nvm so non-root users can reach the
# node/npm binaries.
# CN mirrors: https://mirrors.tuna.tsinghua.edu.cn/nodejs-release/ and
#             https://mirrors.tuna.tsinghua.edu.cn/iojs-release/
ENV NVM_DIR="/opt/nvm" \
    NVM_NODEJS_ORG_MIRROR="https://nodejs.org/dist/" \
    NVM_IOJS_ORG_MIRROR="https://iojs.org/dist/"

# =============================================================================
# System dependencies
# =============================================================================
RUN apt-get update && \
    apt-get install -y curl && \
    mkdir -p /opt/nvm && \
    curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.5/install.sh | bash && \
    chmod -R 755 /opt/nvm && \
    apt-get install -y --no-install-recommends \
    # Terminal multiplexing / session recording
    tmux \
    asciinema \
    \
    # Virtual display and media
    xvfb \
    ffmpeg \
    python3-pil \
    \
    # Screenshot tools
    gnome-screenshot \
    scrot \
    imagemagick \
    \
    # General tooling
    wget \
    git \
    nano \
    htop \
    \
    ca-certificates \
    python3 \
    python3-dev \
    python3-pip \
    python3-venv \
    python3-tk \
    python3-pyatspi \
    at-spi2-core \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libatspi2.0-0 \
    gir1.2-atspi-2.0 \
    xclip \
    xdg-utils \
    adb \
    libsm6 \
    libxext6 \
    libgl1 \
    libglib2.0-0 \
    libgtk-3-0 \
    pkg-config \
    build-essential \
    xz-utils \
    libdbus-glib-1-2 \
    # libasound2 is a virtual package on 24.04; the t64 variant must be named.
    libasound2t64 \
    orca \
    \
    fonts-liberation \
    fonts-noto-core \
    fonts-noto-ui-core \
    fonts-dejavu-core \
    fonts-kacst \
    xfonts-encodings \
    \
    # Java runtime for Java/Swing projects. The full JDK (not -headless) is
    # required: Swing/AWT needs libawt_xawt, which the headless build omits.
    openjdk-17-jdk \
    \
    # Vulkan + EGL, for GPU-accelerated Chrome rendering when a GPU is passed in.
    libvulkan1 \
    vulkan-tools \
    libegl1 \
    libgles2 \
    # Mesa 23+ folded the GLX implementation into libglx-mesa0.
    libglx-mesa0 \
    mesa-vulkan-drivers \
    # mesa-vulkan-drivers only provides CPU software rendering; these are needed
    # to actually reach an NVIDIA device.
    libnvidia-egl-wayland1 \
    libglvnd0 \
    libglvnd-dev \
    # Registers the Mesa EGL vendor in /usr/share/glvnd/egl_vendor.d.
    libegl-mesa0 \
    \
    # Chromium runtime libraries. Installed here rather than via
    # `playwright install-deps`, which fetches over plain http:// apt sources and
    # is commonly blocked by corporate proxies.
    libnss3 \
    libnspr4 \
    libxshmfence1 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libdrm2 \
    libgbm1 \
    libpango-1.0-0 \
    libcairo2 \
    libcups2 \
    \
    unzip \
    \
    # Port-cleanup toolchain -- a hard dependency, not a convenience.
    # Both cleanup paths shell out to external binaries: the server calls
    # `fuser -k <port>/tcp`, and project teardown commands conventionally use
    # `kill $(lsof -t -i:PORT)`. If either binary is missing the failure is
    # silent (swallowed by `|| true` / command-not-found), leftover dev servers
    # keep holding their ports, and the next setup hits EADDRINUSE with no
    # visible cause.
    #   psmisc   -> fuser
    #   lsof     -> teardown-command convention
    #   procps   -> pkill / ps
    #   iproute2 -> ss, for diagnosing who holds a port
    psmisc \
    lsof \
    procps \
    iproute2 \
    \
    # ripgrep backs the agent's glob_files and grep tools, its main means of
    # reading a project. There is a pure-Python fallback, so a missing rg only
    # makes searches slower, but rg is one to two orders of magnitude faster on
    # large trees.
    ripgrep && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    # Fail the build now rather than silently degrading at evaluation time.
    command -v fuser && command -v lsof && command -v pkill && command -v ss && \
    command -v rg && rg --version | head -1

RUN mkdir -p /tmp/runtime-root && chmod 0700 /tmp/runtime-root

# NVIDIA driver libraries are bind-mounted by --gpus, but the ICD / vendor
# registration files are not always provided; write them explicitly.
RUN mkdir -p /usr/share/vulkan/icd.d && \
    echo '{"file_format_version":"1.0.0","ICD":{"library_path":"libGLX_nvidia.so.0","api_version":"1.3"}}' \
    > /usr/share/vulkan/icd.d/nvidia_icd.x86_64.json

RUN mkdir -p /usr/share/glvnd/egl_vendor.d && \
    echo '{"file_format_version":"1.0.0","ICD":{"library_path":"libEGL_nvidia.so.0"}}' \
    > /usr/share/glvnd/egl_vendor.d/10_nvidia.json

# =============================================================================
# Node.js 22 + global npm packages
# =============================================================================
# Everything is copied to /usr/local/ afterwards so the binaries resolve from
# PATH without sourcing nvm.
#
# The npm global `playwright` package is deliberately NOT installed. The Node
# sidecar loads the JS driver bundled inside the Python playwright package, so a
# second copy would only risk a revision mismatch -- and a mismatched
# `playwright install chromium` will delete the already-provisioned browser and
# re-download a different revision.
# CN mirror: https://registry.npmmirror.com
RUN source "$NVM_DIR/nvm.sh" && \
    nvm install 22 && \
    nvm use 22 && \
    nvm alias default 22 && \
    npm config set registry https://registry.npmjs.org && \
    npm install -g pnpm pm2 serve && \
    NODE_PATH="$(nvm which 22 | xargs dirname | xargs dirname)" && \
    cp -r "$NODE_PATH"/bin/* /usr/local/bin/ && \
    cp -r "$NODE_PATH"/lib/* /usr/local/lib/ && \
    /usr/local/bin/node -v && \
    /usr/local/bin/npm -v && \
    /usr/local/bin/pnpm -v && \
    /usr/local/bin/pm2 --version && \
    /usr/local/bin/serve --version && \
    chmod -R 755 /opt/nvm

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/.cache/ms-playwright

# =============================================================================
# .NET SDK 8.0 (ASP.NET Core / C# projects)
# =============================================================================
# A coding agent given "build an admin dashboard" may well pick ASP.NET Core
# MVC. Without the SDK, `dotnet restore` / `dotnet run` exit 127 and the task
# fails for reasons unrelated to the project's quality.
#
# Installed from Ubuntu's own universe repository rather than
# packages.microsoft.com: no extra apt source or GPG key, and it avoids hosts
# that corporate proxies often block. The SDK (not just aspnetcore-runtime) is
# required, since restore/build/run are SDK commands.
#
#   DOTNET_NOLOGO / SKIP_FIRST_TIME_EXPERIENCE  keep first-run banners out of
#                                               parsed command output
#   NUGET_PACKAGES                              world-writable cache, so a
#                                               non-root user can restore
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    DOTNET_ROOT=/usr/lib/dotnet \
    NUGET_PACKAGES=/opt/nuget/packages

RUN apt-get update && \
    apt-get install -y --no-install-recommends dotnet-sdk-8.0 && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    mkdir -p /opt/nuget/packages && chmod -R 777 /opt/nuget && \
    dotnet --version && \
    dotnet --list-sdks

# =============================================================================
# Python (conda base)
# =============================================================================
# All Python lives in the conda base environment, auto-activated for every user.
# CN mirror: https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/
#
# The Miniconda version is pinned for reproducibility: its bundled Python 3.12
# matches the pin below, saving a reinstall, and `latest` could silently move to
# a Python version without prebuilt playwright/pyautogui wheels.
ENV CONDA_DIR=/opt/conda
ENV PATH=${CONDA_DIR}/bin:${PATH}
RUN curl -fsSL https://repo.anaconda.com/miniconda/Miniconda3-py312_24.9.2-0-Linux-x86_64.sh -o /tmp/miniconda.sh && \
    bash /tmp/miniconda.sh -b -p ${CONDA_DIR} && \
    rm /tmp/miniconda.sh && \
    ${CONDA_DIR}/bin/conda config --set always_yes yes --set changeps1 no && \
    # conda-forge only. conda >= 24 validates the Anaconda default channels'
    # terms of service and errors out until they are accepted.
    ${CONDA_DIR}/bin/conda config --remove-key channels || true && \
    ${CONDA_DIR}/bin/conda config --add channels conda-forge && \
    ${CONDA_DIR}/bin/conda config --set channel_priority strict && \
    ${CONDA_DIR}/bin/conda clean -afy && \
    chmod -R 755 ${CONDA_DIR}

# Python is pinned to 3.12 rather than tracking the newest release: playwright
# and the pyautogui family (pyscreeze et al.) only ship cp312 wheels, so a
# newer interpreter makes `pip install --only-binary=:all: playwright` fail
# outright. Other libraries are left for the solver to version.
RUN ${CONDA_DIR}/bin/conda install -n base --override-channels -c conda-forge -y \
        python=3.12 \
        pip \
        wheel \
        bzip2 \
        ca-certificates \
        git-lfs \
        libffi \
        libsqlite \
        libuuid \
        libxcrypt \
        libexpat \
        ncurses \
        openssl \
        readline \
        tk \
        xz && \
    ${CONDA_DIR}/bin/conda clean -afy

# Only top-level imports are declared; pip resolves the rest.
# CN mirrors: https://pypi.tuna.tsinghua.edu.cn/simple and
#             https://mirrors.aliyun.com/pypi/simple/
ENV PIP_INDEX_URL=https://pypi.org/simple \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=5

# --only-binary=:all: forces wheels. Without it, a package missing a wheel sends
# pip backtracking through older versions building sdists -- which looks like an
# unexplained multi-minute hang rather than an error.
RUN ${CONDA_DIR}/bin/pip install --no-cache-dir --only-binary=:all: \
        aiohttp \
        beautifulsoup4 \
        fastapi \
        httpx \
        jinja2 \
        orjson \
        pandas \
        pillow \
        playwright \
        psutil \
        pydantic \
        pyperclip \
        pytest \
        python-dotenv \
        python-multipart \
        pyyaml \
        regex \
        requests \
        requests-toolbelt \
        rich \
        screeninfo \
        six \
        tabulate \
        tenacity \
        tiktoken \
        tqdm \
        uvicorn \
        websocket-client \
        websockets

# These are pure-Python packages that conventionally ship sdist only, so they
# must NOT carry --only-binary. Installing them is just an unpack, with no
# compilation and no backtracking risk.
RUN ${CONDA_DIR}/bin/pip install --no-cache-dir \
        pyautogui \
        pygetwindow \
        pymsgbox \
        pyrect \
        pyscreeze \
        python3-xlib \
        pytweening \
        pyvirtualdisplay

# =============================================================================
# Playwright browsers
# =============================================================================
RUN ${CONDA_DIR}/bin/playwright install chromium && \
    PW_ROOT=/opt/.cache/ms-playwright && \
    chmod -R 777 "$PW_ROOT" && \
    CHROME_BIN="$(${CONDA_DIR}/bin/python -c '\
from playwright.sync_api import sync_playwright; \
p = sync_playwright().start(); \
print(p.chromium.executable_path); \
p.stop()')" && \
    [ -x "$CHROME_BIN" ] || { echo "ERROR: chrome binary not found at $CHROME_BIN" >&2; exit 1; } && \
    ln -sfn "$CHROME_BIN" "$PW_ROOT/default-chrome" && \
    echo "Playwright chromium ready at: $CHROME_BIN" && \
    # Print the driver path the Node sidecar will require(), and assert it exists.
    PW_DRIVER_DIR="$(${CONDA_DIR}/bin/python -c 'import os, playwright; print(os.path.join(os.path.dirname(playwright.__file__), "driver", "package"))')" && \
    echo "Node sidecar will require: $PW_DRIVER_DIR" && \
    [ -f "$PW_DRIVER_DIR/package.json" ] || { echo "ERROR: playwright JS driver missing at $PW_DRIVER_DIR" >&2; exit 1; }

# -----------------------------------------------------------------------------
# Offline alternative, if cdn.playwright.dev is unreachable from your build host
# -----------------------------------------------------------------------------
# 1. On a networked machine, get the archive URLs:
#      pip install playwright==<same version> && playwright install --dry-run
# 2. Download the three archives into ./playwright-bundles/ in the build context:
#      chrome-linux64.zip, chrome-headless-shell-linux64.zip, ffmpeg-linux.zip
# 3. Replace the RUN block above with the commented block below.
#
# Two things make this fiddly. The cache directory must be named
# <browserDirName>-<revision>, where both come from the `browsers.json` shipped
# inside the installed playwright package -- read them from there rather than
# guessing, or the runtime treats the browser as absent and re-downloads. And
# each browser directory needs an INSTALLATION_COMPLETE marker, for the same
# reason.
#
# The inner directory name has varied across Playwright releases (chrome-linux
# vs chrome-linux64), which is why the block below renames conditionally. Verify
# against your version's layout, and rely on the default-chrome symlink rather
# than hardcoding either name.
#
# COPY ./playwright-bundles/chrome-linux64.zip                /tmp/pw/chrome-linux64.zip
# COPY ./playwright-bundles/chrome-headless-shell-linux64.zip /tmp/pw/chrome-headless-shell-linux64.zip
# COPY ./playwright-bundles/ffmpeg-linux.zip                  /tmp/pw/ffmpeg-linux.zip
#
# RUN set -e && \
#     PW_ROOT=/opt/.cache/ms-playwright && \
#     mkdir -p "$PW_ROOT" && \
#     PW_REVS_JSON="$(${CONDA_DIR}/bin/python -c '\
# import json, pathlib, playwright; \
# p = pathlib.Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"; \
# d = json.loads(p.read_text()); \
# out = {b["name"]: b["revision"] for b in d["browsers"] \
#        if b["name"] in ("chromium","chromium-headless-shell","ffmpeg")}; \
# print(json.dumps(out))')" && \
#     CHROMIUM_REV="$(echo "$PW_REVS_JSON" | ${CONDA_DIR}/bin/python -c 'import json,sys;print(json.loads(sys.stdin.read())["chromium"])')" && \
#     SHELL_REV="$(echo "$PW_REVS_JSON" | ${CONDA_DIR}/bin/python -c 'import json,sys;print(json.loads(sys.stdin.read())["chromium-headless-shell"])')" && \
#     FFMPEG_REV="$(echo "$PW_REVS_JSON" | ${CONDA_DIR}/bin/python -c 'import json,sys;print(json.loads(sys.stdin.read())["ffmpeg"])')" && \
#     CHROMIUM_DIR="$PW_ROOT/chromium-$CHROMIUM_REV" && \
#     mkdir -p "$CHROMIUM_DIR" && \
#     unzip -q /tmp/pw/chrome-linux64.zip -d "$CHROMIUM_DIR" && \
#     if [ -d "$CHROMIUM_DIR/chrome-linux64" ]; then \
#         mv "$CHROMIUM_DIR/chrome-linux64" "$CHROMIUM_DIR/chrome-linux"; \
#     fi && \
#     [ -x "$CHROMIUM_DIR/chrome-linux/chrome" ] && \
#     touch "$CHROMIUM_DIR/INSTALLATION_COMPLETE" && \
#     SHELL_DIR="$PW_ROOT/chromium_headless_shell-$SHELL_REV" && \
#     mkdir -p "$SHELL_DIR" && \
#     unzip -q /tmp/pw/chrome-headless-shell-linux64.zip -d "$SHELL_DIR" && \
#     if [ -d "$SHELL_DIR/chrome-headless-shell-linux64" ]; then \
#         mv "$SHELL_DIR/chrome-headless-shell-linux64" "$SHELL_DIR/chrome-headless-shell-linux"; \
#     fi && \
#     touch "$SHELL_DIR/INSTALLATION_COMPLETE" && \
#     FFMPEG_DIR="$PW_ROOT/ffmpeg-$FFMPEG_REV" && \
#     mkdir -p "$FFMPEG_DIR" && \
#     unzip -q /tmp/pw/ffmpeg-linux.zip -d "$FFMPEG_DIR" && \
#     chmod +x "$FFMPEG_DIR/ffmpeg-linux" && \
#     touch "$FFMPEG_DIR/INSTALLATION_COMPLETE" && \
#     rm -rf /tmp/pw && \
#     chmod -R 777 "$PW_ROOT" && \
#     ln -sfn "$CHROMIUM_DIR/chrome-linux/chrome" "$PW_ROOT/default-chrome" && \
#     ${CONDA_DIR}/bin/playwright install chromium
# -----------------------------------------------------------------------------

# Stable path to the bundled Chromium; point CATJUDGE_CHROME_PATH at this.
ENV DEFAULT_CHROME_PATH=/opt/.cache/ms-playwright/default-chrome

ENV PATH="${CONDA_DIR}/bin:/usr/local/bin:${PATH}"

RUN echo '#!/bin/bash' > /usr/local/bin/playwright-python && \
    echo 'exec /opt/conda/bin/python "$@"' >> /usr/local/bin/playwright-python && \
    chmod +x /usr/local/bin/playwright-python

# Load nvm and auto-activate conda base for both login shells
# (/etc/profile.d) and interactive non-login shells (/etc/bash.bashrc).
RUN echo 'export NVM_DIR="/opt/nvm"' > /etc/profile.d/nvm.sh && \
    echo '[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"' >> /etc/profile.d/nvm.sh && \
    echo '[ -s "$NVM_DIR/bash_completion" ] && \. "$NVM_DIR/bash_completion"' >> /etc/profile.d/nvm.sh && \
    chmod +x /etc/profile.d/nvm.sh && \
    { \
        echo '# >>> conda initialize >>>'; \
        echo 'export CONDA_DIR=/opt/conda'; \
        echo 'if [ -f "$CONDA_DIR/etc/profile.d/conda.sh" ]; then'; \
        echo '    . "$CONDA_DIR/etc/profile.d/conda.sh"'; \
        echo '    conda activate base'; \
        echo 'else'; \
        echo '    export PATH="$CONDA_DIR/bin:$PATH"'; \
        echo 'fi'; \
        echo '# <<< conda initialize <<<'; \
    } > /etc/profile.d/conda.sh && \
    chmod +x /etc/profile.d/conda.sh && \
    echo '' >> /etc/bash.bashrc && \
    echo '# Auto-activate conda base for interactive non-login shells' >> /etc/bash.bashrc && \
    echo '[ -f /etc/profile.d/conda.sh ] && . /etc/profile.d/conda.sh' >> /etc/bash.bashrc

# /workspace is 1777 (like /tmp): any non-root user can create files here, and
# the sticky bit keeps them from deleting each other's. Works without chown even
# under `docker run -u 1000:1000`.
RUN mkdir -p /workspace && chmod 1777 /workspace
WORKDIR /workspace
