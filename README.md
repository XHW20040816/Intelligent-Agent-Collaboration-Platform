# IACP — 多智能体协同编程系统

> Intelligent Agent Collaboration Platform
> 一个基于大语言模型（LLM）的多智能体协同编程平台。用户用自然语言描述软件开发需求，系统自动完成 **意图解析 → 任务编排（DAG）→ 多智能体协同执行 → 自愈容错 → 知识沉淀**，最终产出可用的代码、测试、审查报告与文档。
>
> **核心主张：本系统的卖点是“多智能体协作的可靠执行闭环”，不是“多智能体让首轮生成质量更高”。** 在 30 道规划题 × 3 次重复的扩样实验中，同提示词单次调用与 IACP 编排同为 87/90 = 96.7%（配对均值差 0.000，95% CI [-0.067, +0.056]），裸模型为 37/90 = 41.1%，首轮质量主要由质量维度提示词与上下文决定；编排的可测增量是**失败恢复（v4 记录 8/9，v5 全文复核 9/9）、执行前拦截（30 例结构缺陷 19/30 → 30/30）、过程可审计与成本分层**。把这条边界写清楚，实验结论与系统定位才一致。
---

## 一、整体架构

```
                     ┌────────────────────────────────────────────────────────────────┐
   自然语言需求 ──▶    │              IACP Backend (FastAPI)                            │
                     │                                                                │
                     │            意图解析      →     任务编排(DAG)  →  执行引擎          │
                     │          IntentParser      TaskOrchestrator  ExecutionEngine   │
                     │               │                     │               │          │
                     │          四层知识体系             自愈/容错        IoA 协议        │
                     │ (RAG/LLMWiki/Ontology/Neo4j)  (断路器/降级)   (REQUEST/INFORM)   │
                     │                                                                │
                     └──────────────────┬────────────────────────┬────────────────────┘
                                        │ IoA Envelope (HTTP)    │
                        ┌────────── ─┬─────────────┼─────────────┬──────────┬─────┐
                        ▼            ▼             ▼             ▼          ▼
                      PlanAgent   CodeAgent    TestAgent    ReviewAgent  DocAgent
                      (任务规划)   (代码生成)    (测试生成)    (代码审查)   (文档生成)
                       └────────── ──┴─────────────┴─────────────┴────────────────┘
                                             调用各自配置的 LLM

    另有「我的智能体」：登录用户经 POST /agents/mine 保存本人可用的
    私有智能体（模型 / API Key / Base URL），按 owner_id 隔离。用户点击
    「启动服务」后，后端把该智能体托管为独立 Agent 进程并加载其绑定的模型
    配置，进程上报心跳后参与任务调度；停止或后端退出时自动回收。它不影响
    平台内置的五类智能体。
```

### 核心机制

- **意图转译五元组**：将自然语言解析为「目标 / 约束 / 资源 / 优先级 / 验证条件」结构化 JSON，并提取语义上下文（领域、术语、非功能约束、置信度）。
- **任务编排 DAG**：将子任务构建为有向无环图，自动校验依赖合法性与环检测，按拓扑顺序调度执行。
- **项目级文件规划**：意图解析同时生成 `project_spec`（文件树、入口点、节点文件归属），检查文件冲突与遗漏，避免多 Agent 产物无法拼接。
- **沙箱验证与修复**：对生成项目执行编译、静态 import 检查、**项目自带测试（pytest / npm test）**及可选启动验证；宿主路径会先把 `requirements.txt` 装进项目内临时依赖目录（仅 wheel），Docker 路径在镜像构建阶段安装；支持进程资源限制、Docker 网络/文件系统隔离和失败节点回灌重试，并如实记录未执行或降级的验证项。
- **IoA 通信协议**（Internet of Agents）：编排器与智能体之间使用统一消息信封（`REQUEST / INFORM / QUERY / REJECT` 等语用行为）通信。任务分配以 **集中式合同网（Contract Net）为主线**：任务创建时逐节点发起 `CALL_FOR_PROPOSALS`，编排器按类型/能力匹配、语义、负载与成功率授标，允许跨类型中标，模式随任务固化。`im_group`（IM 群聊式动态成团）仅作为**对照实验组**：编排器只做群消息服务器，Agent 经 `/group/speak` 用 LLM 自主表态、多轮自然语言协商，未被认领的节点回退到集中式授标并如实标注。启用对照实验需后端 `TEAM_EXPERIMENT_ENABLED=true`，并在创建任务时显式传 `team_mode=im_group`（详见下文「IoA 自由协商对照实验组」）。
- **用户自建智能体（可托管为独立进程）**：登录用户可在「智能体」页保存私有智能体（`POST /api/v1/agents/mine`），填写模型、API Key 与 Base URL，按 `owner_id` 隔离；普通用户可编辑/删除自己的配置，内置的全局五类智能体仍只有管理员能改。点击「启动服务」后，后端用该智能体的模型配置拉起独立 Agent 进程（`POST /api/v1/agents/{id}/runtime/start`），子进程复用统一 Agent HTTP 服务，以专属令牌心跳上线并参与合同网派单；`runtime/stop` 或后端退出时回收进程。托管进程需与后端同机（或同 Pod 网络命名空间），多 worker 下进程归属拉起它的那个 worker。
- **自愈与容错**：基于 Redis 的断路器（CLOSED → OPEN → HALF_OPEN）、同类型智能体故障转移、任务降级（full_cycle → code_agent → LLM 纯文本兜底）、自适应重试。
- **持久化任务队列**：DB 行即队列——任务与子任务在同一事务原子落库；执行进程崩溃后，看门狗按执行心跳判定孤儿任务并自动重新投递（已完成节点保留，等价续跑），仅超过重投上限才收敛为 failed，避免崩溃循环。
- **弹性扩缩容**：按队列深度扩缩；缩容判据是「无在跑子任务 + 最近任务结束已超阈值」（`last_task_finished_at`），而非心跳年龄——正常 Agent 会持续续心跳，不能用它判断空闲。
- **双执行面（Flash / Pro）**：任务创建时固定 `runtime_profile` 与 `engine_version`，同一任务只由一个编排器控制。Flash 保留原版自研 DAG，面向低延迟、低成本任务；Pro 使用 LangGraph（未安装时等价确定性循环）+ PostgreSQL Checkpoint，支持进程崩溃后续跑。详见 `docs/文档汇编/IACP项目结论汇编.md`。
- **持久化事件与幂等**：Pro 的执行命令、状态变更先写 `outbox_events` 并与业务状态同事务提交，由 Relay 发布到 Kafka（本地可回退 Redis Streams）；`task.status_changed` 同时被通知 Worker 与图同步 Worker 两个消费者组消费（实时推送 / 执行图投影）。节点按 `execution_id + node_id + invocation_seq` 幂等，重放不会重复调用 Agent。
- **独立 Worker 拓扑**：生产模式下 API 只做路由，Flash Worker 消费 Redis 队列、Pro Worker 消费执行命令、Notification Worker 统一扇出 WebSocket 事件；Kubernetes 清单见 `iacp/deploy/k8s/`。
- **四层知识体系**：RAG（ChromaDB + sentence-transformers）负责找依据，索引历史执行产物并做语义检索；LLMWiki 负责整理知识，用 LLM 把零散证据去重/合并/结构化；Ontology 负责对齐业务，维护业务概念、术语与层级关系；Neo4j 图关联层把概念、文章、证据、任务与文件连成图，为意图解析补充关联深度。Neo4j 是**可重建的派生索引**，不是第二事实源。知识条目支持 `private` / `project` / `team` / `public` 四级可见性（默认私有，由所有者显式开放；项目维度复用 `project_acls`；团队维度按独立 `teams` 表 + `users.team_id` 判定，与权限角色解耦，调角色不会改变历史条目的共享范围），并提供污染检测（内容指纹重复、空壳/超短、可疑指令片段、疑似密钥），`GET /api/v1/knowledge/quality` 只出报告不改数据，默认只扫描最近 500 条（`limit` 可调至 5000）。
- **多模型支持**：智能体侧支持 OpenAI 兼容 与 Anthropic Messages 两种 API 格式，可按提供商配置不同模型。

---

## 二、技术栈

