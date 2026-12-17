# IACP — 多智能体协同编程系统

> Intelligent Agent Collaboration Platform
> 把自然语言需求拆成可编排、可拦截、可恢复、可审计的多智能体执行闭环：需求 → 意图解析 → DAG 任务编排 → 多智能体协同执行 → 沙箱验证 → 自愈容错 → 知识沉淀，最终产出代码、测试、审查报告与文档。

> 本文只描述系统本身（功能、架构、运行与部署），不含评估与实验内容。

---

## 一、项目简介

IACP 是一个面向"整项目生成"的多智能体协作平台。用户用自然语言描述需求，平台先把它解析成结构化意图，再拆成带依赖关系的任务图，按任务类型与能力把子任务派给不同角色的 Agent 执行；每个 Agent 的产物都会经过沙箱验证（编译、导入检查、项目自带测试、可选启动验证），失败项进入修复回路；全过程的状态、消息、产物与调用成本落库，可在前端实时查看，也可在崩溃后按已完成节点续跑。

系统由三部分组成：

- **后端（FastAPI）**：意图解析、任务编排、执行引擎、IoA 通信、自愈容错、四层知识体系、多租户与运维面。
- **智能体（独立 HTTP 服务）**：代码、测试、审查、文档、规划五类内置 Agent，各自绑定模型，可水平扩展、可替换、可由用户自建。
- **前端（React）**：需求输入、DAG 可视化、执行时间线、项目 IDE、技能库、知识库、Agent 管理与运维面板。

---

## 二、功能特性

| 能力 | 说明 |
|---|---|
| **自然语言需求理解** | 解析为目标 / 约束 / 资源 / 优先级 / 验证条件五元组，附领域、术语、非功能约束与置信度 |
| **DAG 任务编排** | 子任务建有向无环图，做依赖合法性与环检测后按拓扑序调度；项目级 `project_spec` 先规划文件树与节点归属，避免多 Agent 产物拼接失败 |
| **集中式合同网派单** | `CALL_FOR_PROPOSALS` 招标，按类型 / 能力 / 语义相似度 / 负载 / 成功率授标，允许跨类型中标；`im_group` 群聊式自主成团仅作对照模式，需显式开启 |
| **多智能体协同** | 五个内置角色（代码 / 测试 / 审查 / 文档 / 规划）各为独立服务；同一角色可注册多个专属实现（如 Python 脚本向、TypeScript 向、pytest 向、安全审查向），按能力与负载分流 |
| **用户自建 Agent** | 可保存私有 Agent（模型 / API Key / Base URL，按属主隔离），并由平台拉起独立进程托管，支持启动、停止、状态查询 |
| **沙箱验证** | 生成项目做编译、import 检查、项目自带测试（pytest / npm test）与可选启动验证；宿主路径把依赖装进项目内临时目录（仅 wheel），容器路径在镜像阶段安装；支持 Docker 网络与文件系统隔离 |
| **修复回路** | 验证失败项带证据回流给对应 Agent 修订，按轮次收敛；超限或不可恢复项如实标记 `degraded`，不伪装成功 |
| **自愈与容错** | Redis 断路器（CLOSED → OPEN → HALF_OPEN）、同类型 Agent 故障转移、降级链（full_cycle → code_agent → LLM 纯文本兜底）、自适应重试 |
| **持久化队列与崩溃续跑** | DB 行即队列，任务与子任务同事务落库；进程崩溃后看门狗按执行心跳判定孤儿并重投，已完成节点保留，等价续跑 |
| **双执行面** | 任务创建时固定 `runtime_profile` 与 `engine_version`：Flash 走自研 DAG（低延迟低成本），Pro 走 LangGraph + PostgreSQL Checkpoint（可恢复、可回溯） |
| **事件与幂等** | Pro 面命令先写 `outbox_events` 与业务状态同事务提交，Relay 发布到 Kafka（本地可退 Redis Streams）；节点按 `execution_id + node_id + invocation_seq` 幂等 |
| **四层知识体系** | RAG（向量 + CJK bigram BM25 混合检索）/ LLMWiki（结构化条目）/ Ontology（概念层级）/ Neo4j（图关联投影），条目支持 private / project / team / public 四级可见性与污染检测 |
| **多模型接入** | 支持 OpenAI 兼容与 Anthropic Messages 两种协议，任意模型可注册为任意角色；密钥 Fernet 加密入库，模型配置以前端写库为准、环境变量兜底 |
| **成本与配额** | 经平台代理的调用统一记 `llm_usage_records`，按厂商 usage 标 `source=provider`、缺失按字符估算标 `estimate`；组织级四类硬配额（模型预算 / 存储 / 成员 / 在途任务）在代理、上传、建任务与执行引擎四处生效 |
| **运维可观测** | 分档成功率、Outbox 延迟、图同步滞后、被吞异常计数、窗口用量与预算水位、告警规则与事件；Neo4j 为可重建派生投影，支持手动重建 |
| **前端工作台** | 需求输入、任务与执行时间线、DAG 可视化、项目文件树与 Monaco 编辑（`/ide`）、技能库、知识库、Agent 管理、权限与用户管理、运维面板，中英双语、移动端适配 |
| **安全** | JWT（access / refresh，浏览器走 HttpOnly Cookie）+ RBAC 权限点 + TOTP MFA + 审计日志 + 字段级加密 + 上传校验（sha256 / 病毒扫描）+ 提交期密钥扫描 |

