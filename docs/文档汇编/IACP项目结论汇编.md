# IACP 项目结论汇编

> 项目：Intelligent Agent Collaboration Platform（多智能体协作平台）
> 代码基线：`main` 分支 `c69f183`（其后均为文档提交）
> 结论口径：2026-12-09
> 说明：本文由原 `docs/文档汇编/` 下 25 份方案、审计、验证与实验文档合并而成，只保留结论性内容；过程细节与逐条证据可通过 git 历史回溯。

---

## 1. 项目结论摘要

IACP 是一个以“意图可计算、执行可分层、协作可治理”为主线的多智能体协作平台。系统采用 FastAPI + React，PostgreSQL 为唯一业务事实源，Kafka / Redis Streams 承载事件，Kubernetes 交付，并以 Docker Compose 保留本地演示链路。

核心结论如下：

1. **首轮生成质量主要来自提示词，不是编排。** 30 题 × 3 次重复的扩样对照中，IACP 编排与同提示词单次调用均为 87/90 = 96.7%，配对均值差 0.000（95% CI [-0.067, +0.056]）；裸模型为 37/90 = 41.1%。因此不把“多智能体”包装成首轮写对率的来源。
2. **编排的可测增量在失败恢复与执行前拦截。** 9 个失败样本经审查—修复回路全部恢复（9/9）；项目级一致性缺陷注入 30 例，单次规划 19/30 → 审计—修复 30/30（McNemar p=0.00098）；自愈故障注入 200 次配对，88/200 → 191/200（p≈1.97e-31）。
3. **成本可分层。** 单位成功任务调用数：IACP 3.18，同提示词单次调用 2.07，裸模型 4.87。Flash/Pro 双执行面把“快思考/慢思考”固化为执行语义，而不是按模型名临时路由。
4. **协作主线是集中式合同网，不是自由群聊。** CfP → PROPOSE → ACCEPT/REJECT 的授标过程可审计、可复现；IoA 式自由协商仅作为 40 场景对照实验（`TEAM_EXPERIMENT_ENABLED=true`，seed 20261209）。
5. **工程结论可复核。** 后端 1865 passed / 0 skipped（行覆盖率 100%、分支 99%），独立部署包（`iacp/agents` + `backend/scripts`）281 项用例、覆盖率 97%，前端 418 项单测（行覆盖率 99.62%）与 26 条 E2E 通过；kind 三节点集群 15/15 运行态断言、20/20 编排检查、14/14 Pro 组件探针通过；10 个 Service 均为 ClusterIP、无 NodePort。

---

## 2. 系统架构与双执行面

### 2.1 总体结构

- **交互层**：React 18 + TypeScript + Vite + Ant Design 5，17 个页面，IDE 已并入 `/ide`；WebSocket 推送执行事件。
- **服务层**：FastAPI 后端 118 条路由（117 HTTP + 1 WebSocket），承载认证、意图解析、任务编排、Agent 注册与心跳、知识检索、项目产物与观测接口。
- **执行层**：Flash Worker 与 Pro Worker 分离部署；另有 Outbox Relay、通知、知识、图同步 Worker，共 6 类 Worker，均可水平扩展。
- **基础设施层**：PostgreSQL 唯一业务事实源（27 张业务表）、Redis（锁/心跳/限流/扇出）、Kafka（事件总线）、Neo4j（可重建图投影）、对象存储（项目产物）。

### 2.2 Flash / Pro 职责固定

| 维度 | IACP Flash | IACP Pro |
|---|---|---|
| 定位 | 低延迟、低成本、轻量执行 | 高可靠、高并发、复杂协作 |
| 编排 | 原版自研 DAG | LangGraph 八阶段图式编排 |
| 模型调用 | 原版 OpenAI SDK 封装 | LangChain 统一适配 |
| 恢复 | Task/SubTask + 心跳 | PostgreSQL Checkpoint + 状态对账 |
| 事件 | Redis Pub/Sub，经统一通知适配器 | Outbox + Kafka + Redis 扇出 |
| 知识 | RAG / LLMWiki / Ontology；Neo4j 可读 | 同左，并写入/查询 Neo4j 图投影 |
| 规划审查 | 原版单节点 | AutoGen 隔离子流程（开关就绪时） |
| 文档生成 | 原版 Doc Agent | CrewAI 多阶段流水线（开关就绪时） |

配套规则：

- 任务创建时写入 `runtime_profile`（默认 `flash`）与 `engine_version`，生命周期内不可变；换档必须新建 `task_id` 与 `execution_id`。
- 同一任务只能有一个编排者；Pro 内唯一编排者是 LangGraph，执行中不得把原版状态转换为 Checkpoint。
- 两档共享认证、RBAC、项目 ACL、IoA 协议、任务查询、项目文件锁与统一 WebSocket 消息格式。
- 统一标识：`task_id`、`execution_id`、`node_id`、`invocation_seq`、`event_id`、`state_version`、`trace_id`；Agent 幂等键为 `execution_id + node_id + invocation_seq`。

