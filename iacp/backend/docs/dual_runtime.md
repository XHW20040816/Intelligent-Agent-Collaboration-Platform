# 双执行面：Flash / Pro

本文件描述 `IACP技术改造实施方案_最终稿.md` 在代码中的落地边界、运行方式与验收方法。
原则：**PostgreSQL 是唯一业务事实源**，Flash 与 Pro 共享用户权限、项目治理、IoA 协议、
任务查询、WebSocket 通知与项目验证；两档只在“编排与恢复能力”上不同。

## 1. 档位与不变量

| 项 | Flash | Pro |
|---|---|---|
| 编排 | 原版自研 DAG（`execution_engine`） | LangGraph（未安装时等价确定性循环） |
| 适用 | 低延迟、低成本、快速验证 | 长任务、复杂依赖、需要故障恢复 |
| `engine_version` | `flash-dag-v1` | `pro-langgraph-v1` |
| 队列 | Redis List + DB 行兜底 | Outbox → Kafka/Redis Streams |
| 恢复 | 看门狗重投 + 已完成节点保留 | PostgreSQL Checkpoint + 幂等重放 |

不变量：

1. `tasks.runtime_profile` 在创建任务时写入，之后**任何接口都不修改**；
2. `tasks.execution_id` 一次逻辑执行内稳定，重投/重启/续跑都复用；
3. 两档共用执行锁 `task:exec:{task_id}`，同一任务只会有一个编排器；
4. 所有状态事件都携带 `event_id`、`runtime_profile`、`state_version`、`occurred_at`；
5. `state_version` 单调递增，前端据此丢弃乱序旧消息；
6. `tasks.trace_id` 创建时生成一次，贯穿事件信封、Worker 日志与 Agent 调用契约
   （IoA REQUEST 的 content 携带 `execution_id` / `node_id` / `invocation_seq` /
   `idempotency_key` / `trace_id`，方案 5.1 / 8.4）。

## 2. 运行模式

| `EXECUTION_MODE` | 行为 | 使用场景 |
|---|---|---|
| `embedded`（默认） | Web 进程内执行 Flash/Pro | 本地开发、既有单元测试 |
| `external` | Web 只路由；Flash Worker / Pro Worker 执行 | Docker Compose、Kubernetes |

生产（Compose / K8s）必须使用 `external`：API 进程不承载任何长任务。

## 3. 代码结构

```
backend/app/
├── core/
│   ├── execution_engine.py     # Flash 原版引擎（单一职责节点执行契约；IoA 信封携带 runtime_profile）
│   ├── execution_runner.py     # Flash 后台执行 + 并发闸门 + 超时
│   └── execution_router.py     # 档位校验、engine_version、分发
├── pro/
│   ├── graph.py                # 6.2 标准八节点链（LangGraph 图 / 确定性循环共用阶段函数）
│   │                           #   load_task → prepare_context → build_or_load_plan → invoke_agent
│   │                           #   → validate_output → persist_artifacts → commit_state_and_outbox
│   │                           #   → next_ready_node；含规划审查节点与 6.3 修复回路
│   ├── llm_adapter.py          # 7.2 Pro 模型统一：LangChain ChatOpenAI 优先，
│   │                           #   依赖缺失/调用失败回落原版封装（backend 字段如实标注）
│   ├── checkpoint.py           # pro_checkpoints 读写
│   ├── idempotency.py          # execution_id + node_id + invocation_seq
│   ├── outbox.py               # 同事务发件箱 + Relay（信封顶层含 task_id/execution_id/
│   │                           #   runtime_profile/state_version/trace_id）
│   ├── bus.py                  # Kafka 优先，Redis Streams 回退
│   ├── extensions.py           # Neo4j / AutoGen / CrewAI（隔离开关 + 诚实标签）；
│   │                           #   Neo4j 含概念关联路径、项目概念来源与全量重建
│   └── experiments.py          # 7.8 / 7.9 对照实验设施（任务集 + 指标 + 原始记录）
├── workers/
│   ├── flash_worker.py         # Redis 队列 + DB 兜底
│   ├── pro_worker.py           # 消费 execution.requested / cancel_requested
│   ├── relay_worker.py         # Outbox → 总线
│   ├── notification_worker.py  # Pro 事件 → Redis → WebSocket
│   ├── knowledge_worker.py     # RAG 证据异步入库；Pro 事件触发 LangChain 链路知识整理
│   └── neo4j_worker.py         # ontology.changed → 图投影；同步时间写 Redis 供指标读取
├── api/v1/ops.py               # 12.1 运行指标（管理员）：分档成功率、Outbox 发布延迟、
│                               #   幂等规模、跨档隔离违规数、Neo4j 同步延迟
└── models/pro.py               # outbox_events / idempotency_records / pro_checkpoints

agents/shared/agent_server.py   # Doc Agent 内置 CrewAI 四阶段流水线（仅 Pro 档 doc 任务 + 显式开启）
scripts/run_experiments.py      # 对照实验运行器（真实模型模式）
```

