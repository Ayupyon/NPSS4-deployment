# NPPS4 独立部署仓库实现方案

> 注：本文档已更新为当前基于 **CI 产物（GHCR 服务端镜像 + GitHub `latest-main` 前端滚动发布 + 远端 `config.toml`）** 的 Docker Compose 部署架构设计，取代早期的宿主机 Git 克隆与 `watcher` 本地构建方案。

本文档定义了 NPPS4 服务端独立 Docker Compose 部署仓库的架构设计、核心机制与配套跨平台启停脚本（Bash + PowerShell）的实现方案。

---

## 1. 目标与范围

本部署仓库与 NPPS4 服务端及管理前端源码仓库解耦，直接消费上游 CI 发布的制品并配合编排文件与运维脚本，实现以下核心能力：

1. **服务端镜像自动拉取与兼容性护栏**：`image-updater` 定时拉取 GHCR 上的 `SERVER_IMAGE`，先用候选镜像在隔离的 `--network none` 临时容器中校验当前 `config/config.toml` 与 `keys/`，兼容后重建 `npps4`、`admin-api`、`config-watcher` 并清理无标签旧镜像。
2. **远端配置文件拉取与热重载**：`config-watcher` 从 `CONFIG_URL` 拉取 `config.toml`（支持 `ETag` / `Last-Modified` 条件请求），通过 NPPS4 Schema 与 RSA 私钥校验后原子替换，并更新 `/runtime/restart.token` 触发 `npps4` 与 `admin-api` 优雅重载。
3. **管理前端滚动发布同步**：`web-watcher` 轮询 GitHub `latest-main` 滚动发布的 `manifest.json`（及对应的 `web-management-dist.zip` 等归档），校验元数据、SHA-256 与 ZIP 安全性后原子切换 `/srv/web-dist/current`，并保留前两个版本的静态资源供升级过渡期回退。
4. **Caddy 统一网关与内网隧道隔离**：Caddy 提供 `/admin/*` 前端静态服务、`/api/*` Admin API 代理与其余路径游戏服代理，并通过独立内网端口服务 `tunnel` 流量。
5. **按需启用的 `cloudflared` 临时公网隧道**：`tunnel` 通过 `profiles: ["temp-tunnel"]` 按需启动，经公网 `/server_info.json` 连通性验证后持久化 URL，且在后端镜像或配置更新期间保持域名不断线。
6. **跨平台启停脚本**：同时提供 Linux/macOS 的 Bash 脚本（`npps4-ctl.sh`）与 Windows PowerShell 脚本（`npps4-ctl.ps1`），保持一致的命令与状态输出体验。

---

## 2. 整体架构设计

### 2.1 容器拓扑与数据流

```text
  GHCR (SERVER_IMAGE)       CONFIG_URL             GitHub latest-main (manifest + ZIP)
         |                       |                                  |
         v                       v                                  v
  [image-updater]        [config-watcher]                     [web-watcher]
  - docker.sock          - 校验 TOML & RSA 私钥               - 校验 manifest & ZIP SHA-256
  - 隔离校验候选镜像     - 原子写入 /config/config.toml       - 原子切换 /srv/web-dist/current
  - 重建后端三服务       - 更新 /runtime/restart.token        - 保留 .previous-1 / .previous-2
         |                       |                                  |
         +----------+------------+                                  | (web_dist 命名卷)
                    | (/config, /keys, /runtime, /app/data)         |
                    v                                               v
        +------------------------+                        +-------------------+
        | [npps4] + [admin-api]  |                        |      [caddy]      |
        | (共享 network_mode)    |<---- /api/*, /* -------| - :CADDY_PORT     |
        | - 监听 restart.token   |                        | - :CADDY_TUNNEL_  |
        | - 优雅停止与重载       |                        |   PORT (trusted)  |
        +------------------------+                        +---------+---------+
                                                                    ^
                                                                    | http://caddy:CADDY_TUNNEL_PORT
                                                          [tunnel] (temp-tunnel)
                                                          - cloudflared Quick Tunnel
                                                          - 校验公网 /server_info.json
                                                          - 写入 runtime/tunnel-url.txt
```

