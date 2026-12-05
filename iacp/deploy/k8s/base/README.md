# Kubernetes 部署（双执行面）

本目录是**可部署、可验证**的生产编排：API 只做路由，Flash/Pro Worker 独立伸缩，
Kafka 承接 Pro 执行命令与状态事件，Neo4j 承接只读知识图投影。

布局按 kustomize 标准拆分为 base + overlays，**多环境差异只写在 overlay 里**，
base 永远保持生产口径：

```
deploy/k8s/
├── base/                   # 生产基线，不含任何本地特例
│   ├── api.yaml            # API（httpGet live/ready 探针 + preStop 排水）
│   ├── workers.yaml        # flash / pro / relay / notification / knowledge / neo4j
│   ├── websocket.yaml      # WebSocket 独立接入层
│   ├── agents.yaml         # 五类 Agent
│   ├── frontend.yaml       # 前端 + Ingress
│   ├── hpa.yaml networkpolicy.yaml migrate-job.yaml backup.yaml
│   ├── configmap.yaml secret.example.yaml namespace.yaml
│   └── infra-dev/          # 演示用集群内 PG/Redis/Kafka/Neo4j（仅本地）
└── overlays/
    ├── prod/               # 镜像仓库 + imagePullSecrets（生产）
    └── local/              # kind/minikube：单副本、RWO、关 HPA 依赖（本地验证）
```

## 1. 前置条件

- Kubernetes 1.27+，已安装 ingress-nginx（可选）与 metrics-server（HPA 需要）；
- 共享存储类支持 `ReadWriteMany`（API/Worker 共享 `/app/uploads` 项目产物）。
  `overlays/prod` 已给该 PVC 显式写 `storageClassName: REPLACE_WITH_RWX_STORAGE_CLASS`，
  部署前必须替换成 NAS/EFS/Filestore/CephFS 等支持 RWX 的类；只有 RWO 时
  请改用对象存储或单副本部署。预检会同时检查"是否为 RWX provisioner"和
  "prod 是否显式声明 storageClassName"；
- 生产建议使用托管 PostgreSQL / Redis / Kafka / Neo4j。`base/infra-dev` 只被
  `overlays/local` 引用，生产 overlay 不会带上它。单节点 Kafka 没有副本，
  broker 故障时主题写入直接不可用，**不可用于生产**。

## 2. 镜像：构建、推送与可回溯

镜像由 `.github/workflows/images.yml` 构建并推送到 GHCR，**tag 是 `sha-<12>`**，
不是 `latest`：

| 镜像 | 构建上下文 | 说明 |
|---|---|---|
| `ghcr.io/<owner>/<repo>/backend` | `iacp/backend` | 含 `INSTALL_PRO_EXTRAS=1`，承载 API / Worker / WebSocket / 迁移 Job |
| `ghcr.io/<owner>/<repo>/agents` | `iacp` | 五类 Agent 的最小依赖镜像 |
| `ghcr.io/<owner>/<repo>/frontend` | `iacp/frontend` | nginx 托管静态产物 |

用不可变 tag 的原因：Pod 里跑 `:latest` 时，`kubectl rollout undo` 会"回滚"到一个
内容已经变过的镜像，等于没有回滚；出问题要查"某次提交的代码"也无从对起。

本地手工构建（不走流水线时）：

```bash
cd iacp
docker build -t iacp-backend:local -f backend/Dockerfile --build-arg INSTALL_PRO_EXTRAS=1 backend
docker build -t iacp-agents:local -f agents/Dockerfile .
docker build -t iacp-web:local -f frontend/Dockerfile frontend
```

镜像安装依赖时使用 `--require-hashes` 校验 `requirements*.lock`；升级依赖请运行
`python scripts/lock_requirements.py` 重新生成锁文件并提交。

## 3. 部署

### 3.1 生产（流水线）

`.github/workflows/deploy-k8s.yml` 会：注入 sha tag → `kubectl apply -k overlays/prod`
→ 等迁移 Job 完成 → 跑集群验证 → 失败自动 `rollout undo`。

需要配置：