---

## 三、整体架构

```
                       ┌──────────────────────────────────────────────────────────┐
    自然语言需求  ──▶   │                IACP Backend (FastAPI)                    │
                       │                                                          │
                       │   IntentParser ──▶ TaskOrchestrator(DAG) ──▶ 执行引擎      │
                       │        │                    │                    │         │
                       │   四层知识体系         自愈/容错            IoA 协议       │
                       │  RAG/LLMWiki/        断路器/故障转移      REQUEST/INFORM  │
                       │  Ontology/Neo4j      降级/重试            /QUERY/REJECT  │
                       └───────────────┬──────────────────────────┬────────────────┘
                                       │  IoA Envelope (HTTP)     │
                  ┌──────────┬─────────┼──────────┬───────────────┼─────────┐
                  ▼          ▼         ▼          ▼               ▼         ▼
              PlanAgent  CodeAgent TestAgent ReviewAgent     DocAgent  用户自建
              (8005)     (8001)    (8002)    (8003)         (8004)    Agent
                  └──────────┴─────────┴──────────┴───────────────┴─────────┘
                                       各自调用绑定的 LLM
```

**请求生命周期**：创建任务 → 解析意图 → 生成 `project_spec` 与子任务 DAG → 合同网派单 → Agent 逐节点执行（产物落项目工作区）→ 沙箱验证 → 失败项修复 → 汇总可达节点 → 输出代码 / 测试 / 审查 / 文档 → 过程与成本入库 → 前端实时推送与历史回放。

### 核心机制

