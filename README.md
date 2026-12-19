# NPPS4 Docker Compose 部署仓库

本仓库使用 Docker Compose 部署 NPPS4 游戏服、Admin API 与管理前端（由 Caddy 统一反向代理），并提供 Linux/macOS Bash 与 Windows PowerShell 启停脚本。上游 CI 负责将服务端镜像发布至 GHCR，并将管理前端构建产物（`manifest.json` 与 `web-management-dist.zip` 等归档）发布至 GitHub 公开滚动 Release（tag 为 `latest-main`），本部署栈分别独立轮询服务端镜像、远端配置与前端发布。

---

## 核心特性

- **CI 镜像自动更新与兼容性护栏**：`image-updater` 定时拉取 GHCR 上的 `SERVER_IMAGE`，检测到 `npps4`、`admin-api` 或 `config-watcher` 的运行镜像 ID 变化时，先使用候选镜像在隔离的 `--network none` 容器中校验当前 `config/config.toml` 与 `keys/`。校验不通过时记录 `incompatible` 并保留线上服务；校验通过后重建上述三个服务端容器并清理无标签旧镜像，`caddy`、`web-watcher` 与 `tunnel` 保持在线不中断。
- **远端配置自动同步与平滑重载**：`config-watcher` 定时轮询 `CONFIG_URL`（支持 `ETag` / `Last-Modified` 条件请求），通过 NPPS4 Schema 与 RSA 私钥校验后原子写入 `config/config.toml`，并更新 `runtime/restart.token` 通知 `npps4` 与 `admin-api` 优雅重载。远端故障或配置无效时保留当前有效配置；本地已有合法配置时即使远端不可达也可正常启动。
- **统一网关入口**：Caddy 在 `/admin/*` 提供管理前端并支持 Vue Router History 路由，在 `/game-assets/*` 直接从 `game_assets` 卷提供公开静态资源（拒绝 `.db_`、`beatmaps/`、`catalog_meta.json`、`assets_manifest.json`、`manifest.json` 与 `.previous-*` 等私有/历史路径），将 `/api/*` 转发至 `admin-api`，其余请求转发至 `npps4`。两个后端共用网络命名空间（`network_mode: "service:npps4"`），通过 `runtime/restart.token` 平滑重载。
- **管理前端滚动发布同步**：`web-watcher` 轮询 GitHub `latest-main` 滚动发布的 `manifest.json`（支持 `If-None-Match`），校验元数据、SHA-256 与 ZIP 安全性后原子切换 `/srv/web-dist/current`。`web_dist` 保留当前版本及最近两个旧版本（`.previous-1`、`.previous-2`）供浏览器升级过渡期回退，直接请求 `/.previous-*` 返回 HTTP 404。
- **静态资源发布同步**：`assets-watcher` 轮询 `STATIC_ASSETS_MANIFEST_URL`（或响应 `/runtime/assets-sync.trigger` 立即同步），校验发布清单、各模块与分片 SHA-256、SQLite 完整性与结构（`units`、`items`、`events`）、单包/分片 `previews` 及跨模块引用一致性后，原子切换 `/srv/game-assets/current`（保留 `.previous-1`、`.previous-2`），与 `config-watcher` 协同更新 `runtime/restart.token` 第 2 行触发后端平滑重载，并在 `EVENT_HEALTH_URL` 健康检查失败时自动回滚至 `.previous-1`。
- **按需启用 `cloudflared` 临时隧道**：通过 `--use-temporary-url`（PowerShell 亦支持 `-UseTemporaryUrl`）启用 `temp-tunnel` profile 将 Caddy 暴露至公网。隧道连接 Caddy 的 Docker 内网专用监听端口，使 `admin-api` 能够获取访客真实 IP；Caddy 健康检查（`/__caddy_health`）仅限容器回环访问。隧道通过公网 `/server_info.json` 校验连通性，且在后端镜像更新或配置重载期间保持原域名不断线。
- **数据与密钥隔离**：玩家数据（`data/`）、私钥（`keys/`）、生效配置（`config/`）和运行态文件（`runtime/`）均独立挂载至宿主机并纳入 `.gitignore`。

---

## 架构与服务