| 类型 | 名称 | 说明 |
|---|---|---|
| secret | `KUBE_CONFIG_B64` | 集群 kubeconfig 的 base64（推荐） |
| secret | `KUBE_CONFIG` | 原始 kubeconfig 文本（与上者二选一） |
| secret | `IACP_SECRETS_ENV` | `iacp-secrets` 的 `KEY=VALUE` 多行文本；`DATABASE_URL`/`POSTGRES_PASSWORD`/`JWT_SECRET_KEY`/`ENCRYPTION_KEY` 必填 |
| secret | `GHCR_PAT` | 带 `read:packages` 的 PAT，用于创建 `regcred` |
| var | `AUTO_DEPLOY` | `true` 才允许 CI 成功后自动部署；否则只手动触发 |
| var | `K8S_NAMESPACE` | 默认 `iacp` |
| var | `GHCR_USERNAME` | GHCR 用户名；缺省用触发者 `github.actor` |
| var | `RWX_STORAGE_CLASS` | 生产共享卷存储类（NAS/EFS/Filestore 等），流水线用它替换占位符 |
| var | `MANAGED_NEO4J_URI` | 仅 `overlay=prod-managed-graph` 时需要 |

集群侧准备不再是注释里的三条手工命令，而是流水线固定一步（幂等）：

```bash
python iacp/scripts/k8s_bootstrap.py --namespace iacp --env-file .env.k8s \
  --registry ghcr.io --registry-user <user> --registry-token <PAT>
```

脚本会创建命名空间、`iacp-secrets`、`regcred`，并把 `ENCRYPTION_KEY` 的
sha256 指纹写进 Secret annotation。**已有 Secret 的密钥与本次不一致时直接
拒绝覆盖**（除非 `--allow-key-rotation`）：多副本密钥不一致会让"一个副本
写入的 Agent 密文在另一个副本解密失败"，表现为随机 500，且只在多副本时出现。

> `GHCR_PAT` 不能复用 `GITHUB_TOKEN`：集群不在 GitHub 内，无法验证其短期凭据。

> `overlays/prod/kustomization.yaml` 里的 `registry.example.com/...:REPLACE_WITH_GIT_SHA`
> 是刻意留的占位：没执行 `kustomize edit set image` 直接 apply 会拉取失败，
> 避免把本地镜像名当成生产镜像用。

> 生产默认**关闭图投影**（`NEO4J_ENABLED=false`），主链路的意图解析、DAG 编排、
> 多智能体执行、自愈、RAG/LLMWiki 都不依赖 Neo4j；`/health` 会返回
> `graph=disabled`。需要图能力时用 `overlays/prod-managed-graph`（托管实例，
> URI 占位符由 `no_placeholders` 预检强制替换）。
>
> 共享上传卷 `iacp-uploads` 声明 `ReadWriteMany`；prod overlay 显式写了
> `storageClassName: REPLACE_WITH_RWX_STORAGE_CLASS`。流水线用仓库变量
> `RWX_STORAGE_CLASS` 自动替换，手工部署则自行改成 NAS/EFS/Filestore/
> CephFS 等支持 RWX 的类。依赖默认 StorageClass 且它恰好是 RWO 云盘时，
> PVC 会永远 Pending，现象却像"API 起不来"。
>
> 备份卷 `iacp-backups` 同样按 RWX 声明，prod overlay 用同一个
> `REPLACE_WITH_RWX_STORAGE_CLASS` 替换，不需要额外变量。

### 3.2 上线前必须自己填的值

仓库里只有占位符，没有真实域名/证书/云凭据。下表是发布前必须由部署方提供的
全部内容，缺任何一项都会被流水线或 `k8s_cluster_preflight.py` 直接拦住：

