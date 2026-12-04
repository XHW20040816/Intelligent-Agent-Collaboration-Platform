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
│   ├── hpa.yaml networkpolicy.yaml migrate-job.yaml
│   ├── configmap.yaml secret.example.yaml namespace.yaml
│   └── infra-dev/          # 演示用集群内 PG/Redis/Kafka/Neo4j（仅本地）
└── overlays/
    ├── prod/               # 镜像仓库 + imagePullSecrets（生产）
    └── local/              # kind/minikube：单副本、RWO、关 HPA 依赖（本地验证）
```

## 1. 前置条件

- Kubernetes 1.27+，已安装 ingress-nginx（可选）与 metrics-server（HPA 需要）；
- 共享存储类支持 `ReadWriteMany`（API/Worker 共享 `/app/uploads` 项目产物）。
  集群默认 StorageClass 不是 RWX 时，需给 `base/api.yaml` 的 PVC 显式设置
  `storageClassName`；只有 RWO 时请改用对象存储或单副本部署；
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
| var | `AUTO_DEPLOY` | `true` 才允许 CI 成功后自动部署；否则只手动触发 |
| var | `K8S_NAMESPACE` | 默认 `iacp` |

集群侧一次性准备：

```bash
kubectl create namespace iacp
kubectl create secret generic iacp-secrets -n iacp --from-env-file=.env.k8s   # 参考 base/secret.example.yaml
# GHCR 私有镜像拉取凭据：必须用带 read:packages 的 PAT，GITHUB_TOKEN 在集群内无效
kubectl create secret docker-registry regcred -n iacp \
  --docker-server=ghcr.io --docker-username=<user> --docker-password=<PAT>
```

> `overlays/prod/kustomization.yaml` 里的 `registry.example.com/...:REPLACE_WITH_GIT_SHA`
> 是刻意留的占位：没执行 `kustomize edit set image` 直接 apply 会拉取失败，
> 避免把本地镜像名当成生产镜像用。

### 3.2 生产（手工）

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

### 3.3 本地真实集群（kind）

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
| `NEO4J_ENABLED` | `true` | 关闭后同步 Worker 空转 |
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
