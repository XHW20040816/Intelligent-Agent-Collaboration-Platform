# IACP 架构实现分析

- **分析对象**：`D:/idea项目/毕设(最终版）`（IACP — 多智能体协同编程系统）
- **分析日期**：2026-12-03
- **分析角度**：角度一 · 代码是怎么组织的、为什么这么组织、数据怎么流
- **证据口径**：所有结论均带 `文件路径:行号`，实测于当前工作树；"推断"单独标注；README 自述数字标注为"文档写明"

## 结论先行

IACP 是一个 **FastAPI 单体后端 + 5 个独立 Agent 微服务 + 双前端** 的分层系统。后端以 `app/api`（路由）→ `app/services`（用例/事务）→ `app/core`（领域算法与守护）→ `app/models`+`app/schemas`（数据/契约）四层组织，主链路是"自然语言意图 → 意图解析五元组 + 项目文件规划 → DAG 编排 → 拓扑分层并发执行 → Agent/IoA 协议调用 → 结果校验 + 沙箱验证 → 落库 + 知识沉淀"。架构的核心竞争力在于**多层守护且不谎报通过**；主要代价是**core 层存在对 api 层的反向依赖**，以及**执行引擎巨型化**（单文件 2516 行）。

---

## 一、仓库总览

| 维度 | 实测值 | 证据 |
| --- | --- | --- |
| 项目身份 | IACP 多智能体协同编程平台 | `README.md:1-4` |
| 后端 Python 文件 | app 116 个（其中 core 41 个） | `find iacp/backend/app -name '*.py'` 计数 |
| 后端测试 | 66 个 `test_*.py` | `find iacp/backend/tests -name 'test_*.py'` 计数 |
| 前端 TS/TSX | 42 个（主前端 src） | `find iacp/frontend/src -name '*.ts*'` 计数 |
| Agent 微服务 | 5 个（code/test/review/doc/plan） | `README.md:111-115`，`iacp/agents/` 目录 |
| Git 提交 | 36 次，2026-11-27 ~ 12-03 | `git log --oneline --all \| wc -l` |
| 核心大文件 | execution_engine 2516 行、sandbox 1362 行 | `wc -l` |

技术栈（文档写明，`README.md:42-58`）：FastAPI + Uvicorn / React18+Vite+TS / SQLAlchemy(async)+PostgreSQL+SQLite+Alembic / Redis / ChromaDB+sentence-transformers+faiss-cpu / OpenAI 兼容+Anthropic 双 API / JWT+bcrypt / loguru / pytest+Vitest+Playwright。

---

## 二、分层结构与各层职责

```text
┌─────────────────────────────────────────────────────────────┐
│ 路由层 app/api/v1  — HTTP 路由 / 鉴权 / 响应组装             │
│   intents.py tasks.py executions.py projects.py agents.py … │
├─────────────────────────────────────────────────────────────┤
│ 用例层 app/services — 业务用例 / 事务边界 / 外部集成         │
│   intent_service task_service agent_service storage         │
│   audit_chain device_risk email_notifier maintenance …      │
├─────────────────────────────────────────────────────────────┤
│ 核心层 app/core — 领域算法与守护（41 个文件）                │
│   intent_parser task_orchestrator execution_engine          │
│   self_healing sandbox validator concurrency rag/llm_wiki   │
│   ioa_protocol knowledge_base agent_race/scheduler …        │
├─────────────────────────────────────────────────────────────┤
│ 数据层 app/models（SQLAlchemy）+ app/schemas（Pydantic）     │
│   base.py intent.py task.py project.py agent.py …           │
└─────────────────────────────────────────────────────────────┘
```

### 各层职责表（逐文件归类，实测）