| 层 | 技术 |
| --- | --- |
| Web 框架 | FastAPI + Uvicorn |
| 前端 | React 18 + Vite + TypeScript + Ant Design + React Flow（DAG 可视化）+ Monaco Editor |
| ORM / 数据库 | SQLAlchemy (async) + PostgreSQL（默认，Alembic 完整迁移）/ SQLite（仅轻量单测，`create_all`） |
| 缓存 / 状态 | Redis（断路器、任务取消、心跳） |
| 向量检索 | ChromaDB + sentence-transformers + faiss-cpu（FAISS 用于智能体发现） |
| 知识库 | 四层体系：RAG 证据层 + LLMWiki 知识整理层 + Ontology 业务本体层 + Neo4j 图关联层；知识条目支持 private/project/team/public 可见性与污染检测 |
| LLM 接入 | OpenAI SDK / Anthropic（多模型可配置） |
| 认证 | JWT（access / refresh token，浏览器经 HttpOnly Cookie 携带）+ bcrypt + 字段加密（cryptography）|
| 日志 | loguru（按 10 MB 轮转，保留 7 天，落 `backend/logs/iacp_YYYY-MM-DD.log`） |
| 测试 | pytest + pytest-asyncio（后端 pytest 1897 passed / 0 skipped，行覆盖率 100%、分支覆盖率 96.12%，`--cov-branch` 实测；分支分母含 `# pragma: no cover` 之外的全部条件分支，CI 门禁按行覆盖 ≥98%；独立包 `iacp/agents` + `backend/scripts` 另有 337 项用例，覆盖率 97%、门禁 ≥95%，单独口径统计）；Vitest + Testing Library（前端 37 个测试文件、604 项用例，`npm test` 全绿；覆盖率 statements 99.90% / branches 99.07% / functions 97.86% / lines 99.90%，已全部达到 97/95/97/97 门禁）；Playwright 端到端 32 条（另有 1 条真实模型用例默认跳过） |
| 存储 | 本地磁盘 / 阿里云 OSS（预签名下载）+ NAS 挂载（`PROJECTS_ROOT`） |
| 容器化 / 部署 | Docker Compose（本地 PostgreSQL + Redis）、Nginx（`deploy/nginx`）、Terraform（`deploy/aliyun`） |

---

## 三、目录结构

```text
Intelligent-Agent-Collaboration-Platform/
├── iacp/                            # 平台核心：后端服务 + 智能体微服务
│   ├── backend/
│   │   ├── app/
│   │   │   ├── api/v1/              # REST + WebSocket 路由
│   │   │   │   ├── auth.py users.py roles.py audit_logs.py
│   │   │   │   ├── agents.py intents.py tasks.py executions.py
│   │   │   │   ├── skills.py projects.py knowledge.py messages.py
│   │   │   │   └── config.py websocket.py router.py
│   │   │   ├── core/                # 核心能力
│   │   │   │   ├── intent_parser.py        # 意图解析
│   │   │   │   ├── task_orchestrator.py    # DAG 编排
│   │   │   │   ├── execution_engine.py     # 执行引擎
│   │   │   │   ├── ioa_protocol.py         # IoA 通信协议
│   │   │   │   ├── self_healing.py         # 断路器/故障转移/降级
│   │   │   │   ├── rag.py                  # RAG 证据层（找依据）
│   │   │   │   ├── embedding.py            # 共享 embedding 模型单例
│   │   │   │   ├── llm_wiki.py             # LLMWiki 知识整理层
│   │   │   │   ├── ontology.py             # Ontology 业务本体层
│   │   │   │   ├── knowledge_base.py       # 四层知识编排器
│   │   │   │   ├── agent_discovery.py      # 智能体注册与语义发现
│   │   │   │   ├── agent_scheduler.py      # 负载/容量/心跳/成功率调度
│   │   │   │   ├── agent_race.py           # 多 Agent 竞速与结果择优
│   │   │   │   ├── project_manifest.py     # 项目文件清单与归属检查
│   │   │   │   ├── sandbox.py container.py # 编译/启动验证与容器隔离
│   │   │   │   ├── skill_loader.py llm_client.py validator.py
│   │   │   │   ├── jwt_utils.py jwt_keys.py totp.py permissions.py
│   │   │   │   ├── concurrency.py          # 并发闸门（排队/超时/快照）
│   │   │   │   ├── execution_router.py     # 双执行面路由（档位/版本/分发）
│   │   │   │   └── paths.py                # PROJECTS_ROOT 产物根路径
│   │   │   ├── pro/                 # Pro 执行面（LangGraph/Outbox/幂等/Checkpoint/扩展）
│   │   │   ├── workers/             # 独立 Worker（Flash/Pro/Relay/通知/知识/图同步）
│   │   │   ├── models/              # SQLAlchemy 模型
│   │   │   ├── schemas/             # Pydantic 模型
│   │   │   ├── services/            # 业务服务层（storage.py：local/OSS 双后端；storage_quota.py：用户磁盘配额）
│   │   │   └── config.py main.py
│   │   ├── analysis/                # 日志/测试统计分析与可视化（output/ 为产物）
│   │   ├── scripts/                 # 技能/演示数据导入、备份恢复、OSS 归档、JWT 轮换等脚本
│   │   ├── skills/                  # 内置技能源（SKILL.md，由 seed_skills.py 导入）
│   │   ├── tests/                   # 后端业务代码单元测试（pytest 1897 passed / 0 skipped）
│   │   ├── tests_ops/               # 独立包测试（iacp/agents + backend/scripts，337 项，独立覆盖率口径）
│   │   ├── migrations/              # Alembic 迁移脚本
│   │   ├── uploads/                 # 项目上传文件（运行产物）
│   │   ├── chroma_db/               # ChromaDB 向量库持久化（运行产物）
│   │   ├── logs/                    # loguru 运行日志，10 MB 轮转、保留 7 天（运行产物）
│   │   ├── venv/                    # backend 专用虚拟环境（运行产物）
│   │   └── requirements.txt   requirements-pro.txt   requirements.lock.txt   alembic.ini   .env.example
│   ├── agents/
│   │   ├── shared/agent_server.py   # 统一智能体 HTTP 服务端 + Prompt 库
│   │   ├── shared/bootstrap.py      # 智能体注册/心跳/启动统一引导
│   │   ├── code_agent/main.py       # 代码生成 (8001)
│   │   ├── test_agent/main.py       # 测试生成 (8002)
│   │   ├── review_agent/main.py     # 代码审查 (8003)
│   │   ├── doc_agent/main.py        # 文档生成 (8004)
│   │   └── plan_agent/main.py       # 任务规划 (8005)
│   ├── frontend/                    # React + Vite 主前端（ARGO 主题；含登录/注册、用户管理、i18n、离线草稿、任务通知、大文件分片上传（断点续传）、移动端适配、项目 IDE（/ide，Monaco 编辑与保存）；Vitest 见 src/**/__tests__）
│   │   └── public/art/source/       # 页面配图原图；构建后通过 /art/source/ 访问
│   ├── agents.json                  # 智能体注册清单
│   ├── launch_agents.py             # 按 agents.json 一键启动全部智能体
│   ├── scripts/                     # 实验编排（run_experiments.py）、部署清单校验（validate_manifests.py）、交付打包（make_delivery.py，剔除 venv/缓存/密钥）
│   ├── deploy/
│   │   ├── nginx/default.conf       # 生产前端静态资源 + /api 反代 + /ws 升级
│   │   ├── cpolar/                  # 公网演示：2 条隧道模板 + 启停/探活脚本（见其 README）
│   │   ├── aliyun/                  # 阿里云：terraform(ECS/RDS/Tair/OSS/NAS) + 生产 compose + 预检
│   │   ├── k8s/                     # Kubernetes：API/Worker/HPA/Ingress + 演示中间件 + 部署说明
│   │   └── systemd/iacp-agents.service   # Agent 进程守护
│   └── docker-compose.yml           # PostgreSQL/Redis/Kafka/Neo4j + API + 独立 Worker + Nginx 前端
├── docs/                            # 项目文档：文档汇编/IACP项目结论汇编.md（架构、测试、部署、实验结论）
└── .venv/                           # 项目级 Python 虚拟环境
```

---

## 四、快速开始

### 1. 环境要求

- Python 3.11+（后端测试与 Docker 镜像使用 3.12，清单校验 job 使用 3.11）
- Node.js 22 LTS（推荐，与 CI 一致；Vite 最低要求为 20.19+ 或 22.12+）
- Redis（自愈、心跳、任务状态依赖）
  - 兼容性提示：redis-py 8.x 同步客户端默认 RESP3（HELLO 指令），Redis 5 及更早版本不支持，项目内所有同步客户端已固定 `protocol=2`；本地演示可直接使用便携版 `redis-server.exe`（无需 Docker/WSL）。注意该二进制受 `.gitignore` 排除、**不在仓库与交付包内**：需自行下载 Windows 版 Redis 解压到 `iacp/redis/`，或直接用 `iacp/docker-compose.yml` 里的 Redis 服务。
- PostgreSQL（生产、Compose 默认，Alembic 完整迁移）；SQLite 仅用于轻量单测（`create_all`），不支持完整迁移
- 可用的 LLM API Key（OpenAI 兼容或 Anthropic）
- 可选：Docker Desktop / Docker Engine（启动依赖、全栈编排及生成代码的容器隔离验证）

