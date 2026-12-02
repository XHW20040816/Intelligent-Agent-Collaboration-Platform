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
| 日志 | loguru（按 10 MB 轮转，保留 7 天，落 `backend/logs/iacp_YYYY-MM-DD.log`） |
| 测试 | pytest + pytest-asyncio（后端 45 个测试文件、401 项用例）；Vitest + Testing Library（前端 7 个测试文件、21 项用例）；Playwright 端到端 24 条（功能/国际化/axe/键盘） |
| 存储 | 本地磁盘 / 阿里云 OSS（预签名下载）+ NAS 挂载（`PROJECTS_ROOT`） |
| 容器化 / 部署 | Docker Compose（本地 PostgreSQL + Redis）、Nginx（`deploy/nginx`）、Terraform（`deploy/aliyun`） |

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
│   │   │   │   ├── jwt_utils.py auth_middleware.py redis_client.py
│   │   │   │   ├── concurrency.py          # 并发闸门（排队/超时/快照）
│   │   │   │   └── paths.py                # PROJECTS_ROOT 产物根路径
│   │   │   ├── models/              # SQLAlchemy 模型
│   │   │   ├── schemas/             # Pydantic 模型
│   │   │   ├── services/            # 业务服务层（含 storage.py：local/OSS 双后端）
│   │   │   └── config.py main.py
│   │   ├── analysis/                # 日志/测试统计分析与可视化（output/ 为产物）
│   │   ├── scripts/                 # 运维脚本（archive_to_oss.py、pg_backup.py、rotate_jwt_key.py）
│   │   ├── tests/                   # 单元测试（45 个 test_*.py、401 项用例）
│   │   ├── migrations/              # Alembic 迁移脚本
│   │   ├── uploads/                 # 项目上传文件（运行产物）
│   │   ├── chroma_db/               # ChromaDB 向量库持久化（运行产物）
│   │   ├── logs/                    # loguru 运行日志，10 MB 轮转、保留 7 天（运行产物）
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
│   ├── frontend/                    # React + Vite 主前端（ARGO 主题；含登录/注册、用户管理、i18n、离线草稿、任务通知；Vitest 见 src/**/__tests__）
│   ├── ide-frontend/                # 项目 IDE 前端（Monaco 编辑器）
│   ├── agents.json                  # 智能体注册清单
│   ├── launch_agents.py             # 按 agents.json 一键启动全部智能体
│   ├── deploy/
│   │   ├── nginx/default.conf       # 生产前端静态资源 + /api 反代 + /ws 升级
│   │   ├── cpolar/                  # 公网演示：2 条隧道模板 + 启停/探活脚本（见其 README）
│   │   ├── aliyun/                  # 阿里云：terraform(ECS/RDS/Tair/OSS/NAS) + 生产 compose + 预检
│   │   └── systemd/iacp-agents.service   # Agent 进程守护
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
- Node.js 20.19+ 或 22.12+（前端构建与开发服务器要求）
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
DATABASE_URL=postgresql+asyncpg://iacp:iacp_dev@localhost:5432/iacp
REDIS_URL=redis://localhost:6379/0

# 安全
ENCRYPTION_KEY=<Fernet 密钥，44 字符>
# 留空或保持默认值时，首次启动会自动生成 backend/.jwt_secret 随机密钥
JWT_SECRET_KEY=<随机密钥>

# CORS（主前端与独立 IDE 前端地址）
CORS_ORIGINS=http://localhost:5173,http://localhost:5174

# 后端意图解析模型（数据库 Agent 模型配置不可用时回退）
# 优先级：数据库中已配置模型的 Agent > 以下后端环境变量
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

# 首个管理员注册引导令牌（可留空）
# 配置后，系统首个注册用户必须携带匹配的 X-Bootstrap-Token 才能成为管理员
BOOTSTRAP_ADMIN_TOKEN=
```

> 生产/答辩环境建议使用锁定依赖安装：`pip install -r requirements.lock.txt`。
> 数据库结构只由 Alembic 管理，首次部署或换库后必须执行 `alembic upgrade head`（当前 head：`e5f6a7b8c9d0`）；应用启动时只会检查表是否齐全，不再自动建表。

生成 Fernet 密钥：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

后端意图解析优先使用数据库中配置了模型的 Agent 配置；数据库配置均不可用时，回退到上述 `LLM_PROVIDER`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_FORMAT` 后端环境变量。该配置只用于后端意图解析，不会替代 Agent 执行模型配置。