## 4. 事件契约

主题（Kafka 与 Redis Streams 同名）：

| 主题 | 生产者 | 消费者 |
|---|---|---|
| `iacp.execution.requested` | API（同事务 Outbox）/ 看门狗重投 | Pro Worker |
| `iacp.execution.cancel_requested` | API 取消接口 | Pro Worker |
| `iacp.task.status_changed` | Pro 图节点、Flash 通知适配 | Notification Worker |
| `iacp.knowledge.organize_requested` | Pro 图节点完成（含 owner_id/节点/产物） | Knowledge Worker |
| `iacp.ontology.changed` | Pro 图节点完成（agent 概念 + owner_id） | Neo4j Sync Worker |

信封（契约字段同时出现在顶层与 payload，旧消费者按 payload 读取不受影响）：

```json
{
  "event_id": "evt_...",
  "event_type": "execution.requested",
  "event_version": 1,
  "aggregate_type": "task",
  "aggregate_id": "task-id",
  "partition_key": "task-id",
  "task_id": "task-id",
  "execution_id": "exec-...",
  "runtime_profile": "pro",
  "state_version": 0,
  "trace_id": "trace_...",
  "occurred_at": "2026-12-04T00:00:00+00:00",
  "payload": {
    "task_id": "task-id",
    "execution_id": "exec-...",
    "runtime_profile": "pro",
    "engine_version": "pro-langgraph-v1",
    "state_version": 0,
    "trace_id": "trace_..."
  }
}
```

## 5. 恢复与幂等

1. **Outbox**：`execution.requested` 与 `running` 状态同一事务提交。Relay 采用
   “短事务认领批次（`available_at` 租约）→ 事务外发布 → 独立短事务回写”，
   不在持锁事务里做网络调用；失败按指数退避重试，超过 `OUTBOX_MAX_RETRIES`
   标记 failed 并保留错误。发布成功但回写失败时最多重复投递，消费端按
   `event_id` 去重。
2. **Pro Checkpoint**：每个节点完成后写 `pro_checkpoints`（图状态 + state_version），
   Worker 重启后从最近 Checkpoint 继续；Task/SubTask 仍是查询事实源。
3. **节点幂等**：键为 `execution_id:node_id:invocation_seq`。已完成记录直接复用输出，
   不会重复调用 Agent；节点终态、`state_version`、Outbox 与幂等记录在**同一事务**提交。
4. **节点异常重投**：基础设施异常按 `dispatch_attempts` 重试，未超过
   `ORPHAN_REQUEUE_MAX_ATTEMPTS` 时在同一编排循环内重跑，超限才收敛为 failed。
5. **取消竞态**：节点执行完成写回前复查取消信号；任务已取消时不覆盖 cancelled
   终态，也不补发 completed 子任务事件。取消接口在事务提交后直接推送
   `cancelled` 任务/子任务事件（Pro 额外写入持久化取消命令），前端无需等轮询。
   进程关闭导致的协程取消不会把任务直接判 failed，保留 running 交由心跳看门狗
   按重投上限恢复。
6. **Flash 恢复**：看门狗检测执行心跳消失后，原子 `running → pending` 并重投，
   未完成子任务重置 pending、已完成/已取消保留。
7. **Flash state_version**：事件缺省版本由 Redis `INCR iacp:statever:{task_id}`
   生成（TTL 7 天），Redis 不可用回退 0，前端仍可按版本丢弃旧消息。
8. **保留期清理**：`idempotency_records` 按 `expires_at`、`outbox_events` 按
   已发布/失败状态、`pro_checkpoints` 按更新时间周期清理，与 messages 清理共用
   维护循环，并用 Redis leader 锁保证多副本只有一个进程执行。