> 只需本地 PostgreSQL 与 Redis 时，在 `iacp/` 下执行 `docker compose up -d postgres redis`。
> Compose 默认数据库连接串为 `postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/iacp`，Redis 为 `redis://127.0.0.1:6379/0`；两个端口均只绑定宿主回环地址。

### 2. 安装依赖

```bash
cd iacp/backend
python -m venv venv
.\venv\Scripts\activate        # Windows PowerShell
pip install -r requirements.txt
```

### 3. 配置环境变量（`iacp/backend/.env`）

先复制模板：`Copy-Item .env.example .env`（PowerShell），再按下述说明填写。完整可选项以 `.env.example` 为准。

```env
# 数据库
DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/iacp
REDIS_URL=redis://127.0.0.1:6379/0

# 安全
ENCRYPTION_KEY=<Fernet 密钥，44 字符>
# 留空或保持默认值时，首次启动会自动生成 backend/.jwt_secret 随机密钥
JWT_SECRET_KEY=<随机密钥>

# CORS（主前端地址，项目 IDE 已并入主前端）
CORS_ORIGINS=http://localhost:5173

# 后端意图解析专用模型
# 同时配置 LLM_MODEL + LLM_API_KEY 时优先使用；否则回退到数据库中可用 Agent 的模型配置
LLM_PROVIDER=openai
LLM_API_KEY=
LLM_MODEL=
LLM_BASE_URL=
LLM_API_FORMAT=openai_chat

# Agent 自注册/心跳共享令牌（Agent 进程需设置同名变量）
# 仅用于首次注册；注册成功后后端会为每个 Agent 下发专属令牌（加密存储、只返回一次），
# 后续心跳与 /task 校验优先使用专属令牌。
# 留空时后端拒绝匿名自注册，只能由管理员账号在 UI 中注册 Agent
AGENT_TOKEN=<随机字符串>

# 编排器调用 Agent /task 的令牌（Agent 进程需设置同名变量）
# 留空时回退使用 AGENT_TOKEN
AGENT_TASK_TOKEN=<随机字符串>

# 首个管理员注册引导令牌
# 配置后，系统首个注册用户必须携带匹配的 X-Bootstrap-Token 才能成为管理员。
# 生产环境（ENVIRONMENT=production）必填：为空时后端直接拒绝启动，避免
# 管理员被禁用/删除后，下一个注册者被自动提升为 admin。本地演示可留空。
BOOTSTRAP_ADMIN_TOKEN=

# 公开注册开关（生产默认关闭，账号由管理员在 Users 页开通）
# 要开放公网自助注册显式设 true；可用 REGISTRATION_EMAIL_DOMAINS 限定邮箱域。
# 也可保持关闭并设置 REGISTRATION_INVITE_CODE，注册页"引导令牌"填邀请码即可开通。
ALLOW_REGISTRATION=false
# Agent 自注册只接受内网来源；Agent 部署在集群外网段时设为 false
AGENT_REGISTER_INTERNAL_ONLY=true
```

> 生产与复现环境使用带 sha256 的锁定依赖安装：`pip install --require-hashes -r requirements.lock`（锁由 `.github/workflows/dependency-lock.yml` 在 Linux 上生成/校验，不要在 Windows 上重新生成）。
> 数据库结构只由 Alembic 管理，首次部署或换库后必须执行 `alembic upgrade head`（当前 head：`f2a3b4c5d6e0`）；应用启动时会检查关键表、列及迁移版本，不会自动建表。

生成 Fernet 密钥：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

后端意图解析在同时配置 `LLM_MODEL` 与 `LLM_API_KEY` 时固定使用该专用模型；否则从数据库中选择有模型配置的可用 Agent（在线/忙碌优先，再按注册时间）。`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_API_FORMAT` 用于补全该专用模型配置。环境变量只负责后端意图解析，不会替代 Agent 执行模型配置。

Flash 档的 Agent 执行侧通过进程环境变量选择模型提供商（也可由 `launch_agents.py` 从 `backend/.env` 读取后注入子进程）；Pro 档则由编排器使用前端注册的 Agent 配置，无需这里的密钥：

```env
LLM_PROVIDER=openai           # 提供商前缀
OPENAI_API_KEY=sk-xxxx
OPENAI_MODEL=gpt-4o
OPENAI_BASE_URL=              # 可选，留空使用默认；可带或不带 /v1
OPENAI_API_FORMAT=openai_chat # 或 anthropic_messages

# 可选：LLM 调用超时（秒）与 Anthropic max_tokens 上限
LLM_TIMEOUT_SECONDS=120
ANTHROPIC_MAX_TOKENS=8192
```

### 4. 初始化数据库并启动后端

```bash
cd iacp/backend
alembic upgrade head
python scripts/seed_skills.py       # 全新环境导入 backend/skills；幂等，可重复执行
uvicorn app.main:app --reload --port 8010
```

- 健康检查：`GET http://localhost:8010/health`
- API 文档（Swagger）：默认关闭；本地调试在 `.env` 设 `DOCS_ENABLED=true` 后访问 `http://localhost:8010/docs`
- 所有业务接口前缀：`/api/v1`
- 首次启动后访问前端 `/login` 注册：**系统首个注册用户自动成为管理员**，后续注册用户为普通用户。
  生产环境（`ENVIRONMENT=production`）默认关闭公开注册（`ALLOW_REGISTRATION=false`），
  首个管理员仍可用 `/auth/register` + `X-Bootstrap-Token` 引导创建，之后由管理员在 Users 页开通账号。
- 数据隔离：项目、意图、任务按创建者隔离；普通用户只能看到/操作自己的数据，管理员可查看全部。历史数据（`owner_id` 为空）仅管理员可见。
- 知识库双层隔离：RAG 证据层（原始生成代码与配置）按用户归属严格隔离，普通用户只见自己的、管理员可查看全部；LLMWiki 知识条目在此基础上支持项目/团队/公开共享（默认私有，需所有者显式设置）。技能库、智能体配置为全局共享资源：所有用户可读，只有管理员可写。

### 5. 安装前端依赖并启动前端

主前端（`iacp/frontend`，默认端口 **5173**）：

```bash
cd iacp/frontend
npm ci
npm run dev
```

主前端访问 `http://localhost:5173`，其 `/api/v1` 开发代理默认指向 `http://localhost:8010`，可用 `VITE_BACKEND_ORIGIN` 覆盖。项目 IDE 已并入主前端（侧栏「项目 IDE」或 `/ide`），支持文件浏览、编辑与保存，不再需要单独启动第二套前端。

### 6. 启动智能体（按需逐个启动）

```bash
cd iacp
# Agent 默认连接 8000；后端按本文使用 8010 时必须显式覆盖
$env:PLATFORM_URL="http://localhost:8010/api/v1"
# 每个 Agent 进程需与后端配置相同的注册令牌；注册成功后会切换为专属令牌
$env:AGENT_TOKEN="<与 backend/.env 一致>"
$env:AGENT_TASK_TOKEN="<与 backend/.env 一致，可为空>"
# 若 AGENT_HOST 绑定到非回环地址（如 0.0.0.0），必须配置 AGENT_TASK_TOKEN，
# 否则 Agent 会拒绝外部 /task 请求（fail-closed）
python agents/code_agent/main.py     # 8001
python agents/test_agent/main.py     # 8002
python agents/review_agent/main.py   # 8003
python agents/doc_agent/main.py      # 8004
python agents/plan_agent/main.py     # 8005（可选，启用规划节点）
```

**模型凭据两种来源，按执行档位区分：**

- **Flash 档**：Agent 通过进程环境变量读取 `LLM_PROVIDER`、`*_API_KEY`、`*_MODEL`（可由 `launch_agents.py` 从 `backend/.env` 注入）。
- **Pro 档**：编排器直接从「智能体管理」页注册的 Agent 配置（`model` / `api_key` / `base_url`，密钥 Fernet 加密入库）解析并解密，随 IoA 信封只下发给 Pro 档可信 Agent 端点；`messages` 审计日志中该字段会被替换为 `<已省略>`，不会落库明文。因此 Pro 的 AutoGen 规划审查与 Doc Agent 的 CrewAI 流水线不需要在 `backend/.env` 配置任何 LLM 密钥。

未配置 `AGENT_TOKEN` 时匿名自注册会被拒绝，可由管理员登录后在「智能体管理」页面注册。

推荐用 `launch_agents.py` 统一启动；**Pro 真实执行需使用安装了 Pro 依赖的 Python**（即安装过 `requirements-pro.txt` 的后端虚拟环境）：

```powershell
cd iacp
$env:PLATFORM_URL="http://localhost:8010/api/v1"
.\backend\venv\Scripts\python.exe launch_agents.py
```

