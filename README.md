# IACP — 多智能体协同编程系统

> Intelligent Agent Collaboration Platform
> 一个基于大语言模型（LLM）的多智能体协同编程平台。用户用自然语言描述软件开发需求，系统自动完成 **意图解析 → 任务编排（DAG）→ 多智能体协同执行 → 自愈容错 → 知识沉淀**，最终产出可用的代码、测试、审查报告与文档。
---

## 一、整体架构

```
                     ┌─────────────────────────────────────────────────┐
   自然语言需求 ──▶    │              IACP Backend (FastAPI)             │
                     │                                                 │
                     │  意图解析  →  任务编排(DAG)  →  执行引擎            │
                     │  IntentParser  TaskOrchestrator  ExecutionEngine│
                     │       │              │               │          │
                     │  三层知识库      自愈/容错        IoA 协议         │
                     │ (RAG/LLMWiki/  (断路器/降级)   (REQUEST/INFORM)   │
                     │  Ontology)                                        │
                     └───────────┬────────────────────────┬───────────┘
                                 │ IoA Envelope (HTTP)     │
              ┌──────────────────┼──────────────┬─────────┴──────────┐
              ▼                  ▼              ▼                    ▼
          CodeAgent          TestAgent     ReviewAgent            DocAgent
          (代码生成)          (测试生成)       (代码审查)            (文档生成)
              └──────────────────┴──────────────┴────────────────────┘
                                 调用各自配置的 LLM
```

### 核心机制

- **意图转译五元组**：将自然语言解析为「目标 / 约束 / 资源 / 优先级 / 验证条件」结构化 JSON，并提取语义上下文（领域、术语、非功能约束、置信度）。
- **任务编排 DAG**：将子任务构建为有向无环图，自动校验依赖合法性与环检测，按拓扑顺序调度执行。
- **IoA 通信协议**（Internet of Agents）：编排器与智能体之间使用统一消息信封（`REQUEST / INFORM / QUERY / REJECT` 等语用行为）通信。
- **自愈与容错**：基于 Redis 的断路器（CLOSED → OPEN → HALF_OPEN）、同类型智能体故障转移、任务降级（full_cycle → code_only → description_only）、自适应重试。
- **三层知识库**：RAG（ChromaDB + sentence-transformers）负责找依据，索引历史执行产物并做语义检索；LLMWiki 负责整理知识，用 LLM 把零散证据去重/合并/结构化；Ontology 负责对齐业务，维护业务概念、术语与层级关系。三层协同为意图解析与执行提供上下文增强。
- **多模型支持**：智能体侧支持 OpenAI 兼容 与 Anthropic Messages 两种 API 格式，可按提供商配置不同模型。

---

## 二、技术栈

| 层 | 技术 |
| --- | --- |
| Web 框架 | FastAPI + Uvicorn |
| 前端 | React 18 + Vite + TypeScript + Ant Design + React Flow（DAG 可视化）+ Monaco Editor |
| ORM / 数据库 | SQLAlchemy (async) + PostgreSQL（默认）/ SQLite（开发）+ Alembic 迁移 |
| 缓存 / 状态 | Redis（断路器、任务取消、心跳） |
| 向量检索 | ChromaDB + sentence-transformers + faiss-cpu（FAISS 用于智能体发现） |
| 知识库 | 三层架构：RAG 证据层 + LLMWiki 知识整理层 + Ontology 业务本体层 |
| LLM 接入 | OpenAI SDK / Anthropic（多模型可配置） |
| 认证 | JWT（access / refresh token）+ bcrypt + 字段加密（cryptography）|
| 日志 | loguru（按天轮转，保留 7 天） |
| 测试 | pytest + pytest-asyncio |
| 容器化 | Docker Compose（本地 PostgreSQL + Redis） |

---

## 三、目录结构