| 层 | 代表文件 | 职责 | 关键点（证据） |
| --- | --- | --- | --- |
| 路由 | `app/api/v1/intents.py:22-30` | `APIRouter(prefix="/intents")` + `submit_intent` | `Depends(get_db)` + `require_user`（:29） |
| 路由 | `app/api/v1/tasks.py:20-30` | 任务创建转发 | 调 `task_service.create_task_from_intent` |
| 路由 | `app/api/v1/executions.py:29,71-123` | 执行启停/续跑/取消 | 原子认领 `:94-99` |
| 用例 | `app/services/intent_service.py:14-70` | 意图落库 + 调 core 解析 | 落 `Intent(status=parsing)` `:36-45` → `parse_intent` `:48` → 写回 `:62-69` |
| 用例 | `app/services/task_service.py:16-101` | 从意图建任务/DAG/子任务 | `build_dag :54`、`validate_dag :57`、`_match_best_agent :134-190` |
| 用例 | `app/services/agent_service.py:21-65` | Agent 注册/发现/状态 | 语义发现索引重建 |
| 核心 | `app/core/intent_parser.py:135-218` | 意图解析五元组 + 项目文件规划 | `parse_intent` |
| 核心 | `app/core/task_orchestrator.py:4-74` | DAG 构造/校验/拓扑分层 | `build_dag/validate_dag/_has_cycle/topological_levels` |
| 核心 | `app/core/execution_engine.py:415-643,1711-2227` | 执行引擎（锁/心跳/调度/自愈/落库） | 全链路中枢，2516 行 |
| 核心 | `app/core/self_healing.py:585` | 断路器/故障转移/降级/重试 | 三态断路器 + 四级降级 |
| 核心 | `app/core/sandbox.py:1174-1362` | 四级验证 + 容器隔离 | `verify_project` |
| 核心 | `app/core/validator.py:79-180` | 结果结构/类型/内容三层校验 | `validate_execution_result` |
| 核心 | `app/core/concurrency.py:418` | 两级并发闸门 | `task_slot/subtask_slot/evidence_slot` |
| 核心 | `app/core/knowledge_base.py:53-119` | 三层知识库编排 | `query` 三层独立降级 |
| 数据 | `app/models/base.py:13-20` | SQLAlchemy 声明基类 + TimestampMixin | 统一 `id/created_at/updated_at` |
| 数据 | `app/models/project.py:6-23` | 项目模型 + status 状态机 | building/ready/broken 等 |
| 契约 | `app/schemas/task.py:7-67` | `DAGNode/DAGEdge/TaskDAG` | 拓扑结构契约 |

---

## 三、层间结合机制

### 3.1 全局装配：`app/main.py`

- `:393` 创建 `FastAPI` 实例；`:396-403` 挂 CORS 与 `BearerAuthMiddleware`；`:406-414` 安全响应头；`:416` `include_router(api_router, prefix="/api/v1")`；`:419-426` 全局异常处理。
- `:276-383` `lifespan`：启动做 schema 检查（`:61-120`）、多 worker Redis 注册（`:282-290`）、孤儿任务恢复（`:303-310`）、启动后台维护 loop（`:350-364`）、退出清理（`:374-383`）。

### 3.2 路由注册：`app/api/v1/router.py`

- `:3-21` 导入 17 个子路由模块；`:23` 创建 `APIRouter()`；`:31-48` 逐一 `include_router`。新增业务域只需"写一个路由文件 + 在此注册一行"。

### 3.3 依赖注入：`app/api/deps.py`

- `:34-37` 定义 `engine` / `async_session`；`:40-42` `get_db` yield session；`:81-137` 鉴权依赖。
- 路由统一用 `Depends(get_db)`（`intents.py:29`、`executions.py:72`），控制器不自建连接。
- **推断**：session 生命周期由 FastAPI 管控，便于测试替换与事务边界清晰。

### 3.4 声明与实现解耦

- 技能触发：`app/core/skill_loader.py:4-10` 用显式 `@技能名`（而非关键词猜测）；`:134-157 resolve_triggers` 返回 `(matched, unknown)`；`:163-180` 允许 DB config 覆盖默认映射。
- IoA 协议：`app/core/ioa_protocol.py:16-24` 定义 9 种 `Performative` 语用行为；`:27-44 create_envelope` 生成标准信封；`:47-59 validate_envelope` 用 Pydantic 校验。编排器与 Agent 之间以统一消息格式通信，双方可独立演进。

---

## 四、一次完整数据流（意图提交 → 代码落库）