| 机制 | 实现要点 |
|---|---|
| **意图五元组** | 自然语言 → 目标 / 约束 / 资源 / 优先级 / 验证条件结构化 JSON，附领域、术语、非功能约束与置信度 |
| **DAG 编排** | 依赖合法性校验与环检测后按拓扑序调度；`project_spec` 先定文件树与节点归属 |
| **IoA 通信** | 统一信封（`REQUEST / INFORM / QUERY / REJECT` 等语用行为），跨进程走 HTTP；任务分配以集中式合同网为主线，`im_group` 仅作对照 |
| **沙箱验证** | 编译 / import 检查 / 项目自带测试 / 可选启动；`SANDBOX_DOCKER_ISOLATION=on` 才具备网络与文件系统隔离，`auto` 在无 Docker 时退回宿主（仅 OS 级资源限制）；`ENVIRONMENT=production` 时启动期 fail-fast 校验 |
| **自愈与容错** | Redis 断路器、同类型故障转移、降级链、自适应重试；超限失败项标记 `degraded` |
| **持久化队列** | 任务与子任务同事务落库，看门狗按心跳判孤儿并重投，已完成节点保留 |
| **弹性扩缩容** | 按队列深度扩缩；缩容判据为"无在跑子任务 + 最近任务结束超阈值"；只动托管实例，静态拓扑与管理员手动 `paused` 不被覆盖 |
| **双执行面** | 任务创建时固定执行面，一个任务只由一个编排器控制；缺 Pro 依赖时启动期拒绝，不做"装不上就换实现" |
| **事件与幂等** | Outbox + Relay 至少一次投递，Kafka / Redis Streams 可切换；节点级幂等键防重放 |
| **图投影对账** | Neo4j 为可重建派生投影：outbox 优先、业务表兜底只补缺失，定期对账，运维可重建 |
| **组织与配额** | 组织、配额与 `users.org_id`，四类硬配额接入代理（402）、上传（413）、建任务（429）与执行引擎 |
| **成本计量** | 统一用量记录与价格表，租户月度硬上限超额拒绝；当月累计优先走 Redis，不可用回落数据库聚合 |
| **告警通道** | 规则存"指标路径 + 比较符 + 阈值 + 级别 + 通道 + 冷却"，改阈值不发版；评估为纯函数可回放，派发做冷却闸门并记录实际成功通道数 |
| **统计读路径** | 只读库连接 + 按时间桶缓存聚合，跨桶自然失效，缓存故障回源 |
| **四层知识** | 向量 + BM25 混合召回，条目四级可见性与污染检测（重复指纹、空壳、可疑指令、疑似密钥） |
| **多模型** | 两种协议适配器，任意模型可绑定任意角色；质量由验收契约与结果校验链路兜底 |
| **用户自建 Agent** | 私有 Agent 落库并按属主隔离，运行期以独立进程托管，Redis 注册表预留实例名、pub/sub 路由停止命令，多 worker 下任意 worker 调用均生效 |

---

## 四、技术栈

| 层 | 技术 |
|---|---|
| Web 框架 | FastAPI + Uvicorn（生产多 worker，API 层只做路由） |
| 前端 | React 18 + Vite + TypeScript + Ant Design + React Flow（DAG 可视化）+ Monaco Editor |
| ORM / 数据库 | SQLAlchemy (async) + PostgreSQL 16（默认，Alembic 完整迁移）；SQLite 仅用于轻量单测 |
| 缓存 / 状态 | Redis 7（断路器、任务取消、心跳、运行时注册表、统计缓存） |
| 事件总线 | Kafka（生产）/ Redis Streams（本地回退），Outbox + Relay 保证至少一次 |
| 向量 / 图 | ChromaDB + sentence-transformers + faiss-cpu（语义发现）；Neo4j（可重建图投影） |
| LLM 接入 | OpenAI SDK / Anthropic Messages，多模型可配置，密钥 Fernet 加密入库 |
| 认证 | JWT（access / refresh，HttpOnly Cookie）+ bcrypt + 字段加密 + TOTP MFA |
| 多租户 | 组织 + `users.org_id`，四类硬配额 |
| 日志 | loguru，10 MB 轮转、保留 7 天 |
| 测试 | 后端 pytest + pytest-asyncio；前端 Vitest + Testing Library；端到端 Playwright |
| 存储 | 本地磁盘 / 阿里云 OSS（预签名下载）/ NAS 挂载 |
| 部署 | Docker Compose、Nginx、Terraform（阿里云）、kustomize（Kubernetes） |
| 代码质量 | ruff + bandit；前端 ESLint + Prettier + `tsc -b`；pre-commit 钩子（密钥扫描 / ruff / 暂存区 eslint+prettier） |

---

## 五、目录结构

