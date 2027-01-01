# NPPS4 Docker Compose 部署指南

本目录使用 Docker Compose v2（Linux 容器）和基于 Python 3.11+ 标准库的单文件跨平台控制脚本 [`npps4-ctl.py`](npps4-ctl.py)，编排 `npps4`、`admin-api`、`caddy` 及可选 `tunnel` 服务。宿主机通过 `resources/`、`admin-web/` 与 `current.json` 管理静态资源版本；`npps4` 在覆盖编译切换 `compiled/current` 后零重启原生热生效，并由内部 `/event-health` 自检与编译器回滚兜底。

## 准备本地文件

```bash
mkdir -p config keys data runtime
cp .env.example .env
```

- **`.env`**：参考 [`.env.example`](.env.example)。`SERVER_IMAGE` 接受任意非空镜像引用（例如 `ghcr.io/ayupyon/npps4:v1.2.3` 或 `npps4:staging`）；也可设置 `SERVER_IMAGE_FILE` 指向本地导出的 `.tar`/`.tar.gz`/`.tgz` 镜像包。资源仓库默认分别为 `Ayupyon/NPPS4-base-assets` 与 `Ayupyon/NPPS4-web-management-frontend`（可通过 `BASE_ASSETS_REPO`、`WEB_REPO` 覆盖），可选 `GITHUB_TOKEN` 与 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY` 供 `assets pull` 和隧道使用。
- **`config/config.toml`**：参考 `server` 仓库的 `config.sample.toml` 与配置文档编写（设置独立的 `[main].secret_key`、`[admin_api]` 凭据及数据库/下载配置），并将私钥放在 `keys/` 下。加密私钥可通过 `NPPS_KEY_PASSWORD` 或 `server_private_key_password` 提供口令（空的 `NPPS_KEY_PASSWORD=""` 会回退使用 `config.toml` 中的口令）。容器挂载路径与启动预检要求以下路径约定：

```toml
[main]
data_directory = "/app/data"
server_private_key = "/keys/server_private_key.pem"

[static_assets]
base_dir = "/srv/resources"
overlay_db = "/app/data/overlays.sqlite"
compiled_dir = "/runtime/compiled"
npps4_health_url = "http://npps4:51376/event-health"
public_asset_base_url = "/game-assets"
```

- **主数据**：若使用 `[download] backend = "none"`，需将匹配版本的客户端主数据库置于 `data/db/59.4/`（或 `data/db/`）。

## 管理宿主机资源

`assets` 子命令仅在宿主机维护资源目录，无需 Docker 环境，不影响其他子命令管理的 Docker 容器状态。首次操作会自动创建各目录下的 `.gitignore`（内容 `*`）并原子写入 `current.json`（含 `active`、`release_tag`、`source`、`updated_at`）；切换版本后执行 `restart` 使容器挂载生效。

```bash
# 从 GitHub releases/latest 拉取并校验两个仓库的正式版（默认同时激活）
python3 npps4-ctl.py assets pull

# 指定单个目标与版本（resources 同时兼容 v59.4.0 和 v59.4.0-resources，统一落盘到 resources/v59.4.0/）
python3 npps4-ctl.py assets pull resources --version v59.4.0-resources
python3 npps4-ctl.py assets pull admin-web --version v1.2.3

# 离线目录导入（resources 可自动从 manifest.json 推导版本；admin-web 需显式传 --version）
python3 npps4-ctl.py assets pull resources --from-dir /path/to/v59.4.0-resources
python3 npps4-ctl.py assets pull admin-web --version v1.2.3 --from-dir /path/to/web-release

# 仅下载不切换当前生效版本
python3 npps4-ctl.py assets pull resources --version v59.4.0 --no-activate

# 关闭动态进度条（保留待下载清单、汇总与阶段日志）
python3 npps4-ctl.py assets pull resources --no-progress

# 查看本地版本与当前生效版本
python3 npps4-ctl.py assets list

# 切换版本或 staging 目录
python3 npps4-ctl.py assets use resources v59.4.0
python3 npps4-ctl.py assets use resources staging
python3 npps4-ctl.py assets use admin-web staging