| 类型 | 名称 | 用途 | 怎么填 |
|---|---|---|---|
| var | `PROD_DOMAIN` | Ingress host 与 CORS 同源 | 只填主机名（如 `iacp.example.org`），不要带 `https://` |
| var | `RWX_STORAGE_CLASS` | 上传卷与备份卷 | `kubectl get sc` 里支持 RWX 的类（NAS/EFS/Filestore/CephFS） |
| var | `PROD_KAFKA_SECURITY_PROTOCOL` | 托管 Kafka 加密 | 默认 `SASL_SSL`；预检要求含 `SSL` |
| secret | `PROD_REDIS_URL` | 托管 Redis/Tair | `redis://:<password>@host:6379/0`，必须带认证 |
| secret | `PROD_KAFKA_BOOTSTRAP_SERVERS` | 托管 Kafka 地址 | 逗号分隔的 broker 列表 |
| secret | `IACP_SECRETS_ENV` | `iacp-secrets` 的 `KEY=VALUE` 文本 | 至少含 `DATABASE_URL`/`POSTGRES_PASSWORD`/`JWT_SECRET_KEY`/`ENCRYPTION_KEY`/`BOOTSTRAP_ADMIN_TOKEN`/`AGENT_TOKEN`/`AGENT_TASK_TOKEN`；SASL 启用时再加 `KAFKA_SASL_USERNAME`/`KAFKA_SASL_PASSWORD`；图开启时加 `NEO4J_PASSWORD` |
| secret | `KUBE_CONFIG_B64` | 集群发布凭据 | `base64 -w0 ~/.kube/config` |
| secret | `GHCR_PAT` | 拉取私有镜像 | 带 `read:packages` 的 PAT |
| 集群对象 | `iacp-tls` | Ingress TLS | `kubectl create secret tls iacp-tls -n iacp --cert=fullchain.pem --key=privkey.pem`，或用 cert-manager 签发 |
| 集群对象 | `regcred` | imagePullSecrets | 流水线自动创建；手工部署时 `kubectl create secret docker-registry` |

TLS 证书的两种做法（二选一）：

```bash
# A. 已有证书：直接建 Secret（推荐先用 openssl 检查私钥与证书是否配对）
kubectl create secret tls iacp-tls -n iacp --cert=fullchain.pem --key=privkey.pem

# B. cert-manager：在 overlays/prod 里给 Ingress 加注解，由控制器签发
#    cert-manager.io/cluster-issuer: letsencrypt-prod
#    （secretName 保持 iacp-tls，预检只校验这个 Secret 是否存在）
```

> 代理头信任范围：`configmap.yaml` 里 `TRUST_PROXY_HEADERS=true`，登录限流与
> 审计 IP 取自 `X-Real-IP`。`networkpolicy.yaml` 的 `iacp-api-ingress` 因此只
> 放行 `ingress-nginx` 命名空间与 `app=iacp-agents`；若你的 Ingress Controller
> 部署在别的命名空间，必须同步改 `namespaceSelector` 的标签值，否则外网
> 请求会被网络策略拒掉（页面能开、接口全超时）。所用 CNI 必须真正执行
> NetworkPolicy（Calico/Cilium/Terway 可以，flannel 默认不执行）。

### 3.3 生产（手工）

```bash
cd iacp/deploy/k8s/overlays/prod
kustomize edit set image iacp-backend=ghcr.io/<owner>/<repo>/backend:sha-abc123def456
kustomize edit set image iacp-agents=ghcr.io/<owner>/<repo>/agents:sha-abc123def456
kustomize edit set image iacp-web=ghcr.io/<owner>/<repo>/frontend:sha-abc123def456
cd ../../../..
kubectl delete job iacp-migrate -n iacp --ignore-not-found
kubectl apply -k deploy/k8s/overlays/prod
kubectl wait --for=condition=complete job/iacp-migrate -n iacp --timeout=300s
python scripts/k8s_verify.py --namespace iacp
```

### 3.4 本地真实集群（kind）