### 2.2 关键设计决策

| 设计点 | 方案 | 原因 |
| :--- | :--- | :--- |
| 上游制品与部署解耦 | 服务端直接消费 GHCR 镜像 `SERVER_IMAGE`，前端消费 `latest-main` Release 的 `manifest.json` + ZIP 归档 | 不再在部署宿主机维护源码仓库、虚拟环境或 `pip`/`npm` 构建工具链，部署轻量且结果可复现 |
| 镜像更新兼容性预检 | `image-updater` 持有 `/runtime/.config-watcher.lock`，以候选镜像 ID 运行 `--network none` 一次性容器校验 `/config/config.toml` 与 `/keys` | 阻止不兼容的镜像破坏线上服务；校验失败时标记 `incompatible` 并保留现有容器运行 |
| 配置热重载与命名空间共享 | `admin-api` 使用 `network_mode: "service:npps4"`；两者每 2s 检查 `/runtime/restart.token` 变化后优雅重启 | 共享回环网络使 Admin API 监控可直接探测 `127.0.0.1:NPPS4_PORT`；配置更新无需重建容器，且与镜像更新分离 |
| Caddy 独立隧道监听端口 | Host 访问走 `CADDY_PORT`（默认 `8080`），隧道流量走 `CADDY_TUNNEL_PORT`（默认 `8081`，配置 `trusted_proxies static private_ranges`） | 使 `admin-api` 能准确识别通过 `tunnel` 转发的访客 IP，同时保持 `/__caddy_health` 仅容器回环可达 |
| 隧道独立为 Profile 服务 | `tunnel` 通过 `profiles: ["temp-tunnel"]` 按需启用，指向 `caddy` | `npps4`、`admin-api`、`config-watcher` 重建或重载时，`caddy` 与 `tunnel` 保持运行，随机 `*.trycloudflare.com` 域名不中断 |
| 持久化与安全隔离 | 宿主机独立挂载 `./data`、`./keys`、`./config`、`./runtime`，前端静态文件存于 `web_dist` 命名卷 | 保证玩家数据库、密钥、配置与运行态状态在镜像升级与容器重建时安全保留 |

---

## 3. 仓库目录结构

```text
deploy/
├── PLAN.md                              # 本方案文档
├── README.md                            # 部署与日常运维说明
├── .gitignore                           # 忽略 /.env、/data/、/keys/、/config/、/runtime/
├── .env.example                         # 环境变量配置模板
├── Dockerfile.image-updater             # 基于 docker:cli 的镜像轮询与重建器
├── Dockerfile.web-watcher               # 基于 alpine:3.21 的前端发布同步器
├── Dockerfile.tunnel                    # 基于 alpine:3.21 + cloudflare/cloudflared 的隧道镜像
├── docker-compose.yml                   # 7 服务编排与卷/健康检查定义
├── docker/
│   ├── Caddyfile                        # Caddy 网关路由与静态资源回退规则
│   ├── entrypoint-server.sh             # npps4 入口：守护 main.py 并响应 restart.token
│   ├── entrypoint-admin-api.sh          # admin-api 入口：守护 uvicorn 并响应 restart.token
│   ├── entrypoint-config-watcher.sh     # config-watcher 入口：轮询 CONFIG_URL 与校验逻辑
│   ├── entrypoint-image-updater.sh      # image-updater 入口：轮询 SERVER_IMAGE 与兼容性校验重建
│   ├── entrypoint-web-watcher.sh        # web-watcher 入口：轮询 manifest.json 与原子发布 ZIP
│   └── entrypoint-tunnel.sh             # tunnel 入口：cloudflared 启动、公网探测与状态持久化
├── npps4-ctl.sh                         # Linux / macOS 启停与运维脚本（Bash）
├── npps4-ctl.ps1                        # Windows 启停与运维脚本（PowerShell 5.1+ / 7+）
├── data/                                # (gitignored) 宿主机持久化目录 -> /app/data
├── keys/                                # (gitignored) 宿主机私钥目录 -> /keys:ro
├── config/                              # (gitignored) 校验后的有效配置 -> /config/config.toml
└── runtime/                             # (gitignored) 运行时状态、锁与信号目录 -> /runtime
    ├── restart.token                    # config.toml 的 SHA-256 指纹，触发 npps4/admin-api 重载
    ├── server-image-revision.txt        # 当前应用的服务端镜像 OCI revision 与 digest
    ├── image-update-status.json         # 最近一次镜像轮询状态与候选镜像元数据
    ├── config-updated.txt               # 最近一次配置变更时间
    ├── config-status.json               # 最近一次配置轮询状态
    ├── web-revision.txt                 # 当前激活的前端 revision 与部署时间
    ├── web-deploy-status.json           # 最近一次前端轮询状态与元数据
    ├── tunnel-url.txt                   # 当前临时 Tunnel URL（就绪后写入，停止时清理）
    └── tunnel-state.json                # 隧道生命周期状态与 URL 元信息
```

