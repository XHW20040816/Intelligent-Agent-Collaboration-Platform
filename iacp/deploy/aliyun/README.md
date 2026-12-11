# 阿里云生产部署（ECS + RDS + Tair + OSS + NAS）

本目录将阿里云 ECS + RDS for PostgreSQL + Tair for Redis + OSS + NAS 落地为可执行配置：**基础设施即代码（Terraform）+ 生产编排（compose）+ 预检脚本 + 存储适配代码**。没有阿里云账号凭据时不会创建任何资源，也不会产生费用。

## 一、拓扑

```
                ┌──────────────── 阿里云 VPC 10.0.0.0/8 ────────────────┐
   公网 80/443  │  ECS (ecs.c7.xlarge, Docker)                        │
   ───────────▶│   ├── web      nginx: 静态 dist + /api 反代 + /ws     │
                │   ├── backend  uvicorn × WEB_CONCURRENCY（只路由）     │
                │   ├── flash/pro/relay/notification/knowledge Worker   │
                │   ├── agents   launch_agents.py（8001-8005，仅内网）   │
                │   └── /mnt/iacp  ◀── NAS 挂载（projects / chroma）    │
                │          │                                            │
                │          ├── RDS for PostgreSQL 16（业务库）           │
                │          ├── Tair（Redis 兼容，锁/断路器/心跳/限流）     │
                │          └── OSS（产物归档 + 预签名下载）               │
                └───────────────────────────────────────────────────────┘
```

- **NAS**：项目产物与向量库的持久化根目录。宿主机挂 `/mnt/iacp`，容器内映射为 `PROJECTS_ROOT=/app/uploads/projects`、`CHROMA_DIR=/app/chroma_db`、日志 `/app/logs`。ECS 换机、重装都不丢产物。
- **OSS**：归档后端。`STORAGE_BACKEND=oss` 时 `archive_directory()` 打 tar.gz 上传并返回预签名 URL；`local` 时写 NAS，逻辑同一套。
- **RDS / Tair**：不再用容器里的 PG/Redis，连接串由 `.env.production` 注入，白名单只放 ECS 内网 IP。

## 二、目录

| 路径 | 作用 |
|---|---|
| `terraform/` | VPC / 交换机 / 安全组 / ECS / RDS PostgreSQL / Tair / OSS / NAS 的资源定义与输出 |
| `docker-compose.prod.yml` | ECS 上的生产编排：web + backend（只路由）+ Flash/Pro/事件 Worker + agents，外部 RDS/Tair，NAS 挂载 |
| `.env.production.example` | 生产环境变量模板（连接串、OSS、JWT、并发、执行面、DOCS 关闭） |
| `cloud-init.yaml.tpl` | ECS 首次开机模板：装 Docker、挂 NAS、建目录、拉起 compose（不含密钥，`nas_domain` 等由 terraform template 注入后落到实例） |
| `scripts/mount_nas.sh` | 单独挂载/校验 NAS（换机、扩容后复用） |
| `scripts/backup.sh` | 每日备份：RDS 逻辑备份（pg_dump → gzip）+ NAS 产物归档，带保留期与失败退出码 |
| `scripts/preflight.py` | 上线前自检：变量完整性、端口连通、OSS/NAS 可写、compose 可解析 |
| `../systemd/iacp-agents.service` | Agent 进程守护（不放进 compose，便于单独重启） |

## 三、部署步骤（有账号时）