```text
毕设(最终版)/
├── iacp/
│   ├── backend/
│   │   ├── app/
│   │   │   ├── api/v1/            # REST + WebSocket 路由（auth/users/agents/intents/tasks/
│   │   │   │                      #   executions/skills/projects/knowledge/teams/organizations/ops/...）
│   │   │   ├── core/              # intent_parser、task_orchestrator、execution_engine（lifecycle/
│   │   │   │                      #   subtask/agent_stream/repair/failures/evidence）、ioa_protocol、
│   │   │   │                      #   self_healing、rag、llm_wiki、ontology、knowledge_base、
│   │   │   │                      #   agent_discovery、agent_scheduler、agent_race、sandbox/、skill_loader
│   │   │   ├── pro/               # Pro 执行面（LangGraph / Outbox / 幂等 / Checkpoint）
│   │   │   ├── workers/           # Flash / Pro / Relay / 通知 / 知识 / 图同步
│   │   │   └── models/ schemas/ services/ config.py main.py
│   │   ├── analysis/              # 日志与测试统计分析和可视化（output/ 为产物）
│   │   ├── scripts/               # 技能与演示数据导入、备份恢复、OSS 归档、JWT 轮换
│   │   ├── seeds/                 # 技能初始化快照 skills-seed.json + 第三方许可原文
│   │   ├── tests/ tests_ops/      # 两套独立测试与覆盖率口径
│   │   └── migrations/            # Alembic
│   ├── agents/
│   │   ├── shared/                # 统一 Agent HTTP 服务端 + Prompt 库 + 注册/心跳引导
│   │   ├── code_agent(8001) / test_agent(8002) / review_agent(8003)
│   │   ├── doc_agent(8004) / plan_agent(8005)
│   │   └── code_agent_py(8012) / code_agent_ts(8011) / test_agent_pytest(8013)
│   │                              # doc_agent_dev(8014) / review_agent_sec(8015) 为可选专属实现
│   ├── frontend/                  # React 主前端（登录注册、任务与执行、知识库、技能库、
│   │   │                          #   Agent 管理、权限、运维面板、项目 IDE /ide、i18n）
│   │   └── public/art/            # 页面配图
│   ├── deploy/                    # nginx / cpolar / aliyun(terraform) / k8s / systemd / mock-llm
│   ├── agents.json                # 智能体注册清单
│   ├── launch_agents.py           # 按 agents.json 一键启动全部 Agent
│   └── docker-compose.yml         # PG + Redis + Kafka + Neo4j + API + Worker + Nginx 前端
├── k8s-evidence/                  # 集群断言与运行态证据
├── .githooks/pre-commit           # 提交门禁入口
├── .pre-commit-config.yaml        # 钩子清单
└── .gitleaks.toml                 # gitleaks 豁免边界
```

---

## 六、快速开始

### 1. 环境要求

| 组件 | 版本 | 说明 |
|---|---|---|
| Python | ≥ 3.11 | 后端与 Agent 共用；Pro 面需额外安装 `requirements-pro.txt` |
| Node.js | 22 | 前端与端到端测试 |
| PostgreSQL | 16 | 默认数据库，Alembic 迁移可回滚 |
| Redis | 7 | 断路器、心跳、注册表、缓存；不可用时 `/health` 返回 `degraded` |
| Docker | 可选 | 本地依赖编排、沙箱隔离 |

### 2. 安装后端依赖

```bash
cd iacp/backend
python -m venv venv && venv/Scripts/activate     # Linux/macOS: source venv/bin/activate
pip install -r requirements.lock                  # 生产/运行
pip install -r requirements-test.txt              # 跑测试额外需要
```

### 3. 配置环境变量（`iacp/backend/.env`）

| 变量 | 作用 | 口径 |
|---|---|---|
| `DATABASE_URL` | 异步 PG 连接串 | 必填 |
| `REDIS_URL` | Redis 连接串 | 必填；不可用时降级而非崩溃 |
| `ENVIRONMENT` | `development` / `production` | `production` 触发沙箱 fail-fast 与注册收紧 |
| `AGENT_TOKEN` / `AGENT_TASK_TOKEN` | Agent 自注册令牌 / `/task` 校验令牌 | 留空拒绝匿名自注册；跨主机调用必须配置 |
| `BOOTSTRAP_TOKEN` | 首个管理员引导令牌 | 生产必填 |
| `ALLOW_REGISTRATION` | 公开注册开关 | 生产默认关闭，账号由管理员开通 |
| `SANDBOX_DOCKER_ISOLATION` / `SANDBOX_REQUIRE_LIMITS` | 沙箱隔离模式 / 强制资源限制 | 对外部署必须 `on` + `true` |
| `PROJECTS_ROOT` / `OSS_*` | 产物根目录 / 对象存储 | 本地磁盘、NAS、OSS 三选一 |
| `DOCS_ENABLED` | Swagger 开关 | 默认关闭 |

