import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import httpx
from loguru import logger
from app.config import settings
from app.models.task import Task as TaskModel, SubTask
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.project import Project
from app.models.message import Message
from app.core.llm_client import chat_completion_with_config, resolve_model_config, resolve_first_agent_config, ModelConfig, ApiFormat
from app.core.ioa_protocol import create_envelope, Performative, validate_envelope
from app.core.task_orchestrator import topological_levels
from app.core.skill_loader import get_skills_system_prompt
from app.schemas.task import DAGNode
from app.core.self_healing import (
    self_healing_execute,
    AdaptiveParams,
    AttemptContext,
    TaskCancelledError,
)
from app.core.knowledge_base import ingest_evidence
from app.core.validator import validate_execution_result
from app.core.redis_client import (
    acquire_lock,
    release_lock,
    publish_task_status,
    publish_subtask_status,
    check_cancellation,
    signal_cancel,
    clear_cancellation,
)
from app.services.agent_service import set_agent_busy, set_agent_online, set_agent_error
from app.core.sanitize import redact_sensitive

ORCHESTRATOR_ID = "orchestrator-01"

AGENT_PROMPTS = {
    "code_agent": """你是一个专业全栈代码生成智能体。根据任务描述，生成一个完整的、结构化的工程项目。

语言/框架约束：{language_constraint}

要求：
- 生成完整的项目结构：如果项目需要多个文件，每段代码块前用注释标明文件路径
  格式：### file: path/to/filename.ext
- 每个文件独立成一个 ```{code_fence_tag} ... ``` 代码块
- 代码完整可用，包含必要的导入、依赖文件（如 package.json / go.mod / requirements.txt）
- 遵循该语言/框架的最佳实践和编码规范
- 添加适当的注释
- 只输出代码和文件标记，不要额外解释

任务描述：{description}
用户意图：{task_context}

示例输出格式（TypeScript 项目）：
### file: src/index.ts
```typescript
// ... 入口文件代码 ...
```

### file: package.json
```json
{ "name": "my-project" }
```

如果是单文件项目，直接输出一个代码块即可。""",

    "test_agent": """你是一个测试生成智能体。根据代码和描述，生成完整的单元测试。

语言约束：{language_constraint}

要求：
- 测试代码语言与源项目一致
- 覆盖正常情况和边界条件
- 为每个源文件生成对应的测试文件
  格式：### file: tests/test_filename.ext
- 只输出测试代码和文件标记，不要额外解释

任务描述：{description}
依赖节点的输出：{context}""",

    "review_agent": """你是一个代码审查智能体。审查代码的质量、安全性和最佳实践。
要求：
- 指出潜在的安全漏洞
- 指出性能问题
- 给出改进建议
- 总结代码质量评分 (1-10)

任务描述：{description}
待审查内容：{context}

请输出审查报告：""",

    "doc_agent": """你是一个文档生成智能体。根据代码生成 API 文档 (Markdown 格式)。
要求：
- 包含接口概述、参数说明、返回值说明
- 包含使用示例
- 格式规范，适合直接展示

任务描述：{description}
依赖节点的输出：{context}

请直接输出 Markdown 文档：""",

    "plan_agent": """你是一个任务规划智能体。将需求拆解为可执行的子任务并说明依赖关系。
可用智能体类型：code_agent（代码生成）、test_agent（测试生成）、
review_agent（代码审查）、doc_agent（文档生成）。

要求：
- 按执行顺序列出子任务，标明每个子任务的 agent_type
- 明确依赖关系（测试/审查依赖代码生成，文档依赖代码与测试）
- 只输出规划文本，不要输出代码

任务描述：{description}
用户意图：{task_context}

请输出任务规划：""",
}


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _fail_task(task_id: str, reason: str) -> None:
    """异常兜底：把仍处于 pending/running 的任务标记为 failed。"""
    from app.api.deps import async_session
    try:
        async with async_session() as db:
            result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            task = result.scalar_one_or_none()
            if task and task.status in ("pending", "running"):
                task.status = "failed"
                logger.error(f"任务 {task_id} 失败: {reason[:500]}")
                await db.commit()
                await publish_task_status(task_id, "failed")
    except Exception:
        logger.exception(f"任务 {task_id} 标记失败时再次异常")