```text
① POST /api/v1/intents  ── app/api/v1/intents.py:25-30（入参 schemas/intent.py:27-30）
② 幂等/额度校验          ── intents.py:36-53（幂等键 models/intent.py:17-24）
③ create_intent 落 parsing ── services/intent_service.py:36-45
④ parse_intent            ── core/intent_parser.py:135-218
     ├ 剥离技能触发词      :138   ├ 三层知识上下文 :148
     ├ 技能 system prompt :159   ├ LLM 调用 :181
     ├ JSON 提取/归一      :182-185（_extract_json :72-95 / _normalize_subtasks :98-132）
     └ 文件归属冲突/缺件检测 :187-198
⑤ 写回 parsed 状态        ── services/intent_service.py:62-69
⑥ POST /api/v1/tasks      ── api/v1/tasks.py:20-30
     └ create_task_from_intent ── services/task_service.py:54-99
          ├ build_dag :54   ├ validate_dag :57   └ 写 Task/SubTask :62-99
⑦ POST /executions/{id}/start ── api/v1/executions.py:71-123（原子认领 :94-99）
⑧ execute_task            ── core/execution_engine.py:415-643
     ├ Redis 执行锁 :441-449   ├ 心跳 :457   ├ topological_levels :471
     └ 层内 asyncio.gather :510-512（每子任务独立 session）
⑨ _execute_subtask        ── execution_engine.py:1711-2227
     ├ 上下文构建 :2233   ├ 技能注入 :1811   ├ IoA 信封 :1841
     ├ POST /task :1894   ├ 结果校验 :1900,2120-2129
     ├ 自愈 :2086-2099    └ LLM 兜底 :1924-1998
⑩ 结果落库                ── _flush_subtask_output :2161 / _persist_planned :1043-1166（写文件 :1093-1139）
⑪ 项目收敛                ── _finalize_project :1251-1324（沙箱验证 :1294）
⑫ 知识沉淀                ── 证据索引 :2165 → knowledge_base.ingest_evidence
```

**关键设计点（实测）**：

1. **原子认领**：`/executions/{id}/start` 用 `pending → running` 条件 UPDATE，只允许一个请求成功（`executions.py:94-99`）；执行引擎用 `task:exec:{task_id}` 分布式锁二次防重（`execution_engine.py:441-449`），TTL = `task_timeout + 300` 故意大于任务超时，避免长任务期间锁过期被误判孤儿。
2. **独立 session**：层内子任务并发时各自 session（`execution_engine.py:509-512` `_execute_subtask_isolated` 先拿槽 `:378` 再开 session `:382`），规避 `AsyncSession` 并发 `IllegalStateChange`。
3. **事务提前释放**：意图解析在调几十秒的 LLM 前显式 `db.commit()` 结束只读事务（`intent_parser.py:172-179`），注释说明"否则并发提交会占满 DB 池，连健康检查都拿不到连接"。

---

## 五、校验与守护体系（三层）

| 层 | 文件 | 守什么 | 证据 |
| --- | --- | --- | --- |
| 1 · 结果契约 | `app/core/validator.py:79-180` | 结构/类型/内容三层；`EXPECTED_SCHEMAS :9-35`、`MIN_CONTENT_LENGTH :29-35`、语法检查 `:122`；返回 `ValidationResult(passed/errors/warnings)` `:42-74` | 校验 Agent 输出是否可信 |
| 2 · 项目级规划 | `app/core/project_manifest.py:25-76,92-120,206-248` | `project_spec` 归一；文件归属冲突/无人负责检测；跨文件 import、入口点、语法检查 | 防"多 Agent 产物拼不成可运行项目" |
| 3 · 沙箱验证 | `app/core/sandbox.py:1174-1362,7-28` | 四级 compile/import/typecheck/run；资源限制；容器隔离；**如实记录未执行/降级项** `:1208-1222,1272-1285`；全阶段 ok 才 ok `:1350-1355` | 防"把 skipped 当通过"的假阳性 |