其余变量（成本计量、告警、审计保留期、只读库 `DATABASE_READ_URL`、`PRO_LANGGRAPH_ENABLED` 等）都有默认值，完整清单见 `iacp/backend/.env.example`。

### 4. 初始化数据库并启动后端

```bash
cd iacp/backend
alembic upgrade head
python scripts/seed_skills.py     # 幂等；把 seeds/skills-seed.json 同步进表
uvicorn app.main:app --reload --port 8010
```

- 健康检查 `GET http://localhost:8010/health`；业务接口前缀 `/api/v1`。
- 首次启动后到前端 `/login` 注册：**首个注册用户自动成为管理员**，之后由管理员开通账号。
- 数据隔离：项目 / 意图 / 任务按创建者隔离，管理员可见全部；RAG 证据层按用户严格隔离，LLMWiki 条目支持项目 / 团队 / 公开共享；技能库与 Agent 配置为全局资源（所有用户可读、仅管理员可写）。

技能的**三层归属**决定发版与运维边界：`skill_configs` 表是运行时唯一真源（提示词拼接、`GET /api/v1/skills`、前端技能页、需求框 `@技能名` 都只读表）；`seeds/skills-seed.json` 只是导出快照；代码中的 `DEFAULT_AGENT_TYPES` / `CORE_SKILLS` 仅在表为空时兜底。容器入口同样先迁移再幂等同步（`SEED_SKILLS=0` 可跳过）。

### 5. 启动前端

```bash
cd iacp/frontend
npm ci
npm run dev          # http://localhost:5173，/api/v1 默认代理到 8010
```

项目 IDE 已并入主前端（侧栏「项目 IDE」或 `/ide`），文件浏览、Monaco 编辑与保存都在主前端内完成。

### 6. 启动智能体

```bash
cd iacp
export PLATFORM_URL="http://localhost:8010/api/v1"   # PowerShell: $env:PLATFORM_URL="..."
export AGENT_TOKEN="<与 backend/.env 一致>"
export AGENT_TASK_TOKEN="<与 backend/.env 一致，可为空>"
python agents/code_agent/main.py     # 8001
python agents/test_agent/main.py     # 8002
python agents/review_agent/main.py   # 8003
python agents/doc_agent/main.py      # 8004
python agents/plan_agent/main.py     # 8005（可选）
```

推荐用 `python launch_agents.py` 按 `agents.json` 统一拉起（只从 `backend/.env` 读取令牌与 provider；`PLATFORM_URL` 默认 8000，非 8000 必须显式设置）。

模型凭据按档位分两条路：**Flash 档**由 Agent 进程环境变量读取 `LLM_PROVIDER` / `*_API_KEY` / `*_MODEL`；**Pro 档**由编排器从「智能体管理」页注册的 Agent 配置解密后随信封下发（审计日志中替换为 `<已省略>`），因此 Pro 不需要在 `.env` 里配 LLM 密钥。若要使用 Pro 的真实 AutoGen / CrewAI 能力，需装过 `requirements-pro.txt` 的解释器启动：

```bash
INSTALL_PRO_EXTRAS=1 pip install -r requirements-pro.txt
```

### 7. 演示模式（离线模型）

`docker-compose.yml` 内含 `mock-llm` 服务（`deploy/mock-llm/server.py`），库中内置 Agent 可指向它，按提示词关键词返回合法的意图 JSON / 提纲 / 正文 / 审查意见 / 方案，协议与真实厂商一致（OpenAI 兼容 `/v1/chat/completions`）。正式使用厂商模型时在前端「智能体」页改模型与 Base URL 即可。

---

## 七、API 概览（`/api/v1`）