`agents.json` 的 `provider` 为空时，`launch_agents.py` 会回退使用当前 shell 的 `LLM_PROVIDER`；所有 Agent 都未配置 provider 且 shell 也未设置时，启动器会直接拒绝启动。`launch_agents.py` 仅从 `backend/.env` 读取注册/任务令牌与 provider 模型配置，不会读取 Agent 本地 `.env`；`PLATFORM_URL` 默认是 `http://localhost:8000/api/v1`，非 8000 后端必须显式设置。

### 6.1 启用 Pro 真实 AutoGen / CrewAI

```bash
cd iacp/backend
.\venv\Scripts\python.exe -m pip install -r requirements-pro.txt -c requirements-base-constraints.txt
```

在 `backend/.env` 打开开关（依赖缺失或未注册模型时会自动降级为内置实现，不影响主链路）：

```env
PRO_AUTOGEN_ENABLED=true
PRO_CREWAI_ENABLED=true
PRO_PLAN_REVIEW_ENABLED=true   # Pro 任务规划阶段触发 AutoGen 群聊审查
```

然后在主前端「智能体管理」页给任一 Agent 填写 `model` / `api_key` / `base_url`。Pro 任务启动后：
规划阶段走 AutoGen `RoundRobinGroupChat`；Doc Agent 收到 `runtime_profile=pro` 且开关打开时走 CrewAI 四阶段文档流水线。返回体中的 `backend` / `pipeline` 字段会如实标注 `autogen-agentchat` / `crewai`，失败时标注降级原因。

若 `plan_agent` 在线，创建任务时会先执行规划节点（`plan_0`），其规划结果作为后续子任务的依赖上下文注入 DAG；未启动 `plan_agent` 时沿用内置任务编排。

各智能体的注册信息见 [`iacp/agents.json`](iacp/agents.json)。

### IoA 自由协商对照实验组（`team_mode=im_group`）

主线始终是集中式合同网：任务创建时一次性完成 CfP → 投标 → 授标，执行期不再改变分工。IoA 自由协商只用于对照实验，把一次任务的群聊看作一个多智能体系统：一个任务一个群，每个 DAG 层是一个议题；Agent 是否入群、认领哪个节点由它自己调用 LLM 决定，编排器只负责路由、落库、轮次计数和终止判定。

分工模式随任务固化到 `dag_definition["team"]["mode"]` 与子任务 `input_data.team_mode`，普通请求默认 `central`；执行引擎只读这个固化值，不再读全局 `TEAM_MODE`，因此实验配置不会影响已在跑的主线任务。

在 `backend/.env` 打开实验开关（随后执行 `alembic upgrade head`，新增 `agent_groups` / `group_members` 两张表）：

```env
TEAM_EXPERIMENT_ENABLED=true           # 允许按任务请求 im_group；关闭时只接受 central
TEAM_GROUP_MAX_ROUNDS=3                # 每层发言轮数上限：1=仅自评；2=自评+协商；≥3 最后一轮为确认
TEAM_GROUP_SPEAK_TIMEOUT_SECONDS=90    # 等待单个 Agent 发言（一次 LLM 调用）的上限
TEAM_GROUP_MAX_MEMBERS=8               # 每层参与协商的成员上限
```

创建对照实验任务时显式传模式：

```json
POST /api/v1/tasks
{ "intent_id": "...", "runtime_profile": "flash", "team_mode": "im_group" }
```

每层的协商过程：

1. **发议题**：编排器把本层待认领节点发进群（首层 `GROUP_CREATE`，其后 `CHAT`），所有在线 Agent 都可以入群；
2. **自评**：每个 Agent 回复 `JOIN`（可附带认领）或 `DECLINE`；
3. **协商**：已入群成员看到彼此认领后可修改认领、让出节点或 `LEAVE`；
4. **确认**：编排器按认领汇总分工草案（`COMMIT`），被指派的成员 `CONFIRM`；多人认领同一节点时先由成员自行让出，未让出则按信心、负载、成功率择优。

未被认领的节点、或整层无人有效响应时，回退到集中式授标，并在群公约和子任务的 `input_data.team_charter` 里标注 `source=fallback`。协商发言全部落在 `messages` 表（带 `group_id` / `round`），可在前端「消息」页的「群聊」视图查看；`GET /api/v1/messages/groups` 与 `GET /api/v1/messages/groups/{group_id}` 提供群公约、成员和完整记录。

边界：决策是分散的（认领全部来自 Agent 自己的发言），传输是集中的（经后端转发）；只作用于 Flash 执行面的分层循环，Pro 由 LangGraph 逐节点调度，仍使用创建任务时的集中式授标。

---

## 五、API 概览（`/api/v1`）

| 路由 | 功能 |
| --- | --- |
| `health` | 健康检查（`GET /health` 与 `GET /api/v1/health`） |
| `ops` / `metrics` | 管理员运行指标：分档成功率、Outbox 延迟、Neo4j 同步滞后，以及被刻意吞掉异常的进程内计数（`swallowed_exceptions`） |
| `auth` / `users` | JWT 登录、刷新令牌、改密/管理员重置密码、MFA、用户管理 |
| `roles` / `audit-logs` | 角色与权限矩阵管理、结构化审计日志查询 |
| `agents` | 智能体注册、发现、心跳、状态查询 |
| `intents` | 自然语言意图解析 |
| `tasks` | 任务（DAG）创建（可选 `runtime_profile=flash/pro`）、查询、取消 |
| `executions` | 执行编排与结果获取（Flash 走队列，Pro 走 Outbox → Worker） |
| `pro` | Pro 扩展：`POST /pro/plans/draft` 规划审查、`POST /pro/documents/generate` 多阶段文档；`GET /knowledge/graph/concepts/{id}` 图谱多跳查询 |
| `uploads` | 大文件分片上传（init / chunk / status / complete / abort，sha256 与病毒校验，zip 自动解压建项目，断点续传） |
| `skills` | 技能加载与管理 |
| `projects` | 项目维度管理（含文件树、文本预览、二进制文件下载） |
| `knowledge` | 四层知识体系（RAG 检索 / LLMWiki 整理 / Ontology 本体 / Neo4j 图关联）；`PATCH /knowledge/articles/{id}` 调整可见性，`GET /knowledge/quality?limit=` 质量报告 |
| `teams` | 团队（部门）管理：`GET /teams` 登录可读，`POST/DELETE` 需 `user:manage`；配合 `PUT /users/{id}/team` 分队 |
| `messages` | IoA 消息记录 |
| `config` | 模型/系统配置 |
| `websocket` | 执行过程实时推送 |

---

## 六、测试与分析

```bash
cd iacp/backend
pytest                                  # 后端全量单元测试
pytest tests/test_storage_backend.py -q # 仅存储后端（9 项，不联网）
python analysis/log_analysis.py         # 生成日志/测试统计与可视化（输出至 analysis/output/）
```

任务分配对照实验（集中式合同网 vs IoA 自由协商，离线确定性仿真，40 场景）与对照/消融实验（固定评测集 `exp-ds-v4`、30 题 × 3 次重复、判定器版本与口径说明）的结论汇总在 `docs/文档汇编/IACP项目结论汇编.md`，复现脚本为 `iacp/scripts/team_allocation_benchmark.py`。规划子集上 IACP 编排与同提示词单次调用均为 87/90 = 96.7%（任务聚类 Bootstrap 95% CI [91.1%, 100%] 与 [93.3%, 100%]），裸模型为 37/90 = 41.1%（[28.9%, 53.3%]）；配对均值差显示编排减同提示词单次调用为 0.000（[-0.067, +0.056]），说明首轮质量提升主要来自质量维度提示词，审查—修复回路的增量价值是失败恢复：把 10 题小样本的 9 个失败方案全部恢复（9/9；第 9 个 `plan-divergence-01` 经确定性判定器修正为通过）。早期 10 题单次结果（10/10 vs 1/10）因区间过宽、且对题目构成敏感，不再作为对外引用。

测试规模：**后端 pytest 1897 passed / 0 skipped，行覆盖率 100%（16576 statements / 0 missing）、分支覆盖率 96.12%（5072 branches / 197 半分支）**（2026-12-11 全量口径，`--cov-branch`，单机 15 分 31 秒，结论汇总见 `docs/文档汇编/IACP项目结论汇编.md`）；另有**独立包 `iacp/agents` + `backend/scripts` 337 项用例、覆盖率 97%**，按独立口径统计与门禁（见上一节）。

口径说明：行覆盖率按 coverage 默认口径统计，**88 处 `# pragma: no cover` 标记的防御分支（进程退出兜底、平台不可达的降级分支等）不计入分母**；分支覆盖率是 `--cov-branch` 下「条件分支被走过两个方向」的比例，未走全的分支主要集中在异常兜底与并发竞速的少数路径（如 `execution_engine`、`group_negotiation` 的重试分支）。复测命令：