| 服务 | 镜像来源 | 职责 |
| :--- | :--- | :--- |
| `npps4` | `SERVER_IMAGE`（GHCR） | 运行 `main.py`（`NPPS4_CONFIG=/config/config.toml`），每 2 秒监听 `runtime/restart.token` 变化并优雅重启。 |
| `admin-api` | `SERVER_IMAGE`（GHCR） | 在 `npps4` 网络命名空间内运行 `npps4.run.admin_api:main`（`network_mode: "service:npps4"`），监听 `runtime/restart.token` 优雅重载。 |
| `config-watcher` | `SERVER_IMAGE`（GHCR） | 轮询 `CONFIG_URL`，校验 TOML Schema 与 RSA 私钥，原子更新 `config/config.toml` 与 `runtime/restart.token`。 |
| `image-updater` | 本地构建（`Dockerfile.image-updater`） | 轮询 `SERVER_IMAGE`，在隔离容器中校验候选镜像与当前配置的兼容性，随后重建 `npps4`、`admin-api` 与 `config-watcher`。 |
| `web-watcher` | 本地构建（`Dockerfile.web-watcher`） | 轮询 `WEB_MANIFEST_URL`，校验并解压前端 ZIP 至 `web_dist`，原子切换 `/srv/web-dist/current`。 |
| `assets-watcher` | 本地构建（`Dockerfile.assets-watcher`） | 轮询 `STATIC_ASSETS_MANIFEST_URL` 并监听触发文件，校验并解压静态资源包至 `game_assets`，原子切换 `/srv/game-assets/current` 并更新 `runtime/restart.token`。 |
| `caddy` | `caddy:2-alpine` | 按 [`docker/Caddyfile`](docker/Caddyfile) 路由：`/admin/*` 指向 `web_dist`，`/game-assets/*` 指向 `game_assets` 公开文件，`/api/*` 转发至 `admin-api`，其余路径转发至 `npps4`。 |
| `tunnel` | 本地构建（`Dockerfile.tunnel`） | 可选服务（`profiles: ["temp-tunnel"]`），运行 `cloudflared` Quick Tunnel 指向 Caddy 内部隧道端口。 |

Caddy 在 [`docker/Caddyfile`](docker/Caddyfile) 中开放两个内部监听端口，并配置静态资源访问限制：

两个入口均信任内网代理的转发头，兼容宿主机运行的 Cloudflare Tunnel 与 Compose 内置隧道。游戏服启动脚本与 Admin API 一样，仅信任回环和私有 IPv4 网段的转发头，确保 HTTPS 公网请求生成 HTTPS 下载地址。修改此配置后重启 `npps4` 并重载 Caddy。

- `CADDY_PORT`（默认 `8080`，映射至 `CADDY_BIND_HOST:CADDY_HOST_PORT`）：负责宿主机直连入口。
- `CADDY_TUNNEL_PORT`（默认 `8081`）：Docker 内网专用的隧道监听端口，配置了 `trusted_proxies static private_ranges` 与 `trusted_proxies_strict`，以便 `admin-api` 准确解析隧道转发的访客 IP。
- `/__caddy_health`：仅对容器回环地址（`127.0.0.1` / `::1`）返回 `200 ok`，其余来源一律返回 `404`。
- `/game-assets/*`：从 `game_assets` 提供只读静态资源，仅放行 `<module>/(assets|client)/...` 公开路径（优先 `/current{path}`，回退 `/current/.previous-1{path}`）；请求 `/game-assets` 根路径或匹配 `/.previous-*`、`/.`、`/..`、`/beatmaps`、`/*.db_`、`/catalog_meta.json`、`/assets_manifest.json`、`/manifest.json` 的路径一律返回 `404`。

---

## 上游 CI 产物约定