---

## 4. Docker Compose 编排与本地辅助镜像

### 4.1 镜像来源与本地构建

- **上游镜像（`SERVER_IMAGE`）**：`config-watcher`、`npps4`、`admin-api` 均直接使用 `${SERVER_IMAGE}`（如 `ghcr.io/ayupyon/npps4:master`）。需确保 GHCR 包在 GitHub Packages 中已设为 **Public**（新建包默认为 Private），或在宿主机预先执行 `docker login ghcr.io`。
- **官方基础镜像**：`caddy` 使用 `caddy:2-alpine`。
- **本地辅助镜像**：
  - `Dockerfile.image-updater`：基于 `docker:cli`，安装 `bash`、`flock`、`jq`、`tini`。
  - `Dockerfile.web-watcher`：基于 `alpine:3.21`，安装 `bash`、`ca-certificates`、`coreutils`、`curl`、`flock`、`jq`、`tini`、`unzip`。
  - `Dockerfile.tunnel`：通过 `ARG CLOUDFLARED_VERSION=2026.12.0` 从 `cloudflare/cloudflared:${CLOUDFLARED_VERSION}` 拷贝对应架构的 `/usr/local/bin/cloudflared` 至 `alpine:3.21`（内置 `bash`、`ca-certificates`、`curl`、`jq`、`tini`）。

### 4.2 服务定义概要

1. **`config-watcher`**
   - 依赖：`无`，健康检查验证 `/tmp/npps4-config-watcher-ready` 与 `/config/config.toml` 存在（`start_period: 10m`）。
   - 挂载：`./docker/entrypoint-config-watcher.sh`（`:ro`）、`./config:/config`、`./keys:/keys:ro`、`./runtime:/runtime`。
2. **`npps4`**
   - 依赖：`config-watcher (condition: service_healthy)`。
   - 环境变量：`NPPS4_CONFIG=/config/config.toml`、`NPPS4_WORKER`、`NPPS4_PORT`、`NPPS_KEY_PASSWORD`、`GRACEFUL_STOP_TIMEOUT`。
   - 挂载：`./docker/entrypoint-server.sh`（`:ro`）、`./config:/config:ro`、`./data:/app/data`、`./keys:/keys:ro`、`./runtime:/runtime:ro`。
   - 端口与健康检查：映射 `${NPPS4_BIND_HOST:-127.0.0.1}:${NPPS4_HOST_PORT:-51376}:${NPPS4_PORT:-51376}`，探测 `http://127.0.0.1:$NPPS4_PORT/server_info.json`。