```bash
cd iacp/backend
TEST_DATABASE_URL=... TEST_REDIS_URL=... \
  pytest tests --cov=app --cov-branch --cov-report=term-missing
```

覆盖自愈、结果校验、存储后端、邮件通知与投递留痕、安全与权限、审计与角色变更、负载调度、并行竞速与冲突台账、上传路由与分片上传、密码生命周期、TOTP 防重放、JWT 轮换、zip 内容级检测与回收站及健康信息脱敏、双执行面路由与 Outbox/幂等/Checkpoint 恢复、知识条目可见性 ACL 与污染检测、用户自建智能体的进程托管（令牌落库与心跳鉴权、数量闸门、端口重试、退出回收）等场景。通过情况与耗时以本机或 CI 当次输出为准，Chroma/Redis 预热状态会影响耗时。质量基线补充：关键端点延迟（`scripts/perf_baseline.py` 可复测）、LLM 代理压测（`scripts/llm_loadtest.py`，输出 QPS/P50/P95/失败率；`--stub` 为仅传输链路的本地桩口径）、意图解析评测（`scripts/intent_benchmark.py` + 30 条标注集，输出四维通过率与 95% CI，`--live` 需模型凭据）、`build_changes` 的 27/27 变异测试结论与双执行面设计均汇总在 `docs/文档汇编/IACP项目结论汇编.md`。

### 独立包测试（agents / scripts）

`iacp/agents`（10 个智能体入口 + `shared/agent_server.py` / `bootstrap.py`，以独立镜像 `iacp-agents` 部署）与 `backend/scripts`（19 个运维/CI 脚本）不是后端业务代码，因此**不并入** `--cov=app`：混在一起统计会让 100% 的后端 app 被未覆盖的运维代码稀释到 90% 上下。两套口径分开统计、各自设门禁。

```bash
cd iacp/backend
pytest tests_ops -q --cov=../agents --cov=scripts --cov-branch --cov-report=term
# 337 passed / 0 skipped，行覆盖率 98.6%、分支+行合计 97%，CI 门禁 ≥95%
```

- 用例不依赖数据库 / Redis / 外部服务：DB 会话、httpx、subprocess、SMTP、ChromaDB 全部打桩，CI 里无需额外 service 容器。
- 智能体侧覆盖：信封鉴权与 `/task`、`/cancel`、`/task/stream`（SSE 增量与错误映射）、`/group/speak` 的行为，注册 → 专属令牌落盘 → 心跳退避/重注册，10 个入口的 `AgentSpec`、端口唯一性与"被 import 时不启动服务"。
- 脚本侧覆盖：pg/chroma 备份的保留与校验（拒绝恢复被篡改快照）、OSS 归档的退出码、审计链重建、worker 探针、性能基线与全链路验收的输出口径、LLM 压测脚本的时延/失败率口径与退出码、技能库导入的 upsert 语义、IaC 校验脚本的资源/入向/加密/标签规则命中，以及 terraform 存在时的 `fmt` / `validate` / mock 计划断言的执行口径。
- 4 个会在**导入时**直接执行破坏性 SQL 的脚本（`cleanup_r36_users`、`create_ci_scratch_db`、`reset_audit_chain`、`fix_audit_chain_canonical`）补了 `if __name__ == "__main__":` 守卫：`python scripts/x.py` 行为不变，但被 import 时不再动库。
- 唯一可能跳过的是 `aiosmtpd` 本机调试服务器用例（该依赖未列入 `requirements.lock`，仅在装了它的本机执行），其余邮件链路用例都走打桩。

### 前端组件测试（Vitest + Testing Library）

```bash
cd iacp/frontend
npm test                # = vitest run
npm run test:watch      # 监听模式
npm run test:coverage   # 生成 coverage/
```

- 配置在 `vitest.config.ts`：`environment: jsdom`、`setupFiles: src/test/setup.ts`、用例匹配 `src/**/*.test.{ts,tsx}`。
- `src/test/setup.ts` 注册 jest-dom 断言、注入 `matchMedia` 与 `ResizeObserver` 桩（antd 响应式组件与 React Flow 在 jsdom 下必需）、每例后清空 `localStorage`。
- 测试目录被 `tsconfig.json` 的 `exclude` 排除，`tsc -b` 生产构建不受影响。
- 测试规模：**37 个测试文件、604 项用例**，`npm test` 与 `npm run test:coverage` 全绿；覆盖率 statements 99.90% / branches 99.07% / functions 97.86% / lines 99.90%，均高于 97/95/97/97 门禁；推荐使用 Node.js 22 LTS，与 CI 环境一致。
  - `src/__tests__/`（11 个文件 / 171 项）：`api.test.ts`（85）接口层契约与错误分支、`appShell.test.tsx`（23）路由与布局、`i18nExtra.test.ts`（16）文案覆盖、`useTaskNotifications.test.ts`（15）通知降级、`uploader.test.ts`（13）分片上传、`types.test.ts`（6）、`tokenStore.test.ts`（5）、`useDraft.test.ts`（4）离线草稿、`i18nRuntime.test.ts`（2）、`monacoSetup.test.ts` / `main.test.ts`（各 1）。
  - `src/pages/__tests__/`（19 个文件 / 358 项）：`Knowledge`（47）、`Users`（43）、`Projects`（38）、`Agents`（26）、`IdeEditor`（21）、`Health`（36）、`Intents`（19）、`Ops`（17）、`Login`（17）、`Executions` / `Tasks`（各 14）、`PermissionsPage` / `Skills`（各 12）、`Messages`（10）、`Examples`（9）、`ApiDocs` / `IntentManage`（各 8）、`ProTools`（6）、`Dashboard`（1）。
  - `src/components/__tests__/`（6 个文件 / 41 项）：`SecuritySettings`（17）、`GroupChat`（11）、`ErrorBoundary`（6）、`ArgoLogo`（3）、`GreekIcons` / `AriaLiveMirror`（各 2）。

### 首屏加载与分包

Vite 构建通过 manualChunks + 路由懒加载控制首屏体积：入口 chunk 约 210KB，
首屏必需资源约 1.56MB（index + antd + react-vendor + vendor）；Monaco 编辑器
（3.8MB + 语言 worker）与流程图画布（@xyflow，graph 124KB）拆为独立 chunk，
仅在进入对应路由（`/ide`、`/tasks`）时按需加载。口径详见
`docs/文档汇编/IACP项目结论汇编.md`（注意区分"入口 chunk"与"首屏总下载量"）。

### 静态检查（ESLint 9）

```bash
cd iacp/frontend
npm run lint       # eslint src e2e --max-warnings 0
npm run lint:fix
```

- 配置在 `eslint.config.js`（flat config）：`@eslint/js` + `typescript-eslint` recommended，叠加
  `react-hooks/rules-of-hooks`（error）与 `exhaustive-deps`（warn）。
- 检查范围为 `src` 与 `e2e`，`--max-warnings 0`：当前告警为 0，任何新增告警都会让 CI 失败。
- 可一次执行 `npm run verify`，依次完成 ESLint、Vitest 与生产构建。

### 端到端测试（Playwright）

```bash
# 需要先启动 8010 后端与 5173 前端，并存在 admin / demo_user 两个账号
cd iacp/backend && python scripts/seed_e2e_users.py
cd iacp/frontend && npm run e2e
```

- 配置在 `playwright.config.ts`：默认复用本机 Chrome（CI 用 `E2E_CHANNEL=chromium` 的 Playwright 浏览器），
  `webServer` 自动拉起 5173，`retries: 0`、`workers: 1`，失败保留 trace 与截图。
- 用例 **32 条、8 个文件**（`e2e/`），五组：
  - 功能 9 条：登录页空表单校验、中英文切换、管理员真实登录；用户列表与角色/状态标签、关键词过滤、
    管理员行禁用按钮置灰、禁用二次确认与取消；意图输入草稿刷新后恢复；意图提交 → 任务创建 → 执行启动 → 完成态展示。
  - 国际化 2 条（`i18n.spec.ts`）：登录页切换英文后残留中文为 0；15 个路由逐页英文模式残留中文为 0。
  - 无障碍 15 条（`a11y.spec.ts`）：14 个业务页 + 登录页，按 WCAG 2.1 A/AA 用 `@axe-core/playwright` 审计。
    全局 message 通知经 `AriaLiveMirror` 组件镜像到 `aria-live="assertive"` 区域供读屏播报。
  - 键盘 4 条（`keyboard.spec.ts`）：skip-link 跳转、菜单方向键、弹窗 Esc 关闭与焦点归还、纯键盘登录。
  - 移动端 2 条（`mobile.spec.ts`）：390×844 视口下登录页与项目页无横向溢出、侧栏自动收起、表格横向滚动。