- **服务端镜像（`SERVER_IMAGE`）**：由上游 CI 发布至 GHCR（例如 `ghcr.io/ayupyon/npps4:master`），镜像内包含 `/app` 应用代码、`/opt/venv` Python 虚拟环境以及 `org.opencontainers.image.revision` OCI 标签。**注意：GHCR 新发布的镜像包默认为私有（Private），需在 GitHub Packages 设置中将其改为公开（Public）；若保持私有，请在宿主机预先执行 `docker login ghcr.io`。**
- **前端滚动发布（`WEB_MANIFEST_URL`）**：由上游 CI 发布至 GitHub 公开滚动 Release（tag 为 `latest-main`），包含 `manifest.json` 与前端 ZIP 归档（如 `web-management-dist.zip`）。`web-watcher` 校验 `manifest.json` 时要求包含以下字段：
  - `revision`：40 位小写十六进制 Git commit SHA
  - `built_at`：UTC ISO-8601 时间戳（`Z` 或 `+00:00` 结尾）
  - `base_path`：必须严格为 `"/admin/"`
  - `filename`：`.zip` 归档文件名（不得包含路径分隔符或 `..`）
  - `sha256`：归档文件的 64 位小写十六进制 SHA-256 摘要
  ZIP 归档根目录必须包含非空的 `index.html` 与 `assets/` 目录，且不得包含符号链接或路径穿越条目。

---

## 环境要求

- Docker Engine（或 Docker Desktop）与 Docker Compose 插件（`docker compose` v2）
- 宿主机运维脚本支持：
  - Linux / macOS：Bash（`./npps4-ctl.sh`，默认通过 `sudo docker` 执行，可通过 `--no-sudo` 关闭）
  - Windows：Windows PowerShell 5.1+ 或 PowerShell 7+（`.\npps4-ctl.ps1`）

---

## 快速开始

### 1. 准备环境变量与远端配置

复制模板并填写必填项：

```bash
cp .env.example .env
# 启动前请先编辑 .env
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
# 启动前请先编辑 .env
```

编辑 `.env` 并确认以下三个核心配置：

- `SERVER_IMAGE`：GHCR 服务端镜像地址与标签（例如 `ghcr.io/ayupyon/npps4:master`）
- `WEB_MANIFEST_URL`：`latest-main` 滚动发布的 `manifest.json` 下载地址
- `CONFIG_URL`：远端 `config.toml` 下载地址

在远端 `config.toml` 的 `[admin_api]` 段中配置 `admin_password_hash`（可使用服务端仓库的 `python scripts/set_admin_password.py` 生成）。建议设置固定的随机 `session_secret`，以在 API 重载后保留管理会话；通过 HTTPS 临时隧道访问时，请将 `cookie_secure` 设为 `true`。

> 如服务端使用自定义 RSA 私钥，请将私钥文件放入 `./keys/`，并在远端 `config.toml` 中将 `server_private_key` 设为 `/keys/<你的私钥文件名>`；若私钥已加密，可在 `.env` 中配置 `NPPS_KEY_PASSWORD`。

### 2. 启动服务

```bash
# Linux / macOS
./npps4-ctl.sh start

# Windows PowerShell
.\npps4-ctl.ps1 start
```

每次 `start` 和 `restart` 都会按顺序完成以下步骤，任一步失败即中止：

1. 执行 `docker compose pull --policy always --ignore-buildable`，检查并拉取 `SERVER_IMAGE` 与 Caddy 当前配置标签的最新镜像。
2. 执行 `docker compose build --pull`，更新基础镜像并构建 `image-updater`、`web-watcher`、`assets-watcher`；启用临时隧道时还会构建 `tunnel`。构建保留缓存，基础镜像与本地文件均未变化时复用已有层。
3. 若已有 `config/config.toml`，通过新构建的 `image-updater` 执行一次性 `--validate-startup` 校验：获取配置锁，使用候选服务端镜像的确切 ID 在 `--network none` 隔离容器中校验当前配置与 RSA 私钥，并确认镜像标签在校验期间未变化。首次部署尚无本地配置时，由 `config-watcher` 在启动后下载并校验远端配置。
4. 执行 `docker compose up -d --no-build --pull never`，使用准备好的镜像启动服务；镜像或配置变化的现有容器会被重建。

准备镜像与校验配置期间，控制脚本不会停止现有服务或清除临时隧道 URL；`restart` 会在准备成功后才停止并重新启动部署栈。运行中的 `image-updater` 仍按原有周期独立检查服务端更新。

`--use-temporary-url`（PowerShell 亦支持 `-UseTemporaryUrl`）会在上述各阶段统一启用 `temp-tunnel` profile。`--build` / `-Build` 继续作为兼容参数接受，默认流程已包含构建。

