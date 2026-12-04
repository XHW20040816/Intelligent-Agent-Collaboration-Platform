# 实施任务清单

> 按依赖顺序执行；每完成一项更新状态。

## T1 安全止血：Agent 自注册与密钥外发
- [x] `config.py` / `.env` / `.env.example`：新增并配置 `AGENT_TOKEN`
- [x] `agents.py::_verify_agent_self_service`：fail-closed（admin Bearer 或正确 token）
- [x] `agents.py::register_agent`：匿名 upsert 禁止修改 endpoint/type/api_key/model/base_url
- [x] `execution_engine.py::_dispatch_to_agent`：移除解密与 `_llm_config` 下发
- [x] `agent_server.py`：确认/补齐 `agent_auth_headers()` 读取 `AGENT_TOKEN`，同步注释
- [x] `README.md`：Agent 本地模型配置与 AGENT_TOKEN 说明

## T2 Alembic 迁移链
- [x] 重写 `2f6aeedcd263_initial_schema.py`：显式 `op.create_table` / `op.create_index` DDL（可审计、可回滚），并对存量库做表存在守卫
- [x] `3a1b2c3d4e5f_add_api_key_prefix.py` 增加列存在守卫
- [x] `migrations/env.py` 读取 settings 并转同步驱动
- [x] `alembic.ini` 移除硬编码 URL
- [x] `main.py` 移除 create_all，改为启动检查与提示
- [x] 临时空库验证 `alembic upgrade head`

## T3 ide-frontend 鉴权
- [x] `ide-frontend/src/api.ts` 注入 Bearer + 401 清理跳转
- [x] README 说明同源登录态共享

## T4 plan_agent 链路
- [x] `validator.py` 增加 plan_agent schema/长度/分支校验
- [x] 后端 `AGENT_PROMPTS` 增加 plan_agent 模板
- [x] 后端与 Agent 侧 `_parse_output` 返回 `{'plan': ...}`
- [x] `_save_code_to_project` 跳过 plan 输出

## T5 项目文件去重
- [x] `_save_code_to_project` 按 path 合并去重并重算统计

## T6 FAISS 与状态刷新
- [x] `agent_service` 新增后台重建调度（去抖 + 单飞）
- [x] `agents.py` 各调用点改为后台调度
- [x] `list_agents` 状态刷新 10s 节流
- [x] 启动时调度一次重建

## T7 缓存与 demo 模式
- [x] 删除未使用的 Redis 任务结果缓存读写
- [x] `self_healing_execute` 支持 `max_attempts`
- [x] `execute_task` 读取 mode，demo 时 attempts=1

## T8 查询与批量删除优化
- [x] `delete_agent` 改批量 `delete(...)`
- [x] `_execute_subtask_isolated` 按 id + 依赖节点查询

## T9 仓库卫生
- [x] 新增根 `.gitignore`
- [x] `git rm -r --cached` 移出 venv/node_modules/dist/__pycache__/.env
- [x] 确认 `.env.example` 无真实密钥

## T10 依赖锁定
- [x] 生成 `requirements.lock.txt`
- [x] README 增加锁文件安装说明

## T11 验证
- [x] 后端导入 + pytest
- [x] 前端 `npm run build`
- [x] ide-frontend `npm run build`
- [x] 空库 Alembic 升级验证
- [x] 自注册鉴权/端点不可篡改的接口验证

## T12 残留问题收尾
- [x] 令牌分离：新增 `AGENT_TASK_TOKEN`，后端编排调用与 Agent `/task` 校验优先使用它
- [x] `get_mode` 首次插入并发冲突：捕获 `IntegrityError` 回滚后重读
- [x] FAISS 后台重建丢更新：`_rebuild_pending` 补跑
- [x] 首个管理员原子占位 + `BOOTSTRAP_ADMIN_TOKEN` + 注册限流
- [x] 启动 schema/关键列/迁移版本检查（移除运行时 `create_all`）
- [x] 非管理员不返回 Agent `endpoint`/`base_url`/`api_key_masked`
- [x] plan_agent 前置规划节点接入 DAG（`plan_0`）
- [x] ide-frontend 新增登录页、tokenStore、401 刷新拦截与路由守卫
- [x] 前端 Skills/Knowledge/Agents 写操作按角色隐藏（管理员专属）
- [x] 多 worker 部署时跳过启动期 running 任务回收，避免误伤其它 worker
- [x] WebSocket token 改由子协议传递，URL 不再携带 token（保留 query 兼容）
- [x] 删除 Agent 时子任务只解绑不删除，保留历史任务记录