```text
毕设(最终版)/
├── iacp/                            # 平台核心：后端服务 + 智能体微服务
│   ├── backend/
│   │   ├── app/
│   │   │   ├── api/v1/              # REST + WebSocket 路由
│   │   │   │   ├── auth.py users.py agents.py intents.py tasks.py
│   │   │   │   ├── executions.py skills.py projects.py knowledge.py
│   │   │   │   └── messages.py config.py websocket.py router.py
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
│   │   │   │   ├── knowledge_base.py       # 三层知识库编排器
│   │   │   │   ├── agent_discovery.py      # 智能体注册与发现
│   │   │   │   ├── sanitize.py             # 消息落库脱敏
│   │   │   │   ├── skill_loader.py llm_client.py validator.py
│   │   │   │   └── jwt_utils.py auth_middleware.py redis_client.py
│   │   │   ├── models/              # SQLAlchemy 模型
│   │   │   ├── schemas/             # Pydantic 模型
│   │   │   ├── services/            # 业务服务层
│   │   │   └── config.py main.py
│   │   ├── analysis/                # 日志/测试统计分析与可视化（output/ 为产物）
│   │   ├── tests/                   # 单元测试
│   │   ├── migrations/              # Alembic 迁移脚本
│   │   ├── uploads/                 # 项目上传文件（运行产物）
│   │   ├── chroma_db/               # ChromaDB 向量库持久化（运行产物）
│   │   ├── logs/                    # 按天轮转日志（运行产物）
│   │   ├── venv/                    # backend 专用虚拟环境（运行产物）
│   │   ├── iacp.db                  # 开发用 SQLite 数据库（运行产物）
│   │   └── requirements.txt   requirements.lock.txt   alembic.ini   .env.example
│   ├── agents/
│   │   ├── shared/agent_server.py   # 统一智能体 HTTP 服务端 + Prompt 库
│   │   ├── shared/bootstrap.py      # 智能体注册/心跳/启动统一引导
│   │   ├── code_agent/main.py       # 代码生成 (8001)
│   │   ├── test_agent/main.py       # 测试生成 (8002)
│   │   ├── review_agent/main.py     # 代码审查 (8003)
│   │   ├── doc_agent/main.py        # 文档生成 (8004)
│   │   └── plan_agent/main.py       # 任务规划 (8005)
│   ├── frontend/                    # React + Vite 主前端（ARGO 主题，含登录页）
│   ├── ide-frontend/                # 项目 IDE 前端（Monaco 编辑器）
│   ├── agents.json                  # 智能体注册清单
│   ├── launch_agents.py             # 按 agents.json 一键启动全部智能体
│   └── docker-compose.yml           # 本地 PostgreSQL + Redis 依赖
├── picture/                         # 页面配图资源
├── 项目论文/                        # 论文与配图
├── .trae/                           # Trae IDE 工程配置与技能库
│   └── skills/                      # 内置 Skill 集合（每个子目录含 SKILL.md）
│       ├── banner-design/                   # 横幅/Banner 设计
│       ├── brainstorming/                   # 需求/设计头脑风暴
│       ├── brand/                           # 品牌识别与文案
│       ├── chinese-thesis-workbench/        # 中文本科论文标准化工作台
│       ├── design/                          # 综合设计能力
│       ├── design-system/                   # 设计令牌与组件规范
│       ├── dispatching-parallel-agents/     # 并行子代理调度
│       ├── executing-plans/                 # 执行实施计划
│       ├── finishing-a-development-branch/  # 收尾开发分支（合并/PR）
│       ├── karpathy-guidelines/             # 编码行为准则
│       ├── pptxgenjs/                        # PptxGenJS 生成 PPTX 技能与示例
│       ├── receiving-code-review/           # 接收代码评审反馈
│       ├── requesting-code-review/          # 发起代码评审
│       ├── slides/                          # 策略型 HTML 演示
│       ├── subagent-driven-development/     # 子代理驱动开发
│       ├── systematic-debugging/            # 系统化调试
│       ├── test-driven-development/         # 测试驱动开发
│       ├── ui-styling/                      # UI 样式（shadcn/Tailwind）
│       ├── ui-ux-pro-max/                   # UI/UX 设计智能
│       ├── using-git-worktrees/             # 使用 git worktree 隔离工作区
│       ├── using-superpowers/               # 技能发现与使用
│       ├── verification-before-completion/  # 完成前验证
│       ├── writing-plans/                   # 编写实施计划
│       └── writing-skills/                  # 编写/校验 Skill
├── .venv/                           # 项目级 Python 虚拟环境
```

---

## 四、快速开始

### 1. 环境要求

- Python 3.12+
- Redis（自愈、心跳、任务状态依赖）
- PostgreSQL（生产）或直接使用内置 SQLite（开发，`iacp.db`）
- 可用的 LLM API Key（OpenAI 兼容或 Anthropic）

> 也可在 `iacp/` 下执行 `docker compose up -d` 一键启动 PostgreSQL 与 Redis；
> 该 compose 的数据库连接串为 `postgresql+asyncpg://iacp:iacp_dev@localhost:5432/iacp`。

### 2. 安装依赖

```bash
cd iacp/backend
python -m venv venv
.\venv\Scripts\activate        # Windows PowerShell
pip install -r requirements.txt
```

### 3. 配置环境变量（`iacp/backend/.env`）

```env
# 数据库
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/iacp
REDIS_URL=redis://localhost:6379/0

# 安全
ENCRYPTION_KEY=<Fernet 密钥，44 字符>
# 留空或保持默认值时，首次启动会自动生成 backend/.jwt_secret 随机密钥
JWT_SECRET_KEY=<随机密钥>

# CORS（前端地址）
CORS_ORIGINS=http://localhost:5173

# Agent 自注册/心跳共享令牌（Agent 进程需设置同名变量）
# 仅用于首次注册；注册成功后后端会为每个 Agent 下发专属令牌（加密存储、只返回一次），
# 后续心跳与 /task 校验优先使用专属令牌。
# 留空时后端拒绝匿名自注册，只能由管理员账号在 UI 中注册 Agent
AGENT_TOKEN=<随机字符串>

# 编排器调用 Agent /task 的令牌（Agent 进程需设置同名变量）
# 留空时回退使用 AGENT_TOKEN
AGENT_TASK_TOKEN=<随机字符串>

# 首个管理员注册引导令牌（可留空）
# 配置后，系统首个注册用户必须携带匹配的 X-Bootstrap-Token 才能成为管理员
BOOTSTRAP_ADMIN_TOKEN=
```