“最新”指当前配置标签的最新镜像：`alpine:3.21`、`caddy:2-alpine` 等标签仅跟踪各自版本范围；`Dockerfile.tunnel` 中固定的 `CLOUDFLARED_VERSION` 需另行修改才会升级版本号。固定 digest 的镜像保持该 digest 对应的版本。

默认可通过以下本地地址访问各入口：

- 管理前端：`http://127.0.0.1:8080/admin/`
- Admin API 健康检查：`http://127.0.0.1:8080/api/v1/health`
- 游戏服信息：`http://127.0.0.1:8080/server_info.json`

容器内的 `NPPS4_PORT` 请保持为 `51376`，以便同网络命名空间内的 Admin API 在线监测通过 `127.0.0.1:51376` 探测游戏服；如需修改宿主机监听端口，请调整 `NPPS4_HOST_PORT` 或 `CADDY_HOST_PORT`。

### 3. 从旧版 Git 部署迁移

切换至当前 Compose 编排前，请先停止旧版部署栈，防止旧版 `watcher` 继续写入共享配置；若已覆盖 `docker-compose.yml`，请使用 `docker stop` 按容器名停止残留的旧 `watcher` 容器。随后参照 `.env.example` 更新现有 `.env` 并执行 `start`。新部署栈会直接复用 `config/`、`data/`、`keys/`、`runtime/` 与 `web_dist` 命名卷；确认新栈运行稳定后，可自行清理遗留的旧源码和虚拟环境命名卷。

### 4. 开启临时公网 URL（可选）

在 `start` 或 `restart` 时传入 `--use-temporary-url`（PowerShell 亦支持 `-UseTemporaryUrl`），即可按需启动 Cloudflare Quick Tunnel：

```bash
# Linux / macOS
./npps4-ctl.sh start --use-temporary-url

# Windows PowerShell（同时支持 -UseTemporaryUrl 与 --use-temporary-url）
.\npps4-ctl.ps1 start --use-temporary-url
```

`tunnel` 会等待 `caddy` 就绪后，主动探测公网 `<url>/server_info.json` 返回 HTTP 200 且为合法 JSON 对象，随后输出临时公网地址、客户端配置地址（`/server_info.json`）、管理页地址（`/admin/`）以及持久化文件路径 `./runtime/tunnel-url.txt`。

`Dockerfile.tunnel` 从官方 `cloudflare/cloudflared:${CLOUDFLARED_VERSION}` 镜像提取对应系统架构的 `cloudflared` 二进制文件（支持 Linux AMD64 与 ARM64）。

---

## 自动轮询与兼容性护栏