```bash
kind create cluster --name iacp
# 必须带 INSTALL_PRO_EXTRAS=1：aiokafka / langchain / autogen 等在 pro 可选依赖里，
# 不带它构建的镜像会让 knowledge-worker / notification-worker 在导入 aiokafka 时崩溃
docker build --build-arg INSTALL_PRO_EXTRAS=1 \
  -t iacp-backend:local -f backend/Dockerfile backend
docker build -t iacp-agents:local -f agents/Dockerfile .
docker build -t iacp-web:local -f frontend/Dockerfile frontend
kind load docker-image iacp-backend:local iacp-agents:local iacp-web:local --name iacp
kubectl create namespace iacp
kubectl create secret generic iacp-secrets -n iacp \
  --from-literal=DATABASE_URL="postgresql+asyncpg://postgres:dev-pass@postgres:5432/iacp" \
  --from-literal=POSTGRES_PASSWORD="dev-pass" \
  --from-literal=JWT_SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=ENCRYPTION_KEY="$(openssl rand -base64 32)" \
  --from-literal=BOOTSTRAP_ADMIN_TOKEN="dev-bootstrap" \
  --from-literal=AGENT_TOKEN="dev-agent" \
  --from-literal=AGENT_TASK_TOKEN="dev-agent-task" \
  --from-literal=NEO4J_PASSWORD="dev-neo4j" \
  --from-literal=NEO4J_AUTH="neo4j/dev-neo4j" \
  # NEO4J_AUTH 是 neo4j 容器唯一认的凭据变量，格式 neo4j/<密码>，需与 NEO4J_PASSWORD 一致
kubectl delete job iacp-migrate -n iacp --ignore-not-found
kubectl apply -k deploy/k8s/overlays/local
kubectl wait --for=condition=complete job/iacp-migrate -n iacp --timeout=300s
python scripts/k8s_verify.py --namespace iacp --json-out ../k8s-evidence/kind.json
```

`overlays/local` 与生产的差异只有五处（都在 overlay 里，base 不动）：
单副本、`WEB_CONCURRENCY` 降到 1、PVC 改 `ReadWriteOnce`（kind 默认 StorageClass 不支持 RWX）、
HPA 固定 1 副本（无 metrics-server）、ConfigMap 关闭 Pro 扩展与 `COOKIE_SECURE`（kind 走 HTTP）。

> 真集群才会暴露的坑（已在本仓库修正，列出来是为了改清单时别再踩）：
> ① `iacp-api` 用 2Gi 上限 + 4 worker 直接 `OOMKilled`（exit 137），日志停在 `Started parent process`，
> 只有 `kubectl describe` 的 `lastState` 能看出来；
> ② configMap 的 `WEB_CONCURRENCY` 会经 `envFrom` 灌进 agents 容器，uvicorn 拿到 >1 后要求
> app 是 import string，5 个 Agent 全部 `SystemExit(1)`，因此 agents 里显式覆盖成 1；
> ③ neo4j 官方镜像把所有 `NEO4J_` 前缀变量当配置项，kubelet 注入的 `NEO4J_PORT_7687_TCP_PORT`
> 与 `NEO4J_PASSWORD` 都会被判为非法 setting，需 `enableServiceLinks: false` 且只用 `NEO4J_AUTH`；
> ④ 标准 `nginx` 镜像以 root 起 master 后要 `chown` 临时目录，`drop: ALL` 下缺 `CAP_CHOWN` 直接退出，
> 因此前端镜像改用 `nginx-unprivileged` 并监听 8080。

## 4. 关键配置