```bash
# 0) 本机：装 terraform（>=1.5）与阿里云 AK（环境变量，不要写进仓库）
export ALICLOUD_ACCESS_KEY=...  ALICLOUD_SECRET_KEY=...  ALICLOUD_REGION=cn-beijing

# 1) 建基础设施（先 plan 看清规格与费用）
cd deploy/aliyun/terraform
cp terraform.tfvars.example terraform.tfvars   # 填地域、规格、密钥对、NAS 容量
terraform init && terraform plan
terraform apply

# 2) 拿输出，填 .env.production
terraform output -json > ../outputs.json
cd .. && cp .env.production.example .env.production
#   DATABASE_URL / REDIS_URL / OSS_* / PROJECTS_ROOT 按 outputs.json 填

# 3) 预检（离线只查变量与文件；加 --online 才连库/连 OSS/写 NAS）
python3 scripts/preflight.py --offline
python3 scripts/preflight.py --online

# 4) 在 ECS 上起服务（cloud-init 已装好 Docker；代码用 rsync/git 拉上去）
bash scripts/mount_nas.sh
docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
curl -fsS http://127.0.0.1/health   # 期望 status=ok

# 5) 配好每日备份（写 crontab，见「七、备份与恢复」）
( crontab -l 2>/dev/null; echo '10 3 * * * cd /opt/iacp/deploy/aliyun && ./scripts/backup.sh >> /var/log/iacp-backup.log 2>&1' ) | crontab -

# 需要提高执行并发时（普通 compose 不生效 deploy.replicas，用 --scale）：
docker compose -f docker-compose.prod.yml --env-file .env.production \
  up -d --scale flash-worker=3 --scale pro-worker=3
```

> `terraform apply` 会真的计费。规格默认按「演示验证」档给：ECS `ecs.c7.xlarge`（4C8G）按量、RDS PG 16（`pg.n2.2c.2m`，2C4G，`HighAvailability`）、Tair 标准版（示例 `redis.m-g6.2xlarge`，实际可售规格需按控制台/`DescribeInstanceClasses` 校对）、OSS 按量、NAS 100G 性能型（`storage_type = Performance`）。**首次执行前务必 `terraform plan` 核对规格与价格**，不同地域/计费方式差异很大。

## 四、没有账号凭据时怎么证明它是真的

不做「口头已实现」，做四件能在本机跑的事：

1. `docker compose -f docker-compose.prod.yml config` —— 编排文件能被解析、变量能正确插值；
2. `python scripts/preflight.py --offline` —— 变量、目录、脚本、compose 交叉校验；
3. `pytest tests/test_storage_backend.py` —— 本地/OSS 两种后端的行为（含预签名、越界拒绝、只读降级）；
4. 把 `PROJECTS_ROOT` 指到一个临时目录、`STORAGE_BACKEND=local`，跑一次 `/health`，`storage` 字段应显示 `writable: true` 与真实根路径；
5. `python ../../scripts/validate_iac.py` —— 6 项静态规则（必备资源 / 无硬编码 AK-SK / 公网入向仅 80-443 / RDS-Tair 只允许 ECS 私网 / OSS 加密+私有 ACL+版本化 / 成本标签）；本机装了 terraform（>=1.5）时会继续跑 `fmt -check`、`init -backend=false`、`validate` 与 `tests/deploy.tftest.hcl` 的 mock 计划断言（4 run / 14 assert），**不需要 AK/SK、不发云端请求、不产生费用**。这条路证明的是「配置会生成什么计划」，**不证明账号权限、配额与实建结果**——后者只能靠沙箱子账号 `apply` 一次。

## 五、实现与验证边界

- ECS/RDS/Tair/OSS/NAS 五类资源对应 `terraform/`；对象存储对应 `app/services/storage.py`；文件存储由 `PROJECTS_ROOT` 指向 NAS。
- `preflight.py --online` 的输出和 `terraform output` 可验证资源连通性；`/health` 的 `storage` 字段可验证存储后端就绪状态。
- 只有实际执行过 `terraform apply` 并具备 `outputs.json`、公网域名与验证截图，才应将状态标记为「已上线运行」；未执行时应标记为「已提供 IaC 与生产编排，可在账号下创建」。

## 六、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `terraform apply` 报规格不可用 | 该地域没有这个 instance_type | `aliyun ecs DescribeInstanceTypes` 查实际规格后改 `terraform.tfvars` |
| RDS 连不上 | 白名单没放 ECS 内网 IP | `alicloud_rds_ip_whitelist` 已默认写 ECS 私网 IP；换机后重跑 apply |
| Tair 连不上 | 用了公网地址或未开白名单 | 用内网 endpoint；`security_ip_list` 加 ECS 私网 IP |
| NAS 挂载失败 | 挂载点与 ECS 不同 VPC/交换机 | `mount_target` 的 vswitch 必须与 ECS 同 VPC 且网络可达 |
| `/health` 里 storage 不是 writable | NAS 只读或掉线 | `bash scripts/mount_nas.sh --check` 看挂载与权限 |
| OSS 上传 403 | AK 无该 bucket 权限或 endpoint 写错 | 用同地域内网 endpoint `oss-cn-xxx-internal.aliyuncs.com`，AK 授权 `oss:PutObject` |