### 2.3 一致性与恢复

- 所有任务先写 PostgreSQL 业务台账，再允许执行器处理。
- Pro 业务状态与 Outbox 在同一事务提交；Relay 采用“短事务认领 → 事务外发布 → 短事务回写”的租约模式。
- Worker 崩溃后从最近 Checkpoint 续跑；重放命中幂等键，不重复产生副作用。
- 外部副作用不承诺绝对 exactly-once；通过幂等键、Outbox 与对账把重复概率压到可接受范围。

---

## 3. 意图五元组与可计算编排

意图形式化为五元组 `I = <G, C, R, P, A>`：目标、约束、资源、优先级、验收条件。它不是提示词抽象，而是有真实落点：

| 分量 | 落点 | 说明 |
|---|---|---|
| G 目标 | `target_description`、`requirements` | 任务目标与需求 |
| C 约束 | `constraints`、`semantic_context.constraints` | 显式约束与语义约束 |
| R 资源 | `subtasks[].agent_type`、`project_spec` | Agent 类型、语言/框架能力 |
| P 优先级 | `subtasks.priority`（1–5） | 真实表列，随 DAG 节点携带 |
| A 验收 | `subtasks.acceptance` | 非空列表，随执行请求注入提示词 |

进入执行前经过三类校验：

1. **结构校验**：字段完备性与类型合法；优先级收敛到 1–5；验收条件缺失时按 Agent 类型补默认值。
2. **项目级一致性校验**：重复文件归属、无人负责文件、入口点是否在文件树内、依赖是否指向存在节点、依赖图是否有环；确定性修复后仍有阻断项则拒绝创建任务。
3. **可执行性校验**：所需能力是否存在于 Agent 注册表，依赖能否构成 DAG。

落盘阶段若同一路径出现不同内容，系统拒绝覆盖并将项目判为 `broken`，不做“先写者为准 + 事后打标记”。

---

## 4. 任务分配与多智能体协作

- **默认主线：集中式合同网（Contract Net）。** 每个 DAG 节点发起能力征集（`CALL_FOR_PROPOSALS`），在线 Agent 依据类型/能力匹配、语义相关度、实时负载、历史成功率投标（`PROPOSE`），编排器择优授标（`ACCEPT_PROPOSAL`）并拒绝其余投标（`REJECT_PROPOSAL`）。
- 类型名做归一化（`code_agent` 与 `code` 视为同类型）；同类型不可用或明显更差时，明确声明能力的其它类型可跨类型中标；既无匹配也无能力依据的节点保持未绑定，执行期诚实回退直接 LLM 调用。
- 授标依据写入 `dag_definition.team`，组队信封以 `team-{task_id}` 写入 `messages` 表，可回放审计。
- **Agent 规模**：5 个基础 Agent（Code / Test / Review / Doc / Plan）+ 5 个实验变体；Agent 候选范围为本人 + 全局（`owner_id IS NULL`），执行期二次校验。
- **IoA 自由协商仅作对照实验**：`team_mode=im_group`，需 `TEAM_EXPERIMENT_ENABLED=true`，模式随任务固化；不作为默认路径。

对照实验结论（40 场景，seed 20261209，离线确定性仿真）：

| 指标 | 合同网 | IoA 自由协商 |
|---|---|---|
| 期望质量（匹配度 × 成功率） | 0.7624 | 0.7685（+0.0061，CI 含 0） |
| 每任务 LLM 调用数 | 0 | 18.65 |
| 每任务协议消息数 | 35.05 | 23.45 |
| 初始争议率 | — | 57.26% |
| 回退集中式授标率 | — | 13.36% |

结论：自由协商质量无显著优势，却多付约 18.65 次 LLM 调用/任务，且 57.26% 节点出现初始争议、13.36% 节点仍需回退合同网。因此合同网适配“默认生产、成本敏感、强审计”路径；IoA 仅适配“能力异构、负载动态、可承担协商成本”的局部场景。

---

## 5. 四层知识体系

知识按“检索—记忆—约束—关联”四层组织：

| 层 | 职责 | 实现 |
|---|---|---|
| RAG | 找依据 | ChromaDB + sentence-transformers，索引历史执行产物并做语义检索 |
| LLMWiki | 整理知识 | 用 LLM 把零散证据去重、合并、结构化 |
| Ontology | 对齐业务 | 维护业务概念、术语与层级关系（`ontology_concepts`） |
| Neo4j 图关联 | 连关系 | 把概念、文章、证据、任务与文件连成图，支持来源追溯与多跳影响分析 |

关键结论：