- **服务端镜像更新（`image-updater`）**：每 `IMAGE_POLL_INTERVAL` 秒拉取一次 `SERVER_IMAGE`。当 `npps4`、`admin-api`、`config-watcher` 中任一容器的镜像 ID 与目标不一致时，`image-updater` 获取 `/runtime/.config-watcher.lock` 文件锁，并使用候选镜像启动隔离的 `--rm --pull never --network none` 临时容器运行 `entrypoint-config-watcher.sh --validate /config/config.toml` 校验配置与 RSA 私钥。若校验失败，则将 `status: "incompatible"` 写入 `runtime/image-update-status.json` 并保持现有容器运行；若校验通过且标签在校验期间未发生变化，则重建 `npps4`、`admin-api` 与 `config-watcher` 并清理无标签的旧镜像 ID。
- **远端配置同步（`config-watcher`）**：每 `CONFIG_POLL_INTERVAL` 秒轮询一次 `CONFIG_URL`（本地配置就绪后自动携带 `If-None-Match` 与 `If-Modified-Since`）。新下载的配置需通过 NPPS4 `ConfigData` Schema 与 RSA 私钥校验，才会在锁保护下原子替换 `config/config.toml` 并更新 `runtime/restart.token`。`npps4` 与 `admin-api` 每 2 秒检查一次 `restart.token`，检测到变化后发送 `SIGTERM`（超时 `GRACEFUL_STOP_TIMEOUT` 后升级为 `SIGKILL`）完成平滑重载。
- **管理前端发布（`web-watcher`）**：每 `WEB_POLL_INTERVAL` 秒轮询一次 `WEB_MANIFEST_URL`（存在激活版本时携带 `If-None-Match`）。当 `manifest.json` 中的 `sha256` 变化时，下载对应归档并校验 SHA-256 与 ZIP 安全性（拒绝符号链接与路径穿越），确认根目录存在非空 `index.html` 与 `assets/` 后解压发布，链接 `.previous-1` 与 `.previous-2` 并原子切换 `/srv/web-dist/current`。清单校验失败、404 或哈希不匹配时保持当前版本在线并等待下轮重试。
- **静态资源同步（`assets-watcher`）**：每 `STATIC_ASSETS_POLL_INTERVAL` 秒轮询一次 `STATIC_ASSETS_MANIFEST_URL`（为空时保持空闲等待）。向 `/runtime/assets-sync.trigger`（`STATIC_ASSETS_SYNC_TRIGGER`）写入或更新内容可立即触发一次同步。`assets-watcher` 校验 `manifest.json`（`schema_version == 1`）、各模块及 `previews-shard-NNN.zip` 分片的 SHA-256 与 ZIP 安全性（拒绝符号链接、路径穿越与跨分片重复路径），并在切换 `current` 前对已暂存发布执行统一完整性与跨模块校验：
  - `units`：校验 `catalog_meta.json`、`unit.db_`（`PRAGMA quick_check` 与 67 表完整结构 SHA-256）、`unit_catalog.sqlite`（5 张表、7 个索引、13 份必需 `catalog_documents` 与外键一致性）、`unit_limit_curves` 与 `unit_level_limit_m` / `unit_level_limit_pattern_m`（`100..500` 共 401 行）映射一致性、`unit_db_<sha8>.zip`、按需生成的 `custom_card_art.json`（仅在存在自制社员时出现且与 `unit_m` 一致），以及 `assets_manifest.json` / `unit_assets_<sha8>.zip`；
  - `events`：校验固定发布快照（`schedule.json`、`installed.json`、`definitions/*/runtime.json`、呈现 ZIP）及 `event_catalog.sqlite` 与 `installed.json` 的一致性；
  - `previews`：兼容单包 `previews-bundle.zip` 与分片 `previews-shard-NNN.zip` 合并目录，校验多尺寸 WebP 变体（`thumb`/`medium`/`full`）、文件头与 SHA-256、`max_shard_bytes` 及全量引用覆盖；
  - 跨模块引用校验：校验 `units` 资产路径存在于 `previews`，以及 `events` 选中社员存在于 `units`、奖励引用存在于启用 `items` 或选中 `u<id>` 社员、曲目存在于 `songs/live.db_`、横幅/背景存在于 `previews` 且尺寸匹配。
  对未变更模块通过硬链接复用（遇 `EXDEV`/`EMLINK` 时回退为复制），若目标版本为 `.previous-1` 则直接复用已保留目录实现快速回滚；随后原子切换 `/srv/game-assets/current`（维护 `.previous-1` 与 `.previous-2`），并在 `/runtime/.config-watcher.lock` 锁保护下更新 `runtime/restart.token` 第 2 行（`assets-revision=<revision>`）同时保留第 1 行的配置 SHA-256（`config-watcher` 更新配置时亦会保留第 2 行）。当配置 `EVENT_HEALTH_URL`（Compose 默认 `http://npps4:51376/event-health`）时，切换后通过 `/srv/game-assets/event-status.json` 跟踪 `checking`/`active`/`rolled_back`/`failed` 状态；若健康检查未通过或上次检查中断，自动回滚 `current` 至 `.previous-1`（或清理无历史版本的 `current`）并重写 `restart.token`。每次轮询还会先对账已激活的 `current` 与 `restart.token`，防止切换与写令牌之间意外退出导致重载遗漏。相关单元测试位于 `deploy/tests/test_assets_watcher.py` 与 `deploy/tests/test_unified_catalogs.py`。

> **Docker Socket 安全说明**：`image-updater` 通过挂载 `/var/run/docker.sock` 管理本 Compose 项目。拥有 Docker Socket 权限等同于控制宿主机 Docker 守护进程，请仅使用受信任的部署文件与镜像。`image-updater` 通过自身容器标签识别 Compose 项目名、宿主机工作目录与配置文件列表，并从只读挂载 `/deploy` 读取编排文件与 `.env`。请将需要持久生效的 Compose 插值变量全部写入 `.env`，确保宿主机与容器内的 `docker compose` 解析结果一致。