## 6. 扩展隔离

| 扩展 | 开关 | 未满足条件时 |
|---|---|---|
| LangGraph | `PRO_LANGGRAPH_ENABLED=true`（默认开） | 使用确定性循环，语义一致 |
| LangChain | `PRO_LANGCHAIN_ENABLED=true`（默认开） + `langchain-openai` | `chat_completion_with_config(profile="pro")` 回落原版 OpenAI/Anthropic 封装 |
| Kafka | `EVENT_BUS=kafka` + `aiokafka` | 回退 Redis Streams（本地演示） |
| Neo4j | `NEO4J_ENABLED=true` + `neo4j` 驱动 | 同步 skipped，查询返回空结果 |
| AutoGen | `PRO_AUTOGEN_ENABLED=true` + `autogen-agentchat` | 使用内置规划/审查有限轮 |
| CrewAI | `PRO_CREWAI_ENABLED=true` + `crewai` | 使用内置四阶段文档流水线 |
| 规划审查节点 | `PRO_PLAN_REVIEW_ENABLED=true` | build_or_load_plan 只加载既有拆解 |
| 修复回路 | `PRO_REPAIR_MAX_ROUNDS`（默认 2） | 达上限后保持失败终态 |

Pro 知识链路（LLMWiki / Ontology / Pro 图内模型调用 / Pro 演示接口）统一走
`app/pro/llm_adapter.py`：`api_format=openai_chat` 且 LangChain 可用时经
`ChatOpenAI`，否则回落原版封装；`backend` 字段如实记录
`langchain-chatopenai` / `builtin-openai-sdk` / `builtin-anthropic-sdk`。
Flash 侧调用保持原版路径，行为不变。

Neo4j 扩展查询（方案 7.7 查询 2/3 与 11.5 全量重建）经知识 API 暴露：

- `GET /api/v1/knowledge/graph/related?concept_a=&concept_b=` 两概念关联路径；
- `GET /api/v1/knowledge/graph/projects/{project_id}` 项目涉及概念及知识来源；
- `POST /api/v1/knowledge/graph/rebuild`（管理员）从 PostgreSQL Ontology 主数据
  全量重建 Concept/KnowledgeArticle/Evidence 节点与知识边；SubTask/Project 边由
  `ontology.changed` 事件回放补齐。

扩展失败只记录日志，不改变 Task/SubTask/Checkpoint；图服务可由事件全量重建。

**能力标签必须诚实**：`backend` / `pipeline` 字段固定为**实际执行**的后端——
只有 `PRO_AUTOGEN_ENABLED=true`、依赖已安装且提供了模型配置时，`plan_with_review`
才真正运行 AutoGen AgentChat 群聊并返回 `backend=autogen-agentchat`；真实后端
异常/超时（`PRO_EXTENSION_TIMEOUT_SECONDS`）会降级回内置流程并在 `degraded`
字段记录原因。`generate_document` 同理（`pipeline=crewai` / `builtin-flow`）。
`review_failure`（6.3 审查诊断节点）按同样规则返回 `backend=autogen-agentchat`
或 `builtin-review`。不能因为安装了依赖就在响应/文档里声称已使用框架。

### 6.1 Pro 图节点链与修复回路（实施方案 6.2 / 6.3）

Pro 主执行图按实施方案 6.2 定义八节点链，LangGraph 把每个阶段注册为真实图
节点；未安装 langgraph 时确定性循环按相同顺序调用同一组阶段函数，语义一致：

```text
load_task → prepare_context → build_or_load_plan → invoke_agent
  → validate_output → persist_artifacts → commit_state_and_outbox → next_ready_node
```

- `build_or_load_plan`：加载创建时生成的子任务拆解；`PRO_PLAN_REVIEW_ENABLED=true`
  时经规划/审查节点（AutoGen 或内置讨论）做一轮方案确认，结果写入图状态
  `node_results.__plan_review__`，失败/超时降级不阻断执行。
- 修复回路（6.3）：`invoke_agent` 之后 code 节点验证失败时，`validate_output`
  调用审查节点生成结构化诊断 → 注入 `_repair_hint` → 以新的 `invocation_seq`
  重新调度同一节点（幂等键随之变化，不会复用失败产物）。修复轮数受
  `PRO_REPAIR_MAX_ROUNDS` 限制，轮次与诊断记录进入图状态（`repair_count` /
  `diagnostics`）。
