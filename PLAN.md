# NPPS4 独立部署仓库实现方案

本文档定义了 NPPS4 服务端独立 Docker Compose 部署仓库的架构设计、核心机制与配套跨平台启停脚本（Bash + PowerShell）的实现方案。

---

## 1. 目标与范围

本部署仓库与 NPPS4 服务端源码仓库解耦，独立维护容器镜像、编排文件与运维脚本，实现以下核心能力：

1. **仓库主分支自动监测与热更新**：独立监测容器定时检查 NPPS4 源码仓库主分支更新，检测到新提交时拉取代码、按需更新依赖并重启服务端。
2. **远端配置文件拉取与更新监测**：从指定 URL 拉取 `config.toml` 并定时监测变更，经过语法与 Schema 校验后原子更新并重启服务端。
3. **内置 `cloudflared` 临时公网隧道**：镜像内置 `cloudflared`，启停脚本提供 `--use-temporary-url` 选项；启用时自动建立临时 Cloudflare Tunnel 暴露服务，并将公网 URL 持久化到本地文件以便查找。
4. **跨平台启停脚本**：同时提供 Linux/macOS 的 Bash 脚本与 Windows PowerShell 脚本，保持一致的命令与参数体验。
5. **默认 Python 3.15 运行时**：基础镜像默认使用 Python 3.15，并通过构建参数保持可配置。

---

## 2. 整体架构设计

### 2.1 容器拓扑（单镜像多角色）

使用同一个自定义镜像（内置 Python 3.15、Git、`cloudflared`）运行最多 3 个服务，通过共享卷协调代码、依赖、配置与运行态信号：

```text
                    +-------------------------------------------------+
                    |              Docker Compose Stack               |
                    |                                                 |
  Git Remote ------>|  [watcher]                                      |
  CONFIG_URL ------>|  - 首次克隆 / 定时监测主分支 commit              |
                    |  - 定时拉取并校验远端 config.toml                |
                    |  - requirements.txt 变更时增量更新 /opt/venv     |
                    |  - 写入 /runtime/restart.token 触发平滑重启      |
                    |            | (共享卷: /app /opt/venv /config     |
                    |            |          /runtime)                  |
                    |            v                                    |
                    |  [npps4]                                        |
                    |  - 监听 /runtime/restart.token，守护 main.py     |
                    |  - NPPS4_CONFIG=/config/config.toml             |
                    |  - 持久化挂载 data/ 与服务器私钥                 |
                    |            ^                                    |
                    |            | http://npps4:51376                 |
                    |  [tunnel]  (profiles: ["temp-tunnel"], 按需启用) |
                    |  - 运行镜像内置 cloudflared Quick Tunnel         |
                    |  - 提取公网 URL 并持久化到 /runtime/tunnel-url.txt|
                    +-------------------------------------------------+
```

### 2.2 关键设计决策

| 设计点 | 方案 | 原因 |
| :--- | :--- | :--- |
| 隧道独立为 Profile 服务 | 镜像内置 `cloudflared`，但作为 `tunnel` 服务通过 `profiles: ["temp-tunnel"]` 按需启动 | 代码或配置更新触发 `npps4` 重启时，**临时隧道保持不断线，随机 `*.trycloudflare.com` 域名不会变化** |
| 服务端重启触发机制 | 通过共享卷 `/runtime/restart.token` 信号触发 `npps4` 内部守护脚本优雅 `SIGTERM` 重启 `main.py` | 无需挂载宿主机 `/var/run/docker.sock`，安全性高，在 Linux/macOS/Windows Docker Desktop 下无权限兼容问题，且每次重启都会重新执行 `main.py` 中的 `alembic upgrade head` 与 `scripts/apply_fixes.py` |
| 配置文件隔离 | 利用 NPPS4 原生支持的 `NPPS4_CONFIG=/config/config.toml` 环境变量 | 配置文件不落在 `/app` Git 工作区内，避免 `git pull` 冲突与误提交 |
| 源码与数据隔离 | 源码由 `watcher` 克隆至独立卷 `/app`，玩家数据 `data/` 与私钥单独挂载为宿主机持久化目录 | 保障数据库、事件记录与密钥在代码拉取或容器重建时绝不丢失 |

---

## 3. 独立仓库目录结构