## T13 第二轮审查问题修复
- [x] 禁用用户立即失效：refresh 校验 status 并撤销全部 refresh token；刷新改为条件更新保证轮换原子性
- [x] Agent `/task` fail-closed：未配置令牌时仅允许回环地址访问
- [x] JWT 默认密钥兜底：未配置时生成 `backend/.jwt_secret` 随机密钥并加入 `.gitignore`
- [x] 任务归属跟随意图，修复管理员代建任务后原用户不可见
- [x] 删除意图前检查运行中任务并返回 409；级联删除改为批量语句
- [x] 意图解析协程被取消时用独立会话标记 failed；启动清理超时 parsing 意图
- [x] 项目文件预览支持二进制/超大文件友好报错，读取改为线程池
- [x] FAISS 索引原子替换 + 查询快照，修复重建期映射错位
- [x] LLM 客户端缓存使用完整密钥哈希并限制容量
- [x] WebSocket 连接级鉴权缓存（30s TTL）降低事件查询压力
- [x] 前端 WebSocket 指数退避重连；退出登录异常时仍跳转登录页
- [x] 意图输入长度、技能上传大小限制；上传/解压移入线程池
- [x] 任务取消可在 2s 内中断进行中的 Agent/LLM 调用
- [x] 删除无用的 `get_or_create_user`，修正 Agent 过期文案

## T14 第三轮审查问题修复
- [x] 项目文件预览按二进制/文本分流：二进制与超大文件返回 400/413，不再 500
- [x] zip 解压改为流式写入 + 实际字节累计（单文件 50MB / 总量 200MB）+ 失败清理目录
- [x] LLM 客户端：`max_tokens`/超时/重试可配置；base_url 已含 `/v1` 不再重复拼接；空内容显式报错；缓存键改完整密钥哈希并限制容量
- [x] 移除只写不读的 Redis 任务结果缓存（含 `get_cached_task_result` 残留调用）
- [x] 仓库卫生复核：`.gitignore` 覆盖 `.env`/venv/node_modules/dist，Git 索引无敏感文件
- [x] Agent 令牌改为「共享令牌仅注册 + 每 Agent 专属令牌（加密存储、只返回一次）」，所有比较使用 `secrets.compare_digest`
- [x] 抽取 `agents/shared/bootstrap.py`（`AgentSpec` + `run_agent`），5 个 Agent main 只声明常量
- [x] 断路器改为纯 Redis 单状态源，Redis 不可用时统一 fail-open，移除进程内回落
- [x] 初始迁移改为显式 DDL，迁移后 schema 与 ORM 模型无差异

## T15 第四轮审查问题修复
- [x] `launch_agents.py` 按 `agents.json` 的 `provider` 从 `backend/.env` 注入 `LLM_PROVIDER`/`*_API_KEY`/`*_MODEL`/`*_BASE_URL`/`*_API_FORMAT`，缺失时打印警告
- [x] `agents.json` 增加 `provider` 字段；README 说明统一启动方式与回退规则
- [x] 项目文件预览按扩展名识别二进制并返回元信息，新增 `GET /projects/{id}/download/{path}` 下载接口
- [x] 两个前端 IDE 识别二进制文件，展示提示并提供带鉴权的 Blob 下载
- [x] `resolve_first_agent_config` 在线/忙碌 Agent 优先排序，离线时再退回全表
- [x] 复核：任务结果缓存已无写入/读取调用；Git 索引与历史均无 `.env`/venv/node_modules/dist