- Neo4j 是前三层事实知识的**可重建派生投影**，不是第二事实源；丢库可从事件日志重建，图能力关闭时健康检查降级为 info，不阻断主链路。
- 图同步 Worker 还消费 `task.status_changed`，把 Task → SubTask → Agent/File 投影为执行血缘，支持“文件被哪些任务改过”的影响面查询。
- 意图解析在 Ontology 之后增加图关联层；图查询失败静默降级，不影响解析主链路。
- 执行完成形成“产物入 RAG → LLMWiki 提炼 → Ontology 归类 → 图投影同步”的执行即学习闭环。

---

## 6. 安全与治理

- **认证与会话**：JWT（密钥环 + kid）+ bcrypt；刷新令牌与 Secure Cookie；WebSocket 通过 `Sec-WebSocket-Protocol` 传递令牌，不在 URL 暴露。
- **授权**：RBAC 权限点注册表 + 项目级 ACL（含临时授权过期、转交与可见列表）；Agent 归属作用域贯穿授标、协商、自愈与执行期二次校验。
- **数据保护**：Agent `api_key` 等敏感字段以 Fernet 对称加密存储；KMS 抽象（file/env 后端）已接入 JWT 密钥读写链路，未配置时保持原有优先级。
- **接入防护**：登录限流、CORS 白名单、安全响应头、Origin 校验、请求体大小限制；上传支持分片/断点续传、ZIP 嵌套与可执行魔数检测、回收站语义。
- **账号安全**：TOTP + 恢复码（单次消费、再生成作废）、设备信誉与分级挑战、密码生命周期。
- **审计**：审计哈希链（sha256 + prev_hash + 锚点），篡改可检测；项目与知识条目字段级变更强制落链。
- **依赖安全**：生产锁文件带 sha256，Docker/CI 使用 `--require-hashes` 安装；PyJWT 2.15、cryptography 50、Starlette 1.10 等 CVE 已完成升级回归。
- **发布前检查**：生产模板默认 `ENVIRONMENT=production`、`COOKIE_SECURE=true`、`DOCS_ENABLED=false`；预检脚本检查占位符、TLS 证书与私有仓库配置。

边界：已完成源码审查与隔离环境动态验证；真实生产网络渗透测试待在真实集群补做。

---

## 7. 工程质量与测试证据

| 项目 | 结论 |
|---|---|
| 后端测试 | 115 个 `test_*.py`，**1865 passed / 0 skipped**，行覆盖率 **100%**（16145 statements / 0 missing）、分支覆盖率 **99%**（4940 branches / 195 半分支） |
| 独立包测试 | `iacp/agents`（10 入口 + shared 服务端/引导，1829 行）与 `backend/scripts`（17 个运维脚本）单列一套：`tests_ops` **281 passed / 0 skipped**，覆盖率 **97%**（行 98.6%，1733 statements / 25 missing / 568 branches），CI 门禁 ≥95% |
| 前端单测 | Vitest 33 个测试文件、**418 项用例**全部通过；覆盖率 statements 99.62% / branches 96.94% / functions 98.98% / lines 99.62% |
| 端到端 | Playwright 8 个 spec、**26 条用例**通过；另 1 条 `LIVE_MODEL=1` 真实模型用例默认跳过 |
| 后端静态检查 | Ruff 0.8.4，`app scripts tests tests_ops` 全绿；bandit 1.8.6 中高危 **0 条** |
| 变异测试 | `build_changes` **27/27 killed = 100%**，无幸存/超时/可疑变异体 |
| 覆盖率门禁 | 后端 CI `pytest --cov-branch --cov-fail-under=98`（实测 99%）；独立包 CI `pytest tests_ops --cov=../agents --cov=scripts --cov-fail-under=95`（实测 97%）；前端阈值 statements/lines 97%、branches 95%、functions 97% |
| CI | 5 个 job：backend / frontend / deploy-config / k8s-cluster / e2e；backend 依次跑 app 门禁与独立包门禁，并额外跑迁移 `upgrade → downgrade base → upgrade` 往返校验 |

补充说明：

- 后端 app 套件当前 **0 skipped**（历史遗留的条件跳过已改为显式失败或自建任务）。独立包套件里唯一可能跳过的是 `aiosmtpd` 本机调试服务器用例——该依赖只服务本机邮件联调、未列入 `requirements.lock`，其余邮件链路用例均走打桩并在 CI 执行。
- 历史口径 722 passed / 63.01% 为 2026-12-07 快照，仅用于回溯，不作为当前结论。

---

## 8. 部署与运行验证

### 8.1 本地与生产

- **Docker Compose**：本地演示链路，复用生产镜像与配置契约。
- **Kubernetes**：生产工作负载，包含迁移 Job、PVC、探针、HPA 与 NetworkPolicy；API、Flash/Pro Worker、6 类 Worker、前端独立运行。
- 生产模式下 Web 进程不承载长任务；Worker 心跳文件同时记录时间戳与订阅状态（`consumers=alive/total`），可识别“进程活着但没在消费”的假活。

