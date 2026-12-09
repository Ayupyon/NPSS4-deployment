# NPPS4 Docker Compose 部署仓库

本仓库使用 Docker Compose 部署 NPPS4 游戏服、Admin API 和管理前端，并提供 Linux/macOS Bash 与 Windows PowerShell 启停脚本。

## 核心特性

- **主分支自动更新**：`watcher` 容器定时监测目标 Git 仓库分支更新，检测到新提交时先在隔离的临时 `git worktree` 中完成启动预检，通过后再更新代码、按需在共享虚拟环境中增量更新依赖，并触发服务端平滑重启。
- **远端配置自动同步与启动预检**：从指定 `CONFIG_URL` 拉取 `config.toml`（支持 `ETag` / `Last-Modified` 条件请求），除 Pydantic Schema 校验外，默认还会以候选代码与候选配置在隔离临时 SQLite 环境中真实启动 NPPS4 并校验 `/server_info.json`（HTTP 200 且返回合法 JSON）。任意环节失败时，现有代码、依赖、配置与运行中的服务端均保持不变，不执行重启。
- **统一入口**：Caddy 在 `/admin/` 提供管理前端并支持 Vue Router History 路由，将 `/api/*` 转发到 Admin API，其余请求转发到游戏服。两个后端共用网络命名空间，并通过 `runtime/restart.token` 平滑重载。
- **管理前端自动构建**：`web-watcher` 轮询 Git 分支，按依赖清单和 Node.js 版本复用依赖，通过类型检查和 Vite 构建后原子发布。当前版本及最近两个旧版本可提供静态资源，缺失的资源返回 HTTP 404。Git 和依赖安装失败会在下轮重试，类型检查或编译失败的提交跳过至下一次远端更新。
- **内置 `cloudflared` 临时隧道**：通过 `--use-temporary-url`（PowerShell 亦支持 `-UseTemporaryUrl`）将 Caddy 暴露至公网。隧道走 Docker 内网专用监听端口，Admin API 由此获得访客 IP。宿主机直连入口采用连接来源，Caddy 健康检查仅供容器回环访问。隧道通过 `/server_info.json` 检查连通性，后端重载期间保持原域名。
- **默认 Python 3.15**：镜像默认基于 `python:3.15-slim` 构建，可通过 `.env` 中的 `PYTHON_VERSION` 覆盖。
- **数据与密钥隔离**：玩家数据（`data/`）、私钥（`keys/`）、拉取的配置（`config/`）和运行态文件（`runtime/`）均独立挂载并纳入 `.gitignore`。

---

## 环境要求

- Docker Engine 与 Docker Compose 插件（`docker compose` v2）
- 宿主机运维脚本支持：
  - Linux / macOS：Bash（`./npps4-ctl.sh`，默认通过 `sudo docker compose` 执行，可通过 `--no-sudo` 关闭）
  - Windows：Windows PowerShell 5.1+ 或 PowerShell 7+（`.\npps4-ctl.ps1`）

---

## 快速开始

### 1. 准备环境变量

复制模板并填写必填项：

```bash
cp .env.example .env
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
```

编辑 `.env` 并填写三个必填项。

- `GIT_REPO_URL`：NPPS4 服务端 Git 仓库地址（例如 `https://github.com/<owner>/<repo>.git`）
- `CONFIG_URL`：远端 `config.toml` 下载地址
- `WEB_GIT_REPO_URL`：管理前端 Git 仓库地址，所选分支需包含支持 `import.meta.env.BASE_URL` 的路由代码

在远端 `config.toml` 的 `[admin_api]` 中配置 `admin_password_hash`（用服务端仓库的 `python scripts/set_admin_password.py` 生成）。设置固定的随机 `session_secret` 可在 API 重载后保留管理会话。通过 HTTPS 隧道访问时，将 `cookie_secure` 设为 `true`。

