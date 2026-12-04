# IACP 安全与工程问题修复规格

## 背景与目标

针对代码复查提出的 14 项问题，分批修复「Agent 注册劫持 / 迁移链断裂 / IDE 无鉴权」三类致命问题，再修复功能逻辑与工程细节问题。目标是：默认配置下不能通过自注册劫持 Agent 端点、不能把解密后的 LLM Key 主动外发；空库和存量库都能通过 Alembic 完成升级；所有前端（含 ide-frontend）请求都携带鉴权信息。

## 已核实结论（不改代码）

- 问题 8：`rag.py` 与 `agent_discovery.py` 已统一使用 `app.core.embedding.get_embedding_model()` 单例，无需修改。
- 问题 10：`main.py` 全局异常处理器已只返回「服务器内部错误」，不泄露 `str(exc)`，无需修改。
- 问题 11：`websocket.py` 已在建连时通过 `?token=` 校验 access token，并按 `owner_id` 过滤事件；中间件将 `/api/v1/ws` 列为公开路径是握手所需（浏览器无法设置 Authorization 头），无需修改。

## 变更清单

### 1. 修复 Agent 自注册劫持与密钥外发（P0）

**文件**
- `iacp/backend/app/config.py`
- `iacp/backend/app/api/v1/agents.py`
- `iacp/backend/app/core/execution_engine.py`
- `iacp/backend/app/core/auth_middleware.py`（仅注释同步）
- `iacp/backend/.env`、新增 `iacp/backend/.env.example`
- `iacp/agents/shared/agent_server.py`（仅注释/兼容）
- `README.md`

**规则**
1. `_verify_agent_self_service(request)` 改为 fail-closed：
   - 已通过 Bearer 认证且 `role=admin` → 允许（用户在 UI 注册/更新）。
   - 否则必须携带 `X-Agent-Token` 且与 `settings.agent_token` 非空值相等，否则 `401`。
   - `settings.agent_token` 为空时，匿名自注册/心跳一律拒绝，并返回明确提示「自注册已禁用，请配置 AGENT_TOKEN 或使用管理员登录」。
2. 自注册 upsert 限制：
   - 匿名自注册已存在同名 Agent 时，只允许更新 `status`、`last_heartbeat`、`capabilities`、`description`；**禁止修改 `endpoint`、`type`、`api_key`、`model`、`base_url`**。
   - 匿名注册不允许写入 `api_key`（忽略并记警告）；首次创建仍允许落 `endpoint`。
   - 管理员 Bearer 请求保留现有完整 upsert 能力。
3. 停止由后端向 Agent 下发明文密钥：
   - `_dispatch_to_agent` 删除 `decrypt_api_key` 与 `_llm_config` 组装，信封中不再包含 `_llm_config`。
   - `agent_server._call_llm` 保留「无 override 时读 Agent 本地环境变量」的回退逻辑；注释改为「模型配置由 Agent 本地 `.env` 提供」。
   - 后端注册表中保存的 key 仅用于后端自身 `_llm_fallback`。
4. `.env` 新增随机 `AGENT_TOKEN`；新增 `.env.example`（占位值，不含真实密钥）。各 Agent 启动说明改为需设置同名 `AGENT_TOKEN`。
5. `agents` 子进程通过 `agent_auth_headers()` 读取 `AGENT_TOKEN`（实现时确认该函数已读取环境变量，否则补齐）。

### 2. 修复 Alembic 迁移链（P0）

**文件**
- `iacp/backend/migrations/versions/2f6aeedcd263_initial_schema.py`
- `iacp/backend/migrations/versions/3a1b2c3d4e5f_add_api_key_prefix.py`
- `iacp/backend/migrations/env.py`
- `iacp/backend/alembic.ini`
- `iacp/backend/app/main.py`

**规则**
1. `2f6aeedcd263` 改为真正的初始迁移：
   - `upgrade()` 使用 `Base.metadata.create_all(bind=op.get_bind(), checkfirst=True)` 创建全部模型表（空库可直接成功）。
   - 若 `intents` 表已存在但缺 `semantic_context`，补加该列（兼容最老的存量库）。
   - `downgrade()` 使用 `Base.metadata.drop_all(bind=op.get_bind())`。
2. `3a1b2c3d4e5f` 增加 `_has_column` 守卫，列已存在则跳过；`downgrade` 同样守卫。
3. `env.py`：
   - 从 `app.config.settings.database_url` 读取 URL，覆盖 `alembic.ini`。
   - 转换为同步驱动：`postgresql+asyncpg://` → `postgresql+psycopg2://`；`sqlite+aiosqlite://` → `sqlite://`。
   - 写入 `config.set_main_option("sqlalchemy.url", ...)` 前对 `%` 转义。
4. `alembic.ini` 移除硬编码数据库地址，保留空的 `sqlalchemy.url =` 并注释说明由 `env.py` 注入。
5. `main.py` 移除 lifespan 中的 `Base.metadata.create_all`，避免「迁移 + create_all」两套真相；启动时做一次表存在性检查，缺失则记录明确错误日志提示执行 `alembic upgrade head`（不自动建表）。测试夹具如依赖应用建表，改由测试自身 `create_all`。

### 3. ide-frontend 鉴权（P0）

**文件**
- `iacp/ide-frontend/src/api.ts`
- `README.md`（说明 IDE 与主前端共用同源 localStorage 令牌）

**规则**
- 请求拦截器读取 `localStorage['iacp_access_token']` 并注入 `Authorization: Bearer <token>`。
- 响应 401 时清除 `iacp_access_token` / `iacp_refresh_token` / `iacp_user`，并跳转 `/login`（同源部署前提；非同源时提示需重新登录）。
- 不新增独立登录页，复用主前端登录态。

