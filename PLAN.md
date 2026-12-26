# NPPS4 部署设计与验收

运维步骤见 [README](README.md)。本文件记录 [Compose](docker-compose.yml) 的启动顺序、文件边界和故障验收条件。

## 初始化与切换

[初始化程序](docker/entrypoint-assets-init.py) 复用所选服务端镜像，独立运行一次。镜像提供应用代码、Python 和发布包校验工具。常驻服务为 `npps4`、`admin-api` 与 `caddy`，可选的 `tunnel` 使用本地镜像。配置、密钥、缓存和数据均在镜像外维护。

1. [Bash](npps4-ctl.sh) 和 [PowerShell](npps4-ctl.ps1) 先确认可用的 Compose 配置及所需镜像。`--validate-only` 核对三项版本、两种发布来源、本地 TOML 和密钥。`--validate-config-only` 用于重载前检查，不依赖发布源可达性。密钥须位于 `/keys` 内，且与默认密钥不同。随后运行 `python -m npps4.static_assets.fetch --validate-config /config/config.toml`。
2. 切换前停止三个常驻服务。游戏容器运行期间持有 `/runtime/deployment.lock` 共享锁。安装需独占该锁，并创建 `/runtime/release-in-progress`。标记存在时游戏入口拒绝启动，仍在运行的 Caddy 对 `/admin/*` 和 `/game-assets/*` 返回 503。
3. 分别执行 `resources` 与 `web`，每项均传入精确标签、目标目录、`--keep 2` 和 `--repo <slug>` 或 `--from-dir`。校验摘要及包结构后各自激活。两个目录分别切换，不保证跨目录原子性。两项都成功后才写入重启令牌并移除标记。
4. 控制脚本依次等待游戏服、强制重建的 Admin API 和 Caddy 就绪。管理接口使用 `network_mode: service:npps4`，重建后加入当前游戏容器的网络。可选隧道通过独立端口连接 Caddy，隧道可用性与应用健康状态分别检查。

## 文件与进程边界

| 容器路径 | 读写约定 |
| --- | --- |
| `/config/config.toml`、`/keys/` | 来自本地目录，初始化和两个后端只读。 |
| `/srv/release-cache` | 命名卷或宿主机目录。初始化可写，两个后端及网关只读。整体挂载以保留指向 `releases/` 的相对链接。 |
| `/app/data` | 两个后端共享。保存玩家数据、本地覆盖库及下载后端所需主数据。覆盖库包含结构化记录、源素材与默认 10 份应用快照。 |
| `/runtime/compiled` | Admin API 编译和维护当前代、上一代、暂存预览和应用状态。游戏服只读。网关以 `/srv/compiled` 只读挂载。 |
| `/runtime/restart.token` | 初始化与编译器通过 `compiled/.apply.lock` 协调写入。第一行为配置标识，第二行为 `assets-revision=` 加编译代号。 |
| `/runtime/event-stops.json` | 紧急终止由管理接口写入，游戏服据此阻止新会话。迁移和恢复时保留。 |

[游戏服入口](docker/entrypoint-server.sh) 监听完整令牌，[管理接口入口](docker/entrypoint-admin-api.sh) 只监听首行。配置重载影响两个服务，玩法应用只重载游戏。纯管理变更无需重载游戏进程。

[健康检查](docker/health-gate.py) 在转发前后比较当前令牌和游戏启动时读取的令牌。`/ready` 同时检查游戏信息和活动健康状态。应用期间只通过内部 `51378/event-health` 获取实际版本，避免等待被应用操作暂停的普通路由。旧进程拒绝为新令牌报告就绪。仅 Global Apply 期间的游戏健康检查失败会触发编译器回退，发布包切换失败由运维按版本组合恢复。

## 网关

[路由规则](docker/Caddyfile) 在 `CADDY_PORT` 和 `CADDY_TUNNEL_PORT` 共用。`/__caddy_health` 仅限容器回环访问。`/admin/` 使用前端当前版本，缺失的 `/admin/assets/*` 文件返回 404，普通页面路径未命中文件时回退到 `index.html` 并返回 200。`/api/` 和其余游戏请求分别转发到对应后端。

`/game-assets/` 仅放行社员与道具的公开 PNG、歌曲图片和音频、客户端 ZIP，以及活动客户端 ZIP、TEXB、IMAG 文件。依次从 `/srv/compiled/current`、`/srv/compiled/.previous-1`、`/srv/release-cache/base-assets/current` 取文件。缺失或不允许的路径返回 404，不能借此读取原始数据库、清单、谱面和历史目录。

## 变更验收

在独立测试目录中运行，勿使用生产凭据或在线数据。准备 Docker Compose、Python、Bash 和 PowerShell。可通过 `CADDY_TEST_BINARY` 指定 Caddy 可执行文件。检查跳过的测试，缺少运行时的用例需另行验证。

```bash
docker compose config --quiet
RELEASE_CACHE=./cache docker compose --profile temp-tunnel config --quiet
bash -n npps4-ctl.sh
for file in docker/*.sh; do bash -n "$file" || exit 1; done
python -m unittest discover -s tests -v
```

- 验证 Bash 与 PowerShell 的预检参数会传入初始化程序。使用无效的本地路径、错误密钥和非规范标签，确认预检失败时服务、令牌和隧道地址均未改变。
- 按[离线预检](README.md#缓存与离线预检)分别演练两种挂载。连续安装三个版本，核对每棵树的当前、前一版本与清理结果。同一文件系统下，相同内容的解压后 WebP 应有相同的设备号和 inode。
- 损坏第二包的摘要后确认初始化失败，前端原指针保留，未完成标记阻止启动。还原完整输入并重新安装，核对两个指针及标记清理。
- 核对公开资源三级回退、私有路径拒绝、管理页刷新、鉴权、配置重载、全局应用及健康失败回退。开启隧道后检查公网游戏信息与管理入口，停止后核对地址文件。真实客户端登录及下载验收单独记录。