---

## 启停与运维命令

> **Linux / macOS `sudo` 说明**：`./npps4-ctl.sh` 默认通过 `sudo docker` 执行容器命令；在子命令前或后传入 `--no-sudo` 可改为直接调用 `docker`。
>
> **PowerShell 参数兼容说明**：`.\npps4-ctl.ps1` 同时支持 PowerShell 风格开关（如 `-UseTemporaryUrl`、`-ConfigUrl`、`-Build`、`-Follow`）与 POSIX 风格参数（如 `--use-temporary-url`、`--config-url`、`--build`、`--follow`、`-f`）。

| 操作 | Bash（`./npps4-ctl.sh [--no-sudo]`） | PowerShell（`.\npps4-ctl.ps1`） |
| :--- | :--- | :--- |
| 启动 | `./npps4-ctl.sh start [--use-temporary-url] [--config-url URL] [--build]` | `.\npps4-ctl.ps1 start [-UseTemporaryUrl] [-ConfigUrl URL] [-Build]` |
| 停止 | `./npps4-ctl.sh stop` | `.\npps4-ctl.ps1 stop` |
| 重启 | `./npps4-ctl.sh restart [--use-temporary-url]` | `.\npps4-ctl.ps1 restart [-UseTemporaryUrl]` |
| 查看状态 | `./npps4-ctl.sh status` | `.\npps4-ctl.ps1 status` |
| 读取公网 URL | `./npps4-ctl.sh url` | `.\npps4-ctl.ps1 url` |
| 查看日志 | `./npps4-ctl.sh logs [SERVICE] [-f\|--follow]` | `.\npps4-ctl.ps1 logs [SERVICE] [-Follow\|-f]` |

`logs` 可选的 `SERVICE` 名称为：`npps4`、`admin-api`、`config-watcher`、`image-updater`、`web-watcher`、`caddy`、`tunnel`。

执行 `status` 会输出 `docker compose --profile temp-tunnel ps -a` 以及以下运行态信息（存在时显示）：

- `Server image revision`（`runtime/server-image-revision.txt`）
- `Image update status`（`runtime/image-update-status.json`）
- `Config updated`（`runtime/config-updated.txt`）
- `Config update status`（`runtime/config-status.json`）
- `Web revision`（`runtime/web-revision.txt`）
- `Web deploy status`（`runtime/web-deploy-status.json`）
- `Temporary public URL` 与 `Admin URL`（临时隧道就绪时显示）

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `SERVER_IMAGE` | （必填） | GHCR 服务端镜像与标签，例如 `ghcr.io/ayupyon/npps4:master` |
| `IMAGE_POLL_INTERVAL` | `120` | 服务端镜像轮询间隔（秒） |
| `WEB_MANIFEST_URL` | （必填） | `latest-main` 滚动发布 `manifest.json` 的 HTTP(S) 地址 |
| `WEB_POLL_INTERVAL` | `120` | 前端清单轮询间隔（秒） |
| `WEB_ARCHIVE_URL` | （由清单推导） | 可选的归档 ZIP 直链地址（留空时按清单所在目录拼接清单中的 `filename`） |
| `WEB_AUTH_HEADER` | （空） | 可选的单个自定义 HTTP 请求头，同时用于清单与归档下载 |
| `STATIC_ASSETS_MANIFEST_URL` | `https://github.com/Ayupyon/NPPS4-static-resources/releases/download/latest-main/manifest.json` | 静态资源发布 `manifest.json` 地址；留空时 `assets-watcher` 空闲等待 |
| `STATIC_ASSETS_POLL_INTERVAL` | `60` | 静态资源清单轮询间隔（秒） |
| `STATIC_ASSETS_TOKEN` | （空） | 可选 GitHub Token，供 `assets-watcher` 读取私有 GitHub Release 资产（通过 GitHub Releases API 鉴权下载） |
| `STATIC_ASSETS_GITHUB_TOKEN` | （空） | 可选 GitHub Token，传递给 `admin-api` 用于 Phase 2 提交静态资源变更 |
| `STATIC_ASSETS_SYNC_TRIGGER` | `/runtime/assets-sync.trigger` | 变更该触发文件时，`assets-watcher` 立即执行一次同步检查 |
| `CONFIG_URL` | （必填） | 远端 `config.toml` 下载地址 |
| `CONFIG_POLL_INTERVAL` | `60` | 远端配置轮询间隔（秒） |
| `CONFIG_AUTH_HEADER` | （空） | 可选的单个自定义 HTTP 请求头，用于远端配置下载 |
| `NPPS4_BIND_HOST` / `NPPS4_HOST_PORT` | `127.0.0.1` / `51376` | 游戏服在宿主机的绑定地址与映射端口 |
| `NPPS4_PORT` / `NPPS4_WORKER` | `51376` / `1` | 容器内游戏服监听端口与 worker 数量 |
| `NPPS_KEY_PASSWORD` | （空） | 加密 RSA 服务器私钥的解锁密码 |
| `GRACEFUL_STOP_TIMEOUT` / `NPPS4_STOP_GRACE_PERIOD` | `15` / `30s` | 游戏服与 Admin API 进程优雅退出超时（秒）及 Docker 容器总停止宽限时间 |
| `ADMIN_API_PORT` | `51377` | `npps4` 网络命名空间内的 Admin API 监听端口 |
| `CADDY_BIND_HOST` / `CADDY_HOST_PORT` | `127.0.0.1` / `8080` | Caddy 网关在宿主机的绑定地址与映射端口 |
| `CADDY_PORT` / `CADDY_TUNNEL_PORT` | `8080` / `8081` | Caddy 容器内分别服务宿主机流量与隧道流量的独立监听端口 |
| `CLOUDFLARED_PROTOCOL` | `auto` | `cloudflared` 传输协议，可选 `auto`、`http2`、`quic` |
| `TUNNEL_READY_TIMEOUT` | `45` | 启停脚本等待临时隧道就绪的超时秒数 |

