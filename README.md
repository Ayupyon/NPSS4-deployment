# NPPS4 Docker Compose 部署指南

本目录使用 Docker Compose v2（Linux 容器）和单文件跨平台控制脚本 [`npps4-ctl.py`](npps4-ctl.py)（Python 3.11+ 纯标准库，零第三方依赖）。宿主机直接管理 `resources/` 与 `admin-web/` 发布目录并通过 `current.json` 切换版本；容器内不再运行 `assets-init`、包装入口脚本或 `restart.token` 重启机制。`npps4` 在覆盖编译切换 `compiled/current` 后零重启原生热生效，并由内部 `/event-health` 自检与编译器回滚兜底。

## 从旧部署迁移

1. **备份数据**：暂停写入，如有管理后台先导出 `overlays.sqlite` 热备；完整保存 `.env`、`config/`、`keys/`、`data/`（包括 `event-stops.json`）及可选 `runtime/`。外部数据库需单独备份。
2. **关停旧栈**：在旧部署目录用原 Compose 项目名运行 `docker compose --profile temp-tunnel down --remove-orphans`（保留卷），确认旧的 `assets-init`、`npps4`、`admin-api`、`caddy` 等容器已退出。
3. **迁移配置**：
   - 将旧的 `runtime/event-stops.json`（若存在）迁至 `data/event-stops.json`。
   - 对照 [`.env.example`](.env.example) 清理旧变量 `BASE_ASSETS_TAG`、`WEB_TAG`、`STATIC_ASSETS_DIR`、`ALLOW_ONLINE_INSTALL`；按需设置 `SERVER_IMAGE` 或 `SERVER_IMAGE_FILE`。
   - 对照 [`config.sample.toml`](config.sample.toml) 更新 `[static_assets]`：`base_dir = "/srv/resources"`、`compiled_dir = "/runtime/compiled"`、`npps4_health_url = "http://npps4:51376/event-health"`，并移除 `restart_token_file`（服务端仍会忽略旧配置中残留的该键）。
   - 删除旧的 `release_cache` 命名卷仅在确认无需回退旧部署后手动执行。
4. **准备宿主机资源并启动**：按下方步骤拉取或导入 `resources/` 与 `admin-web/`，再运行 `python3 npps4-ctl.py start`。

## 准备本地文件

```bash
mkdir -p config keys data runtime
cp .env.example .env
cp config.sample.toml config/config.toml
```

- **`.env`**：参考 [`.env.example`](.env.example)。`SERVER_IMAGE` 接受任意非空镜像引用（例如 `ghcr.io/ayupyon/npps4:v1.2.3` 或 `npps4:staging`）；也可设置 `SERVER_IMAGE_FILE` 指向本地导出的 `.tar`/`.tar.gz`/`.tgz` 镜像包。资源仓库默认分别为 `Ayupyon/NPPS4-base-assets` 与 `Ayupyon/NPPS4-web-management-frontend`（可通过 `BASE_ASSETS_REPO`、`WEB_REPO` 覆盖），可选 `GITHUB_TOKEN` 与 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY` 供 `assets pull` 和隧道使用。
- **`config/config.toml`**：保持样例中的 `[static_assets]` 路径不变；设置独立的 `[main].secret_key`；将私钥放到 `keys/server_private_key.pem` 并保持 `[main].server_private_key = "/keys/server_private_key.pem"`。加密私钥可通过 `NPPS_KEY_PASSWORD` 或 `server_private_key_password` 提供口令（空的 `NPPS_KEY_PASSWORD=""` 会回退使用 `config.toml` 中的口令）。
- **主数据**：样例使用 `[download] backend = "none"`，需将匹配版本的客户端主数据库置于 `data/db/59.4/`（或 `data/db/`）。

## 管理宿主机资源（无 Docker 依赖）

资源目录由 `npps4-ctl.py` 维护，首次操作会自动创建各目录下的 `.gitignore`（内容 `*`）与原子写入的 `current.json`（含 `active`、`release_tag`、`source`、`updated_at`）。所有 `assets` 命令**绝不调用 Docker 或自动重启容器**，变更完成后需执行 `restart` 使容器挂载生效。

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
- **`releases/latest` 校验**：不传 `--version` 时拒绝草稿、预发布或不符合命名规则的标签（`resources` 必须为 `vX.Y.Z-resources`，`admin-web` 必须为 `vX.Y.Z`）。
- **已存在版本复用**：目标版本目录已存在且通过校验时直接复用不重复下载；若目录已损坏则直接报错拒绝，不会静默覆盖。

## `staging` 开发测试流程

1. 将开发中资源分别放入 `deploy/resources/staging/`（含 `units/`、`items/`、`songs/`、`events/` 及 5 个 SQLite DB；`manifest.json` 的 `release_tag` 检查放宽）与 `deploy/admin-web/staging/`（含非空 `index.html`）。
2. 执行 `python3 npps4-ctl.py assets use resources staging` 与 `python3 npps4-ctl.py assets use admin-web staging`。
3. 结合下方本地镜像导包命令启动或重启服务即可验证。

## 本地构建服务端镜像并导包测试

在 `server/` 仓库使用纯标准库脚本 `scripts/build_image.py`（永不包含 push 或 registry 登录逻辑）构建并验证单平台镜像包：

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

脚本会执行 `docker load -i` 并校验输出恰好加载出 1 个镜像（拒绝 0 个或多个镜像），随后禁用 `npps4`/`admin-api` 远程拉取并按顺序重启服务。

## 容器控制命令

默认直接调用 `docker`；POSIX 环境如需 `sudo` 可在命令前后加 `--sudo`（Windows 下会拒绝）。已移除旧的 `reload` 命令。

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
- `/api/*` → 独立服务 `admin-api:${ADMIN_API_PORT:51377}`；`/admin/*` → `/srv/admin-web`；`/game-assets/*` 按 `/compiled/current{path}` → `/compiled/.previous-1{path}` → `/resources{path}` → `=404` 查找；`/event-health` 与 `/event-health/*` 直接返回 `404`。
- `compiled_assets` 命名卷挂载到 `/runtime/compiled`（`admin-api` 读写，`npps4` 与 `caddy` 只读）。管理后台「应用变更」原子切换 `compiled/current` 后，涉及游戏玩法的变更直连 `http://npps4:51376/event-health` 触发 4 域运行态加载校验；若返回 `503` 或超时则自动回滚至 `.previous-1`。
- 如需修改本地 `config/config.toml` 或私钥，执行 `python3 npps4-ctl.py restart`。

更多架构与验收细节见 [`PLAN.md`](PLAN.md)。
