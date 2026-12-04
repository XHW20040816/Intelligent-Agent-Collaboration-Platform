# Kubernetes 部署（双执行面）

本目录提供生产部署骨架：API 只做路由，Flash/Pro Worker 独立伸缩，Kafka 承接 Pro
执行命令与状态事件，Neo4j 承接只读知识图投影。

## 1. 前置条件

- Kubernetes 1.27+，已安装 ingress-nginx（可选）与 metrics-server（HPA 需要）；
- 共享存储类支持 `ReadWriteMany`（API/Worker 共享 `/app/uploads` 项目产物）。
  集群默认 StorageClass 不是 RWX 时，需在 `api.yaml` 的 PVC 上显式设置
  `storageClassName`；只有 RWO 时请改用对象存储或单副本部署；
- 生产建议使用托管 PostgreSQL / Redis / Kafka / Neo4j；`infra-dev.yaml` 仅用于演示集群。

## 2. 构建镜像

```bash
# 后端（含 Pro 可选依赖：aiokafka / neo4j / langgraph）
docker build -t iacp-backend:latest -f backend/Dockerfile \
  --build-arg INSTALL_PRO_EXTRAS=1 backend
docker build -t iacp-web:latest frontend
```

## 3. 部署顺序

```bash
kubectl apply -f deploy/k8s/namespace.yaml
kubectl create secret generic iacp-secrets -n iacp --from-env-file=.env.k8s  # 参考 secret.example.yaml
kubectl apply -f deploy/k8s/configmap.yaml
# 需要演示用中间件时：
kubectl apply -f deploy/k8s/infra-dev.yaml
# 每次发布先迁移：
kubectl apply -f deploy/k8s/migrate-job.yaml
kubectl wait --for=condition=complete job/iacp-migrate -n iacp --timeout=300s
# 应用与 Worker：
kubectl apply -k deploy/k8s
```

## 4. 关键配置

| 变量 | 值 | 说明 |
|---|---|---|
| `EXECUTION_MODE` | `external` | Web 不执行长任务 |
| `EVENT_BUS` | `kafka` | Pro 事件持久化总线 |
| `KAFKA_BOOTSTRAP_SERVERS` | `kafka:9092` | 托管集群替换为实际地址 |
| `PRO_LANGGRAPH_ENABLED` | `true` | 未安装依赖时自动回退 |
| `PRO_LANGCHAIN_ENABLED` | `true` | Pro 模型调用经 LangChain（7.2）：需镜像含 `langchain-core`，否则回落原版封装 |
| `COOKIE_SECURE` | `true` | HTTPS 链路必须开启：Cookie 仅经 TLS 传输 |
| `PRO_AUTOGEN_ENABLED` | `false` | 真实 AutoGen 后端：需镜像含 `autogen-agentchat` 且模型配置可用，否则回退内置 |
| `PRO_CREWAI_ENABLED` | `false` | Doc Agent CrewAI 流水线：需镜像含 `crewai` 且 Agent 侧 `PRO_CREWAI_ENABLED=true` |
| `PRO_PLAN_REVIEW_ENABLED` | `false` | Pro 图规划/审查节点（7.8），开启有模型调用开销 |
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
`knowledge_worker` / `neo4j_worker`。所有 Worker 都配置了
`livenessProbe/readinessProbe`（`kill -0 1`），进程退出即被重建。

## 5. 伸缩与容量

- Flash Worker 按 Redis 队列深度 + CPU 扩容（示例 HPA 用 CPU，队列指标需 Prometheus Adapter）；
- Pro Worker 并行度受 Kafka 分区数限制，扩容前先扩分区；
- API 与 Worker 的数据库连接数需按 `WEB_CONCURRENCY × (8+12)` 与 PG `max_connections` 对齐；
- `outbox-relay` 支持多副本：Relay 先用 `SKIP LOCKED` + `available_at` 租约认领批次，
  再在事务外发布；重复投递由消费端按 `event_id` 去重。仍建议先按单副本运行观察延迟。

## 6. 观测与告警

- 事件：`outbox_events.status='pending'` 的年龄（Relay 滞后）、`retry_count` 增速；
- 执行：`dispatch_attempts > 0` 的任务数、Pro Checkpoint 落后 `state_version` 的执行；
- 队列：Redis `LLEN iacp:flash:queue`、Kafka consumer lag；
- 扩展：Neo4j 同步失败日志、`pro_autogen/pro_crewai` 回退计数。