- 登录与基础页面用例走真实 `/auth/login`（凭据由 HttpOnly Cookie 携带）；`fullchain.spec.ts` 仅对意图、任务、执行接口使用确定性桩数据，不依赖外部 LLM 与邮件通道。通过情况以当次 Playwright 输出为准。
- Ant Design 双字按钮会渲染成“登 录 / 恢 复 / 取 消”，用例统一用正则匹配，避免空格差异导致选择器失效。

### 全站国际化（i18n）

- 界面文案词典在 `src/locales/uiText.ts`（约 700 条），`src/i18nRuntime.ts` 按渲染后的文本节点与
  `placeholder/title/aria-label/alt` 查表替换，带数字的动态句式（计数、心跳、依赖列表等）由少量正则模式覆盖；
  缺失词条保留原文，`MutationObserver` 跟随异步渲染。
- `main.tsx` 把 antd `ConfigProvider` 的 `locale` 与当前语言联动（zhCN / enUS）。
- 示例页（Examples）的示例提示词、示例标题/描述/使用技巧与解析结果展示已整体纳入翻译层（243 个词条）；
  接口文档正文（Swagger 渲染内容）、导出数据与用户昵称属业务内容，仍以 `data-i18n-ignore` 显式排除。
- 当前口径：15 个页面英文模式可见文本节点残留中文为 0（数据区除外）。

### 任务终态邮件通知（SMTP）

- 新增 `app/services/email_notifier.py`：任务 completed / failed / cancelled 后，编排器调用
  `notify_task_terminal()`，在同一会话取负责人邮箱，`asyncio.create_task` + `asyncio.to_thread(smtplib)` 后台发送。
- 默认关闭，需同时设置 `NOTIFY_EMAIL_ENABLED`、`SMTP_ENABLED`、`SMTP_HOST`、`SMTP_FROM`；支持 465 隐式 SSL 与 587 STARTTLS。
- 用户可在页头昵称的“通知邮箱”弹窗设置地址：`PUT /api/v1/users/me/notification-email`，传空串关闭；注册表单也可选填邮箱。
- 可靠性：指数退避重试（次数与间隔可配），`SMTPRecipientsRefused` 视为退信不重试；每收件人小时级限流（Redis 计数，存储不可用时 fail-open）；每次投递在 `email_delivery_log` 留痕（状态、重试次数、related_task_id），失败不阻断编排。
- `tests/test_email_retry.py` 5 项、`tests/test_email_notify.py` 11 项用桩 SMTP 验证。

### 安全与权限（第 36 轮）

- **登录风控**：按 `username` 连续失败 3 次后要求一次性图形验证码（`GET /api/v1/auth/captcha` 返回 Pillow 生成的 4 位 PNG，答案仅存 Redis 300 秒，单 worker 内存兜底）；按 `username`（5 次 / 300 秒）、来源 IP（20 次 / 300 秒）与 `X-Device-Id` 设备指纹（10 次 / 300 秒）分别锁定，超限返回 429。
- **设备信誉与分级挑战**：按设备指纹维护信任分（Redis），新设备 / 低信誉设备登录时触发分级挑战（验证码升级 / 临时锁定），`/auth/trusted-devices` 可查看与移除已信任设备。
- **多因子认证（TOTP）**：`app/core/totp.py` 实现 RFC 6238，`/auth/mfa/status|setup|enable|disable` 管理绑定；密钥 Fernet 加密存 `users.mfa_secret`，启用后登录密码通过还需 6 位动态码；动态码经 Redis `SET NX EX 120` 单次消费，重复提交返回 401，存储不可用则 fail-closed 返回 503；支持一次性恢复码（遗失验证器时可自救），页头“安全设置”提供绑定、关闭、恢复码管理与登录密码修改界面。
- **JWT 密钥环与自动轮换**：用 `JWT_KEY_RING`（JSON）或 `backend/.jwt_keys.json` 维护带 `kid` 与 `created_at` 的多把密钥；文件密钥环由每日任务在超过轮换周期时自动生成新钥并保留旧钥校验，环境变量环仍需人工替换；密钥来源抽象为可插拔 KMS 接口（文件 / 环境变量两种内置实现）；`python scripts/rotate_jwt_key.py` 可手工切换。
- **认证边界**：浏览器请求经 HttpOnly Cookie 携带 JWT，脚本/CLI 可设 `AUTH_TOKENS_IN_BODY=true` 从响应体取 token 走 Bearer（默认关闭，避免脚本读取令牌）；旧静态 `API_TOKEN` 超级管理员路径已移除，避免绕过 MFA、用户禁用状态与审计。
- **结构化审计**：`audit_logs` 表记录操作人、动作、目标、详情、结果状态、IP 与 request_id；用户状态/角色、Agent 配置、运行模式变更保存字段级 before/after（敏感字段脱敏），业务对象同样留痕——项目改名（name diff）/删除/所有权转让/ACL 授予与撤销、知识条目删除、本体概念注册、知识整理产出与证据层清空均写入审计链；审计链带哈希链字段（逐条链式摘要，可检测篡改）并支持保留期清理任务，`GET /api/v1/audit-logs` 需 `audit:read` 权限；知识库证据层清空为全库破坏性操作，仅限管理员调用。
- **角色权限矩阵**：内置 `admin` / `ops_admin` / `biz_admin` / `user` 四类角色；`/api/v1/roles` 的角色增删改与用户角色分配仅 `admin` 可操作，管理员不能修改自己的角色，避免业务管理员自助提权；自定义角色写操作通过 Redis 频道 `iacp:roles:changed` 广播，各 worker 收到后重载进程缓存；`GET /api/v1/users/me` 返回 `permissions`，前端据此控制菜单，用户管理页可在全部可分配角色间调整并撤销 refresh token。
- **动态权限注册表与 ACL**：权限点与「路径 → 权限」映射已从代码常量迁入数据库，管理员可通过 `/api/v1/admin/permissions`、`/api/v1/admin/path-rules` 在线增删改（Redis 失效广播，无需重启）；项目支持资源级 ACL（`/api/v1/projects/{id}/acl`）：授权指定用户读写、临时授权（带过期时间）、所有权转让，前端提供权限管理页面。
- **密码生命周期**：注册与改密要求至少 8 位、同时含字母和数字、UTF-8 不超过 72 字节；`POST /api/v1/auth/change-password` 校验旧密码并撤销全部 refresh token；管理员可通过 `POST /api/v1/users/{user_id}/reset-password` 生成 `Tmp` 前缀临时密码，同样强制下线。
- **上传安全**：项目上传与 ZIP 解压统一做扩展名白名单（拒绝 exe 等可执行类型）；解压前做嵌套压缩包深度与可执行文件魔数检测（内容级递归防护）；配置 `CLAMAV_HOST` 后经 INSTREAM 协议调用 ClamAV，检出恶意内容返回 400，扫描器不可用返回 503（fail-closed），`backend/scripts/clamav_update.sh` 负责病毒库更新；超大文件走 `/api/v1/uploads` 分片通道，同样过白名单、单片 sha256、整文件 sha256 与总量/病毒校验，支持断点续传、取消后重选同文件续传与多文件顺序分片队列；超时未完成的分片会话与孤儿分片目录由维护循环按 `UPLOAD_SESSION_TTL_HOURS`（默认 24h）周期回收。
- **产物回收站**：项目删除进入回收站（本地 / OSS / 内存后端一致支持），管理员可 `restore` / `purge`；`storage.py` 归档语义保持不变。
- **调度与竞速**：`rank_candidates` 在 FAISS 语义分上叠加负载、容量、心跳陈旧惩罚、运行版本协商与 7 天在线成功率（Redis 计数，Beta 先验平滑避免低样本抖动）；`AGENT_RACE_ENABLED=true` 时同一子任务由多个 Agent 并行执行，按通过票数与警告数择优，并对互不冲突的 `files` 做结构化合并，同文件冲突写入冲突台账（`/api/v1/executions` 相关接口）供人工裁决；队列深度看板可自动恢复或暂停闲置 Agent 实例；无共识回退串行自愈。
- **备份**：`python scripts/chroma_backup.py backup --out backups/chroma.json` 导出向量与文档，`restore` 校验 SHA-256 后分批 upsert（默认拒绝覆盖已有集合，`--force` 才覆盖同 id），`verify` 子命令校验备份文件完整性；`python scripts/pg_backup.py backup` 调用 `pg_dump` 生成 gzip 逻辑备份，`list` 查看、`restore <文件> --yes` 恢复，默认保留 7 天；`docker-compose.yml` 内置 `backup` 服务可定时执行上述脚本。Windows 下自动回退到 `C:\Program Files\PostgreSQL\17\bin\pg_dump.exe`。
- **恢复演练**：`python scripts/restore_drill.py --latest --recreate --target-url postgresql://…/iacp_drill` 把 dump 恢复到隔离库（拒绝与源库同库），再比对 Alembic 版本、7 张核心表行数与审计哈希链，任一项失败退出码 1，`--json-out` 留档。除同宿主隔离实例外，已做过**虚拟机异机演练**：`wsl --import` 一个独立发行版（Alpine + PostgreSQL 17.12，独立内核与虚拟磁盘），`--target-url` 指向该 VM 的 `172.x.x.x:5432`，实测 dump 80 KB、建库 0.30s、恢复 0.32s、校验 0.60s、全流程 1.23s，7 张核心表 0 偏差、审计链 9 条 valid（结果 JSON 为本地留档 `iacp/experiments/results/drill-vm-wsl2.json`；该目录按 `.gitignore` 排除，不随仓库与交付包分发，复测用上文 `restore_drill.py` 命令即可重建）。真跨机房还需把 dump 搬到另一台物理/云主机，且端到端 RTO 要把 dump 传输时间算进去。