Agent 执行侧必须通过进程环境变量选择模型提供商（也可由 `launch_agents.py` 从 `backend/.env` 读取后注入子进程）：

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
uvicorn app.main:app --reload --port 8010
```

- 健康检查：`GET http://localhost:8010/health`
- API 文档（Swagger）：默认关闭；本地调试在 `.env` 设 `DOCS_ENABLED=true` 后访问 `http://localhost:8010/docs`
- 所有业务接口前缀：`/api/v1`
- 首次启动后访问前端 `/login` 注册：**系统首个注册用户自动成为管理员**，后续注册用户为普通用户。
- 数据隔离：项目、意图、任务按创建者隔离；普通用户只能看到/操作自己的数据，管理员可查看全部。历史数据（`owner_id` 为空）仅管理员可见。
- 知识库、技能库、智能体配置为全局共享资源：所有用户可读，只有管理员可写。

### 5. 安装前端依赖并启动两套前端

主前端（`iacp/frontend`，默认端口 **5173**）：

```bash
cd iacp/frontend
npm ci
npm run dev
```

独立项目 IDE（`iacp/ide-frontend`，当前 `vite.config.ts` 配置为 **5174**；实际端口以该配置为准）：

```bash
cd iacp/ide-frontend
npm ci
npm run dev
```

两套前端需分别启动。主前端访问 `http://localhost:5173`；独立 IDE 的访问端口以其 `vite.config.ts` 中的 `server.port` 为准。

### 6. 启动智能体（按需逐个启动）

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

各 Agent 的执行模型配置（`LLM_PROVIDER`、`*_API_KEY`、`*_MODEL` 等）必须通过进程环境变量或 `launch_agents.py` 注入；Agent 启动器不会自动读取 Agent 本地 `.env`，后端也不会向 Agent 下发明文密钥。未配置 `AGENT_TOKEN` 时匿名自注册会被拒绝，可由管理员登录后在「智能体管理」页面注册。

推荐用 `launch_agents.py` 统一启动：在 `agents.json` 为每个 Agent 填 `"provider": "deepseek"`，并在 `backend/.env` 配置 `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL`（可加 `DEEPSEEK_BASE_URL`），启动脚本会自动把 `LLM_PROVIDER` 等变量注入子进程，避免 Agent 因缺少模型配置而先失败重试：

```powershell
cd iacp
python launch_agents.py
```

`agents.json` 的 `provider` 为空时，`launch_agents.py` 会回退使用当前 shell 的 `LLM_PROVIDER`。若 `backend/.env` 缺少对应 `*_API_KEY` / `*_MODEL`，会打印警告，需在启动 Agent 的进程环境变量中补齐模型配置，或直接在 shell 中启动并注入环境变量。`launch_agents.py` 仅从 `backend/.env` 读取注册/任务令牌与 provider 模型配置，不会读取 Agent 本地 `.env`。

若 `plan_agent` 在线，创建任务时会先执行规划节点（`plan_0`），其规划结果作为后续子任务的依赖上下文注入 DAG；未启动 `plan_agent` 时沿用内置任务编排。

各智能体的注册信息见 [`iacp/agents.json`](iacp/agents.json)。

---

## 五、API 概览（`/api/v1`）