async def _execute_subtask_isolated(task_id: str, subtask_id: str) -> None:
    """每个并发子任务使用独立 AsyncSession，避免共享 session 并发操作。"""
    from app.api.deps import async_session
    async with async_session() as session:
        # 只取当前子任务与其依赖节点，避免每个节点都拉取全任务子任务（O(N²)）
        result = await session.execute(select(SubTask).where(SubTask.id == subtask_id))
        subtask = result.scalar_one_or_none()
        if subtask is None:
            return

        by_node = {}
        deps = list(subtask.dependencies or [])
        if deps:
            dep_result = await session.execute(
                select(SubTask).where(
                    SubTask.task_id == task_id, SubTask.node_id.in_(deps)
                )
            )
            by_node = {st.node_id: st for st in dep_result.scalars().all()}

        await _execute_subtask(session, subtask, by_node)


async def execute_task(task_id: str):
    """执行任务（后台运行，自行管理 DB session）。"""
    from app.api.deps import async_session

    try:
        async with async_session() as db:
            result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            task = result.scalar_one_or_none()
            if not task:
                return {"error": "task not found"}
            if task.status not in ("pending",):
                return {"error": f"task status is {task.status}, cannot start"}

            # 分布式锁: 防止重复执行
            lock_token = await acquire_lock(f"task:exec:{task_id}", ttl_seconds=600, retry_times=2)
            if lock_token is None:
                logger.warning(f"任务 {task_id} 已在执行中，跳过重复触发")
                return {"error": "task is already being executed"}

            try:
                task.status = "running"
                await db.commit()
                await publish_task_status(task_id, "running")

                dag_def = task.dag_definition or {"nodes": [], "edges": []}
                dag_nodes = [
                    DAGNode(
                        node_id=n.get("node_id", ""),
                        agent_type=n.get("agent_type", ""),
                        description=n.get("description", ""),
                        dependencies=list(n.get("dependencies", [])),
                    )
                    for n in dag_def.get("nodes", [])
                ]
                try:
                    levels = topological_levels(dag_nodes)
                except (ValueError, KeyError) as e:
                    logger.error(f"任务 {task_id} DAG 不合法: {e}")
                    task.status = "failed"
                    await db.commit()
                    await publish_task_status(task_id, "failed")
                    return {"error": f"invalid DAG: {e}"}

                subtasks_result = await db.execute(
                    select(SubTask).where(SubTask.task_id == task_id)
                )
                all_subtasks = {st.node_id: st for st in subtasks_result.scalars().all()}

                if not dag_nodes or not all_subtasks:
                    logger.warning(f"任务 {task_id} 没有可执行节点，直接标记 failed")
                    task.status = "failed"
                    await db.commit()
                    await publish_task_status(task_id, "failed")
                    return {"error": "task has no executable subtasks"}

                for level in levels:
                    if await check_cancellation(task_id):
                        logger.info(f"任务 {task_id} 收到取消信号，中止执行")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        return {"status": "cancelled"}

                    level_tasks = [all_subtasks[nid] for nid in level if nid in all_subtasks]
                    for st in level_tasks:
                        if st.status == "pending":
                            st.status = "waiting"
                            await publish_subtask_status(st.task_id, st.id, "waiting")
                    await db.commit()

                    # 每个子任务独立 session，避免 AsyncSession 并发 IllegalStateChange
                    await asyncio.gather(*[
                        _execute_subtask_isolated(task_id, st.id) for st in level_tasks
                    ])

                    # 子任务已在各自 session 中提交，强制用数据库最新值刷新身份映射
                    refreshed = await db.execute(
                        select(SubTask)
                        .where(SubTask.task_id == task_id)
                        .execution_options(populate_existing=True)
                    )
                    all_subtasks = {st.node_id: st for st in refreshed.scalars().all()}

                # 取消优先级最高：取消端点可能已把 task 置为 cancelled，
                # 也可能刚写入取消信号，不能被子任务结果覆盖。
                await db.refresh(task)
                if task.status == "cancelled" or await check_cancellation(task_id):
                    for st in all_subtasks.values():
                        if st.status not in ("completed", "failed", "cancelled"):
                            st.status = "cancelled"
                    task.status = "cancelled"
                else:
                    all_done = all(
                        s.status in ("completed", "cancelled")
                        for s in all_subtasks.values()
                    )
                    task.status = "completed" if all_done else "failed"
                await db.commit()

                if task.status == "completed":
                    await _save_code_to_project(db, task)

                final_status = task.status
                await publish_task_status(task_id, final_status)
                return {"status": task.status}
            finally:
                await release_lock(f"task:exec:{task_id}", lock_token)
                await clear_cancellation(task_id)
    except Exception as e:
        logger.exception(f"任务 {task_id} 执行异常，已标记 failed")
        await _fail_task(task_id, f"{type(e).__name__}: {e}")
        return {"error": str(e)}