> 私有请求头请在 `.env` 中加引号，例如 `CONFIG_AUTH_HEADER='Authorization: Bearer ...'`。当设置 `CONFIG_AUTH_HEADER` 或 `WEB_AUTH_HEADER` 时，下载请求不会跟随 HTTP 重定向，目标必须为直链；未设置鉴权头时最多跟随 5 次重定向（包括 GitHub Release 资产下载跳转）。

---

## 目录、挂载卷与运行态文件

### 宿主机挂载与命名卷

| 宿主机路径 / 卷名 | 容器内目标与权限 | 说明 |
| :--- | :--- | :--- |
| `./data` | `/app/data`（`npps4`、`admin-api` 读写） | 持久化游戏数据、玩家数据库与 Admin API 数据 |
| `./keys` | `/keys`（`config-watcher`、`npps4`、`admin-api` 只读） | 自定义 RSA 服务器私钥 |
| `./config` | `/config`（`config-watcher` 读写，`npps4`、`admin-api` 只读） | 存放已校验生效的 `config.toml` |
| `./runtime` | `/runtime`（各 watcher/updater/tunnel 读写，后端只读） | 共享运行态状态、文件锁、重载令牌与隧道状态文件 |
| `.` | `/deploy`（`image-updater` 只读） | 供 `image-updater` 读取 Compose 文件与 `.env` |
| `/var/run/docker.sock` | `/var/run/docker.sock`（`image-updater`） | 宿主机 Docker 守护进程 Socket，用于拉取镜像并重建后端服务 |
| `./docker/Caddyfile` | `/etc/caddy/Caddyfile`（`caddy` 只读） | Caddy 路由与静态资源配置 |
| `./docker/entrypoint-*.sh` | `/usr/local/bin/entrypoint-*.sh`（各对应服务只读） | `config-watcher`、`npps4`、`admin-api` 入口脚本 |
| `game_assets`（命名卷） | `/srv/game-assets`（`assets-watcher` 读写，`npps4`、`admin-api`、`caddy` 只读） | 当前激活静态资源版本（`current` 指向 `releases/<revision>`）及历史版本（`.previous-1`、`.previous-2`） |
| `web_dist`（命名卷） | `/srv/web-dist`（`web-watcher` 读写，`caddy` 只读） | 当前激活版本（`current`）及最近两个旧版本（`.previous-1`、`.previous-2`） |

### 运行态状态文件