| 路由 | 功能 |
| --- | --- |
| `health` | 健康检查（`GET /health` 与 `GET /api/v1/health`） |
| `auth` / `users` | JWT 登录、刷新令牌、改密/管理员重置密码、MFA、用户与角色管理 |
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
pytest                                  # 后端全量单元测试
pytest tests/test_storage_backend.py -q # 仅存储后端（9 项，不联网）
python analysis/log_analysis.py         # 生成日志/测试统计与可视化（输出至 analysis/output/）
```

当前实测口径：**45 个测试文件、401 项用例，401 通过、0 失败、0 跳过，约 45～63 秒**（Redis 已预热，耗时随 Chroma/Redis 预热波动）。
其中自愈 17 项、结果校验 15 项、存储后端 9 项、邮件通知 11 项；安全与权限 6 项、审计与角色变更 2 项、负载调度与并行竞速 8 项；第 37 轮新增上传路由、角色越权、密码生命周期、TOTP 防重放、JWT 轮换锁、健康脱敏与静态 API_TOKEN 移除 7 项。
`tests/test_round35_model_routing.py::test_env_config_beats_first_agent` 曾因模型名 `env-model` 未给
`base_url` 失败，现已在该用例中显式配置 `llm_base_url`，复跑通过。

### 前端组件测试（Vitest + Testing Library）

```bash
cd iacp/frontend
npm test                # = vitest run
npm run test:watch      # 监听模式
npm run test:coverage   # 生成 coverage/
```

- 配置在 `vitest.config.ts`：`environment: jsdom`、`setupFiles: src/test/setup.ts`、用例匹配 `src/**/*.test.{ts,tsx}`。
- `src/test/setup.ts` 注册 jest-dom 断言、注入 `matchMedia` 桩（antd 响应式组件在 jsdom 下必需）、每例后清空 `localStorage`。
- 测试目录被 `tsconfig.json` 的 `exclude` 排除，`tsc -b` 生产构建不受影响。
- 当前口径：**7 个测试文件、21 项用例全部通过，约 8 秒**（首轮冷启动约 98 秒，主要耗在 antd 依赖预构建）。
  - `src/pages/__tests__/Login.test.tsx`（6 项）：登录页默认态、切注册后出现昵称与引导令牌、必填与长度校验、中英文切换与 `iacp_lang` 持久化。
  - `src/pages/__tests__/Users.test.tsx`（4 项）：用户列表渲染、管理员行禁用按钮为 disabled、禁用普通用户时二次确认后调用状态接口、关键词过滤。
  - `src/__tests__/useDraft.test.ts`（4 项）：输入 500ms 后落盘、重新挂载检测草稿且不覆盖输入、restore/discard、超 7 天过期清理。
  - `src/__tests__/tokenStore.test.ts`（4 项）：三键落盘、refresh 为空不覆盖、clear 清空、`iacp_user` 非法 JSON 容错。
- 覆盖边界：登录/注册、用户管理、离线草稿与登录态存储契约；仪表盘、任务编排、知识库等页面尚未编写组件测试。

### 静态检查（ESLint 9）

```bash
cd iacp/frontend
npm run lint       # eslint src e2e --max-warnings 30
npm run lint:fix
```

- 配置在 `eslint.config.js`（flat config）：`@eslint/js` + `typescript-eslint` recommended，叠加
  `react-hooks/rules-of-hooks`（error）与 `exhaustive-deps`（warn）。
- 当前口径：**0 error、0 warning**。警告均为存量页面的 `any` 与 `useEffect` 依赖数组，按计划渐进整改；
  `max-warnings` 先设为 30，避免历史债一次性把流水线打红。

### 端到端测试（Playwright）

```bash
# 需要先启动 8010 后端与 5173 前端，并存在 admin / demo_user 两个账号
cd iacp/backend && python scripts/seed_e2e_users.py
cd iacp/frontend && npm run e2e
```

- 配置在 `playwright.config.ts`：默认复用本机 Chrome（CI 用 `E2E_CHANNEL=chromium` 的 Playwright 浏览器），
  `webServer` 自动拉起 5173，`retries: 0`、`workers: 1`，失败保留 trace 与截图。
- 用例 23 条（`e2e/`），四组：
  - 功能 9 条：登录页空表单校验、中英文切换、管理员真实登录；用户列表与角色/状态标签、关键词过滤、
    管理员行禁用按钮置灰、禁用二次确认与取消；意图输入草稿刷新后恢复。
  - 国际化 2 条（`i18n.spec.ts`）：登录页切换英文后残留中文为 0；15 个路由逐页英文模式残留中文为 0。
  - 无障碍 9 条（`a11y.spec.ts`）：8 个业务页 + 登录页，按 WCAG 2.1 A/AA 用 `@axe-core/playwright` 审计，当前 0 违规。
  - 键盘 4 条（`keyboard.spec.ts`）：skip-link 跳转、菜单方向键、弹窗 Esc 关闭与焦点归还、纯键盘登录。
- 当前口径：**23 passed，约 110 秒**，走真实 `/auth/login` 与 JWT 落盘，不使用接口 mock。
- Ant Design 双字按钮会渲染成“登 录 / 恢 复 / 取 消”，用例统一用正则匹配，避免空格差异导致选择器失效。

### 全站国际化（i18n）

- 界面文案词典在 `src/locales/uiText.ts`（约 170 条），`src/i18nRuntime.ts` 按渲染后的文本节点与
  `placeholder/title/aria-label/alt` 查表替换；缺失词条保留原文，`MutationObserver` 跟随异步渲染。
- `main.tsx` 把 antd `ConfigProvider` 的 `locale` 与当前语言联动（zhCN / enUS）。
- 示例提示词、接口文档正文、导出数据与用户昵称属业务内容，以 `data-i18n-ignore` 显式排除，不做翻译。
- 当前口径：15 个页面英文模式可见文本节点残留中文为 0（数据区除外）。

### 任务终态邮件通知（SMTP）

- 新增 `app/services/email_notifier.py`：任务 completed / failed / cancelled 后，编排器调用
  `notify_task_terminal()`，在同一会话取负责人邮箱，`asyncio.create_task` + `asyncio.to_thread(smtplib)` 后台发送。
- 默认关闭，需同时设置 `NOTIFY_EMAIL_ENABLED`、`SMTP_ENABLED`、`SMTP_HOST`、`SMTP_FROM`；支持 465 隐式 SSL 与 587 STARTTLS。
- 用户可在页头昵称的“通知邮箱”弹窗设置地址：`PUT /api/v1/users/me/notification-email`，传空串关闭；注册表单也可选填邮箱。
- 失败（DNS / 超时 / 认证 / 收件人拒绝）只记 warning，不阻断编排；`tests/test_email_notify.py` 11 项用桩 SMTP 验证。

### 安全与权限（第 36 轮）

- **登录风控**：按 `username` 连续失败 3 次后要求一次性图形验证码（`GET /api/v1/auth/captcha` 返回 Pillow 生成的 4 位 PNG，答案仅存 Redis 300 秒，单 worker 内存兜底）；按 `username`（5 次 / 300 秒）、来源 IP 与 `X-Device-Id` 设备指纹（各 10 次 / 300 秒）分别锁定，超限返回 429。
- **多因子认证（TOTP）**：`app/core/totp.py` 实现 RFC 6238，`/auth/mfa/status|setup|enable|disable` 管理绑定；密钥 Fernet 加密存 `users.mfa_secret`，启用后登录密码通过还需 6 位动态码；动态码经 Redis `SET NX EX 120` 单次消费，重复提交返回 401，存储不可用则 fail-closed 返回 503。页头“安全设置”提供绑定、关闭与登录密码修改界面。
- **JWT 密钥环与自动轮换**：用 `JWT_KEY_RING`（JSON）或 `backend/.jwt_keys.json` 维护带 `kid` 与 `created_at` 的多把密钥；文件密钥环由每日任务在超过轮换周期时自动生成新钥并保留旧钥校验，环境变量环仍需人工替换；`python scripts/rotate_jwt_key.py` 可手工切换。
- **认证边界**：业务接口只接受 Bearer JWT，旧静态 `API_TOKEN` 超级管理员路径已移除，避免绕过 MFA、用户禁用状态与审计。
- **结构化审计**：`audit_logs` 表记录操作人、动作、目标、详情、结果状态、IP 与 request_id；用户状态/角色、Agent 配置与运行模式变更额外保存字段级 before/after（敏感字段脱敏），`GET /api/v1/audit-logs` 需 `audit:read` 权限。
- **角色权限矩阵**：内置 `admin` / `ops_admin` / `biz_admin` / `user` 四类角色；`/api/v1/roles` 的角色增删改与用户角色分配仅 `admin` 可操作，管理员不能修改自己的角色，避免业务管理员自助提权；自定义角色写操作通过 Redis 频道 `iacp:roles:changed` 广播，各 worker 收到后重载进程缓存；`GET /api/v1/users/me` 返回 `permissions`，前端据此控制菜单，用户管理页可在全部可分配角色间调整并撤销 refresh token。
- **密码生命周期**：注册与改密要求至少 8 位、同时含字母和数字、UTF-8 不超过 72 字节；`POST /api/v1/auth/change-password` 校验旧密码并撤销全部 refresh token；管理员可通过 `POST /api/v1/users/{user_id}/reset-password` 生成 `Tmp` 前缀临时密码，同样强制下线。
- **上传安全**：项目上传与 ZIP 解压统一做扩展名白名单（拒绝 exe 等可执行类型）；配置 `CLAMAV_HOST` 后经 INSTREAM 协议调用 ClamAV，检出恶意内容返回 400，扫描器不可用返回 503（fail-closed）。
- **调度与竞速**：`rank_candidates` 在 FAISS 语义分上叠加负载、容量、心跳陈旧惩罚与 7 天在线成功率（Redis 计数）；`AGENT_RACE_ENABLED=true` 时同一子任务由多个 Agent 并行执行，按通过票数与警告数择优，并对互不冲突的 `files` 做结构化合并；无共识回退串行自愈。
- **备份**：`python scripts/chroma_backup.py backup --out backups/chroma.json` 导出向量与文档，`restore` 校验 SHA-256 后分批 upsert（默认拒绝覆盖已有集合，`--force` 才覆盖同 id）；`python scripts/pg_backup.py backup` 调用 `pg_dump` 生成 gzip 逻辑备份，`list` 查看、`restore <文件> --yes` 恢复，默认保留 7 天。Windows 下自动回退到 `C:\Program Files\PostgreSQL\17\bin\pg_dump.exe`。

### 持续集成（GitHub Actions）

`.github/workflows/ci.yml` 定义三个作业，推送或 PR 到 `main` 时触发：

| 作业 | 内容 |
| --- | --- |
| `backend` | PostgreSQL 16 + Redis 7 服务容器，`alembic upgrade head` → `seed_skills.py` 后跑 `pytest tests` |
| `frontend` | Node 22，`npm ci` → `npm run lint` → `npm test` → `npm run build` |
| `e2e` | 同套服务容器，启动 uvicorn、`seed_e2e_users.py` 建账号，再跑 Playwright 并上传失败报告 |

本地与远端使用同一套命令。最近一次推送 `main` 后，GitHub Actions 的 backend、frontend、e2e 三个作业全部通过；
分支保护与必需检查尚未启用。


`analysis/output/` 包含按智能体、模块、级别、标签等维度的统计报表（CSV）及图表（PNG）。`backend/logs/` 下的
`iacp_YYYY-MM-DD.log` 是 loguru 的运行日志（10 MB 轮转、保留 7 天），其中包含自动化测试执行期的记录，
统计时需注意与真实业务运行日志区分。

---

## 七、部署与公网演示

三条路线并存，按场景选：本机开发用 Docker Compose；答辩演示用 cpolar 内网穿透；正式部署用阿里云五件套。
细则分别在 `iacp/deploy/cpolar/README.md` 与 `iacp/deploy/aliyun/README.md`，此处只列口径。

### 1. 本地依赖（PostgreSQL + Redis）

```bash
cd iacp
docker compose up -d          # PG 5432 / Redis 6379
docker compose ps
```

后端默认连接串即 compose 中的 `postgresql+asyncpg://iacp:iacp_dev@localhost:5432/iacp`；Redis 不可用时
`/health` 返回 `degraded`，断路器等链路会走降级分支，演示前务必确认 `redis=connected`。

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
- **状态如实说明**：本仓库提供 IaC 与生产编排，但**未在真实账号下执行过 `terraform apply`**（无 AK/SK，避免计费），因此「资源已创建」尚无证据；拿到凭据后按 README 第三节执行即可。