```text
deploy/
├── PLAN.md                        # 本方案文档
├── README.md                      # 部署与日常运维说明
├── .gitignore                     # 忽略 .env、runtime/、data/、config/、keys/
├── .env.example                   # 环境变量配置模板
├── Dockerfile                     # Python 3.15 + git + curl + cloudflared 多架构镜像
├── docker-compose.yml             # 定义 npps4 / watcher / tunnel 服务与共享卷
├── docker/
│   ├── entrypoint-server.sh       # npps4 容器入口：守护 main.py 并响应重启信号
│   ├── entrypoint-watcher.sh      # watcher 容器入口：Git 与 CONFIG_URL 轮询监测
│   └── entrypoint-tunnel.sh       # tunnel 容器入口：cloudflared 启动、URL 解析与持久化
├── npps4-ctl.sh                   # Linux / macOS 启停与运维脚本（Bash）
├── npps4-ctl.ps1                  # Windows 启停与运维脚本（PowerShell 5.1+ / 7+）
├── data/                          # (gitignored) 宿主机持久化目录 -> /app/data（数据库、玩家数据）
├── keys/                          # (gitignored) 宿主机私钥目录 -> /keys（如 server_key.pem）
├── config/                        # (gitignored) 拉取并校验后的配置 -> /config/config.toml
└── runtime/                       # (gitignored) 运行时状态目录 -> /runtime
    ├── restart.token              # 触发 npps4 重启的信号文件
    ├── tunnel-url.txt             # 当前临时 Tunnel URL（纯文本单行，方便查找/脚本读取）
    └── tunnel-state.json          # 隧道状态元信息（url、server_info_url、status、started_at）
```

> `.gitignore` 必须包含 `.env`、`data/`、`keys/`、`config/`、`runtime/`，避免私有配置、数据库或凭据进入版本控制。

---

## 4. 镜像构建设计（默认 Python 3.15）

### 4.1 基础镜像与版本控制
- 使用 `ARG PYTHON_VERSION=3.15`，基础镜像为 `python:${PYTHON_VERSION}-slim`。
- 保留构建参数，便于在极少数第三方依赖尚未发布 Python 3.15 预编译 wheel 时灵活切换或排查。

### 4.2 系统组件与 `cloudflared` 安装
- 安装基础工具：`git`、`curl`、`ca-certificates`、`tini`（避免容器内僵尸进程并正确转发 `SIGTERM`）。
- 针对 Python 3.15 生态，预装最小编译工具链（`build-essential`、`libffi-dev` 等），确保部分 C 扩展包（如 `pycryptodomex`、`httptools`、`uvloop` 等）在无预编译 wheel 时能够顺利源码编译安装。
- 通过 `TARGETARCH`（Docker BuildKit 自动注入 `amd64` / `arm64`）下载并安装对应架构的官方 `cloudflared` 二进制文件至 `/usr/local/bin/cloudflared`。

### 4.3 共享虚拟环境（`/opt/venv`）
- `watcher` 与 `npps4` 挂载同一个命名卷 `npps4_venv:/opt/venv`。
- 首次启动或 `requirements.txt` 的 SHA256 发生变化时，由 `watcher` 在 `/opt/venv` 中执行初始化或增量 `pip install --no-cache-dir -r /app/requirements.txt`，避免每次代码更新都重建镜像。

---

## 5. Docker Compose 编排设计

### 5.1 服务定义概要

1. **`watcher`**
   - 负责首次初始化源码仓库、依赖环境与初始配置文件，随后进入定时监测循环，并在应用更新前执行隔离启动预检。
   - 挂载卷：
     - `npps4_app:/app`
     - `npps4_venv:/opt/venv`
     - `./config:/config`
     - `./runtime:/runtime`
     - `./keys:/keys:ro`（只读，供预检验证私钥加载）
     - `./data:/live-data:ro`（只读，供预检只读软链静态游戏库，排除 `main.sqlite3*`）
   - 健康检查：检查 `/app/main.py`、`/opt/venv/bin/python` 与 `/config/config.toml` 均已就绪后标记 `healthy`。