PROJECTS_DIR = Path(__file__).resolve().parent.parent.parent / "uploads" / "projects"


def _safe_project_path(root: Path, rel_path: str) -> Path:
    """将模型返回的相对路径安全地拼接到项目目录，拒绝路径穿越。"""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    if os.path.commonpath([str(candidate), str(root_resolved)]) != str(root_resolved):
        raise ValueError(f"非法文件路径: {rel_path}")
    return candidate

async def _save_code_to_project(db: AsyncSession, task: TaskModel):
    """将任务执行的代码产物保存到关联的项目文件夹中。
    支持单文件（旧格式）和多文件（新格式）输出。"""
    intent_result = await db.execute(select(Intent).where(Intent.id == task.intent_id))
    intent = intent_result.scalar_one_or_none()
    if not intent or not intent.project_id:
        return

    project_result = await db.execute(select(Project).where(Project.id == intent.project_id))
    project = project_result.scalar_one_or_none()
    if not project:
        return

    project_dir = PROJECTS_DIR / project.id
    project_dir.mkdir(parents=True, exist_ok=True)

    subtask_result = await db.execute(select(SubTask).where(SubTask.task_id == task.id))
    subtasks = subtask_result.scalars().all()

    file_infos = []
    idx = 0
    for st in subtasks:
        if not st.output_data:
            continue
        # 规划类产物是文本计划，不是源码，不能写进项目目录
        if "plan" in st.output_data and "code" not in st.output_data:
            continue

        # ── 多文件格式 (新) ──
        if "files" in st.output_data and isinstance(st.output_data["files"], dict):
            lang = st.output_data.get("language", "python")
            for rel_path, content in st.output_data["files"].items():
                if rel_path.startswith("_"):
                    continue  # 跳过 _language 等元数据
                if not isinstance(content, str) or not content.strip():
                    continue
                # 确保子目录存在（拒绝 ../ 或绝对路径穿越）
                try:
                    filepath = _safe_project_path(project_dir, rel_path)
                except ValueError as e:
                    logger.warning(f"[ProjectSave] 跳过非法路径: {e}")
                    continue
                filepath.parent.mkdir(parents=True, exist_ok=True)
                filepath.write_text(content, encoding="utf-8")
                size = filepath.stat().st_size
                file_infos.append({"path": rel_path, "size": size})
                logger.info(f"[ProjectSave] {project.name}/{rel_path} ({size} bytes)")

        # ── 单文件格式 (兼容旧) ──
        else:
            code = st.output_data.get("code") or st.output_data.get("tests") or ""
            if not code:
                continue
            lang = st.output_data.get("language", "python")
            ext = LANG_EXT.get(lang, "py")
            agent_type = (st.node_id or "").replace("-", "_")
            safe_type = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in agent_type)
            filename = f"{safe_type}_{idx}.{ext}" if safe_type else f"generated_{idx}.{ext}"
            filepath = _safe_project_path(project_dir, filename)
            filepath.write_text(code, encoding="utf-8")
            size = filepath.stat().st_size
            file_infos.append({"path": filename, "size": size})
            logger.info(f"[ProjectSave] {project.name}/{filename}")
            idx += 1

    if file_infos:
        # 以 path 为键合并：重复执行同一任务时覆盖旧记录，避免文件列表膨胀
        by_path: dict[str, dict] = {}
        for info in list(project.files or []):
            if isinstance(info, dict) and info.get("path"):
                by_path[info["path"]] = info
        for info in file_infos:
            by_path[info["path"]] = info

        existing_files = list(by_path.values())
        project.files = existing_files
        project.file_count = len(existing_files)
        project.total_size = sum(int(f.get("size", 0)) for f in existing_files)
        await db.commit()
        logger.info(f"[ProjectSave] 项目 {project.name} 更新: {project.file_count} 个文件, {project.total_size} bytes")