> 如服务端使用自定义 RSA 私钥，请将私钥文件放入 `./keys/`，并在远端 `config.toml` 中将 `server_private_key` 指向 `/keys/<你的私钥文件名>`。

### 2. 启动服务

启动本地服务。

```bash
# Linux / macOS
./npps4-ctl.sh start --build

# Windows PowerShell
.\npps4-ctl.ps1 start -Build
```

默认可通过 `http://127.0.0.1:8080/admin/` 打开管理页，通过 `http://127.0.0.1:8080/api/v1/health` 检查 Admin API，通过 `http://127.0.0.1:8080/server_info.json` 获取客户端配置。

容器内的 `NPPS4_PORT` 保持为 `51376`，让 Admin API 的在线监测能通过 `127.0.0.1:51376` 访问游戏服。需要调整宿主机端口时，修改 `NPPS4_HOST_PORT` 或 `CADDY_HOST_PORT`。

以下命令为同一网关开启临时 Cloudflare Tunnel。

```bash
# Linux / macOS
./npps4-ctl.sh start --use-temporary-url

# Windows PowerShell（支持 -UseTemporaryUrl 或 --use-temporary-url）
.\npps4-ctl.ps1 start --use-temporary-url
```

隧道就绪后，终端会打印临时公网地址、客户端配置地址（`/server_info.json`）、管理地址（`/admin/`）及公网地址的保存路径 `./runtime/tunnel-url.txt`。

---

## 启停与运维命令

> **Linux / macOS `sudo` 说明**：`./npps4-ctl.sh` 默认使用 `sudo docker compose`（及 `sudo docker`）执行容器命令，并在使用 `--config-url` / `--branch` 时通过 `sudo --preserve-env=CONFIG_URL,GIT_BRANCH` 透传覆盖变量。若当前用户已加入 `docker` 用户组或使用无 root Docker，可在子命令**之前或之后**传入 `--no-sudo` 显式关闭 `sudo`（例如 `./npps4-ctl.sh --no-sudo start` 或 `./npps4-ctl.sh start --no-sudo --use-temporary-url`）。

| 功能 | Linux / macOS (`./npps4-ctl.sh`) | Windows (`.\npps4-ctl.ps1`) |
| :--- | :--- | :--- |
| 启动服务 | `./npps4-ctl.sh [--no-sudo] start [--use-temporary-url] [--config-url URL] [--branch BRANCH] [--build] [--no-sudo]` | `.\npps4-ctl.ps1 start [-UseTemporaryUrl\|--use-temporary-url] [-ConfigUrl\|--config-url URL] [-Branch\|--branch BRANCH] [-Build\|--build]` |
| 停止服务（含隧道） | `./npps4-ctl.sh [--no-sudo] stop [--no-sudo]` | `.\npps4-ctl.ps1 stop` |
| 重启服务 | `./npps4-ctl.sh [--no-sudo] restart [--use-temporary-url] [--no-sudo]` | `.\npps4-ctl.ps1 restart [-UseTemporaryUrl\|--use-temporary-url]` |
| 查看状态与当前版本 | `./npps4-ctl.sh [--no-sudo] status [--no-sudo]` | `.\npps4-ctl.ps1 status` |
| 读取当前临时隧道地址 | `./npps4-ctl.sh [--no-sudo] url [--no-sudo]` | `.\npps4-ctl.ps1 url` |
| 查看日志 | `./npps4-ctl.sh [--no-sudo] logs [npps4\|admin-api\|web-watcher\|caddy\|watcher\|tunnel] [-f\|--follow] [--no-sudo]` | `.\npps4-ctl.ps1 logs [npps4\|admin-api\|web-watcher\|caddy\|watcher\|tunnel] [-Follow\|-f\|--follow]` |

---