3. **`admin-api`**
   - 网络与依赖：`network_mode: "service:npps4"`；依赖 `config-watcher (service_healthy)` 与 `npps4 (service_started, restart: true)`。
   - 环境变量：`NPPS4_CONFIG=/config/config.toml`、`NPPS4_CONFIG_ADMIN_API_HOST=0.0.0.0`、`NPPS4_CONFIG_ADMIN_API_PORT` / `ADMIN_API_PORT`、`NPPS_KEY_PASSWORD`、`GRACEFUL_STOP_TIMEOUT`。
   - 健康检查：探测 `http://127.0.0.1:$ADMIN_API_PORT/api/v1/health`。
4. **`image-updater`**
   - 依赖：`config-watcher (service_healthy)`、`npps4 (service_started)`、`admin-api (service_started)`。
   - 挂载：`/var/run/docker.sock:/var/run/docker.sock`、`.:/deploy:ro`、`./runtime:/runtime`。
5. **`web-watcher`**
   - 挂载：`web_dist:/srv/web-dist`、`./runtime:/runtime`。
   - 健康检查：验证 `/tmp/npps4-web-watcher-ready` 且 `/srv/web-dist/current/index.html` 非空（`start_period: 10m`）。
6. **`caddy`**
   - 依赖：`npps4 (service_healthy)`、`admin-api (service_started)`、`web-watcher (service_started)`。
   - 挂载：`./docker/Caddyfile:/etc/caddy/Caddyfile:ro`、`web_dist:/srv/web-dist:ro`。
   - 端口与健康检查：映射 `${CADDY_BIND_HOST:-127.0.0.1}:${CADDY_HOST_PORT:-8080}:${CADDY_PORT:-8080}`，探测 `http://127.0.0.1:$CADDY_PORT/__caddy_health`。
7. **`tunnel`**（`profiles: ["temp-tunnel"]`）
   - 依赖：`caddy (service_healthy)`。
   - 挂载：`./runtime:/runtime`。
   - 转发目标：`http://caddy:${CADDY_TUNNEL_PORT:-8081}`。

---

## 5. 核心模块实现细节

### 5.1 远端配置同步与校验（`docker/entrypoint-config-watcher.sh`）

1. **条件请求与重定向控制**：
   - 当本地已就绪且存在 `/config/config.toml` 时，携带 `If-None-Match`（`ETag`）与 `If-Modified-Since`（`Last-Modified`）请求 `CONFIG_URL`。
   - 未配置 `CONFIG_AUTH_HEADER` 时允许最多 5 次重定向；配置鉴权头时禁止重定向并要求直链。
2. **Schema 与私钥校验（含 `--validate` 模式）**：
   - 使用 `/opt/venv/bin/python` 导入 `npps4.config.data.ConfigData` 并执行 `ConfigData.model_validate({})` 校验 TOML 结构，同时使用 `Cryptodome.PublicKey.RSA.import_key` 校验私钥与 `NPPS_KEY_PASSWORD`（或配置中的密码）。
   - 校验诊断输出默认静默脱敏，避免泄露配置内容或密钥密码。
3. **原子安装与重载信号**：
   - 在 `/runtime/.config-watcher.lock` 文件锁保护下原子替换 `/config/config.toml`，并写入 `/config/config.toml` 的 SHA-256 至 `/runtime/restart.token`，同时更新 `/runtime/config-updated.txt` 与 `/runtime/config-status.json`。
   - 远端异常或校验失败时保留现有有效 `/config/config.toml`，状态写为 `retrying`。

### 5.2 服务端镜像更新与兼容性预检（`docker/entrypoint-image-updater.sh`）

