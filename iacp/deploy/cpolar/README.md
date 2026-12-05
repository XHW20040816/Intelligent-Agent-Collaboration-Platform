# 公网演示：cpolar 内网穿透

本目录提供可复现的公网发布配置与脚本。仓库里只放**模板与脚本**，`authtoken` 一律通过环境变量注入，不写进代码库。

> **重要口径（与本机实测一致）**：cpolar **免费套餐的隧道额度是 2 条**，因此对外只暴露 **后端 + 前端** 两个入口；`agents.json` 里的 5 个 Agent（8001–8005，含 PlanAgent）属于平台内部服务，由后端在局域网内调用，**不对外暴露**。想要 Agent 也对外，需 VIP 套餐并在 `cpolar.yml.example` 中放开注释。

## 一、两条隧道与服务的对应

| 隧道名 | 本地端口 | 对应服务 | 自检路径 |
|---|---|---|---|
| `iacp-backend` | 8000（可用 `-BackendPort` 改） | 后端 FastAPI（`/health`、`/docs`、`/api/v1/*`、`/api/v1/ws`） | `/health`，期望 200 且含 `"status"` |
| `iacp-frontend` | 5173 | 前端 Vite（生产可换成 nginx:80） | `/`，期望 200 |

前端用的是相对路径 `/api/v1` + Vite 代理，所以**走前端域名一个入口就能同时拿到页面和接口**；后端域名主要给 `/docs`（Swagger）与 WebSocket 用。

## 二、第一次用（5 分钟）

1. 注册并复制 authtoken：<https://dashboard.cpolar.com/auth>
2. 安装客户端
   - Windows：<https://www.cpolar.com/download> → `cpolar.exe` 放进 `PATH` 或 `C:\cpolar\`
   - Linux：`curl -L https://www.cpolar.com/static/downloads/install-release-cpolar.sh | sudo bash`
3. 起齐本地服务（隧道只做转发，本地不监听就会 502）
   ```powershell
   python iacp/launch_agents.py                                   # 8001-8005（仅内网）
   iacp\backend\venv\Scripts\python -m uvicorn app.main:app --port 8000
   cd iacp\frontend; npm run dev                                  # 5173
   ```
4. 启动隧道
   ```powershell
   $env:CPOLAR_AUTHTOKEN = "<你的 token>"
   .\deploy\cpolar\start_tunnels.ps1
   ```
   Linux：
   ```bash
   export CPOLAR_AUTHTOKEN="<你的 token>"
   ./deploy/cpolar/start_tunnels.sh
   ```

脚本会：定位 cpolar → 若 `~/.cpolar/cpolar.yml` 已含后端端口与 5173 且有 authtoken 则**直接复用**（旧文件不覆盖），否则按模板渲染（`.bak` 备份）→ 校验端口 → `cpolar start-all` → **优先从本地面板 `http://127.0.0.1:4040` 读取 Tunnel 列表拿到公网地址**（控制台输出仅作兜底）→ 写 `public_urls.json` → 调 `verify_public_urls.py` 逐条探活。

## 三、端口冲突与被占用

默认后端 8000。本机若 8000 被别的程序占用（例如另一个 FastAPI 项目），把后端换到 8010 并同步三处：

```powershell
# 1) 后端
iacp\backend\venv\Scripts\python -m uvicorn app.main:app --port 8010
# 2) 前端代理目标（frontend/.env.local，已被 .gitignore 忽略）
VITE_BACKEND_ORIGIN=http://localhost:8010
# 3) 隧道端口
.\deploy\cpolar\start_tunnels.ps1 -BackendPort 8010
```

`start_tunnels.ps1` 的 `-BackendPort` 会同时影响复用判断与模板渲染，避免“隧道指向别人的服务”这类排查成本很高的坑。

## 四、常用命令

| 目的 | 命令 |
|---|---|
| 只看映射、不启动 | `.\start_tunnels.ps1 -DryRun` |
| 停止隧道 | `.\start_tunnels.ps1 -Stop`（Linux：`./start_tunnels.sh --stop`） |
| 只做公网自检 | `python deploy/cpolar/verify_public_urls.py` |
| 看本地面板 | <http://127.0.0.1:4040> |
| 看后台隧道状态 | <https://dashboard.cpolar.com/status> |