### 持续集成（GitHub Actions）

`.github/workflows/ci.yml` 定义五个作业，推送或 PR 到 `main` 时触发：

| 作业 | 内容 |
| --- | --- |
| `backend` | PostgreSQL 16 + Redis 7 服务容器，`alembic upgrade head` → `seed_skills.py`；独立库跑 `upgrade → downgrade base → upgrade` 迁移回滚往返校验；bandit 中高危 0 容忍；跑 `pytest tests --cov-branch`（覆盖率门禁 ≥ 98%，含分支） |
| `frontend` | Node 22，`npm ci` → `npm run lint` → `npm run test:coverage`（vitest 覆盖率阈值 97/95/97/97）→ `npm run build` |
| `deploy-config` | `docker compose config -q` + `python iacp/scripts/validate_manifests.py` 静态校验 Compose/K8s 清单 |
| `k8s-cluster` | 仅 main 推送/手动：kind 起**真实集群**，构建并导入三个镜像，`kubectl apply -k overlays/local` 后跑 `k8s_verify.py` 断言并归档证据 JSON |
| `e2e` | 同套服务容器，启动 uvicorn、`seed_e2e_users.py` 建账号，再跑 Playwright 并上传失败报告 |

本地与远端使用同一套命令。仓库还提供 `.pre-commit-config.yaml`（前端暂存文件 eslint/prettier + 后端 ruff）。
分支保护已在 GitHub 上以 Ruleset 启用（`Required CI`）：main 禁止删除与 force push，且 `backend` / `frontend` /
`e2e` 三个必需检查通过后更新才被接受；配置细则见 `docs/文档汇编/IACP项目结论汇编.md`。


`analysis/output/` 包含按智能体、模块、级别、标签等维度的统计报表（CSV）及图表（PNG）。`backend/logs/` 下的
`iacp_YYYY-MM-DD.log` 是 loguru 的运行日志（10 MB 轮转、保留 7 天），其中包含自动化测试执行期的记录，
统计时需注意与真实业务运行日志区分。

---

## 七、部署与公网演示

四条路线并存，按场景选：本机开发用 Docker Compose；公网演示用 cpolar 内网穿透；正式部署用阿里云五件套；
需要弹性伸缩与滚动发布时用 Kubernetes（kustomize base + overlays）。细则分别在
`iacp/deploy/cpolar/README.md`、`iacp/deploy/aliyun/README.md` 与 `iacp/deploy/k8s/base/README.md`，此处只列口径。

### 1. Docker Compose（本地依赖或全栈）

仅启动 PostgreSQL 与 Redis，配合本机 Python / Node 开发：

```bash
cd iacp
docker compose up -d postgres redis
docker compose ps
```

此时后端 `.env` 应显式配置为 `postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/iacp` 与 `redis://127.0.0.1:6379/0`。Redis 不可用时 `/health` 返回 `degraded`，断路器等链路会进入降级分支，演示前应确认 `redis=connected`。

构建并启动 Compose 全栈（PostgreSQL、Redis、Kafka、Neo4j、后端、独立 Worker、Nginx 主前端）：

```bash
cd iacp
docker compose up -d --build
```

Compose 默认设置 `EXECUTION_MODE=external`：`backend` 只做路由，`flash-worker` / `pro-worker`
独立执行任务，`outbox-relay` 负责把 Outbox 事件发到 Kafka，`notification-worker` 把 Pro 事件
转成与 Flash 一致的 WebSocket 消息。图同步 Worker 除消费 `ontology.changed` 外，还消费
`task.status_changed`，把 **Task → SubTask → Agent / File** 投影成执行图，并为意图解析提供
图关联文章/证据上下文；Neo4j 未启用或图查询失败时自动降级，不影响主链路。
默认入口为 `http://localhost`（可用 `WEB_PORT` 修改）。后端容器监听 8000，entrypoint 会先执行
Alembic 迁移再启动多 worker（Worker 容器不重复迁移）；宿主未映射 8010，API 由 Nginx 的 `/api`
反代。默认编排**不包含 5 个 Agent**，需要执行任务时须另行部署 Agent，并确保其 `PLATFORM_URL`
指向 Compose 入口、注册的 `AGENT_ENDPOINT` 能被 backend 容器访问；默认的
`http://localhost:8001`～`8005` 只适用于同主机进程，容器不能用它调用宿主机 Agent。公网或多人部署前必须设置持久化的 `JWT_SECRET_KEY`、`ENCRYPTION_KEY`、`BOOTSTRAP_ADMIN_TOKEN` 与 Agent 令牌。

### 2. 公网演示（cpolar，2 条隧道）

```powershell
$env:CPOLAR_AUTHTOKEN = "<你的 token>"
.\iacp\deploy\cpolar\start_tunnels.ps1 -BackendPort 8010   # 8000 被占用时改端口
python iacp\deploy\cpolar\verify_public_urls.py            # 逐条探活，期望 2/2
```

- 免费套餐隧道上限 **2 条**，因此只暴露 **后端 + 前端**；5 个 Agent（8001–8005）是内部服务，不对外暴露。
- 公网地址由 cpolar 随机分配（形如 `https://xxxx.r6.cpolar.cn`），每次重启会变；需要固定域名得在后台申请保留二级子域名。
- 前端 `vite.config.ts` 已加 `allowedHosts: ['.cpolar.cn', ...]`，否则非 localhost 的 Host 头会被 403。

### 3. 阿里云生产部署（ECS + RDS + Tair + OSS + NAS）

```bash
cd iacp/deploy/aliyun/terraform
cp terraform.tfvars.example terraform.tfvars   # 填地域、规格、密钥对、NAS 容量
terraform init && terraform plan                # 先看清规格与费用
```

- `terraform/`：VPC / vSwitch / 安全组 / ECS / RDS PostgreSQL 16 / Tair / OSS / NAS，`outputs` 直接给出 `DATABASE_URL`、Tair 密码、OSS 内网 endpoint、NAS 域名。
- `docker-compose.prod.yml`：web（nginx）+ backend + agents，外部 RDS/Tair，NAS 挂 `/mnt/iacp`。
- `scripts/preflight.py`：上线前自检（变量完整性、端口连通、OSS/NAS 可写、compose 可解析），`--offline` 仅查变量与文件。
- **执行说明**：本仓库提供 IaC 与生产编排；`terraform apply` 需在真实账号下执行（仓库不包含 AK/SK，避免计费），拿到凭据后按第三节执行即可。
- **没有账号时的校验**：`python iacp/scripts/validate_iac.py` 先跑 6 项静态规则，装了 terraform 再跑 `fmt -check` / `init -backend=false` / `validate` / `tests/*.tftest.hcl` 的 mock 计划断言（4 run / 14 assert），不需要 AK/SK、不发云端请求；它证明"配置会生成什么计划"，不证明账号权限与配额。

### 4. Kubernetes（生产编排 + 真实集群验证）

清单按 kustomize 标准拆成 `base/` 与 `overlays/`：`base` 保持生产口径，`overlays/prod` 追加镜像仓库与拉取凭据，
`overlays/local` 适配 kind（单副本、`ReadWriteOnce`、关 HPA 依赖、关 Secure Cookie）。本地真跑一遍：