1. **项目与宿主机路径发现**：通过 `docker inspect "$HOSTNAME"` 读取 Compose 标签（`com.docker.compose.project`、`working_dir`、`config_files`）与 `/deploy` 挂载源路径（兼容 Windows Docker Desktop `/run/desktop/mnt/host/...` 路径映射），结合 `/deploy/.env` 组装 `docker compose` 命令。
2. **拉取与一致性检查**：每 `IMAGE_POLL_INTERVAL` 秒执行 `docker pull --quiet "$SERVER_IMAGE"`，提取 `image_id`、`org.opencontainers.image.revision` 与 `RepoDigests` 摘要。
3. **隔离兼容性校验与滚动重建**：
   - 获取 `/runtime/.config-watcher.lock` 后，若 `npps4`、`admin-api`、`config-watcher` 中任一服务镜像 ID 与目标不一致（或同 `image_id` 上次 `rollout_failed`），使用 `--rm --pull never --network none` 运行候选镜像的 `entrypoint-config-watcher.sh --validate /config/config.toml`（传入 `NPPS_KEY_PASSWORD`）。
   - 校验失败时写入 `status: "incompatible"` 至 `/runtime/image-update-status.json` 并保持现有容器运行。
   - 校验通过并确认标签未在校验期间变化后，执行 `docker compose up -d --no-build --no-deps --pull never --force-recreate npps4 admin-api config-watcher`，并清理无标签旧镜像 ID，记录 `/runtime/server-image-revision.txt`。

### 5.3 管理前端制品轮询与原子切换（`docker/entrypoint-web-watcher.sh`）

1. **Manifest 校验**：每 `WEB_POLL_INTERVAL` 秒（存在激活版本时携带 `If-None-Match`）轮询 `WEB_MANIFEST_URL`，要求 `manifest.json` 满足：
   - `revision`：40 位小写十六进制 Git commit SHA
   - `built_at`：UTC ISO-8601 时间戳（`Z` 或 `+00:00`）
   - `base_path`：严格等于 `"/admin/"`
   - `filename`：合法 `.zip` 文件名（无路径分隔符与 `..`）
   - `sha256`：64 位小写十六进制 SHA-256
2. **归档下载、安全校验与原子发布**：
   - 当 `sha256` 与当前 `/srv/web-dist/current/.release-manifest.json` 不同时，下载 `WEB_ARCHIVE_URL`（未配置时取 `WEB_MANIFEST_URL` 同目录拼接 `filename`）。
   - 核对 ZIP 的 SHA-256、压缩包完整性，并拒绝符号链接、`..`、绝对路径、反斜杠及保留文件名（`.previous-*`、`.release-manifest.json*`）。
   - 解压后校验根目录下存在非空 `index.html` 与 `assets/` 目录，建立 `.previous-1` 与 `.previous-2` 软链接，原子替换 `/srv/web-dist/current` 并清理更早版本，写入 `/runtime/web-revision.txt` 与 `/runtime/web-deploy-status.json`。

### 5.4 服务端与 Admin API 优雅重启（`entrypoint-server.sh` / `entrypoint-admin-api.sh`）

- 两者均在独立进程组（`setsid`）中启动服务进程（`main.py` 与 `uvicorn npps4.run.admin_api:main`），每 2 秒轮询 `/runtime/restart.token`。
- 检测到 `restart.token` 变化时向进程组发送 `SIGTERM`，最多等待 `GRACEFUL_STOP_TIMEOUT` 秒（默认 `15`s，超时后 `SIGKILL`），随后自动拉起新进程；收到容器 `SIGTERM`/`SIGINT` 时执行优雅关闭并退出。

### 5.5 临时公网隧道（`docker/entrypoint-tunnel.sh`）

- 启动 `cloudflared tunnel --no-autoupdate --url "http://caddy:${CADDY_TUNNEL_PORT:-8081}"`（支持 `CLOUDFLARED_PROTOCOL=auto|http2|quic`）。
- 解析到 `https://[a-z0-9-]+\.trycloudflare\.com` 后，主动探测 `<url>/server_info.json` 确认返回 HTTP 200 且为合法 JSON 对象，随后原子写入 `/runtime/tunnel-url.txt` 并更新 `/runtime/tunnel-state.json`（含 `status: "ready"`、`url`、`admin_url`、`server_info_url`、`target`、`started_at`、`container_id`）。
- 退出时更新 `tunnel-state.json` 为 `"stopped"` 并删除过期的 `/runtime/tunnel-url.txt`。