**补充守护**：并发闸门 `app/core/concurrency.py:95-168`（本地 Semaphore + `asyncio.shield` 防漏 release）、`:220-319`（Redis 租约闸门）、`:369-418`（三级 slot + snapshot 供 `/health`）；启动 schema fail-fast `app/main.py:61-120`；孤儿任务心跳判活 `app/main.py:148-188`。

---

## 六、分层依赖方向（实测存在越界）

**期望**：依赖单向流动（路由 → 用例 → 核心 → 数据）。**实测**：存在 core → api 的反向依赖：

| 越界 | 证据 | 说明 |
| --- | --- | --- |
| core → api.v1.roles | `app/core/role_sync.py:35-36`：`from app.api.deps import async_session` + `from app.api.v1.roles import load_roles`（函数体内延迟导入） | 最明确越界：核心层订阅角色变更时要调 API 层函数重载缓存 |
| core → api.deps | `app/core/execution_engine.py:284,339,373,423,1175,1209,2186`；`app/core/audit.py:95`；`app/core/auth_middleware.py:106` | session 工厂实际放在 API 层，core 不得不反向引用 |
| services → api.deps | `app/services/intent_service.py:75,96`；`agent_service.py:40`；`maintenance.py:55,118,268`；`email_notifier.py:140` | 用例层同样依赖 API 层的 session 工厂 |
| core → services | `execution_engine.py:56,408,2020`；`audit.py:68`；`permissions.py:103`；`self_healing.py:393` | core 与 services 双向交织 |

**未见**：models → api/core/services 的反向依赖（Grep 无匹配）；schemas → core 仅 `app/schemas/skill.py:6`、`agent.py:159` 引用 `time_utils`（工具函数，影响较小）。

**推断（非实测）**：session 工厂放在 API 层是历史选择，导致 core 层无法完全脱离 FastAPI 独立复用/测试。若要修正，应把 `async_session` 下沉到 `app/db.py` 或 `app/infra/`，再让 api/core/services 共同依赖它。

---

## 七、架构评估

### 优势（每条附证据）

1. **统一装配 + 依赖注入**：`app/main.py:393-416` 集中装配，`app/api/deps.py:34-42` 统一 session 工厂，路由统一 `Depends(get_db)`（`intents.py:29`）。推断：测试替换与事务边界清晰。
2. **多层守护且"不谎报通过"**：`validator.py:79-180`、`sandbox.py:1208-1222,1350-1355`、`execution_engine.py:2119-2129` 区分"未验证/降级/真通过"。推断：在 LLM 生成代码的场景下，这是防止"假阳性交付"的关键。
3. **并发与自愈恢复**：`concurrency.py:11-24` 两级闸门 + `execution_engine.py:378-382` 槽位 + `main.py:148-188` 孤儿任务心跳回收，支撑多 worker 场景。

### 代价（每条附证据）

1. **反向依赖**：`app/core/role_sync.py:35-36` 等（见第六节）。推断：core 层不可独立复用，分层不纯。
2. **执行引擎巨型化**：`app/core/execution_engine.py` 2516 行，`_execute_subtask :1711-2227` 单函数逾 500 行且嵌套多个闭包（`_release_busy_agent`、`_dispatch_to_agent`、`_llm_fallback`、`_on_self_healing_attempt`）；为跨进程一致性大量使用条件 UPDATE（`:1606-1659,1736-1743,2140-2144`）。推断：维护与测试成本高。
3. **请求内同步 LLM 延迟**：`app/api/v1/intents.py:33-35` 注明 120s×2 重试、前端 180s 超时，需 DB 幂等键兜底（`models/intent.py:17-24`、`intents.py:36-52`）。推断：链路延迟与状态补偿复杂度上升。

---

## 八、结论

IACP 的架构选择服务于一个清晰命题：**让不可靠的 LLM 输出，通过分层守护变成可信的软件工程产物**。分层、DAG 编排、IoA 协议、三层知识库都是这一命题的直接结果。当前最值得关注的技术债是 **core → api 反向依赖** 与 **执行引擎巨型化**——二者都不影响功能正确性，但会持续抬高维护成本。演化视角见《IACP基础层与领域模型演化分析》，设计动机深挖见《IACP第一性原理与设计巧思分析》。