2. **`npps4`**
   - `depends_on: watcher (condition: service_healthy)`，确保首次启动时源码、依赖与配置文件均已准备完毕。
   - 关键环境变量：
     - `NPPS4_CONFIG=/config/config.toml`
     - `NPPS4_WORKER=${NPPS4_WORKER:-1}`
     - `NPPS4_PORT=${NPPS4_PORT:-51376}`
     - `NPPS_KEY_PASSWORD=${NPPS_KEY_PASSWORD:-}`
   - 挂载卷：
     - `npps4_app:/app`（只读挂载或共享挂载；由于 `data/` 单独挂载在 `/app/data`，可避免误写源码）
     - `npps4_venv:/opt/venv:ro`
     - `./config:/config:ro`
     - `./data:/app/data`（持久化数据库与游戏数据）
     - `./keys:/keys:ro`（可选服务器私钥）
     - `./runtime:/runtime:ro`
   - 端口映射：`${NPPS4_BIND_HOST:-127.0.0.1}:${NPPS4_HOST_PORT:-51376}:${NPPS4_PORT:-51376}`。
   - 健康检查：探测 `http://127.0.0.1:${NPPS4_PORT:-51376}/server_info.json`（或 TCP 端口连通）。

3. **`tunnel`**（`profiles: ["temp-tunnel"]`）
   - 仅当启停脚本传入 `--use-temporary-url` 时激活。
   - `depends_on: npps4 (condition: service_healthy)`。
   - 挂载卷：`./runtime:/runtime`。
   - 转发目标：`http://npps4:${NPPS4_PORT:-51376}`。

---

## 6. 核心模块实现细节

### 6.1 仓库主分支更新监测（`docker/entrypoint-watcher.sh`）

1. **首次初始化**：
   - 若 `/app/.git` 不存在，执行 `git clone --branch "$GIT_BRANCH" "$GIT_REPO_URL" /app`。
   - 若配置了 `GIT_AUTH_TOKEN`，通过临时 `GIT_ASKPASS` 辅助脚本注入凭据，**不将 Token 写入 `.git/config` 明文**。
   - 若 `/opt/venv/bin/python` 不存在，创建虚拟环境并安装 `requirements.txt`（可选同时安装 `requirements-perf.txt`），记录 `requirements.txt` 的 SHA256 至 `/runtime/requirements.sha256`。

2. **定时轮询（每 `GIT_POLL_INTERVAL` 秒，默认 60s）**：
   - 执行 `git -C /app fetch origin "$GIT_BRANCH" --quiet`。
   - 比较 `git -C /app rev-parse HEAD` 与 `git -C /app rev-parse FETCH_HEAD`。
   - 发现新提交时：
     1. 执行 `git -C /app pull --ff-only origin "$GIT_BRANCH"`（如启用强制跟随策略可配置 `GIT_RESET_HARD=true`）。
     2. 计算最新 `requirements.txt` 的 SHA256；若与上次记录不一致，在 `/opt/venv` 中执行 `pip install --no-cache-dir -r /app/requirements.txt`；若安装失败则中止本轮重启并记录错误日志。
     3. 更新 `/runtime/git-revision.txt`（记录当前 commit hash 与更新时间），并标记本轮 `NEED_RESTART=1`。

### 6.2 远端配置文件获取与监测（`docker/entrypoint-watcher.sh`）

1. **请求与缓存机制**：
   - 支持配置 `CONFIG_URL`（必填）与可选 `CONFIG_AUTH_HEADER`（例如 `Authorization: Bearer xxx`）。
   - 使用 `curl` 携带 `If-None-Match`（`ETag`）与 `If-Modified-Since` 条件请求，HTTP `304` 时跳过下载与比对；HTTP `200` 时下载到临时文件 `/config/config.toml.tmp`。
   - 计算临时文件的 `SHA256`，与当前 `/config/config.toml` 比对，内容无实质变化则跳过。

2. **配置预校验（防错误配置搞挂线上）**：
   - 使用 `/opt/venv/bin/python` 验证 TOML 语法与 NPPS4 的 Pydantic Schema：
     ```bash
     NPPS4_CONFIG=/config/config.toml.tmp /opt/venv/bin/python -c \
       "from npps4.config import data; data.ConfigData.model_validate({})"
     ```
   - 校验通过：执行原子替换 `mv /config/config.toml.tmp /config/config.toml`，记录更新时间至 `/runtime/config-updated.txt`，并标记 `NEED_RESTART=1`。
   - 校验失败或远端网络异常：删除临时文件、**保留现有有效配置**并输出告警日志，不触发重启。