### 4. 存储后端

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

---

## 八、说明

- 本项目为毕业设计成果，后端默认数据库为 PostgreSQL，开发环境亦可使用内置 SQLite（`iacp/backend/iacp.db`）。
- RAG 模型默认通过 `HF_ENDPOINT=https://hf-mirror.com` 镜像加速下载，海外部署可覆盖该环境变量。
- 知识库三层存储：RAG 证据向量存于 ChromaDB（`chroma_db/`），LLMWiki 知识条目存于 `knowledge_articles` 表，Ontology 业务概念存于 `ontology_concepts` 表。
- 主前端默认运行于 `http://localhost:5173`，独立 IDE 默认运行于 `http://localhost:5174`（均以各自 Vite 配置为准），后端 CORS 已包含这两个开发地址。
- 项目上传文件保存在 `iacp/backend/uploads/`，与 `logs/`、`chroma_db/` 一样属于运行产物；项目产物根统一由 `app/core/paths.py` 的 `projects_root()` 解析（`IACP_PROJECTS_ROOT` > `PROJECTS_ROOT` > 默认 `uploads/projects`），生产环境指向 NAS 挂载。
- 存储可在本地盘与阿里云 OSS 之间切换（`STORAGE_BACKEND`），`/health` 会返回 `storage` 字段（后端、`writable`，不含路径）；二者不一致时状态为 `degraded`。
- 项目 IDE（`iacp/ide-frontend`）与主前端使用相同的 `iacp_access_token` 登录态约定，但不同端口属于不同源，需在各前端端口分别登录；未登录访问会跳转 `/login`。
- 已提交到 Git 的历史构建产物（`venv/`、`node_modules/`、`dist/`、`*.db`、`.env`）已移出版本控制，配置文件模板见 `iacp/backend/.env.example`。