| 变量 | 值 | 说明 |
|---|---|---|
| `EXECUTION_MODE` | `external` | Web 不执行长任务 |
| `EVENT_BUS` | `kafka` | Pro 事件持久化总线 |
| `KAFKA_BOOTSTRAP_SERVERS` | `kafka:9092` | 生产替换为托管实例地址（逗号分隔多地址）；自建集群至少 3 broker、主题副本数 ≥ 3 |
| `KAFKA_SECURITY_PROTOCOL` | `PLAINTEXT` | 托管 Kafka 常用 `SASL_PLAINTEXT` / `SASL_SSL` |
| `KAFKA_SASL_MECHANISM` | `PLAIN` | `PLAIN` / `SCRAM-SHA-256` / `SCRAM-SHA-512`；账号密码放 `iacp-secrets` |
| `PRO_LANGGRAPH_ENABLED` | `true` | 未安装依赖时自动回退 |
| `PRO_LANGCHAIN_ENABLED` | `true` | Pro 模型调用经 LangChain（7.2）：需镜像含 `langchain-core`，否则回落原版封装 |
| `COOKIE_SECURE` | `true` | HTTPS 链路必须开启：Cookie 仅经 TLS 传输 |
| `PRO_AUTOGEN_ENABLED` | `false` | 真实 AutoGen 后端：需镜像含 `autogen-agentchat`，模型凭据来自前端注册 Agent，否则回退内置 |
| `PRO_CREWAI_ENABLED` | `false` | Doc Agent CrewAI 流水线：需镜像含 `crewai`；编排器会把 Pro 模型配置与开关随信封下发 |
| `PRO_PLAN_REVIEW_ENABLED` | `false` | Pro 图规划/审查节点（7.8），开启后真实调用 AutoGen，有模型调用开销 |
| `PRO_REPAIR_MAX_ROUNDS` | `2` | 6.3 修复回路轮数上限 |
| `PRO_EXTENSION_TIMEOUT_SECONDS` | `120` | 扩展子流程超时，超时降级内置实现 |
| `NEO4J_ENABLED` | `true` | 图是只读派生投影；`false` 时同步 Worker 空转、写入 soft-skip、健康接口报 `graph=disabled`，预检只记 info |
| `NEO4J_MANAGED` | `false` | 与 `NEO4J_ENABLED` 正交：`true` 表示托管实例（URI 必须 `neo4j+s://`） |
| `ORPHAN_REQUEUE_MAX_ATTEMPTS` | `3` | 崩溃重投上限 |
| `SKIP_MIGRATIONS` | `1` | API/Worker 跳过迁移，只由 migrate Job 执行 |
| `PRO_IDEMPOTENCY_RETENTION_DAYS` | `7` | 幂等记录保留期 |
| `PRO_OUTBOX_RETENTION_DAYS` | `7` | 已发布/失败 Outbox 保留期 |
| `PRO_CHECKPOINT_RETENTION_DAYS` | `30` | Checkpoint 保留期 |

Worker 通过 `WORKER_KIND` 选择主循环，取值：
`flash_worker` / `pro_worker` / `relay_worker` / `notification_worker` /
`knowledge_worker` / `neo4j_worker`。

## 5. 探针口径（应用如何配合调度器）

| 工作负载 | 存活 | 就绪 | 为什么这样分工 |
|---|---|---|---|
| API / WebSocket | `/health/live` | `/health/ready` | 存活只看进程能否响应 HTTP。若用查依赖的 `/health` 做 liveness，数据库抖动会让**所有副本同时重启**，重启修不好下游还放大故障；依赖不可用只应摘流量 |
| Worker | `kill -0 1` | `scripts/worker_healthcheck.py` | 存活看进程是否还在；就绪看心跳文件新鲜度——事件循环被同步调用或锁等待卡死时进程仍然"活着"，只有心跳会停 |
| Agents | 五个端口的 `/health` | 同左 | 单进程失败的组合探针 |

滚动发布不会中断在途请求/任务：API `terminationGracePeriodSeconds=45` 且有
`preStop sleep 10`（先摘端点再退进程）；Worker 为 90s，收到 SIGTERM 后停止认领新任务、
跑完当前任务再退出，超时未完成的由执行心跳过期后的孤儿恢复逻辑重新投递。

`POD_NAME` 通过 Downward API 注入，日志与 `/health/live` 响应里都带实例标识，
滚动期间新旧副本并存时能判断错误来自哪个 Pod（Worker 未显式注入，K8s 默认把
Pod 名设为容器主机名，`HOSTNAME` 回退即可覆盖）。

## 6. 伸缩与容量

- Flash Worker 按 Redis 队列深度 + CPU 扩容（示例 HPA 用 CPU，队列指标需 Prometheus Adapter）；
- Pro Worker 并行度受 Kafka 分区数限制，扩容前先扩分区；
- API 与 Worker 的数据库连接数需按 `WEB_CONCURRENCY × (8+12)` 与 PG `max_connections` 对齐；
- `outbox-relay` 支持多副本：Relay 先用 `SKIP LOCKED` + `available_at` 租约认领批次，
  再在事务外发布；重复投递由消费端按 `event_id` 去重。仍建议先按单副本运行观察延迟。