```bash
kind create cluster --name iacp
# 与生产镜像同口径：不带 INSTALL_PRO_EXTRAS=1 会缺 aiokafka 等事件总线依赖，
# knowledge-worker / notification-worker 起来即崩
docker build --build-arg INSTALL_PRO_EXTRAS=1 -t iacp-backend:local -f iacp/backend/Dockerfile iacp/backend
docker build -t iacp-web:local -f iacp/frontend/Dockerfile iacp/frontend
# 三个镜像都要 load 进节点，否则本地 overlay 的 imagePullPolicy 会回源失败
kind load docker-image iacp-backend:local iacp-agents:local iacp-web:local --name iacp
kubectl apply -k iacp/deploy/k8s/overlays/local
python iacp/scripts/k8s_verify.py --namespace iacp --json-out k8s-evidence/kind.json
```

- `k8s_verify.py` 对**运行态**做只读断言（副本就绪、迁移 Job 成功、PVC Bound、Service/NetworkPolicy/HPA 存在、
  探针口径、优雅停机时限、Pod 名与 `/health/live` 的 instance 一致），失败退出码 1，证据可归档。
  证据默认写入 `k8s-evidence/`；该目录**不随仓库分发**（`.gitignore` 忽略，只保留说明），CI 以 Actions artifact 归档。
- 发布链路由 `.github/workflows/images.yml`（构建推 GHCR，tag `sha-<12>`）与 `deploy-k8s.yml`
  （注入 tag → apply → 等迁移 Job → `rollout status` → 失败回滚）组成，只在配置好 `KUBECONFIG` 的仓库启用。
- 本轮验证中发现并修复的真实问题：`infra-dev` 的 neo4j 因 kubelet 注入 `NEO4J_PORT_7687_TCP_PORT`
  被镜像当作配置项解析而启动失败，已在 Pod 上加 `enableServiceLinks: false`；`bitnami/kafka:3.7` 标签已不存在，
  改用官方 `apache/kafka`。这类问题静态 YAML 校验永远发现不了，只能靠真集群暴露。
- 记录与实际输出见 `docs/文档汇编/IACP项目结论汇编.md`。

### 5. 存储后端

```env
STORAGE_BACKEND=local          # local 写本地/挂载盘；oss 走阿里云 OSS
# PROJECTS_ROOT=/mnt/iacp/projects
# OSS_ENDPOINT=https://oss-cn-beijing-internal.aliyuncs.com
# OSS_BUCKET=iacp-artifacts-xxxx
OSS_PREFIX=iacp/
```

`app/services/storage.py` 提供写入 / 读取 / 预签名 / 越界拒绝 / 只读降级 / 目录归档；`/health` 的 `storage`
字段只报告当前后端与 `writable`，不暴露绝对路径。产物根统一由 `app/core/paths.py` 的 `projects_root()` 解析，
本地默认 `backend/uploads/projects`，生产指向 NAS。归档命令：`python scripts/archive_to_oss.py --project <id>`。

### 6. 前后端连接契约（上线自检）

前端不使用环境变量拼后端地址：所有请求都走同源相对路径，由开发代理或 nginx 转发，因此不存在跨域拼 URL 的问题。

| 链路 | 前端实现 | 转发 / 后端 | 关键约束 |
| --- | --- | --- | --- |
| REST | axios `baseURL: '/api/v1'`、`withCredentials` | 开发：Vite `server.proxy` → `VITE_BACKEND_ORIGIN`（默认 `http://localhost:8010`）；生产：nginx `location /api/` → `backend:8000` | 同源部署；CORS 只在脚本直连后端时才需要 |
| 登录态 | HttpOnly `iacp_access_token` / `iacp_refresh_token`，`Path=/` | 401 时前端调 `/auth/refresh` 静默续期后重放原请求 | 生产 `COOKIE_SECURE=true` 必须配 HTTPS，否则 Cookie 不会写入 |
| WebSocket | `ws(s)://<当前 host>/api/v1/ws`，凭同源 Cookie 认证 | 开发代理 `ws: true`；nginx `location /api/v1/ws` 升级；K8s Ingress 单独指向 `iacp-websocket` | 服务端每 10s 下发 `ping`，前端需回 `pong`；90s 无客户端数据会主动断开并触发重连 |
| CSRF | 写请求由浏览器自动带 `Origin` | 后端 `OriginGuardMiddleware` 校验 Origin/Referer | 生产只认 `CORS_ORIGINS` / `FRONTEND_BASE_URL`，不再信任请求 Host；对外域名或端口变了必须同步配置，否则页面能开、所有写请求 403 |
| 上传 | ≤20MB 走 FormData；大文件按 8MB 分片（断点续传） | 后端单请求总量 50MB、单片 8MB、分片会话总量 200MB | nginx `client_max_body_size` 与 Ingress `proxy-body-size` 已设为 64m，给 multipart 边界留余量；超限由后端返回可读 JSON |
| 长任务 | 意图解析/知识整理/续跑使用 600s 超时 | nginx `proxy_read_timeout 620s` | 代理超时必须大于客户端超时，否则出现"前端还在等、nginx 先 504" |
| 接口文档 | 尝试读取 `/openapi.json` | 生产 nginx 与后端均关闭文档 | 取不到时自动回退到内置离线接口清单，不影响页面 |

上线前逐项确认：

1. 浏览器地址与 `CORS_ORIGINS`（或 `FRONTEND_BASE_URL`）**完全一致**（scheme、域名、端口都要一致）。
2. 改过 `WEB_PORT` 时同步设置 `FRONTEND_BASE_URL`，否则通知邮件里的"查看执行"会跳到错误地址。
3. K8s 部署确认 Ingress 带 `nginx.ingress.kubernetes.io/proxy-body-size: "64m"`（ingress-nginx 默认仅 1MB）。
4. HTTPS 环境必须 `COOKIE_SECURE=true`，且 nginx/Ingress 已终止 TLS。

---

## 八、说明

- 后端默认数据库为 PostgreSQL；SQLite 仅用于轻量单测（`create_all`），`alembic upgrade head` 需要 PostgreSQL（`ALTER COLUMN` 等不受 SQLite 支持，见 `docs/文档汇编/IACP项目结论汇编.md`）。
- RAG 模型默认通过 `HF_ENDPOINT=https://hf-mirror.com` 镜像加速下载，海外部署可覆盖该环境变量。
- 知识库四层存储：RAG 证据向量存于 ChromaDB（`chroma_db/`），LLMWiki 知识条目存于 `knowledge_articles` 表（含 `visibility` / `project_id` / `team_id` / `content_hash` 列），Ontology 业务概念存于 `ontology_concepts` 表，团队存于 `teams` 表（成员见 `users.team_id`），Neo4j 图关联存于图库并可从 PostgreSQL/事件日志重建。
- 主前端默认运行于 `http://localhost:5173`（含项目 IDE 路由 `/ide`），后端 CORS 默认允许该开发地址（`CORS_ORIGINS` 可覆盖）。
- 项目上传文件保存在 `iacp/backend/uploads/`，与 `logs/`、`chroma_db/` 一样属于运行产物；项目产物根统一由 `app/core/paths.py` 的 `projects_root()` 解析（`IACP_PROJECTS_ROOT` > `PROJECTS_ROOT` > 默认 `uploads/projects`），生产环境指向 NAS 挂载。
- 存储可在本地盘与阿里云 OSS 之间切换（`STORAGE_BACKEND`），`/health` 会返回 `storage` 字段（后端、`writable`，不含路径）；二者不一致时状态为 `degraded`。
- 项目 IDE 已并入主前端（`/ide`），与其余页面共用同一 HttpOnly Cookie 登录态，不再维护第二套 API/登录/编辑器代码。
- 已提交到 Git 的历史构建产物（`venv/`、`node_modules/`、`dist/`、`*.db`、`.env`）已移出版本控制，配置文件模板见 `iacp/backend/.env.example`。
- **交付与打包**：目录本身含 `venv`/`node_modules`/`uploads`/`logs` 等运行产物（约 4.2 GB），不要直接压缩外发。用 `python iacp/scripts/make_delivery.py`（先 `--list` 看清单）生成只含源码的 zip，脚本会剔除依赖目录、运行产物与 `.env`、`.jwt_secret`、`*.db` 等敏感文件，并在压缩后解包复查。交付前的密钥轮换清单、接收方启动步骤与已知限制见 [`docs/交付说明.md`](docs/交付说明.md)。

---

## 九、许可证

本项目采用 [MIT License](LICENSE)，允许复用、修改与商用，保留版权与许可声明即可。

随仓库分发的第三方内容（运行时依赖、`iacp/backend/skills/` 下的内置技能包、字体与图标）的来源与许可状态见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。内置技能包来自两个上游仓库（nextlevelbuilder 的设计类技能、
obra/superpowers 的工程类技能），均为 MIT；作者分发时未逐个目录带许可文件，本仓库已在
`iacp/backend/skills/` 下按上游补齐 `LICENSE-nextlevelbuilder.txt` 与 `LICENSE-obra-superpowers.txt`（原文逐字复制）。