- `persist_artifacts` 与 `commit_state_and_outbox`：幂等记录与（state_version +
  Outbox + Checkpoint）分别原子提交；崩溃在两段之间时由 `prepare_context`
  的幂等复用路径补齐状态，重放不产生重复副作用。

### 6.2 对照实验（7.8 / 7.9 验收）

```bash
cd backend
# 真实模型模式：需要 DB 可用、模型凭据已配置；
# 启用真实框架时设置 PRO_AUTOGEN_ENABLED=true / PRO_CREWAI_ENABLED=true 并安装
# requirements-pro.txt（否则自动走内置实现，backend 标签如实记录）
python ../scripts/run_experiments.py --kind all --out ../experiments/results
```

- 任务集：`app/pro/experiment_datasets.json`（`exp-ds-v1`），规划任务含多轮
  分歧提示，文档任务带必需章节；
- 指标：统一审查者接受率、扩展首轮通过率（规划）；确定性结构校验通过率
  （文档）；成本以模型调用次数/字符量代理；
- 原始记录：逐任务 JSON（含 transcript、阶段输出、失败样例）+ `summary.json`
  写入 `experiments/results/`（已 gitignore，本地保存）；
- 验收结论（通过率不低于基线、单位成功任务成本不高于基线）须在真实模型
  运行后依据记录填写，单元测试只验证机制不证明效果。

## 7. 验收命令

```bash
# 1) 迁移与单元测试
cd backend
python -m alembic upgrade head
python -m pytest tests -q

# 2) 双档路由与恢复专题
python -m pytest tests/test_dual_profile.py -q

# 3) 本地全链路（Compose，Kafka + Neo4j + 独立 Worker）
cd ..
docker compose up --build -d
python backend/scripts/live_fullchain_check.py   # LIVE_INPUT 指定需求

# 4) 事件观测
docker compose logs -f outbox-relay pro-worker notification-worker
```

## 8. 已知边界（不含糊）

- **默认 CI 不连接外部 Kafka/Neo4j**：使用 Redis Streams 回退与扩展隔离测试保证回归；
  Compose 才启用真实 Kafka/Neo4j。
- **AutoGen / CrewAI**：真实后端已接入——AutoGen AgentChat 群聊位于 Pro 图的
  规划/审查节点与修复诊断节点（开关 + 依赖 + 模型配置三重门控），CrewAI 流水线
  位于 Doc Agent（仅 Pro 档 doc 任务）；未满足条件时自动走内置确定性实现并如实
  标注。真实模型效果需配置凭据并完成对照实验（见 6.2）后人工验收，不能由
  单元测试证明。
- **Neo4j 是只读投影**：不是任务事实源，允许延迟与重建；不做写回。概念节点以
  `(concept_id, owner_id)` 为键，多用户不会共享同一节点导致证据串读。
- **Kafka 单节点**：Compose/K8s 示例仅用于演示；生产需多副本或托管 Kafka。
  单分区下同一任务的并行度受分区数限制。
- **Pro 单任务串行**：一个 Pro 图在同一任务内按依赖顺序推进节点，不追求单任务内
  并行；并行度来自多任务并发。
- **Compose `deploy.replicas`**：普通 `docker compose` 不应用该字段，需要多副本时
  用 `docker compose up --scale flash-worker=N`；K8s 的 `replicas` 正常生效。
- **K8s 上传卷**：`iacp-uploads` 声明 `ReadWriteMany`，集群必须提供 RWX StorageClass
  （NFS/CephFS/云文件存储）；只有 RWO 时需要改用对象存储或单副本部署。
- **Agent 服务部署形态**：本地 Compose 与阿里云生产复用 `iacp-backend` 镜像 +
  只读挂载 Agent 代码（`entrypoint` 覆盖为 `python launch_agents.py`，不做迁移、
  不起 API）；Kubernetes 使用 `iacp-agents` 镜像（`agents/Dockerfile`，依赖版本与
  `requirements.lock` 对齐）。WebSocket 在 K8s 由独立 `iacp-websocket` 工作负载
  承载（同 backend 镜像，`SKIP_MIGRATIONS=1`），Ingress 把 `/api/v1/ws` 路由到它。