## 7. 验证与证据

`scripts/k8s_verify.py` 对**真实集群**做只读断言并输出可归档 JSON：
工作负载就绪数、迁移 Job 是否成功、PVC 是否 Bound、必需 Service/NetworkPolicy/HPA、
探针口径是否与下表一致、宽限期是否放宽、Pod 内 `/health/live` 返回的实例名是否等于 Pod 名。

```bash
python iacp/scripts/k8s_verify.py --namespace iacp --json-out k8s-evidence/deploy.json
```

它会出现在三处，保证"清单改了但跑不起来"能被立刻发现：

| 场景 | 触发 |
|---|---|
| CI `k8s-cluster` job（kind 真实集群，main 推送/手动） | 每次主干合并都真部署一次并归档证据 |
| 部署流水线 `deploy-k8s.yml` | 发布后验证，失败自动回滚 |
| 本地 `overlays/local` | 改清单时先在本地跑通 |

验证记录存档见 `docs/文档汇编/16_K8s部署验证记录.md`。

## 8. 观测与告警

- 事件：`outbox_events.status='pending'` 的年龄（Relay 滞后）、`retry_count` 增速；
- 执行：`dispatch_attempts > 0` 的任务数、Pro Checkpoint 落后 `state_version` 的执行；
- 队列：Redis `LLEN iacp:flash:queue`、Kafka consumer lag；
- 扩展：Neo4j 同步失败日志、`pro_autogen/pro_crewai` 回退计数。

## 9. 备份与恢复

`base/backup.yaml` 定义每日备份（CronJob `iacp-backup`，北京时间 03:00），
产物写到独立 PVC `iacp-backups`，保留 7 天：

| 产物 | 内容 | 说明 |
|---|---|---|
| `/backup/pg/iacp-<时间戳>.dump` | `pg_dump --format=custom` 全库备份 | 用 `postgres:16-alpine` 执行，版本与 RDS PG 16 对齐；失败时删除半截文件 |
| `/backup/files/uploads-<时间戳>.tar.gz` | 上传卷（`/app/uploads`）归档 | 只读挂载，备份进程不能反向改业务产物 |

```bash
# 查看最近一轮结果
kubectl -n iacp get cronjob iacp-backup
kubectl -n iacp get jobs -l app=iacp-backup --sort-by=.metadata.creationTimestamp
kubectl -n iacp logs job/<最近的 job 名>

# 手工触发一次
kubectl -n iacp create job --from=cronjob/iacp-backup iacp-backup-manual

# 恢复：把备份拷出后恢复到临时库验证，再切主库
kubectl -n iacp exec deploy/iacp-api -- ls -lh /app/uploads   # 先确认 API 能挂到同一卷
pg_restore --clean --if-exists -d "$DATABASE_URL" iacp-20261206-030000.dump
```

- 备份卷与上传卷都声明 `ReadWriteMany`，prod overlay 统一用
  `REPLACE_WITH_RWX_STORAGE_CLASS` 替换；只有 RWO 存储时 CronJob 换节点会 Pending。
- 备份容器使用 `postgres:16-alpine`（后端镜像里没有 `pg_dump`）。集群拉不到
  Docker Hub 时，请把该镜像同步到内网仓库并修改 `base/backup.yaml` 的 `image`；
  否则每天 03:00 的 Pod 会静默 `ImagePullBackOff`，只有查 CronJob 的 Job 才看得到。
- Neo4j 不需要备份：它是只读派生投影，丢失后按 `scripts/neo4j_rebuild.py` 从事件重建。
- 备份失败会体现为 CronJob 的 Job 失败（`failedJobsHistoryLimit: 3` 保留现场），
  建议对 `kube_job_failed{job_name=~"iacp-backup.*"}` 或备份卷文件新鲜度配告警；
  备份成功但从未做过恢复演练，等于没有备份。