| 路由 | 功能 |
|---|---|
| `health` | 健康检查（`/health` 与 `/api/v1/health`） |
| `auth` / `users` / `roles` / `audit-logs` | JWT 登录刷新、改密与管理员重置、MFA、用户与角色权限矩阵、结构化审计查询 |
| `agents` | 注册、发现、心跳、状态；`POST /agents/mine` 私有 Agent；`runtime/start|stop|status` 托管进程 |
| `intents` / `tasks` / `executions` | 意图解析、DAG 创建（可选 `runtime_profile=flash/pro`）与取消、执行编排与结果 |
| `pro` | `POST /pro/plans/draft` 规划审查、`POST /pro/documents/generate` 多阶段文档、多跳知识查询 |
| `uploads` | 分片上传（init / chunk / status / complete / abort，sha256 + 病毒校验，zip 自动解压建项目，断点续传） |
| `projects` / `knowledge` / `skills` / `messages` / `config` | 项目文件树与预览下载、四层知识、技能管理、IoA 消息记录、模型与系统配置 |
| `teams` / `organizations` | 团队与组织（租户）管理面：CRUD、成员、四类配额与用量汇总 |
| `llm` | 平台 LLM 代理（统一配额、计量与密钥托管） |
| `admin` / `admin/storage` / `admin/race-conflicts` | 权限点管理、存储运维、竞速冲突处理 |
| `system` | 系统信息与运行期开关 |
| `websocket` | 执行过程实时推送 |
| `ops` | 运行指标（分档成功率、Outbox 延迟、Neo4j 同步滞后、被吞异常计数）、图投影查询与重建、用量与预算、告警规则 / 评估 / 事件 |

---

## 八、测试与质量门禁

| 套件 | 规模 | 覆盖率 / 门禁 |
|---|---|---|
| 后端 `pytest tests` | 2193 项通过 | 行+分支合计 97.60%（行 98.40% / 分支 94.93%），门禁 ≥97 |
| 独立包 `pytest tests_ops` | 557 项通过 | 合计 96.35%（行 97.65% / 分支 92.11%），门禁 ≥95 |
| 前端 `npm test`（Vitest） | 39 个测试文件 / 612 项通过 | statements 99.88% / branches 98.71% / functions 97.83% / lines 99.88%，门禁 97/95/97/97 |
| 端到端（Playwright） | 32 条 | 需先起后端 8010 + 前端 5173，并存在 admin / demo_user |
| 静态检查 | ruff + bandit（后端中高危 0 容忍）、ESLint + Prettier + `tsc -b` | 与 CI 同版本 |
| 密钥扫描 | `python iacp/scripts/check_secrets.py --all` → 0 命中 | 脚本自身带双向回归用例 |

- 两套后端测试必须分两个 session 运行，混跑会因共享模块状态互相污染。
- CI（GitHub Actions）含五个作业：后端测试与迁移往返、前端 lint/test/build、部署清单静态校验、kind 真实集群断言、Playwright 端到端；`main` 分支以 Ruleset 强制 `backend` / `frontend` / `e2e` 通过，禁删禁强推。
- 提交门禁由 `.githooks/pre-commit` 调用 `.pre-commit-config.yaml`：密钥扫描 + 后端 ruff + 暂存区 eslint / prettier；换机器需 `git config core.hooksPath .githooks` 重设。
- 覆盖率的定位是回归护栏，跨平台不可达分支会带来约 0.5pp 抖动，判定以 Linux CI 为准。

---

## 九、部署

| 场景 | 路线 | 要点 |
|---|---|---|
| 本机开发 | Docker Compose（基础依赖） | 只起 PostgreSQL + Redis，后端 / 前端本机跑，`.env` 指向 `127.0.0.1` |
| 全栈演示 | Compose 全栈 | `docker-compose.yml` 起 PG / Redis / Kafka / Neo4j + API + 独立 Worker + Nginx 前端 + `mock-llm` 离线夹具；镜像需 `INSTALL_PRO_EXTRAS=1`，否则部分 Worker 导入 `aiokafka` 会失败 |
| 公网演示 | cpolar 内网穿透 | 前端 / 后端两条隧道，启停与探活脚本在 `deploy/cpolar/` |
| 生产（云） | 阿里云 ECS + RDS + Tair + OSS + NAS | Terraform 建基础设施，`preflight` 预检，生产 compose 起服务，每日备份 |
| 生产（集群） | Kubernetes（kustomize） | base + overlays（local / prod-selfhosted / prod-selfhosted-certmanager），API / Worker / HPA / Ingress + 演示中间件 |