### 4. plan_agent 链路接通（P1）

**文件**
- `iacp/backend/app/core/validator.py`
- `iacp/backend/app/core/execution_engine.py`
- `iacp/backend/app/core/task_orchestrator.py`（仅当节点映射需要）
- `iacp/agents/shared/agent_server.py`

**规则**
- `EXPECTED_SCHEMAS['plan_agent'] = {'plan': str}`，`MIN_CONTENT_LENGTH['plan_agent'] = {'plan': 50}`。
- `validate_execution_result` 对 `plan_agent` 走必需字段校验，空/非字符串直接失败。
- 后端 `AGENT_PROMPTS` 增加 `plan_agent` 提示词（输出可执行计划文本）。
- 后端 `_parse_output` 对 `plan_agent` 返回 `{'plan': raw}`（代码块与无代码块两条分支都要处理）。
- Agent 侧 `agent_server._parse_output` 同步支持 `plan_agent`，避免返回 `code` 字段。
- `_save_code_to_project` 明确跳过 `plan` 输出，保证不再生成 `plan_agent_0.py`。

### 5. project.files 去重（P1）

**文件**
- `iacp/backend/app/core/execution_engine.py`

**规则**
- 以 `path` 为键合并既有 `project.files` 与新产物，重复路径覆盖 size 而不追加。
- `file_count = len(去重后列表)`，`total_size = sum(size)`，保持既有顺序、新文件追加在后。
- 保存文件到磁盘的逻辑不变（同一路径覆盖写）。

### 6. FAISS 索引重建与 Agent 状态刷新（P1）

**文件**
- `iacp/backend/app/services/agent_service.py`
- `iacp/backend/app/api/v1/agents.py`
- `iacp/backend/app/main.py`

**规则**
- 新增 `schedule_discovery_index_rebuild()`：自行开 `async_session` 读取在线 Agent，再 `asyncio.create_task(asyncio.to_thread(build_index, ...))`；同一时刻只允许一个重建任务（模块级标志/锁），重复触发合并。
- 注册/更新/心跳/删除/状态刷新等调用点改为调度后台重建，不再在请求内同步等待模型加载与 encode。
- `list_agents` 的状态刷新加 10 秒节流（模块级时间戳），轮询不再每次写库。
- 应用启动时调度一次索引重建。

### 7. 未使用的缓存与 demo 模式（P2）

**文件**
- `iacp/backend/app/core/execution_engine.py`
- `iacp/backend/app/core/redis_client.py`
- `iacp/backend/app/core/self_healing.py`

**规则**
- 删除未被读取的 `cache_task_result` / `get_cached_task_result` 及执行引擎中的写入调用（任务结果以数据库为准）。
- demo 模式接入执行流程：`execute_task` 读取 `get_mode(db)`；`demo` 时把自愈最大尝试次数降为 1（跳过重试/故障转移），`standard` 保持现状。`self_healing_execute` 增加可选 `max_attempts` 参数，默认沿用 `settings.max_retries`。

### 8. delete_agent 批量删除（P2）

**文件**
- `iacp/backend/app/api/v1/agents.py`

**规则**
- 先 `delete(Message).where(sender_id==id | receiver_id==id)`，再 `delete(SubTask).where(agent_id==id)`，最后删除 Agent；单条 SQL，不再逐行 `await db.delete`。

### 9. 子任务查询 O(N²)（P2）

**文件**
- `iacp/backend/app/core/execution_engine.py`

**规则**
- `_execute_subtask_isolated` 改为：按 `SubTask.id == subtask_id` 查当前子任务；再按 `task_id == task_id AND node_id IN (dependencies)` 查依赖节点，组装 `by_node` 供 `_build_context` 使用。

### 10. Git 仓库卫生（P2）

**文件**
- 新增根目录 `.gitignore`
- 新增 `iacp/backend/.env.example`

**规则**
- 忽略：`**/venv/`、`.venv/`、`**/node_modules/`、`**/dist/`、`**/__pycache__/`、`*.pyc`、`*.db`、`logs/`、`chroma_db/`、`uploads/projects/`、`.pytest_cache/`、`analysis/output/`、`.env`。
- 执行 `git rm -r --cached` 将已跟踪的 `venv`、`node_modules`、`dist`、`__pycache__`、`.env` 等移出索引（保留磁盘文件），不提交。

### 11. 依赖锁定（P2）

**文件**
- 新增 `iacp/backend/requirements.lock.txt`
- `README.md`

**规则**
- 用后端虚拟环境 `pip freeze` 生成锁文件（优先 `iacp/backend/venv`，否则 `.venv`）。
- README 增加「答辩/复现环境使用 `pip install -r requirements.lock.txt`」说明。

## 验收标准

1. 未带令牌 `POST /api/v1/agents` → 401；带正确 `X-Agent-Token` → 201；匿名对同名 Agent 提交不同 `endpoint` → 端点保持原值。
2. 执行请求信封与消息日志中不再出现 `_llm_config`/明文 API Key。
3. 空 SQLite 临时库执行 `alembic upgrade head` 成功，`alembic current` 为 `7f8a9b0c1d2e`；`intents/projects/tasks/agents` 列齐全。
4. `python -c "from app.main import app"` 成功；`pytest tests -q` 全绿；`frontend` 与 `ide-frontend` 的 `npm run build` 成功。
5. plan_agent 输出为 `{'plan': ...}`，不会被写入项目目录；项目重复执行同一文件后 `files` 无重复、`total_size` 不膨胀。
6. 注册/更新 Agent 的 HTTP 请求不再等待 embedding/FAISS 构建。