# 手动清理旧版本（始终保护当前生效版本与 staging）
python3 npps4-ctl.py assets prune all --keep 2
```

- **完整性与去重**：正式版校验 `SHA256SUMS`、`manifest.json`（`schema_version == 2` 及 `release_tag`）、ZIP 安全性（禁穿越/软链接/重复成员/文件目录冲突）、预览分片文件清单与 SHA-256、5 个 SQLite DB `PRAGMA quick_check`（以及 `admin-web/index.html`）。跨版本相同 SHA-256 的解压预览 WebP 优先通过硬链接去重，`EXDEV` 或不支持时自动回退复制。
- **远端拉取日志与进度**：从 GitHub 拉取未缓存版本时，脚本会先静默获取并校验 `SHA256SUMS` 与 `manifest.json`，再在 `stdout` 输出精确的待下载文件清单、总大小、下载汇总与阶段提示，并在 `stderr` 输出逐文件实时进度条、速度与 ETA（流式计算 SHA-256 并 fail-fast 校验）。若缺少文件大小则显示 `unknown size` 并降级为无百分比/ETA 的不确定进度；非 TTY 终端、`TERM=dumb` 或传入 `--no-progress` 时降级为每个文件完成时输出一行干净日志；`Ctrl+C` 中断时清理未完成临时文件并以退出码 `130` 退出；省略 `--version` 且最新远端版本已本地缓存时仍会先打印版本解析提示再复用本地版本。离线 `--from-dir` 导入不受影响。
- **`releases/latest` 校验**：不传 `--version` 时拒绝草稿、预发布或不符合命名规则的标签（`resources` 必须为 `vX.Y.Z-resources`，`admin-web` 必须为 `vX.Y.Z`）。
- **已存在版本复用**：目标版本目录已存在且通过校验时直接复用不重复下载；若目录校验失败则直接报错中止。

## `staging` 开发测试流程

1. 将开发中资源分别放入 `deploy/resources/staging/`（含 `units/`、`items/`、`songs/`、`events/` 及 5 个 SQLite DB；不要求 `manifest.json` 匹配发布标签）与 `deploy/admin-web/staging/`（含非空 `index.html`）。
2. 执行 `python3 npps4-ctl.py assets use resources staging` 与 `python3 npps4-ctl.py assets use admin-web staging`。
3. 结合下方本地镜像导包命令启动或重启服务即可验证。

## 本地构建服务端镜像并导包测试

在 `server/` 仓库使用 `scripts/build_image.py` 构建并验证单平台镜像包：

```bash
# 在开发机（server/ 目录）：构建 → 容器级冒烟测试 → 原子导出 gzip 归档
python3 scripts/build_image.py --output dist/npps4-staging.tar.gz --smoke-test
```

将 `dist/npps4-staging.tar.gz` 传到部署机后：

```bash
# 方式一：命令行指定归档（优先级最高）
python3 npps4-ctl.py restart --image-file /path/to/npps4-staging.tar.gz

# 方式二：写入 .env
# SERVER_IMAGE_FILE=/path/to/npps4-staging.tar.gz
python3 npps4-ctl.py restart
```

脚本会执行 `docker load -i` 并校验输出恰好包含 1 个镜像（否则中止），随后仅使用该本地镜像按顺序重启服务。

## 容器控制命令

默认直接调用 `docker`；POSIX 环境如需 `sudo` 可在命令前后加 `--sudo`（Windows 下不支持）。

| 用途 | 命令 |
| --- | --- |
| 启动服务 | `python3 npps4-ctl.py start` |
| 重启/应用新镜像或新资源 | `python3 npps4-ctl.py restart` |
| 显式指定本地镜像标签（不联网） | `python3 npps4-ctl.py restart --image npps4:staging` |
| 强制远程拉取镜像 | `python3 npps4-ctl.py restart --pull` |
| 启用临时公网隧道 | `python3 npps4-ctl.py start --use-temporary-url` |
| 停止全部服务（含隧道） | `python3 npps4-ctl.py stop` |
| 查看状态与当前生效资源 | `python3 npps4-ctl.py status` |
| 查看临时隧道地址 | `python3 npps4-ctl.py url` |
| 查看/跟踪日志 | `python3 npps4-ctl.py logs [npps4\|admin-api\|caddy\|tunnel] [-f]` |

镜像解析优先级：`--image-file` > `--image` > `.env` `SERVER_IMAGE_FILE` > `.env` `SERVER_IMAGE`。常规 `.env` `SERVER_IMAGE` 与 `caddy` 默认使用 `pull --policy missing`（仅在 `--pull` 时切换为 `--policy always`）。

## 网关路由与零重启热切换

- Caddy 仅通过 `${CADDY_BIND_HOST:-127.0.0.1}:${CADDY_HOST_PORT:-8080}` 对外暴露单个入口。
- `/api/*` → `admin-api:${ADMIN_API_PORT:51377}`；`/admin/*` → `/srv/admin-web`；`/game-assets/*` 按 `/compiled/current{path}` → `/compiled/.previous-1{path}` → `/resources{path}` → `=404` 查找；`/event-health` 与 `/event-health/*` 直接返回 `404`。
- `compiled_assets` 命名卷挂载到 `/runtime/compiled`（`admin-api` 读写，`npps4` 与 `caddy` 只读）。管理后台「应用变更」原子切换 `compiled/current` 后，涉及游戏玩法的变更直连 `http://npps4:51376/event-health` 触发 4 域运行态加载校验；若返回 `503` 或超时则自动回滚至 `.previous-1`。
- 如需修改本地 `config/config.toml` 或私钥，执行 `python3 npps4-ctl.py restart`。

更多架构与验收细节见 [`PLAN.md`](PLAN.md)。