3. **隔离启动预检（Preflight Smoke Test）**：
   - 当 `PREFLIGHT_ENABLED=true`（默认）且检测到新代码提交或新配置时，不直接修改 `/app`、`/opt/venv` 或 `/config/config.toml`，而是在临时 `git worktree`（以及必要时的临时 venv）中组装候选环境。
   - 预检进程使用独立临时空库 `preflight.sqlite3`（覆盖 `NPPS4_CONFIG_DATABASE_URL` 与 `NPPS4_CONFIG_MAIN_DATADIR`/`NPPS4_CONFIG_MAIN`）及只读软链的静态数据（排除 `main.sqlite3*`），在本地回环随机端口真实启动 `main.py -H 127.0.0.1 -p <port> -w 1`，并在 `PREFLIGHT_TIMEOUT` 秒内探测 `GET /server_info.json` 返回 HTTP 200 且为合法 JSON。
   - **通过后原子切换**：将候选提交同步至 `/app`、安装已构建的候选 wheel 至 `/opt/venv`、原子替换 `/config/config.toml` 并写入 `/runtime/restart.token` 触发重启，同时记录 `passed` 至 `/runtime/preflight-status.json`。
   - **失败后拦截与去重**：保持 `/app`、`/opt/venv`、`/config/config.toml` 与运行中的 `npps4` 原封不动，输出脱敏后的尾部诊断日志（隐藏 `NPPS_KEY_PASSWORD`），并将失败指纹写入 `/runtime/preflight-status.json`；同一失败组合在后续轮询中跳过重复预检，直至检测到新提交或新配置。

4. **重启防抖**：
   - 每一轮循环同时检查完 Git 与 `CONFIG_URL` 后，合并组装为单一候选组合执行一次预检与一次原子提交，仅写入一次 `/runtime/restart.token`。

### 6.3 服务端守护与优雅重启（`docker/entrypoint-server.sh`）

1. 启动主循环：
   - 记录当前 `/runtime/restart.token` 内容。
   - 在后台启动 `/opt/venv/bin/python /app/main.py -H 0.0.0.0 -p "${NPPS4_PORT:-51376}" -w "${NPPS4_WORKER:-1}"`。
   - 持续监控 `main.py` 子进程存活状态与 `/runtime/restart.token` 变化（每 2 秒检查一次）：
     - 若检测到 `restart.token` 变化：向子进程发送 `SIGTERM`，等待最多 `GRACEFUL_STOP_TIMEOUT`（默认 15s）让其优雅退出（超时后 `SIGKILL`），随后立即重新拉起 `main.py`。
     - 若容器本身收到 `SIGTERM`/`SIGINT`：转发信号给 `main.py` 并退出。
     - 若 `main.py` 异常崩溃退出：短暂退避（如 3s）后退出容器交由 Docker `restart: unless-stopped` 策略处理或循环重启。

### 6.4 内置 `cloudflared` 与临时 URL 持久化（`docker/entrypoint-tunnel.sh`）

1. 启动前先写入初始状态 `status: "starting"` 至 `/runtime/tunnel-state.json`，并清理遗留的过期 `/runtime/tunnel-url.txt`。
2. 启动 `cloudflared tunnel --no-autoupdate --url "http://npps4:${NPPS4_PORT:-51376}"`（支持通过 `CLOUDFLARED_PROTOCOL` 可选指定 `http2` / `quic` / `auto`），合并标准输出与错误输出进行逐行实时读取。
3. 使用正则匹配 `https://[a-z0-9-]+\.trycloudflare\.com`：
   - 提取到 URL 后，进行公网连通性验证（带重试请求 `<url>/server_info.json`，确认返回 HTTP 200 且为有效 JSON）。
   - 原子写入持久化文件：
     - `/runtime/tunnel-url.txt`：仅包含单行 `https://xxxx.trycloudflare.com`
     - `/runtime/tunnel-state.json`：
       ```json
       {
         "status": "ready",
         "url": "https://xxxx.trycloudflare.com",
         "server_info_url": "https://xxxx.trycloudflare.com/server_info.json",
         "target": "http://npps4:51376",
         "started_at": "2026-12-08T11:30:00Z"
       }
       ```