### 8.2 真集群证据

在 kind 三节点真实集群上：

- 15/15 项运行态断言通过；
- 20/20 项编排端到端检查通过；
- 14/14 项 Pro 组件探针通过；
- 10 个 Deployment / 10 个 Service 全部为 ClusterIP，无 NodePort；6 条 NetworkPolicy 生效；
- 覆盖 HPA 扩容、Kafka 积压与重平衡、发布失败回滚、节点级调度契约。

### 8.3 可观测性

- `/health/live` 返回基于 `POD_NAME` 的实例标识，便于把错误日志定位到具体 Pod。
- 健康检查区分 `verified / degraded / skipped` 三态，未做检查不冒充通过。
- 吞异常统一经 `log_swallowed` 记录，并在 `/ops/metrics` 的 `swallowed_exceptions` 暴露计数。
- 执行引擎收紧产物解析：Agent 声称返回 JSON 契约却解析失败时直接判失败，不把半截 JSON 当代码写盘。

边界：阿里云 `terraform apply` 未实际执行，相关章节只描述目标配置与自检项，不作完成性陈述。

---

## 9. 实验与量化结论

### 9.1 规划质量（30 题 × 3 次重复）

| 方案 | 通过率 | 95% CI |
|---|---|---|
| IACP 编排 | 87/90 = 96.7% | [91.1%, 100%] |
| 同提示词单次调用 | 87/90 = 96.7% | [93.3%, 100%] |
| 裸模型 | 37/90 = 41.1% | [28.9%, 53.3%] |

- 配对均值差（编排 − 同提示词单次调用）= 0.000 [-0.067, +0.056]，说明首轮通过率主要来自质量维度提示词。
- 早期 10 题单次结果（10/10 vs 1/10）因区间过宽、对题目构成敏感，不再对外引用。

### 9.2 机制级基准

| 机制 | 对照 | 结果 |
|---|---|---|
| 审查—修复回路 | 9 个失败样本 | 9/9 恢复（v4 记录恢复 8 个，v5 全文复核补齐第 9 个；单次运行，不外推） |
| 项目级一致性审计—修复 | 缺陷注入 30 例 | 19/30 → 30/30，McNemar p=0.00098 |
| 自愈故障注入 | 200 次配对 | 88/200 → 191/200，p≈1.97e-31 |

两项均为机制级证据，不外推到真实任务生成质量。

### 9.3 成本

单位成功任务调用数：IACP 3.18，同提示词单次调用 2.07，裸模型 4.87。双执行面的价值是把简单任务留在 Flash 低成本路径，把复杂任务交给 Pro 的可恢复深执行。

---

## 10. 明确边界与非目标

1. 不将所有业务数据迁移到图数据库；Neo4j 仅为可重建只读投影。
2. 不将浏览器直接接入 Kafka；不将高频 token 流默认写入 Kafka。
3. 不让 LLM 或工具直接控制任务状态与项目权限。
4. 不默认执行生成代码；生成代码先经沙箱与项目验证。
5. 不承诺分布式外部副作用的绝对 exactly-once。
6. 不允许 Flash 与 Pro 同时控制同一任务，也不允许执行中原地换档。
7. AutoGen / CrewAI 已实现但受依赖与开关控制；未就绪时回退内置实现并标注 `builtin-*`，不把“安装框架”表述为“使用框架”。
8. 真实模型 E2E 用例默认跳过，需显式 `LIVE_MODEL=1`。
9. 阿里云实际部署、生产网络渗透测试未执行，属于后续工作。

---

## 11. 关键数字速查

| 指标 | 数值 |
|---|---|
| 后端路由 | 118（117 HTTP + 1 WebSocket） |
| 业务表 | 27 张 |
| 后端 Python 文件 | 159 个（`app/`） |
| 执行引擎规模 | 2081 行（非空行；含空行 2298 行） |
| Alembic head | `d2e3f4a5b6c7` |
| 前端页面 | 17 个 |
| 基础 Agent / 实验变体 | 5 / 5 |
| Worker 类型 | 6 类 |
| K8s Deployment / Service | 10 / 10（Service 全 ClusterIP） |
| NetworkPolicy | 6 条 |
| 后端测试 | 1865 passed / 0 skipped，行覆盖率 100%（分支 99%） |
| 独立包测试 | 281 passed / 0 skipped，覆盖率 97%（agents + scripts，独立口径） |
| 前端单测 / E2E | 418 / 26（另 1 条真实模型默认跳过） |
| 变异测试 | 27/27 killed |
| CI job | 5 个 |
| Git 提交 | 100+ 次（2026-12-09 实测 106 次） |
| 首屏下载量 | 1.60 MB |