---

## 6. 跨平台运维脚本（Bash + PowerShell）

提供功能对等的入口脚本：`./npps4-ctl.sh`（Linux / macOS）与 `.\npps4-ctl.ps1`（Windows PowerShell 5.1+ / 7+）。

| 子命令 | Bash 用法 | PowerShell 用法 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `start` | `./npps4-ctl.sh [--no-sudo] start [--use-temporary-url] [--config-url URL] [--build]` | `.\npps4-ctl.ps1 start [-UseTemporaryUrl] [-ConfigUrl URL] [-Build]` | 检查 `.env`，创建宿主机目录，执行 `up -d --pull missing`；启用 `--use-temporary-url` 时附加 `--profile temp-tunnel` 并等待 `TUNNEL_READY_TIMEOUT` 秒后打印公网与管理 URL |
| `stop` | `./npps4-ctl.sh [--no-sudo] stop` | `.\npps4-ctl.ps1 stop` | 停止全部服务（含 `temp-tunnel` profile）并清理 `runtime/tunnel-url.txt` |
| `restart` | `./npps4-ctl.sh [--no-sudo] restart [--use-temporary-url]` | `.\npps4-ctl.ps1 restart [-UseTemporaryUrl]` | 先停止全部服务再重新启动（未传 `--use-temporary-url` 时关闭临时隧道） |
| `status` | `./npps4-ctl.sh [--no-sudo] status` | `.\npps4-ctl.ps1 status` | 输出 `docker compose --profile temp-tunnel ps -a`、镜像/配置/前端的修订与状态文件，以及就绪后的临时公网与管理 URL |
| `url` | `./npps4-ctl.sh [--no-sudo] url` | `.\npps4-ctl.ps1 url` | 校验并输出当前就绪的临时公网 URL |
| `logs` | `./npps4-ctl.sh [--no-sudo] logs [SERVICE] [-f\|--follow]` | `.\npps4-ctl.ps1 logs [SERVICE] [-Follow\|-f]` | 查看全部或指定服务（`npps4`、`admin-api`、`config-watcher`、`image-updater`、`web-watcher`、`caddy`、`tunnel`）日志 |

> **说明**：`npps4-ctl.sh` 默认使用 `sudo docker`，可在子命令前或后传入 `--no-sudo` 关闭；`npps4-ctl.ps1` 同时兼容 PowerShell 参数（如 `-UseTemporaryUrl`）与 POSIX 风格参数（如 `--use-temporary-url`）。

---

## 7. 验收清单

- [ ] **基础启动**：配置 `.env` 后执行 `start`，7 个基础运行服务（不含 `tunnel`）正常拉取/构建并进入健康状态，Caddy `/server_info.json`、`/api/v1/health` 与 `/admin/` 正常响应。
- [ ] **服务端镜像自动更新与兼容性拦截**：GHCR 推送新 `SERVER_IMAGE` 后，`image-updater` 校验配置兼容并重建 `npps4`、`admin-api`、`config-watcher`；不兼容时写入 `incompatible` 并保持原服务在线。
- [ ] **远端配置热更新与拦截**：修改 `CONFIG_URL` 指向的配置后，`config-watcher` 校验通过并更新 `restart.token` 触发后端重载；推送非法 TOML 时保留现网配置。
- [ ] **前端发布同步与旧资源兜底**：更新 `latest-main` 的 `manifest.json` 与 ZIP 后，`web-watcher` 原子切换 `/srv/web-dist/current` 并保留 `.previous-1`/`.previous-2`，Caddy 正常兜底旧版 `/assets/*`。
- [ ] **临时隧道与不断线更新**：执行 `start --use-temporary-url` 后 `status`/`url` 返回公网地址；后端镜像或配置更新期间隧道域名保持不变；执行 `stop` 后清理 `runtime/tunnel-url.txt`。