4. 捕获 `SIGTERM` / `SIGINT` 或 `cloudflared` 退出时，更新 `tunnel-state.json` 的 `status` 为 `"stopped"`，并删除 `/runtime/tunnel-url.txt`，防止后续读取到失效地址。

---

## 7. 跨平台启停脚本设计（Bash + PowerShell）

提供功能完全对等的两个入口脚本：
- **Linux / macOS**：`./npps4-ctl.sh`
- **Windows**：`.\npps4-ctl.ps1`（兼容 Windows PowerShell 5.1 与 PowerShell 7+）

### 7.1 统一命令集与参数对照

| 子命令 | Bash 用法 | PowerShell 用法 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `start` | `./npps4-ctl.sh [--no-sudo] start [--use-temporary-url] [--config-url <URL>] [--branch <BRANCH>] [--build] [--no-sudo]` | `.\npps4-ctl.ps1 start [--use-temporary-url \| -UseTemporaryUrl] [-ConfigUrl <URL>] [-Branch <BRANCH>] [-Build]` | 启动服务端与监测器；启用临时隧道时附加 `--profile temp-tunnel`，轮询等待 `runtime/tunnel-url.txt`（默认超时 45s）并输出公网地址与 `server_info.json` 地址 |
| `stop` | `./npps4-ctl.sh [--no-sudo] stop [--no-sudo]` | `.\npps4-ctl.ps1 stop` | 停止全部服务（自动包含 `--profile temp-tunnel`），确保 `tunnel` 一并关闭并清理过期 URL 文件 |
| `restart` | `./npps4-ctl.sh [--no-sudo] restart [--use-temporary-url] [--no-sudo]` | `.\npps4-ctl.ps1 restart [--use-temporary-url \| -UseTemporaryUrl]` | 重启整个部署栈；未传 `--use-temporary-url` 时若之前启用了隧道，默认关闭隧道（或按参数切换） |
| `status` | `./npps4-ctl.sh [--no-sudo] status [--no-sudo]` | `.\npps4-ctl.ps1 status` | 显示容器运行状态、当前 Git commit、配置更新时间以及持久化文件中的临时 Tunnel URL |
| `url` | `./npps4-ctl.sh [--no-sudo] url [--no-sudo]` | `.\npps4-ctl.ps1 url` | 读取 `runtime/tunnel-url.txt` 并输出当前临时隧道地址（未启用或未就绪时返回非 0 退出码并提示） |
| `logs` | `./npps4-ctl.sh [--no-sudo] logs [npps4\|watcher\|tunnel] [-f] [--no-sudo]` | `.\npps4-ctl.ps1 logs [npps4\|watcher\|tunnel] [-Follow]` | 查看指定或全部服务日志 |

> **Bash `sudo` 说明**：`npps4-ctl.sh` 默认通过 `sudo docker compose`（及 `sudo docker`）执行 Docker 命令，在传入 `--config-url` / `--branch` 时使用 `sudo --preserve-env=CONFIG_URL,GIT_BRANCH` 保留覆盖环境变量；在子命令之前或之后传入 `--no-sudo` 可显式关闭 `sudo`。
>
> **PowerShell 参数兼容性说明**：`npps4-ctl.ps1` 会同时识别标准 PowerShell 开关 `-UseTemporaryUrl` 与 POSIX 风格 `--use-temporary-url`（在参数解析阶段做规范化映射），确保直接复制 Bash 示例命令也能在 PowerShell 中执行。

### 7.2 `start --use-temporary-url` 执行流程

1. 校验 `docker` 与 `docker compose` 可用性，检查 `.env` 是否存在（若不存在则提示基于 `.env.example` 创建）。
2. 如命令行传入 `--config-url` 或 `--branch`，以环境变量形式覆盖 `.env` 中对应配置。
3. 确保宿主机挂载目录 `data/`、`keys/`、`config/`、`runtime/` 存在。
4. 执行 `docker compose --profile temp-tunnel up -d`（带 `--build` 时附加 `--build`）。
5. 轮询检查 `runtime/tunnel-url.txt` 与 `runtime/tunnel-state.json`（最长等待 45 秒）：
   - 若就绪，打印：
     - 临时公网地址：`https://xxxx.trycloudflare.com`
     - 客户端配置地址：`https://xxxx.trycloudflare.com/server_info.json`
     - 持久化文件路径：`./runtime/tunnel-url.txt`
   - 若超时或 `tunnel` 容器异常退出，打印错误提示并引导执行 `logs tunnel` 排查。