> 生产/答辩环境建议使用锁定依赖安装：`pip install -r requirements.lock.txt`。
> 数据库结构只由 Alembic 管理，首次部署或换库后必须执行 `alembic upgrade head`（当前 head：`9b0c1d2e3f4a`）；应用启动时只会检查表是否齐全，不再自动建表。

生成 Fernet 密钥：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

智能体侧通过环境变量选择模型提供商：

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
uvicorn app.main:app --reload --port 8000
```

- 健康检查：`GET http://localhost:8000/health`
- API 文档（Swagger）：`http://localhost:8000/docs`
- 所有业务接口前缀：`/api/v1`
- 首次启动后访问前端 `/login` 注册：**系统首个注册用户自动成为管理员**，后续注册用户为普通用户。
- 数据隔离：项目、意图、任务按创建者隔离；普通用户只能看到/操作自己的数据，管理员可查看全部。历史数据（`owner_id` 为空）仅管理员可见。
- 知识库、技能库、智能体配置为全局共享资源：所有用户可读，只有管理员可写。

### 5. 启动智能体（按需逐个启动）

```bash
cd iacp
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

各 Agent 的模型配置（`LLM_PROVIDER`、`*_API_KEY`、`*_MODEL`）由 **Agent 本地环境变量 / .env** 提供，后端不再向 Agent 下发明文密钥。未配置 `AGENT_TOKEN` 时匿名自注册会被拒绝，可由管理员登录后在「智能体管理」页面注册。

推荐用 `launch_agents.py` 统一启动：在 `agents.json` 为每个 Agent 填 `"provider": "deepseek"`，并在 `backend/.env` 配置 `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL`（可加 `DEEPSEEK_BASE_URL`），启动脚本会自动把 `LLM_PROVIDER` 等变量注入子进程，避免 Agent 因缺少模型配置而先失败重试：

```powershell
cd iacp
python launch_agents.py
```

`agents.json` 的 `provider` 为空时，`launch_agents.py` 会回退读取当前 shell 的 `LLM_PROVIDER`；若 `backend/.env` 中没有对应 `*_API_KEY` / `*_MODEL`，会打印警告，此时需在 Agent 本地 `.env` 中自行配置。

若 `plan_agent` 在线，创建任务时会先执行规划节点（`plan_0`），其规划结果作为后续子任务的依赖上下文注入 DAG；未启动 `plan_agent` 时沿用内置任务编排。

各智能体的注册信息见 [`iacp/agents.json`](iacp/agents.json)。

---

## 五、API 概览（`/api/v1`）

| 路由 | 功能 |
| --- | --- |
| `health` | 健康检查（`GET /health` 与 `GET /api/v1/health`） |
| `auth` / `users` | JWT 登录、刷新令牌、用户管理 |
| `agents` | 智能体注册、发现、心跳、状态查询 |
| `intents` | 自然语言意图解析 |
| `tasks` | 任务（DAG）创建、查询、取消 |
| `executions` | 执行编排与结果获取 |
| `skills` | 技能加载与管理 |
| `projects` | 项目维度管理（含文件树、文本预览、二进制文件下载） |
| `knowledge` | 三层知识库（RAG 检索 / LLMWiki 整理 / Ontology 本体） |
| `messages` | IoA 消息记录 |
| `config` | 模型/系统配置 |
| `websocket` | 执行过程实时推送 |

---

## 六、测试与分析

```bash
cd iacp/backend
pytest                                  # 运行单元测试
python analysis/log_analysis.py         # 生成日志/测试统计与可视化（输出至 analysis/output/）
```

`analysis/output/` 包含按智能体、模块、级别、标签等维度的统计报表（CSV）及图表（PNG）。

---

## 七、说明

- 本项目为毕业设计成果，后端默认数据库为 PostgreSQL，开发环境亦可使用内置 SQLite（`iacp/backend/iacp.db`）。
- RAG 模型默认通过 `HF_ENDPOINT=https://hf-mirror.com` 镜像加速下载，海外部署可覆盖该环境变量。
- 知识库三层存储：RAG 证据向量存于 ChromaDB（`chroma_db/`），LLMWiki 知识条目存于 `knowledge_articles` 表，Ontology 业务概念存于 `ontology_concepts` 表。
- 前端运行于 `http://localhost:5173`，后端已通过 CORS 放行该地址。
- 项目上传文件保存在 `iacp/backend/uploads/`，与 `logs/`、`chroma_db/` 一样属于运行产物。
- 项目 IDE（`iacp/ide-frontend`）与主前端同源部署，共用 `localStorage` 中的 `iacp_access_token` 登录态；未登录访问会跳转 `/login`。
- 已提交到 Git 的历史构建产物（`venv/`、`node_modules/`、`dist/`、`*.db`、`.env`）已移出版本控制，配置文件模板见 `iacp/backend/.env.example`。