**存储后端**：本地磁盘（默认）、NAS 挂载（`PROJECTS_ROOT=/mnt/iacp/projects`）、阿里云 OSS（预签名下载）；三者对上层同接口，切换只改环境变量，`/health` 会返回后端与可写状态。

**前后端连接契约**：前端静态资源由 Nginx 托管，`/api` 反代后端、`/ws` 走协议升级；`CORS_ORIGINS` 必须含实际访问域名；反代或隧道场景下后端看到的 `Host` 与 `X-Forwarded-*` 必须与前端域名一致，否则会出现登录态与 WebSocket"本机可用、公网断开"。

---

## 十、运行约束与已知边界

| # | 事项 | 事实 |
|---|---|---|
| 1 | 沙箱隔离范围 | 网络与文件系统命名空间隔离只在 `SANDBOX_DOCKER_ISOLATION=on` 的容器路径成立；`auto` 在无 Docker 时退回宿主，仅 OS 级资源限制（Windows Job Object / POSIX rlimit）；生产启动期强制校验 |
| 2 | Compose 栈内沙箱模式 | Compose 起的容器栈把 `SANDBOX_DOCKER_ISOLATION` 固定为 `off`（镜像无 docker CLI、未挂 docker.sock），沙箱走"容器内子进程 + rlimit"；宿主直跑才是 `on` |
| 3 | 注册与权限 | 生产默认关闭公开注册，首个注册用户自动成为管理员；权限点是 RBAC 显式声明，越权返回 403 并记审计 |
| 4 | 模型配置来源 | 默认模型优先取库中可用 Agent 配置（前端写库），表里为空才回退 `LLM_*` 环境变量；两者都空直接报"未找到可用模型配置"，不静默降级 |
| 5 | 演示模型端点 | 演示栈用 `mock-llm` 离线夹具应答，只用于无网络 / 无厂商 Key 的演示，不是生产依赖 |
| 6 | 技能存放位置 | 技能正文与附属文件只存 `skill_configs` 表，仓库仅保留导出快照与上游许可原文；改技能以表为准 |
| 7 | IoA 适用范围 | 信封协议与语用行为用于平台内通信，跨组织互操作不在当前范围 |
| 8 | 图关联可重建 | Neo4j 只存派生投影，删除后可由 outbox 与业务表重建，不作为唯一事实源 |
| 9 | 知识沉淀档位 | Pro 档自动提炼闭环；Flash 档只摄入证据，配额触发整理需显式开启 `KNOWLEDGE_AUTO_ORGANIZE_ENABLED`（默认关） |
| 10 | 后端已有、前端未接入 | 组织管理、运维告警与用量、MFA 备份码、`/llm` 代理等接口已实现并可用，但前端暂未提供入口 |
| 11 | 提交门禁性质 | 钩子可被 `--no-verify` 绕过，属"降低手滑概率"，强制点在 CI 的密钥扫描与必需检查 |
| 12 | 默认数据库 | PostgreSQL；SQLite 仅用于轻量单测（`create_all`），`alembic upgrade head` 需要 PG |

---

## 十一、许可证

本项目采用 [MIT License](LICENSE)，允许复用、修改与商用，保留版权与许可声明即可。第三方内容随仓库分发时逐项列明许可状态：

- **运行时依赖**：Python 见 `iacp/backend/requirements.txt`，前端见 `iacp/frontend/package.json`，均为通用开源库，以各自原始许可（多为 MIT / Apache-2.0 / BSD）分发，仓库内未修改或再发布。
- **内置技能包**：正文与附属文件已导入 `skill_configs` 表，仓库保留导出快照 `iacp/backend/seeds/skills-seed.json` 与上游许可原文（`iacp/backend/seeds/licenses/`），新增技能包须一并附上游许可。
- **图片、字体与图标**：页面配图为本地生成素材；字体使用系统字体栈与公共字体；图标来自 Ant Design Icons（MIT）。
