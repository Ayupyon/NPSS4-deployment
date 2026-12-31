# NPPS4 部署设计与验收

运维步骤见 [`README.md`](README.md)。本文档记录 [`docker-compose.yml`](docker-compose.yml)、[`npps4-ctl.py`](npps4-ctl.py) 与 [`docker/Caddyfile`](docker/Caddyfile) 的架构边界及验收条件。

## 架构概览

1. **宿主机资源目录（无软链接）**：
   - `resources/` 存放 `vX.Y.Z/`（由 `vX.Y.Z-resources` 剥离后缀命名）、可选 `staging/`、自动生成的 `.gitignore`（`*`）及原子更新的 `current.json`。
   - `admin-web/` 存放 `vX.Y.Z/`、可选 `staging/`、自动生成的 `.gitignore`（`*`）及原子更新的 `current.json`。
   - `assets` 子命令完全独立于 Docker，不触碰运行中容器。
2. **标准 Compose 服务拓扑**：
   - `npps4`：直接执行镜像原生 `main.py -H 0.0.0.0 -p 51376 -w ${NPPS4_WORKER:-1}`；健康检查同时探测 `127.0.0.1:51376/server_info.json` 与 `127.0.0.1:51376/event-health`。
   - `admin-api`：独立 Compose 服务（无 `network_mode: service:npps4`），运行 `uvicorn npps4.run.admin_api:main`，依赖 `npps4` `service_healthy`。
   - `caddy`：统一网关，依赖 `npps4` 与 `admin-api` `service_healthy`，仅暴露 `${CADDY_BIND_HOST}:${CADDY_HOST_PORT}`。
   - `tunnel`：保留 `profiles: ["temp-tunnel"]`，挂载 `./runtime:/runtime`。
3. **启动前轻量预检与镜像解析**：
   - 预检在宿主机执行，不拉起临时容器：检查 `.env`、`config/config.toml`（TOML 语法、关键 `[static_assets]` 路径、拒绝废弃 `dir`/`github`、容忍残留 `restart_token_file`）、`[main].server_private_key` 严格位于 `/keys/` 且宿主机文件非空、`resources/current.json` 与 `admin-web/current.json` 及其目标目录有效。
   - 镜像解析顺序：`--image-file` > `--image` > `SERVER_IMAGE_FILE` > `SERVER_IMAGE`。归档文件执行 `docker load -i` 并 fail-closed 要求恰好加载 1 个镜像（拒绝符号链接归档路径），随后对 `npps4`/`admin-api` 禁用远程拉取（`--pull never`）。
   - 启动顺序：`stop caddy admin-api npps4` → 依次 `up -d --no-deps --no-build --pull never --wait --wait-timeout 180`（`npps4` → `admin-api` → `caddy`），任意服务未就绪则停下三个消费者。

## 卷与进程边界

| 容器路径 | 来源 | 读写约定 |
| --- | --- | --- |
| `/config/config.toml`、`/keys/` | 宿主机 `./config`、`./keys` | `npps4`、`admin-api` 只读 |
| `/app/data` | 宿主机 `./data` | `npps4`、`admin-api` 共享读写（含 `main.sqlite3`、`overlays.sqlite`、`event-stops.json`） |
| `/srv/resources` | `ACTIVE_RESOURCES_DIR`（由 `current.json` 解析） | `npps4`、`admin-api`、`caddy` 只读 |
| `/srv/admin-web` | `ACTIVE_ADMIN_WEB_DIR`（由 `current.json` 解析） | `caddy` 只读 |
| `/runtime/compiled`（网关 `/srv/compiled`） | 命名卷 `compiled_assets` | `admin-api` 读写；`npps4`、`caddy` 只读 |
| `/runtime` | 宿主机 `./runtime` | 仅 `tunnel` 挂载（保存隧道 URL/状态） |

## 零重启热切换与网关隔离

- Global Apply 在 `compiled_assets` 命名卷内验证并原子切换 `compiled/current`（保留 `.previous-1`）。
- 所有 4 个域（`units`、`items`、`songs`、`events`）在单 worker 与多 worker `npps4` 中动态解析 `compiled/current` 与文件签名，无需重启进程。
- 涉及玩法变更时，`admin-api` 直连 `http://npps4:51376/event-health`；`/event-health` 主动验证 4 域运行态加载器（含 `event_song_goal`、`event_charts`、`event_presentation`、`score_match_presentation` 及 `live.db_` 头与 `quick_check`），任意异常返回 `503` 并触发编译器自动回滚至 `.previous-1`。
- Caddy 对 `/event-health` 与 `/event-health/*` 返回 `404`，将 `/api/*` 反向代理至 `admin-api`，对 `/game-assets/*` 仅放行公开资源正则并依次回退 `/compiled/current{path}` → `/compiled/.previous-1{path}` → `/resources{path}` → `=404`。

## 本地验收命令

```bash
SERVER_IMAGE=npps4:staging ACTIVE_RESOURCES_DIR=./resources/staging ACTIVE_ADMIN_WEB_DIR=./admin-web/staging \
  docker compose config --quiet
SERVER_IMAGE=npps4:staging ACTIVE_RESOURCES_DIR=./resources/staging ACTIVE_ADMIN_WEB_DIR=./admin-web/staging \
  docker compose --profile temp-tunnel config --quiet
python3 -m unittest discover -s tests -v
```