## 五、固定二级子域名

免费套餐每次启动分配的是**随机**二级域名（形如 `34990db4.r6.cpolar.cn`），其中 `r6`/`r7` 是接入节点编号，会随账号、区域和分配结果变化。如需固定地址，应通过后台“预留 → 保留二级子域名”申请，再在隧道下加一行：

```yaml
  iacp-backend:
    proto: http
    addr: 8000
    region: cn
    subdomain: r7        # 与后台保留的二级子域名一致
```

没有做保留时，不要在配置或文档中写死某个随机域名，应记录为“由 cpolar 分配、形如 `xxxx.<节点>.cpolar.cn`”；实际演示以 `public_urls.json` / 4040 面板显示的地址为准。

## 六、本机实测记录（2026-12-01）

| 隧道 | 公网地址 | 本地 | 结果 |
|---|---|---|---|
| iacp-backend | `https://34990db4.r6.cpolar.cn` | `127.0.0.1:8010` | `/health` 200（`DOCS_ENABLED=false` 时 `/docs` 为 404，属预期） |
| iacp-frontend | `https://133bc405.r6.cpolar.cn` | `127.0.0.1:5173` | `/` 200（标题 `IACP - 意图驱动的多智能体协作平台`）、`/api/v1/health` 200 |

`verify_public_urls.py` 结果：`通过 2/2 条隧道`（`deploy/cpolar/verify_result.json` 留档）。

> 当天 8000 被另一个项目（“文档分段效果分析系统”）占用，因此后端取 8010；换机器时如果 8000 空闲，按默认 8000 即可。
> 本机原来没起 Redis，`/health` 一度返回 `degraded`；用 `docker run -d --name iacp-redis -p 127.0.0.1:6379:6379 redis:7-alpine` 起 Redis 后，公网 `/health` 返回 `status=ok`、`database=connected`、`redis=connected`。演示前务必先起 Redis，否则整个平台的自愈、锁、限流都会走降级分支。

## 七、常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| 脚本提示“未检测到 cpolar” | 客户端未安装或不在 PATH | 按第二节第 2 步安装 |
| 解析不到公网地址（exit 4） | 只解析 stdout，但 cpolar 把地址放在 4040 面板 | 用本脚本（已改为优先读 4040）；或手动开 `http://127.0.0.1:4040` |
| 启动报“Tunnel 数超过限制” | 免费套餐上限 2 条 | 只留后端+前端；Agent 内网 |
| 公网返回 403（前端） | Vite 拒绝非 localhost 的 Host 头 | `vite.config.ts` 已加 `allowedHosts: ['.cpolar.cn', ...]` |
| 页面能打开，但登录/提交返回 403「跨站来源请求已被拒绝」 | 后端以 `ENVIRONMENT=production` 运行，OriginGuard 只认 `CORS_ORIGINS`，cpolar 随机域名不在白名单 | 开发演示直接以 development 运行（按请求 Host 放行）；确需 production 时把公网前端地址（含 https）加入 `CORS_ORIGINS` 后重启后端 |
| 公网返回 401（后端） | 打到了别的服务，或路径不在 `PUBLIC_PATHS` | 核对 `-BackendPort`；只有 `/health`、`/docs`、`/openapi.json`、`/auth/*`、`/api/v1/ws` 与 Agent 注册/心跳免鉴权 |
| 公网返回 502 | 本地端口没监听 | 先起服务，`Test-NetConnection 127.0.0.1 -Port 8010` |
| 地址第二天变了 | 随机域名 24 小时失效 | 申请固定二级子域名 |
| Windows 服务占用 4040 | Web UI 端口冲突 | 在 `cpolar.yml` 加 `client_dashboard_addr: 127.0.0.1:4050` |

## 八、配置与验证清单

- `cpolar.yml.example` 提供隧道定义，`start_tunnels.ps1` / `start_tunnels.sh` 负责启停，`verify_public_urls.py` 负责公网可达性验证。
- 可用验证脚本输出和 4040 面板截图确认隧道 online 且公网可访问。
- `authtoken`、保留域名、套餐额度属于**部署环境凭据**，不随代码提交；复现时按第二节自行建立。