## 环境变量说明（`.env`）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PYTHON_VERSION` | `3.15` | 基础镜像 Python 版本（`python:${PYTHON_VERSION}-slim`） |
| `NODE_VERSION` | `22` | 前端构建镜像的 Node.js 版本（`node:${NODE_VERSION}-alpine`） |
| `GIT_REPO_URL` | （必填） | NPPS4 服务端 Git 仓库地址（不支持在 URL 中内嵌凭据、查询参数或 fragment） |
| `GIT_BRANCH` | `main` | 监测的仓库分支名 |
| `GIT_POLL_INTERVAL` | `60` | Git 更新轮询间隔（秒） |
| `GIT_AUTH_TOKEN` | （空） | 私有 HTTPS 仓库访问令牌，通过临时 `GIT_ASKPASS` 注入，不写入 `.git/config` |
| `GIT_RESET_HARD` | `false` | 设为 `true` 时使用 `git reset --hard` 跟随远端强推；默认 `false` 使用 `--ff-only` |
| `WEB_GIT_REPO_URL` | （必填） | 管理前端 Git 仓库地址，使用不含内嵌凭据、查询参数或 fragment 的地址 |
| `WEB_GIT_BRANCH` | `main` | 监测的前端仓库分支 |
| `WEB_GIT_POLL_INTERVAL` | `60` | 前端 Git 更新轮询间隔（秒） |
| `WEB_GIT_AUTH_TOKEN` | （空） | 私有 HTTPS 前端仓库令牌，通过临时 `GIT_ASKPASS` 注入 |
| `WEB_GIT_RESET_HARD` | `false` | 默认只构建已发布提交的后继提交。设为 `true` 允许跟随远端强推或回退 |
| `WEB_BASE_PATH` | `/admin/` | Vite 构建的基础路径，必须以 `/` 开头和结尾。改用其他路径时需同步调整 Caddy 路由和管理地址 |
| `CONFIG_URL` | （必填） | 远端 `config.toml` 下载地址 |
| `CONFIG_POLL_INTERVAL` | `60` | 远端配置轮询间隔（秒） |
| `CONFIG_AUTH_HEADER` | （空） | 私有配置地址的单个自定义 HTTP 请求头（例如 `'Authorization: Bearer <token>'`）。未设置时自动跟随最多 5 次重定向；设置后禁止重定向以防凭据泄露 |
| `PREFLIGHT_ENABLED` | `true` | 是否在应用代码/配置更新前执行隔离启动预检（`true` / `false`）。设为 `false` 时仍保留 Pydantic 配置校验 |
| `PREFLIGHT_TIMEOUT` | `30` | 单次启动预检等待 `/server_info.json` 就绪的超时秒数 |
| `NPPS4_BIND_HOST` | `127.0.0.1` | 宿主机端口绑定地址 |
| `NPPS4_HOST_PORT` | `51376` | 宿主机映射端口 |
| `NPPS4_PORT` | `51376` | 容器内 NPPS4 监听端口，在线监测固定探测 `127.0.0.1:51376` |
| `NPPS4_WORKER` | `1` | NPPS4 worker 数量（`>1` 时使用 Gunicorn，`=1` 时使用 Uvicorn） |
| `NPPS_KEY_PASSWORD` | （空） | 加密服务器私钥的解锁密码 |
| `GRACEFUL_STOP_TIMEOUT` | `15` | 游戏服和 Admin API 重载或停止时等待优雅退出的秒数 |
| `NPPS4_STOP_GRACE_PERIOD` | `30s` | Docker 停止游戏服或 Admin API 容器的总宽限时间，建议大于 `GRACEFUL_STOP_TIMEOUT` |
| `ADMIN_API_PORT` | `51377` | Admin API 容器内监听端口，由 Caddy 代理 |
| `CADDY_BIND_HOST` | `127.0.0.1` | Caddy 宿主机端口绑定地址 |
| `CADDY_HOST_PORT` | `8080` | Caddy 宿主机映射端口 |
| `CADDY_PORT` | `8080` | Caddy 容器内负责宿主机直连的监听端口 |
| `CADDY_TUNNEL_PORT` | `8081` | Docker 内网专用的 Caddy 隧道监听端口，须与 `CADDY_PORT` 不同 |
| `CLOUDFLARED_PROTOCOL` | `auto` | `cloudflared` 传输协议，可选 `auto`、`http2`、`quic` |
| `TUNNEL_READY_TIMEOUT` | `45` | 启停脚本等待临时隧道就绪的超时秒数 |

