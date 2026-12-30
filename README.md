# NPPS4 Docker Compose 部署指南

在本目录使用 Docker Compose v2 和 Linux 容器。先准备本地配置、密钥和游戏数据，再用控制脚本安装两个指定版本的发布包。`assets-init` 与游戏服、Admin API 共用服务端镜像。初始化完成后由 Caddy 提供统一入口。部署不轮询远端配置或版本，也不挂载 Docker 套接字。

## 从旧部署迁移

新装可直接从[准备本地文件](#准备本地文件)开始。已有实例请安排维护窗口，先在隔离环境用备份副本演练。

1. 记录旧 Compose 项目名、镜像、配置和资源版本。暂停写入，能访问本地覆盖后台时先下载 SQLite 热备。妥善保存玩家数据库、活动记录、源素材、`.env`、`config/`、`keys/`、`data/` 和 `runtime/`，包括 `event-stops.json`。外部数据库需单独备份。使用数据库的在线备份功能，或停服后复制完整文件集，避免遗漏 SQLite 的 WAL 数据。
2. 在**原部署目录**用原项目名和原 Compose 配置运行 `docker compose --profile temp-tunnel down --remove-orphans`，保留卷。先核对项目范围，避免影响其他服务。若旧编排已被替换，用 `docker compose ls -a` 和 `docker ps -a` 查明旧项目及其容器，在原配置副本下按原项目名关停。核对旧的配置、资源、前端轮询容器和镜像更新容器均已退出且不会自动恢复。新控制脚本的 `stop` 只管理当前编排，无法代替这一步。
3. 保留旧目录、卷及备份，另建新版部署目录。按新样例逐项迁移配置、兼容数据和密钥。旧的 `static_assets.dir` 和 `[static_assets.github]` 会导致启动失败。不要沿用旧重启令牌或将旧资源卷当作发布缓存。核对已有自定义内容是否已保存到本地覆盖库，初始化不会从旧仓库导入编辑记录。

## 准备本地文件

首次安装在空目录结构下复制样例。已有同名文件时请先比对，避免覆盖。

```bash
mkdir -p config keys data runtime
cp .env.example .env
cp config.sample.toml config/config.toml
```

```powershell
New-Item -ItemType Directory -Path config,keys,data,runtime -Force
Copy-Item .env.example .env
Copy-Item config.sample.toml config/config.toml
```

### 指定已发布的版本

编辑 [`.env.example`](.env.example) 的本地副本 `.env`。**先确认三个版本已发布、可获取且彼此兼容**。应用版本留空，不能直接启动。若尚无兼容的应用版本，请等待发布。资源标签与应用标签分别选取，不能相互替代。

| 设置 | 要填写的内容 |
| --- | --- |
| `SERVER_IMAGE` | 完整服务端镜像引用，须以 `:vX.Y.Z` 结尾，支持本地覆盖、初始化命令和所需活动修正。私有镜像需要在执行 Docker 的账户下先登录镜像仓库。 |
| `BASE_ASSETS_TAG` | `NPPS4-base-assets` 的 `vX.Y.Z-resources`，样例为 `v59.4.0-resources`。客户端构建包不能用作游戏服基线。 |
| `WEB_TAG` | 与所选 Admin API 兼容的 `web-management` 发布标签 `vX.Y.Z`，构建路径须为 `/admin/`。 |
| `STATIC_ASSETS_DIR` | 默认 `release_cache`（Docker 命名卷），也可改为支持 POSIX 文件锁、符号链接和硬链接的宿主机目录（如 `./assets`）。挂载到 `/srv/release-cache`，同时承载运行缓存与约定离线目录。 |
| `ALLOW_ONLINE_INSTALL` | 默认 `true`。目标版本既未在缓存中完整安装、也未在 `offline/` 下提供离线包时，是否允许联网下载。设为 `false` 时缺失即直接报错。 |
| `BASE_ASSETS_REPO`、`WEB_REPO` | 可选的 GitHub 仓库标识（`owner/repo`），仅在 `ALLOW_ONLINE_INSTALL=true` 且需要联网下载时生效；留空分别默认使用 `Ayupyon/NPPS4-base-assets` 和 `Ayupyon/NPPS4-web-management-frontend`。 |
| `GITHUB_TOKEN` | 可选的发布附件读取凭据，仅传给 `assets-init`。镜像仓库登录另行处理。 |
| `CADDY_BIND_HOST`、`CADDY_HOST_PORT` | 唯一对外暴露的网关绑定地址与端口，默认 `127.0.0.1` 和 `8080`。 |
| `NPPS4_WORKER`、`NPPS_KEY_PASSWORD` | 游戏服 worker 数（默认 `1`）与可选的 RSA 私钥口令。 |
| `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` | 按需配置发布包下载与隧道的代理，保留本机和容器内服务的直连例外。Docker 引擎拉取镜像的代理单独配置。 |

三个数字段除单个零外均不得有前导零。不要使用滚动标签、分支、预发布后缀或镜像摘要替代精确标签。保存已验证的版本组合及其原始附件，以便恢复。内部端口（`ADMIN_API_PORT`、`CADDY_PORT`、`CADDY_TUNNEL_PORT`）、优雅退出超时（`GRACEFUL_STOP_TIMEOUT`、`NPPS4_STOP_GRACE_PERIOD`）以及隧道参数（`TUNNEL_READY_TIMEOUT`、`CLOUDFLARED_PROTOCOL`）已保留默认值，仅在特殊排障时按需写入 `.env` 覆盖。

### 配置、私钥与主数据

- 编辑 [配置样例](config.sample.toml) 的本地副本 `config/config.toml`。`[main]` 中设置独立的 `secret_key`，迁移时保留原值。将与客户端公钥匹配的 RSA 私钥放在 `keys/server_private_key.pem`，`server_private_key` 使用容器绝对路径 `/keys/server_private_key.pem`。不得使用镜像内置默认密钥、公钥或解析后指向 `/keys` 之外的文件。加密私钥可通过 `NPPS_KEY_PASSWORD` 提供口令。
- 在 `[admin_api]` 填入 `admin_password_hash`，可在已安装依赖的服务端源码目录运行 `python scripts/set_admin_password.py` 交互生成。使用固定的随机 `session_secret` 保持重载后的会话。仅通过 HTTPS 访问时设置 `cookie_secure = true`。限制本地文件与备份的访问权限，不要提交实际配置、数据或凭据。
- 保持样例中的 `[static_assets]` 路径和健康检查地址。玩家库默认是 `data/main.sqlite3`，独立覆盖库是 `data/overlays.sqlite`。若使用外部数据库，请核对 `[database].url`、容器网络与驱动可用性。
- 样例使用 `[download] backend = "none"`，不会自动下载其余 59.4 游戏主数据。将匹配版本的 `achievement.db_`、`effort.db_`、`exchange.db_`、`game_mater.db_`、`museum.db_`、`scenario.db_`、`subscenario.db_` 等置于宿主机 `data/db/59.4/`（容器 `/app/data/db/59.4/`），也可从 `data/db/` 回退读取。需要其他下载功能时配置可用的 `[download]` 后端。资源基线仅覆盖部分游戏数据，配置预检不会验证这些数据库是否齐全。

## 缓存与离线预检

`STATIC_ASSETS_DIR=release_cache` 使用默认命名卷。需要在宿主机检查文件或放置离线包时，改用 `STATIC_ASSETS_DIR=./assets`，并在支持 POSIX 文件锁、符号链接和硬链接的文件系统上运行。`runtime/` 同样需要支持文件锁和符号链接。两种模式都挂载到 `/srv/release-cache`，仅初始化容器可写。切换挂载方式时需重新初始化。

- `base-assets/` 和 `web/` 各自保存 `releases/`、`current` 和有历史时的 `.previous-1`。每棵树保留两个版本。相同 SHA-256 的**解压后预览 WebP 文件**在同一文件系统中复用硬链接，跨设备时可回退复制。分片 ZIP 只是传输格式。
- 初始化会按以下顺序自动解析每一棵发布树（即使离线也要填写匹配版本的标签）：
  1. **复用已安装版本**：若 `releases/<TAG>` 已存在且通过完整性校验（无内部符号链接、清单版本匹配、预览分片文件齐全、SQLite `quick_check` 通过），直接激活 `current` 并跳过下载/解压。
  2. **离线包安装**：否则检查 `<STATIC_ASSETS_DIR>/offline/base-assets/` 或 `<STATIC_ASSETS_DIR>/offline/web/` 是否为非空目录，若是则通过 `--from-dir` 校验并安装。基线离线目录需包含 `SHA256SUMS`、`manifest.json`、四个模块包和全部预览分片；前端离线目录需包含单个 `web-management-dist.zip`（根目录有 `index.html`）、`manifest.json` 和 `SHA256SUMS`。
  3. **在线下载**：若前两者均未命中，仅在 `ALLOW_ONLINE_INSTALL=true` 时联网拉取（未填 `*_REPO` 时使用默认官方仓库）；设为 `false` 则直接报错退出。

```dotenv
STATIC_ASSETS_DIR=./assets
ALLOW_ONLINE_INSTALL=false
```

在已具备 Docker 权限的终端执行以下只检查输入的命令。离线环境须预先备好所选服务端镜像和 `caddy:2-alpine`。预检检查版本格式、来源路径或仓库标识、本地配置和密钥，不会下载、验证附件内容或切换缓存。

```bash
docker compose config --quiet
docker compose run --rm --no-deps --pull never -T assets-init --validate-only
```

如需在切换前完整验证附件，请使用**独立的部署目录、项目名、缓存和运行目录**，在该副本中运行 `docker compose run --rm --no-deps --pull never -T assets-init`。它会实际安装两个包并写入令牌。不要对在线实例直接运行该命令。

## 启停和维护

在部署目录选择对应平台的命令。Bash 默认使用 `sudo`，已有 Docker 权限时可加 `--no-sudo`。PowerShell 直接调用 Docker。

| 用途 | Bash | PowerShell |
| --- | --- | --- |
| 首次启动 | `./npps4-ctl.sh start` | `.\npps4-ctl.ps1 start` |
| 检查服务与应用状态 | `./npps4-ctl.sh status` | `.\npps4-ctl.ps1 status` |
| 跟踪游戏服日志 | `./npps4-ctl.sh logs npps4 -f` | `.\npps4-ctl.ps1 logs npps4 -Follow` |
| 重载配置 | `./npps4-ctl.sh reload` | `.\npps4-ctl.ps1 reload` |
| 安装版本并重启 | `./npps4-ctl.sh restart` | `.\npps4-ctl.ps1 restart` |
| 停止整套服务和隧道 | `./npps4-ctl.sh stop` | `.\npps4-ctl.ps1 stop` |

`start` 和 `restart` 都会拉取缺失的镜像，预检通过后停止 Caddy、Admin API 和游戏服，依次校验/激活或安装基线和前端，再按游戏服、Admin API、Caddy 的顺序启动并等待健康检查。每个服务最多等待 180 秒。若目标版本已在缓存中完整安装，重启会直接复用而无需再次联网或保留离线包；若需安装新版本或缓存缺失，则需在 `offline/` 提供离线包或启用 `ALLOW_ONLINE_INSTALL=true`。脚本用临时容器执行初始化，诊断时请保留终端输出。

- 仅改本地 TOML 或密钥文件时使用 `reload`。脚本用本地镜像重新验证输入，更新 `runtime/restart.token` 第一行，保留第二行的编译版本。两个后端会重新加载。命令返回后再核实健康状态。改动 `.env`、镜像、挂载或发布标签时使用 `restart`。
- 管理后台的「应用变更」会编译服务端暂存内容。涉及游戏玩法的变更通过令牌第二行触发游戏服优雅重载，Admin API 继续处理请求。仅 Global Apply 期间的游戏健康校验失败会触发编译器回退。`runtime/compiled/apply-status.json` 记录应用状态，`runtime/event-stops.json` 供两个后端共享。
- 日志可指定 `npps4`、`admin-api`、`assets-init`、`caddy` 或 `tunnel`。默认 `NPPS4_WORKER=1`，进程优雅退出等待 `GRACEFUL_STOP_TIMEOUT=15` 秒，容器停止宽限期 `NPPS4_STOP_GRACE_PERIOD=30s`。为容器预留足够的退出时间。

## 访问和验收

默认仅通过 Caddy 暴露单个宿主机入口 `127.0.0.1:8080`，由 `CADDY_BIND_HOST` 和 `CADDY_HOST_PORT` 控制。`npps4` 和 `admin-api` 均仅在容器内网通信，不直接映射宿主机端口。

1. 检查 `/server_info.json` 和 `/api/v1/health`。Caddy 将普通请求转到游戏服，`/api/` 转到共享游戏服网络的 Admin API（默认 `51377`）。
2. 打开 `/admin/`，确认登录、页面刷新、覆盖版本和差异展示正常。入口文件来自 `/srv/release-cache/web/current`。普通页面路径未命中文件时回退到入口页并返回 200。升级后若旧页面请求的 `/admin/assets/*` 文件返回 404，请刷新入口页。
3. 验证 `/game-assets/` 的公开文件，按 `compiled/current` → `compiled/.previous-1` → `base-assets/current` 顺序查找。确认数据库、谱面目录、清单和历史路径不可直接访问。游戏服按编译目录、官方基线、`[download]` 分层读取。两种回退次序适用不同请求。

### 可选临时隧道

使用 `./npps4-ctl.sh start --use-temporary-url` 或 `.\npps4-ctl.ps1 start -UseTemporaryUrl`，`restart` 也接受该参数。首次启用且本地没有隧道镜像时脚本会构建它。`temp-tunnel` 通过 Caddy 内网端口 `8081` 对外公开整套入口，包括管理后台。请先配置管理员认证与 HTTPS Cookie。

隧道通过公网 `/server_info.json` 校验后将地址写入 `runtime/tunnel-url.txt`，状态写入 `runtime/tunnel-state.json`。用 `url` 查询地址，超时后查看 `logs tunnel`。`TUNNEL_READY_TIMEOUT` 默认 45 秒，`CLOUDFLARED_PROTOCOL` 可选 `auto`、`http2`、`quic`。已运行的隧道可能在重启期间保留，地址存在不代表后端已恢复。要关闭隧道并仅在本地运行，请先 `stop` 再无隧道参数 `start`。

## 失败恢复

| 现象 | 处理 |
| --- | --- |
| 预检失败 | 此时脚本尚未停止运行中的服务。检查镜像、版本格式、来源、路径及密钥，修正后重试。 |
| 一个包安装失败 | 保持后端和 Caddy 停止。两棵缓存树独立切换，失败的一棵保留原版本，另一棵可能已经更新。修正输入或恢复上次验证的完整版本组合与来源，重新执行 `restart`。不要手动删掉 `runtime/release-in-progress` 或强行改指针。 |
| 服务未就绪 | 脚本尝试停下三个服务。查看日志，核对主数据、数据库迁移、权限、端口和镜像兼容性。必要时停服恢复与旧版匹配的配置、数据及运行目录备份，再重新安装旧组合。 |
| 目录应用失败 | 查看 `status`、游戏服及 Admin API 日志并核对实际生效版本。修正暂存错误或在管理后台选择留存快照回滚。覆盖快照不会回滚镜像、发布包或玩家库。 |

更多实现细节和回归方法见[部署设计与验收](PLAN.md)。