## 七、备份与恢复

`scripts/backup.sh` 是 ECS 侧的每日备份入口，不依赖宿主机装 PostgreSQL 客户端：
用 `postgres:16-alpine` 容器执行 `pg_dump`（与 RDS PostgreSQL 16 版本对齐），
内容直接走 stdout 由宿主机 gzip 落到 NAS，容器不挂载共享目录、也不留 root 属主文件。

```bash
cd /opt/iacp/deploy/aliyun
ENV_FILE=.env.production ./scripts/backup.sh          # 手工跑一次
KEEP_DAYS=14 ./scripts/backup.sh                      # 自定义保留天数（默认 7）
BACKUP_DIR=/mnt/iacp/backups NAS_ROOT=/mnt/iacp ...   # 默认值，可覆盖
```

产物：

| 文件 | 内容 | 恢复方式 |
|---|---|---|
| `iacp-<时间戳>.sql.gz` | 全库 plain SQL 逻辑备份（`--no-owner --no-privileges`） | `gunzip -c ... \| psql "$DATABASE_URL"` |
| `uploads-<时间戳>.tar.gz` | NAS 上 `projects/` 与 `chroma/` 的归档 | `tar -xzf ... -C /mnt/iacp` |

- 失败退出码：缺配置 / 缺 Docker 返回 2，`pg_dump`、归档、空文件返回 1；crontab
  里配 `>> /var/log/iacp-backup.log 2>&1`，再用云监控对日志或文件新鲜度告警。
- 保留策略：脚本按 mtime 删除超过 `KEEP_DAYS` 的同类文件；异地副本建议在 NAS
  或 OSS 侧配置生命周期与跨区域复制，而不是在脚本里再写一套上传逻辑。
- 恢复演练：先恢复到临时库（`createdb iacp_restore` 后 `psql -d iacp_restore`），
  确认行数与 `/health/ready` 正常后再切主库，不要在业务库上直接覆盖。

## 八、上线前必须自己填的值

仓库里不保存任何真实凭据与环境相关值。以下内容需要按你的账号/域名填写，
缺失时预检或启动会直接失败（这是刻意的 fail-fast，不是配置麻烦）：

| 位置 | 变量/文件 | 说明 |
|---|---|---|
| `deploy/aliyun/.env.production` | `DATABASE_URL` / `REDIS_URL` | RDS / Tair 内网地址与密码（`terraform output` 可拿到） |
| 同上 | `JWT_SECRET_KEY` / `ENCRYPTION_KEY` / `BOOTSTRAP_ADMIN_TOKEN` / `AGENT_TOKEN` / `AGENT_TASK_TOKEN` / `EVENT_SIGNING_KEY` | 各自随机生成，**首启后不要更换 ENCRYPTION_KEY**（Agent 密文会解不开） |
| 同上 | `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET` / `OSS_BUCKET` / `OSS_ENDPOINT` | 仅授 `oss:PutObject/GetObject/ListObjects` 的 RAM 子账号 |
| 同上 | `CORS_ORIGINS` / `COOKIE_SECURE` / `TRUST_PROXY_HEADERS` | 域名改成真实域名；只在反向代理之后才把 `TRUST_PROXY_HEADERS` 置 `true`（本编排 backend 不对外发布，可开启） |
| 同上（启用 Kafka 时） | `KAFKA_SECURITY_PROTOCOL` / `KAFKA_SASL_MECHANISM` / `KAFKA_SASL_USERNAME` / `KAFKA_SASL_PASSWORD` | 阿里云消息队列 Kafka 版的内网接入点与 SASL 凭据 |
| `deploy/nginx/certs/` | `fullchain.pem` / `privkey.pem` | 证书与私钥，只读挂进 web 容器；自签只用于验证，浏览器会告警 |