---

## 目录与运行态文件说明

| 路径 | 归属与用途 |
| :--- | :--- |
| `data/` | 游戏服和 Admin API 共享的读写目录，保存游戏数据库、玩家数据和在线监控历史 |
| `keys/` | 只读挂载至 `/keys`，存放服务端 RSA 私钥 |
| `config/config.toml` | 由 `watcher` 拉取并通过校验后原子写入的生效配置 |
| `runtime/tunnel-url.txt` | 当前临时隧道公网地址（纯文本单行），停止隧道时自动清理 |
| `runtime/tunnel-state.json` | 临时隧道状态（含 `status`、`url`、`admin_url`、`server_info_url`、`target`、`started_at`、`container_id`） |
| `runtime/git-revision.txt` | 当前已就绪的 Git commit hash 与更新时间 |
| `runtime/config-updated.txt` | 最近一次配置校验通过并更新的 UTC 时间 |
| `runtime/preflight-status.json` | 最近一次启动预检结果（含 `status`、`fingerprint`、`revision`、`checked_at`、`reason`），`status` 命令会据此展示状态或拦截告警 |
| `runtime/restart.token` | 触发 `npps4` 和 `admin-api` 容器内平滑重载的信号文件 |
| `runtime/web-git-revision.txt` | 当前已发布的前端 Git commit hash 与发布时间 |
| `runtime/web-build-status.json` | 最近一次前端构建或更新状态（含 `status`、`revision`、`checked_at`、`reason`、`base_path`），编译失败的提交和原因分别记录在 `failed_revision` 和 `failed_reason` |
| `web_repo`（命名卷） | 前端独立构建目录，持久化 Git 源码、`node_modules` 和包含 Node.js 版本的依赖缓存校验和 |
| `web_dist`（命名卷） | 前端发布卷，保留当前版本和最近两个旧版本。`current` 是指向 `releases/` 下当前版本的相对软链接，Caddy 只读挂载 |

---

## 常见排查

- **首次启动较慢**：首次启动时 `watcher` 需要克隆仓库、初始化虚拟环境并安装 `requirements.txt`（Python 3.15 下部分扩展包可能触发源码编译）。可通过 `./npps4-ctl.sh logs watcher -f` 查看实时进度。
- **管理页未就绪或版本未更新**：游戏服入口和隧道可以在前端构建期间正常使用。运行 `status` 对照 `Web Git revision` 和 `Web build`，用 `logs web-watcher -f` 查看构建进度和脱敏错误。
- **远端配置或新提交未生效**：执行 `./npps4-ctl.sh status`（或 `.\npps4-ctl.ps1 status`）查看 `Preflight check` 状态，再通过 `logs watcher` 排查具体报错。若启动预检失败，日志会输出脱敏后的最后 20 行报错（自动隐藏 `NPPS_KEY_PASSWORD` 与 Pydantic 字段原始值），现有线上服务不会重启；同一失败组合在后续轮询中会自动跳过重复预检，直至远端推送新提交或新配置。
- **临时隧道启动超时或退出**：执行 `./npps4-ctl.sh logs tunnel` 查看 `cloudflared` 输出；部分网络环境若阻断 QUIC/UDP，可在 `.env` 中设置 `CLOUDFLARED_PROTOCOL=http2` 后重启。
- **架构与设计细节**：参阅 [PLAN.md](./PLAN.md)。