async def _run_with_cancel(coro, task_id: str, poll_interval: float = 2.0):
    """执行协程并轮询取消信号；取消时中断协程（含正在进行的 Agent HTTP 调用）。"""
    waiter = asyncio.create_task(coro)
    try:
        while True:
            done, _ = await asyncio.wait({waiter}, timeout=poll_interval)
            if waiter in done:
                return waiter.result()
            if await check_cancellation(task_id):
                waiter.cancel()
                try:
                    await waiter
                except BaseException:
                    pass
                raise TaskCancelledError(f"任务 {task_id} 已被取消")
    finally:
        if not waiter.done():
            waiter.cancel()
            try:
                await waiter
            except BaseException:
                pass


async def _execute_subtask(db: AsyncSession, subtask: SubTask, all_subtasks: dict):
    now = _utcnow_naive()
    # 取消时可能需要回滚会话，先缓存基本字段，避免回滚后触发异步惰性加载
    subtask_id = subtask.id
    task_id = subtask.task_id
    bound_agent_id = subtask.agent_id
    subtask_desc = subtask.description or ""

    # 子任务开始前检查取消信号
    if await check_cancellation(subtask.task_id):
        subtask.status = "cancelled"
        await db.commit()
        await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
        return

    # waiting → running
    subtask.status = "running"
    subtask.started_at = now
    await db.commit()
    await publish_subtask_status(subtask.task_id, subtask.id, "running")

    agent_result = await db.execute(
        select(Agent).where(Agent.id == subtask.agent_id)
    )
    agent = agent_result.scalar_one_or_none()
    # Agent 未匹配时回退到 DAG 节点声明的 agent_type，
    # 不能用 node_id 代替（否则 test/doc 节点会拿到 code_agent 的提示词与校验规则）
    agent_type = (
        agent.type if agent
        else (subtask.input_data or {}).get("agent_type")
        or "code_agent"
    )
    agent_endpoint = agent.endpoint if agent else None

    # 标记 Agent 为 BUSY（执行中）
    if agent and agent_endpoint and subtask.agent_id:
        await set_agent_busy(db, subtask.agent_id)
        logger.info(f"[AgentStatus] {agent.name}({agent.id[:8]}) → BUSY")

    context = _build_context(subtask, all_subtasks)

    # 按当前子任务的 agent_type 加载已启用技能，随 IoA 信封下发给 Agent 并注入其 system prompt
    skills_prompt = await get_skills_system_prompt(db, agent_type=agent_type)

    async def _dispatch_to_agent(agent_id: str, atype: str, attempt: int) -> dict:
        """向指定 Agent 发送 IoA REQUEST 并解析响应。"""
        # 查找 Agent 端点
        ag_result = await db.execute(select(Agent).where(Agent.id == agent_id))
        ag = ag_result.scalar_one_or_none()
        if not ag or not ag.endpoint:
            raise _AgentUnavailableError(f"Agent {agent_id[:8]} has no endpoint")

        # 自适应参数调整（用于附带 hint 到请求中）
        adaptive = AdaptiveParams.for_attempt(attempt)

        # 不向 Agent 下发明文密钥：模型配置由各 Agent 本地 .env 提供，
        # 避免端点和调用方被劫持后泄露后端保存的凭据。
        envelope = create_envelope(
            sender_id=ORCHESTRATOR_ID,
            receiver_id=agent_id,
            session_id=subtask.task_id,
            performative=Performative.REQUEST,
            content={
                "description": subtask.description,
                "task_context": subtask.input_data.get("task", ""),
                "language": subtask.input_data.get("language", "python"),
                "framework": subtask.input_data.get("framework", ""),
                "context": context,
                "_attempt": attempt,
                "_adaptive": adaptive,
                "_skills": skills_prompt,
            },
        )

        _record_message_sync(db, envelope)
        logger.info(f"[MsgLog] {ORCHESTRATOR_ID} → {agent_id[:8]} REQUEST (attempt={attempt})")

        async with httpx.AsyncClient(timeout=settings.execution_timeout) as client:
            url = ag.endpoint.rstrip("/") + "/task"
            headers = {}
            # 优先使用该 Agent 的专属令牌（自注册时下发），否则回退共享令牌
            task_token = ""
            if getattr(ag, "auth_token_enc", ""):
                try:
                    from app.schemas.agent import decrypt_api_key

                    task_token = decrypt_api_key(ag.auth_token_enc)
                except Exception as e:
                    logger.warning(f"[IoA] 解密 Agent {agent_id[:8]} 专属令牌失败: {e}")
            task_token = task_token or settings.agent_task_token or settings.agent_token
            if task_token:
                headers["X-Agent-Token"] = task_token
            resp = await client.post(url, json=envelope, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        # 校验响应信封结构
        try:
            validate_envelope(data)
        except Exception as e:
            logger.warning(f"[IoA] Agent {agent_id[:8]} 响应信封无效: {e}")
            raise _AgentUnavailableError(f"invalid envelope from {agent_id[:8]}: {e}")

        _record_message_sync(db, data, in_reply_to=envelope["msg_id"])
        logger.info(
            f"[MsgLog] {agent_id[:8]} → {ORCHESTRATOR_ID} {data.get('performative', '?')}"
        )

        performative = data.get("performative", "")
        if performative == "INFORM":
            content = data.get("content", {})
            result = content.get("result", content)
            if isinstance(result, dict):
                return result
            return {"code": str(result)}
        elif performative == "REJECT":
            error = data.get("content", {}).get("error", "agent rejected")
            raise _AgentUnavailableError(f"agent rejected: {error}")
        else:
            return data.get("content", data)

    async def _llm_fallback(atype: str, attempt: int) -> dict:
        """LLM 兜底生成，带自适应参数调整。

        模型配置完全来自 Agent 注册信息（api_key/model/api_format）。
        无可用 Agent 时从数据库查找任意已注册 Agent 兜底。
        """
        adaptive = AdaptiveParams.for_attempt(attempt)
        prompt_template = AGENT_PROMPTS.get(atype, AGENT_PROMPTS["code_agent"])

        # 提取语言约束
        language = subtask.input_data.get("language", "python")
        framework = subtask.input_data.get("framework", "")
        lang_str = language
        if framework:
            lang_str = f"{language} + {framework}"
        code_fence_tag = LANG_EXT.get(language.lower(), "python")

        prompt = prompt_template.format(
            description=subtask.description,
            task_context=subtask.input_data.get("task", ""),
            language_constraint=lang_str,
            code_fence_tag=code_fence_tag,
            context=context,
        )
        prompt = AdaptiveParams.simplify_prompt(prompt, attempt)

        _skills = skills_prompt

        # ── 从 Agent 注册信息获取模型配置 ────────────────
        agent_config = resolve_model_config(agent) if agent else None
        if agent_config is None:
            # 兜底：查找任意已注册的 Agent 配置
            try:
                agent_config = await resolve_first_agent_config(db)
            except RuntimeError as e:
                logger.error(f"[LLMFallback] {e}")
                raise

        messages = [
            {"role": "system", "content": _skills + "\n" + prompt if _skills else prompt},
            {"role": "user", "content": f"请执行: {subtask.description}"},
        ]
        raw = await chat_completion_with_config(
            agent_config,
            messages,
            temperature=adaptive["temperature"],
        )

        llm_req_id = str(uuid.uuid4())
        _record_message_sync(db, {
            "msg_id": llm_req_id,
            "session_id": subtask.task_id,
            "sender_id": ORCHESTRATOR_ID,
            "receiver_id": f"llm:{atype}",
            "performative": "REQUEST",
            "content": {
                "system_prompt": prompt[:1000],
                "user_message": messages[1]["content"],
                "temperature": adaptive["temperature"],
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        _record_message_sync(db, {
            "msg_id": str(uuid.uuid4()),
            "session_id": subtask.task_id,
            "sender_id": f"llm:{atype}",
            "receiver_id": ORCHESTRATOR_ID,
            "performative": "INFORM",
            "content": {"raw_response": raw[:2000]},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, in_reply_to=llm_req_id)
        logger.info(
            f"[MsgLog] {ORCHESTRATOR_ID} → LLM({atype}) "
            f"temp={adaptive['temperature']}"
        )

        return _parse_output(raw, atype, fallback_language=language)

    async def _on_self_healing_attempt(ctx: AttemptContext, exc: Exception | None):
        if exc:
            # 自愈重试中 → healing
            subtask.status = "healing"
            await db.commit()
            await publish_subtask_status(subtask.task_id, subtask.id, "healing")
            subtask.error_message = (
                f"自愈第 {ctx.attempt + 1} 次尝试失败 (agent={ctx.agent_id[:8] if ctx.agent_id else 'llm'}, "
                f"degraded={ctx.is_degraded}): {exc}"
            )
        else:
            subtask.error_message = (
                f"自愈成功: agent={ctx.agent_id[:8] if ctx.agent_id else 'llm'}, "
                f"attempt={ctx.attempt}, degraded={ctx.is_degraded}"
            )
        await db.commit()

    # demo 模式跳过故障转移/降级重试，减少演示等待
    from app.services.config_service import get_mode
    try:
        mode = await get_mode(db)
    except Exception:
        mode = "standard"

    try:
        # 轮询取消信号，使取消能够中断正在进行的 Agent / LLM 调用
        output = await _run_with_cancel(
            self_healing_execute(
                primary_agent_id=subtask.agent_id,
                agent_type=agent_type,
                db=db,
                execute_with_agent=_dispatch_to_agent,
                execute_llm_fallback=_llm_fallback,
                on_attempt=_on_self_healing_attempt,
                query_text=subtask.description or "",
                task_id=subtask.task_id,
                max_attempts=1 if mode == "demo" else None,
            ),
            subtask.task_id,
        )

        # 自愈执行完成后再次检查取消信号
        if await check_cancellation(subtask.task_id):
            subtask.status = "cancelled"
            await db.commit()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # running/healing → verifying
        subtask.status = "verifying"
        await db.commit()
        await publish_subtask_status(subtask.task_id, subtask.id, "verifying")

        # 校验执行结果 (全量三层校验，包含结构/类型/内容+warnings)
        validation = await validate_execution_result(agent_type, output)
        if not validation.passed:
            raise ValueError(f"输出校验失败: {'; '.join(validation.errors)}")

        # 校验警告写入 subtask 输出和日志
        if validation.warnings:
            logger.warning(
                f"[Validator] {agent_type} 输出校验 warning(s): {validation.warnings}"
            )
            output["_validation_warnings"] = validation.warnings

        subtask.status = "completed"
        subtask.output_data = output
        subtask.completed_at = _utcnow_naive()
        logger.info(
            f"[SubTask] {subtask.description[:30]}... "
            f"pending→waiting→running→{'healing→' if subtask.error_message and '自愈' in (subtask.error_message or '') else ''}"
            f"verifying→completed"
        )

        # 索引前再次检查取消信号（避免浪费 RAG 资源）
        if await check_cancellation(subtask.task_id):
            subtask.status = "cancelled"
            await db.commit()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # 执行成功 → 产物写入 RAG 证据层（找依据，后续由 LLMWiki/Ontology 整理与对齐）
        await ingest_evidence(
            agent_type=agent_type,
            description=subtask.description,
            output=output,
            task_id=subtask.task_id,
        )
        await publish_subtask_status(
            subtask.task_id, subtask.id, "completed",
            extra={"agent_type": agent_type},
        )
        # 恢复 Agent 为 ONLINE
        if agent and subtask.agent_id:
            await set_agent_online(db, subtask.agent_id)
    except TaskCancelledError:
        # 等待中的 Agent/LLM 调用可能刚被中断，当前会话状态不可靠，使用独立会话落库
        try:
            await db.rollback()
        except Exception:
            pass
        from app.api.deps import async_session

        async with async_session() as session:
            st = (
                await session.execute(select(SubTask).where(SubTask.id == subtask_id))
            ).scalar_one_or_none()
            if st:
                st.status = "cancelled"
                await session.commit()
            if bound_agent_id:
                await set_agent_online(session, bound_agent_id)
        await publish_subtask_status(task_id, subtask_id, "cancelled")
        logger.info(f"[SubTask] {subtask_desc[:30]}... 被取消")
        return
    except Exception as e:
        subtask.status = "failed"
        subtask.error_message = (
            subtask.error_message + f" | 最终失败: {e}"
            if subtask.error_message
            else str(e)
        )
        await publish_subtask_status(
            subtask.task_id, subtask.id, "failed",
            extra={"error": subtask.error_message},
        )
        # 标记 Agent 为 ERROR
        if agent and subtask.agent_id:
            await set_agent_error(db, subtask.agent_id, reason=str(e))
            logger.error(f"[AgentStatus] {agent.name}({agent.id[:8]}) → ERROR: {e}")
    await db.commit()


class _AgentUnavailableError(Exception):
    """智能体不可达异常，触发重试或 LLM 兜底。"""
    pass


def _build_context(subtask: SubTask, all_subtasks: dict) -> str:
    parts = []
    for dep_id in subtask.dependencies or []:
        dep = all_subtasks.get(dep_id)
        if dep and dep.output_data:
            for k, v in dep.output_data.items():
                if isinstance(v, str) and len(v) > 20:
                    parts.append(f"[{dep.description}] {k}:\n{v[:2000]}")
    return "\n\n".join(parts) if parts else "无"


LANG_EXT = {
    "python": "py", "py": "py",
    "typescript": "ts", "ts": "ts", "tsx": "tsx",
    "javascript": "js", "js": "js", "jsx": "jsx",
    "go": "go", "golang": "go",
    "rust": "rs", "rs": "rs",
    "java": "java",
    "kotlin": "kt", "kt": "kt",
    "swift": "swift",
    "ruby": "rb", "rb": "rb",
    "php": "php",
    "c": "c", "cpp": "cpp", "c++": "cpp",
    "csharp": "cs", "cs": "cs", "c#": "cs",
    "sh": "sh", "bash": "sh",
    "yaml": "yaml", "yml": "yml",
    "json": "json",
    "sql": "sql",
    "html": "html", "css": "css",
    "dockerfile": "dockerfile",
    "markdown": "md", "md": "md",
}


FILE_MARKER_PREFIXES = ("### file:", "// file:", "-- file:", "# file:")


def _file_marker_from_text(text: str) -> str:
    """从紧邻代码块前的文本中提取 `### file: path` 标记。

    LLM 常按示例把标记写在围栏外（而不是代码块内首行），两种都要兼容。
    """
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        for prefix in FILE_MARKER_PREFIXES:
            if line.lower().startswith(prefix):
                return line.split(":", 1)[1].strip()
        break  # 只看紧挨代码块的最后一个非空行
    return ""


def _parse_output(raw: str, agent_type: str, fallback_language: str = "python") -> dict:
    """解析 LLM 输出，支持多文件代码块。

    格式:
    1. LLM 在一个响应中使用多个 ``` 代码块，每个块开头可标注语言
    2. LLM 返回 JSON 格式的文件映射: {"files": {"path/to/file": "content", ...}, "language": "..."}
    3. LLM 在代码块前使用注释标注文件路径: // file: path/to/main.go

    Returns:
        - code_agent: {"files": {"main.py": "...", "utils.py": "..."}, "language": "python"}
        - 或兼容旧格式: {"code": "...", "language": "python"}
    """
    raw = raw.strip()

    # 评审/文档/规划类 Agent 只产出文本，不产出 files（否则校验器必然失败）
    if agent_type not in ("code_agent", "test_agent"):
        if agent_type == "review_agent":
            return {"review": raw}
        if agent_type == "doc_agent":
            return {"documentation": raw}
        if agent_type == "plan_agent":
            return {"plan": raw}

    # 尝试 JSON 格式
    if raw.startswith("{") and raw.endswith("}"):
        try:
            data = json.loads(raw)
            if "files" in data:
                return {"files": data["files"], "language": data.get("language", fallback_language)}
            if "code" in data:
                return {"code": data["code"], "language": data.get("language", fallback_language)}
        except (json.JSONDecodeError, TypeError):
            pass

    # 解析多代码块
    if "```" in raw:
        blocks = raw.split("```")
        files_output: dict[str, str] = {}
        primary_code = ""
        detected_lang = fallback_language
        current_file = ""

        for i in range(1, len(blocks), 2):
            if i >= len(blocks):
                break
            header_line, *code_lines = blocks[i].split("\n", 1)
            header = header_line.strip().lower()
            code = code_lines[0] if code_lines else ""

            # 检测语言
            if header and header in LANG_EXT:
                detected_lang = header

            # 优先取代码块外部的文件标记（如示例中的 `### file: path` 写在围栏前）
            if not current_file:
                current_file = _file_marker_from_text(blocks[i - 1])

            # 检测代码块内部的文件路径标记: ### file: path/to/x.py 或 // file: path/to/x.py
            lines = code.split("\n")
            if lines:
                first_line = lines[0].strip()
                if first_line.startswith("### file:") or first_line.startswith("// file:") or first_line.startswith("-- file:") or first_line.startswith("# file:"):
                    current_file = first_line.split("file:", 1)[1].strip()
                    code = "\n".join(lines[1:]).strip()
                elif first_line.startswith("// "):
                    parts = first_line[3:].strip()
                    if not parts.startswith("file:") and "/" in parts and "." in parts and len(parts) < 80:
                        current_file = parts
                        code = "\n".join(lines[1:]).strip()

            code = code.strip()
            if code:
                if current_file:
                    files_output[current_file] = code
                    current_file = ""
                elif not primary_code:
                    primary_code = code
                else:
                    # 没有文件标记的额外代码块 → 用序号命名
                    ext = LANG_EXT.get(detected_lang, "txt")
                    files_output[f"code_{len(files_output) + 1}.{ext}"] = code

        if files_output:
            files_output["_language"] = detected_lang
            if primary_code and not any(k.startswith("main.") for k in files_output):
                ext = LANG_EXT.get(detected_lang, "txt")
                files_output[f"main.{ext}"] = primary_code
            return {"files": files_output, "language": detected_lang}

        if agent_type == "code_agent":
            return {"code": primary_code or raw, "language": detected_lang}
        elif agent_type == "test_agent":
            return {"tests": primary_code or raw, "language": detected_lang}
        else:
            return {"code": primary_code or raw}

    # 无代码块
    if agent_type == "code_agent":
        return {"code": raw, "language": fallback_language}
    elif agent_type == "test_agent":
        return {"tests": raw, "language": fallback_language}
    elif agent_type == "review_agent":
        return {"review": raw}
    elif agent_type == "doc_agent":
        return {"documentation": raw}
    elif agent_type == "plan_agent":
        return {"plan": raw}
    return {"code": raw, "language": fallback_language}


def _record_message_sync(
    db: AsyncSession,
    envelope: dict,
    in_reply_to: str | None = None,
) -> None:
    """将 IoA 协议信封持久化到 messages 表（同步写入，调用方自行 commit）。

    对齐 Message 模型的字段映射:
    - envelope 的 msg_id / session_id / sender_id / receiver_id /
      performative / content / timestamp / in_reply_to
    """
    msg = Message(
        id=str(uuid.uuid4()),
        msg_id=envelope.get("msg_id", ""),
        session_id=envelope.get("session_id", ""),
        sender_id=envelope.get("sender_id", ""),
        receiver_id=envelope.get("receiver_id", ""),
        performative=envelope.get("performative", ""),
        content=redact_sensitive(envelope.get("content", {})),
        in_reply_to=in_reply_to or envelope.get("in_reply_to"),
        timestamp=_utcnow_naive(),
    )
    db.add(msg)