---

## 8. 环境变量清单（`.env.example`）

```dotenv
# 基础镜像 Python 版本
PYTHON_VERSION=3.15

# Git 仓库监测配置
GIT_REPO_URL=https://github.com/<owner>/<repo>.git
GIT_BRANCH=main
GIT_POLL_INTERVAL=60
# 私有仓库可选凭据（留空表示公开仓库）
GIT_AUTH_TOKEN=
# 是否允许强制重置以跟踪远端强推（默认 false，使用 --ff-only）
GIT_RESET_HARD=false

# 远端配置文件监测配置
CONFIG_URL=https://example.com/path/to/config.toml
CONFIG_POLL_INTERVAL=60
# 私有配置地址可选请求头（例如 Authorization: Bearer xxxxx）
CONFIG_AUTH_HEADER=

# 启动预检配置
PREFLIGHT_ENABLED=true
PREFLIGHT_TIMEOUT=30

# NPPS4 服务配置
NPPS4_BIND_HOST=127.0.0.1
NPPS4_HOST_PORT=51376
NPPS4_PORT=51376
NPPS4_WORKER=1
NPPS_KEY_PASSWORD=

# 隧道配置（仅在 --use-temporary-url 时生效）
CLOUDFLARED_PROTOCOL=auto
TUNNEL_READY_TIMEOUT=45
```

---

## 9. 异常与安全防护

1. **远端故障不中断线上服务**：Git 远端超时、配置 URL 返回 5xx、或下载的 `config.toml` 语法/Schema 校验失败时，仅记录错误日志，不覆盖当前有效文件，不触发重启。
2. **依赖安装失败保护**：`requirements.txt` 更新但 `pip install` 失败时，不触发服务端重启，避免服务端因缺包进入崩溃循环。
3. **凭据与数据隔离**：`GIT_AUTH_TOKEN`、`CONFIG_AUTH_HEADER`、`NPPS_KEY_PASSWORD` 仅通过环境变量注入，不写入镜像层或仓库文件；`data/` 与 `keys/` 独立挂载，确保升级与重建安全。
4. **重启防抖与优雅退出**：单轮检测同时发生代码更新与配置更新时合并为一次重启；通过 `SIGTERM` 让 uvicorn/gunicorn 优雅释放数据库连接后再启动新进程。

---

## 10. 分阶段实施与验收清单

### 实施阶段
1. **阶段 1 — 基础脚手架与镜像**：创建 `.gitignore`、`.env.example`、`Dockerfile`（Python 3.15 + `cloudflared`）与 `docker-compose.yml`。
2. **阶段 2 — 容器入口脚本**：实现 `docker/entrypoint-watcher.sh`、`docker/entrypoint-server.sh`、`docker/entrypoint-tunnel.sh`。
3. **阶段 3 — 跨平台管理脚本**：实现 `npps4-ctl.sh`（Bash）与 `npps4-ctl.ps1`（PowerShell）及 `README.md`。
4. **阶段 4 — 联调验收**：按以下清单逐项验证。

### 验收清单
- [ ] **基础启动**：执行 `start` 后，`watcher` 完成克隆、依赖安装与配置拉取，`npps4` 正常响应 `/server_info.json`。
- [ ] **主分支更新监测**：向目标分支推送新提交，等待一个轮询周期，`watcher` 自动拉取并触发 `npps4` 重启，`status` 显示新 commit hash。
- [ ] **配置更新监测**：修改 `CONFIG_URL` 指向的配置内容，`watcher` 校验通过后原子更新并重启 `npps4`；推送非法 TOML 时被拦截，服务保持正常运行。
- [ ] **临时隧道与持久化**：执行 `start --use-temporary-url`（Bash 与 PowerShell 均测），自动生成公网 URL 并持久化到 `runtime/tunnel-url.txt`；`url` 子命令可正确读取。
- [ ] **更新不断隧道**：在临时隧道运行期间触发代码或配置更新，`npps4` 完成重启后，原临时 Tunnel URL 依然可访问。
- [ ] **优雅停止**：执行 `stop` 后，所有服务（含 `tunnel`）停止且过期 `runtime/tunnel-url.txt` 被清理。