| 文件路径 | 内容说明 |
| :--- | :--- |
| `runtime/server-image-revision.txt` | 当前服务端镜像的 OCI revision（不可用时为 `unknown`）与仓库 digest |
| `runtime/image-update-status.json` | 最近一次镜像轮询状态（`unchanged`、`updated`、`retrying`、`incompatible`、`rollout_failed`、`idle`）与候选镜像信息 |
| `runtime/config-updated.txt` | 最近一次记录的配置变更 UTC 时间 |
| `runtime/config-status.json` | 最近一次配置轮询状态（`updated`、`unchanged`、`retrying`） |
| `runtime/restart.token` | 两行重载令牌（第 1 行为 `config/config.toml` SHA-256 指纹，第 2 行为 `assets-revision=<revision>`），由 `config-watcher` 与 `assets-watcher` 在 `.config-watcher.lock` 锁下协同更新，供 `npps4` 与 `admin-api` 监听触发重载 |
| `runtime/assets-sync.trigger` | 可选触发文件（由 `STATIC_ASSETS_SYNC_TRIGGER` 指定）；更新内容或时间戳可通知 `assets-watcher` 立即同步 |
| `runtime/web-revision.txt` | 当前激活的前端 revision 与记录的部署时间 |
| `runtime/web-deploy-status.json` | 最近一次前端轮询状态（`updated`、`unchanged`、`retrying`）与候选发布信息 |
| `runtime/tunnel-url.txt` / `runtime/tunnel-state.json` | 当前临时公网 URL 与隧道生命周期状态（`starting`、`ready`、`stopped`） |

---

## 常见排查与回滚

- **查看状态与脱敏日志**：运行 `./npps4-ctl.sh status`（或 `.\npps4-ctl.ps1 status`）查看整体状态，并使用 `./npps4-ctl.sh logs <service>` 排查报错。Watcher 日志与 `runtime/*.json` 中的诊断信息均已隐藏配置内容与密钥密码。
- **GHCR 镜像拉取失败（`image-update-status.json` 显示 `retrying`）**：核对 `.env` 中的 `SERVER_IMAGE`，并确认该包已在 GitHub Packages 设置中设为 **Public**（新建 GHCR 包默认为 Private）；若保持私有，请在宿主机执行 `docker login ghcr.io`。
- **候选镜像不兼容或远端配置无效（`incompatible` / `retrying`）**：旧版本容器与现有 `config/config.toml` 会继续保持在线。查看 `config-watcher` 或 `image-updater` 日志，修正远端 `config.toml` 或 `keys/` 中的私钥，或等待上游发布兼容的新镜像。
- **前端更新失败（`web-deploy-status.json` 显示 `retrying`）**：`web_dist/current` 中的现网版本保持不受影响。检查 `WEB_MANIFEST_URL`（及可选 `WEB_ARCHIVE_URL`）是否可达、`manifest.json` 的 `base_path` 是否为 `"/admin/"`，以及配置了 `WEB_AUTH_HEADER` 时是否使用了无重定向的直链。
- **临时隧道启动超时或退出**：运行 `./npps4-ctl.sh logs tunnel` 查看 `cloudflared` 日志；部分网络环境下若 QUIC/UDP 受阻，可在 `.env` 中设置 `CLOUDFLARED_PROTOCOL=http2` 后重启，或适当调大 `TUNNEL_READY_TIMEOUT`。
- **回滚服务端镜像**：在 `.env` 中将 `SERVER_IMAGE` 固定为已知正常的旧版标签或不可变 digest（可从 `runtime/server-image-revision.txt` 获取，例如 `ghcr.io/ayupyon/npps4@sha256:...`），随后执行 `./npps4-ctl.sh restart`（或 `.\npps4-ctl.ps1 restart`）使 `image-updater` 与服务端容器加载新配置。
- **回滚配置或前端**：将 `CONFIG_URL` 指向的远端配置恢复至上一版本（或在 `.env` 中更换 `CONFIG_URL` 后执行 `restart`）；前端回滚可由上游更新 `latest-main` 发布，或在 `.env` 中将 `WEB_MANIFEST_URL`（及 `WEB_ARCHIVE_URL`）指向历史版本清单后执行 `restart`。
- **架构与设计细节**：参阅 [PLAN.md](./PLAN.md)。
