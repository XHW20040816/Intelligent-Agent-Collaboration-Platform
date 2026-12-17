"""`execution_engine` 的 subtask 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.agent_prompts import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_PROMPTS,
    build_agent_prompt,
    render_prompt,
)
from app.core.agent_scope import agent_owner_scope, agent_visible_to
from app.core.code_index import normalize_rel_path
from app.core.concurrency import ConcurrencyWaitTimeout, subtask_slot
from app.core.context_builder import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_CONTEXT_MAX_CHARS,
    _build_context,
)
from app.core.execution_project_io import (  # noqa: F401 — 项目产物落盘定义已下沉，保留历史导入面
    _collect_planned,
    _finalize_project,
    _flush_subtask_output,
    _node_label,
    _persist_planned,
    _save_code_to_project,
    _settle_aborted_project,
    _status_message,
)
from app.core.ioa_protocol import Performative, create_envelope, validate_envelope
from app.core.llm_client import (
    chat_completion_with_config,
    resolve_agent_config_by_id,
    resolve_first_agent_config,
    resolve_model_config,
    resolve_registered_agent_config,
)
from app.core.observability import log_swallowed
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)
from app.core.project_files import (
    _load_existing_project_files,
    _project_inventory,
)
from app.core.redis_client import (
    check_cancellation,
    publish_subtask_status,
    touch_task_heartbeat,
)
from app.core.sanitize import redact_sensitive
from app.core.self_healing import (
    AdaptiveParams,
    AttemptContext,
    TaskCancelledError,
    self_healing_execute,
)
from app.core.skill_loader import get_skills_system_prompt
from app.core.team_formation import (
    TEAM_MODE_IOA,
    team_mode_of_subtask,
    team_mode_of_task,
)
from app.core.time_utils import utcnow
from app.core.validator import validate_execution_result
from app.models.agent import Agent
from app.models.message import Message
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.services.agent_service import (
    set_agent_busy,
    set_agent_error,
    set_agent_online,
)

from . import agent_stream, constants, evidence, failures


async def _execute_subtask_isolated(task_id: str, subtask_id: str, owner_id: str = "") -> None:
    """每个并发子任务使用独立 AsyncSession，避免共享 session 并发操作。

    进入前先拿并发槽位：排队中的子任务不持有数据库连接，否则连接池会先被
    排队者吃光，闸门就形同虚设。
    """
    from app.db import async_session

    try:
        # 排队期间续任务心跳：一层 8 个节点抢 2 个槽位时，排队可能持续几分钟，
        # 心跳 TTL 只有 120s，不断的话看门狗会把"仍在排队"的任务当孤儿回收。
        async with subtask_slot(
            task_id=task_id,
            on_wait=lambda: touch_task_heartbeat(task_id),
        ):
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

                await _execute_subtask(session, subtask, by_node, owner_id)
    except ConcurrencyWaitTimeout as exc:
        logger.error(f"[Gate] 子任务 {subtask_id[:8]} 排队超时: {exc}")
        await failures._fail_subtask_on_gate_timeout(subtask_id, str(exc))


async def _execute_subtask(db: AsyncSession, subtask: SubTask, all_subtasks: dict, owner_id: str = ""):
    now = utcnow()
    # 取消时可能需要回滚会话，先缓存基本字段，避免回滚后触发异步惰性加载
    subtask_id = subtask.id
    task_id = subtask.task_id
    node_id = subtask.node_id or ""
    bound_agent_id = subtask.agent_id
    subtask_desc = subtask.description or ""

    # 子任务开始前检查取消信号
    if await check_cancellation(subtask.task_id):
        await db.execute(
            update(SubTask)
            .where(SubTask.id == subtask_id)
            .where(SubTask.status.in_(("pending", "waiting", "running")))
            .values(status="cancelled", completed_at=now)
        )
        await db.commit()
        await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
        return

    # waiting → running：用条件更新而不是 ORM 赋值。
    # cancel 端点与执行引擎是不同 session（多 worker 下甚至是不同进程），
    # 无条件赋值会把刚写入的 cancelled 覆盖回 running，导致取消后子任务
    # 继续执行并最终变成 completed。
    started = await db.execute(
        update(SubTask)
        .where(SubTask.id == subtask_id)
        .where(SubTask.status.in_(("pending", "waiting")))
        .values(status="running", started_at=now),
        execution_options={"synchronize_session": "fetch"},
    )
    await db.commit()
    if started.rowcount == 0:
        await db.refresh(subtask)
        logger.info(
            f"[SubTask] {subtask_id[:8]} 状态已变为 {subtask.status}，跳过执行"
        )
        await publish_subtask_status(task_id, subtask_id, subtask.status)
        return
    await publish_subtask_status(subtask.task_id, subtask.id, "running")

    agent_result = await db.execute(
        select(Agent).where(Agent.id == subtask.agent_id)
    )
    agent = agent_result.scalar_one_or_none()
    # 第二道闸：即使 subtask.agent_id 被旧数据/恶意写入指向别人的 Agent，
    # 执行期也不能把提示词和产物送过去；降级为本节点无绑定，走本人候选或 LLM。
    if agent is not None and not agent_visible_to(agent, owner_id):
        logger.error(
            f"[AgentScope] 子任务 {subtask_id[:8]} 绑定的 Agent {agent.id[:8]} "
            f"不属于任务所有者 {owner_id or '<global>'}，已解除绑定"
        )
        subtask.agent_id = None
        bound_agent_id = None
        agent = None
        await db.commit()
    # Agent 未匹配时回退到 DAG 节点声明的 agent_type，
    # 不能用 node_id 代替（否则 test/doc 节点会拿到 code_agent 的提示词与校验规则）
    agent_type = (
        agent.type if agent
        else (subtask.input_data or {}).get("agent_type")
        or "code_agent"
    )
    agent_endpoint = agent.endpoint if agent else None

    # 档位随信封下发（IoA content 追加字段，协议与响应结构不变）：
    # Agent 服务据此判断是否启用 Pro 专属子流程（如 Doc Agent 的 CrewAI 流水线）
    _task_row = await db.get(TaskModel, subtask.task_id)
    runtime_profile = getattr(_task_row, "runtime_profile", None) or "flash"

    # 模型调用统一走后端代理：不再把厂商密钥随信封下发。后端签发短期任务
    # 令牌，Agent 凭它调用 /api/v1/llm/chat，由后端解密已注册模型并完成调用；
    # Agent 进程、HTTP 传输和日志里都不会出现 api_key。未注册模型时保持原
    # 行为（Agent 读取本地 .env），兼容纯本地开发。
    _pro_llm_proxy: dict | None = None
    _llm_agent_id = subtask.agent_id or (agent.id if agent else "")
    try:
        # 与代理侧保持同一口径：优先用执行该子任务的 Agent 自己的模型配置，
        # 取不到才回退到默认（第一个可用）配置；否则下发给 Agent 的 model 名
        # 与代理实际调用的模型会不一致。
        _cfg = (
            await resolve_agent_config_by_id(
                db, _llm_agent_id, owner_id=owner_id or None
            )
            if _llm_agent_id
            else None
        )
        if _cfg is None:
            # 严格按任务归属取配置：绝不回落到别的用户的智能体密钥
            _cfg = await resolve_registered_agent_config(db, owner_id=owner_id or None)
    except Exception as exc:  # noqa: BLE001 - 未注册模型时由 Agent 本地配置兜底
        logger.warning(f"[LLM] 解析前端注册模型配置失败: {exc}")
        _cfg = None
    if _cfg is not None:
        from app.core.llm_token import create_agent_llm_token

        _pro_llm_proxy = {
            "token": create_agent_llm_token(
                subtask.task_id,
                _llm_agent_id,
                settings.agent_llm_proxy_token_ttl,
            ),
            "model": _cfg.model,
            "provider": _cfg.provider,
        }

    # 标记 Agent 为 BUSY（执行中）
    if agent and agent_endpoint and subtask.agent_id:
        await set_agent_busy(db, subtask.agent_id)
        logger.info(f"[AgentStatus] {agent.name}({agent.id[:8]}) → BUSY")

    async def _release_busy_agent():
        """取消等提前退出路径恢复 Agent 在线状态，避免永久卡在 BUSY。

        取消端点只写 Redis 信号并改 subtask 状态，不碰 Agent；若不在此恢复，
        执行引擎检测到取消后直接 return，Agent 会永远停在 busy，影响前端展示与调度。
        """
        if bound_agent_id:
            try:
                await set_agent_online(db, bound_agent_id)
                logger.info(
                    f"[AgentStatus] {bound_agent_id[:8]} → ONLINE（提前退出恢复）"
                )  # pragma: no cover - 日志行
            except Exception as ae:  # pragma: no cover - 恢复失败只记日志
                logger.warning(
                    f"[AgentStatus] 恢复 Agent {bound_agent_id[:8]} 在线状态失败: {ae}"
                )  # pragma: no cover

    _input = subtask.input_data or {}
    # 本节点要写的文件若已存在于项目目录（增量修改），把现状取回来一起注入，
    # 否则模型会凭空重写、把已有实现覆盖掉。
    _own_files = [
        rel
        for rel in (normalize_rel_path(f) for f in (_input.get("files") or []) if isinstance(f, str))
        if rel
    ]
    _existing = await _load_existing_project_files(db, subtask.task_id, _own_files)
    # 修复重试：磁盘上那份是自己刚生成、且编译不过的版本。再把它作为"现有实现"
    # 注入，模型只会照着坏代码改表面；清空后让它按错误提示重新生成。
    _repair_hint = str(_input.get("_repair_hint") or "").strip()
    if _repair_hint:
        _existing = {}
    # 清单里排除本节点要重写的文件：它们的现状已在 _existing 里给了全文
    _inventory = [p for p in await _project_inventory(db, subtask.task_id) if p not in set(_own_files)]
    context = _build_context(subtask, all_subtasks, existing=_existing, inventory=_inventory)
    if _repair_hint:
        context = (
            "⚠️ 本节点上次产出未通过编译验证，本次必须修正以下错误"
            "（不要重复同样的写法）：\n"
            f"{_repair_hint}\n\n" + context
        )

    # 按当前子任务的 agent_type 加载已启用技能，随 IoA 信封下发给 Agent 并注入其 system prompt。
    # query 里带上任务原文（input_data.task）：用户在需求里写的 @技能名 就是在这里被识别，
    # 子任务描述由 LLM 生成、不含触发词，所以必须把原文一起传进来。
    skills_prompt = await get_skills_system_prompt(
        db,
        agent_type=agent_type,
        query=f"{subtask.description}\n{_input.get('task', '')}",
    )

    async def _dispatch_to_agent(
        agent_id: str, atype: str, attempt: int,
        preloaded_agent=None, log_messages: bool = True,
    ) -> dict:
        """向指定 Agent 发送 IoA REQUEST 并解析响应。

        preloaded_agent / log_messages 供并行竞速使用：竞速时多个协程共享
        同一个 AsyncSession，不能各自查库/写 messages；因此 Agent 对象预先取好，
        协议日志在竞速路径关闭，只保留最终结果。
        """
        # 查找 Agent 端点
        if preloaded_agent is not None:  # pragma: no cover - 并行竞速预加载路径
            ag = preloaded_agent
            if not agent_visible_to(ag, owner_id):  # pragma: no cover - 并行竞速预加载校验
                raise agent_stream._AgentUnavailableError(
                    f"Agent {agent_id[:8]} 不属于任务所有者"
                )  # pragma: no cover
        else:
            ag_result = await db.execute(
                select(Agent).where(
                    Agent.id == agent_id,
                    agent_owner_scope(owner_id),
                )
            )
            ag = ag_result.scalar_one_or_none()
        if not ag or not ag.endpoint:
            raise agent_stream._AgentUnavailableError(f"Agent {agent_id[:8]} has no endpoint")

        # 重试前先取消上一次可能仍在跑的 LLM 调用，避免新旧请求并发占用 Agent
        if attempt > 0:
            await failures._cancel_agent_task(ag, subtask.task_id)

        # 自适应参数调整（用于附带 hint 到请求中）
        adaptive = AdaptiveParams.for_attempt(attempt)

        # 方案 8.4 Agent 调用契约：执行标识与幂等键随请求下发，
        # Agent 侧日志与结果可回链到 execution_id + node_id + invocation_seq。
        _exec_id = getattr(_task_row, "execution_id", None) or ""
        _trace = getattr(_task_row, "trace_id", None) or ""
        _invocation_seq = attempt + 1  # 业务性调用序号：首次为 1，重试递增
        _node_key = node_id or subtask_id

        # 模型凭据只下发给 Pro 档的可信 Agent 端点；Flash 不携带任何密钥。
        _content = {
            "description": subtask.description,
            "task_context": subtask.input_data.get("task", ""),
            "language": subtask.input_data.get("language", "python"),
            "framework": subtask.input_data.get("framework", ""),
            "priority": int(getattr(subtask, "priority", 3) or 3),
            "acceptance": list(
                getattr(subtask, "acceptance", None)
                or (subtask.input_data or {}).get("acceptance")
                or []
            ),
            "context": context,
            "runtime_profile": runtime_profile,
            "execution_id": _exec_id,
            "node_id": node_id or subtask_id,
            "invocation_seq": _invocation_seq,
            "idempotency_key": f"{_exec_id}:{_node_key}:{_invocation_seq}",
            "trace_id": _trace,
            "_attempt": attempt,
            "_adaptive": adaptive,
            "_skills": skills_prompt,
        }
        if _pro_llm_proxy is not None:
            _content["model_proxy"] = _pro_llm_proxy
            # 代理模式下 CrewAI 照样能跑：Agent 拿令牌调后端的 OpenAI 兼容端点
            # （/api/v1/llm/v1/chat/completions），厂商密钥不出后端。
            # 之前这里写死 False，等于把 Doc Agent 的多阶段流水线整段关掉。
            _content["pro_crewai_enabled"] = settings.pro_crewai_enabled
        envelope = create_envelope(
            sender_id=constants.ORCHESTRATOR_ID,
            receiver_id=agent_id,
            session_id=subtask.task_id,
            performative=Performative.REQUEST,
            content=_content,
        )

        # 信封里带着技能文本（可达上万字符），落库时只留体积标记：
        # messages 是协议审计日志，不该为每个 REQUEST 存一份整库技能/密钥
        log_envelope = dict(envelope)
        log_content = dict(envelope.get("content") or {})
        if log_content.get("_skills"):
            log_content["_skills"] = f"<{len(skills_prompt)} chars，已省略>"
        if log_content.get("model_proxy"):
            log_content["model_proxy"] = "<已省略>"
        log_envelope["content"] = log_content
        if log_messages:
            _record_message_sync(db, log_envelope)
            logger.info(
                f"[MsgLog] {constants.ORCHESTRATOR_ID} → {agent_id[:8]} REQUEST"
                f" (attempt={attempt}, profile={runtime_profile},"
                f" execution={_exec_id[:12]}, node={_node_key},"
                f" seq={_invocation_seq}, trace={_trace[:16]})"
            )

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

            # 流式路径：Agent 支持 /task/stream 时边生成边推增量到 WS；
            # 端点不存在（404/405，旧版 Agent）时回退普通 /task。
            data = None
            if settings.agent_stream_enabled:
                data = await agent_stream.stream_via_agent(
                    client, ag.endpoint, headers, envelope,
                    task_id=subtask.task_id, subtask_id=subtask.id,
                )
            if data is None:
                resp = await client.post(url, json=envelope, headers=headers)
                resp.raise_for_status()
                data = await agent_stream._read_response_json(resp)

        # 校验响应信封结构
        try:
            validate_envelope(data)
        except Exception as e:
            logger.warning(f"[IoA] Agent {agent_id[:8]} 响应信封无效: {e}")
            raise agent_stream._AgentUnavailableError(f"invalid envelope from {agent_id[:8]}: {e}") from e

        if log_messages:
            _record_message_sync(db, data, in_reply_to=envelope["msg_id"])
            logger.info(
                f"[MsgLog] {agent_id[:8]} → {constants.ORCHESTRATOR_ID} {data.get('performative', '?')}"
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
            raise agent_stream._AgentUnavailableError(f"agent rejected: {error}")
        else:
            return data.get("content", data)

    async def _llm_fallback(atype: str, attempt: int) -> dict:
        """LLM 兜底生成，带自适应参数调整。

        模型配置完全来自 Agent 注册信息（api_key/model/api_format）。
        无可用 Agent 时从数据库查找任意已注册 Agent 兜底。
        """
        adaptive = AdaptiveParams.for_attempt(attempt)

        # 提取语言约束
        language = subtask.input_data.get("language", "python")
        framework = subtask.input_data.get("framework", "")

        # 用 render_prompt 而不是 str.format：模板里有 JSON 示例（{ "name": ... }），
        # format 会把它当占位符抛 KeyError，导致代码节点的 LLM 兜底永远失败。
        prompt = build_agent_prompt(
            agent_type=atype,
            description=subtask.description,
            task_context=subtask.input_data.get("task", ""),
            language=language,
            framework=framework,
            context=context,
        )
        acceptance = list(
            getattr(subtask, "acceptance", None)
            or (subtask.input_data or {}).get("acceptance")
            or []
        )
        if acceptance:
            prompt += "\n\n【验收条件（完成前逐条自检）】\n" + "\n".join(
                f"- {item}" for item in acceptance
            )
        prompt = AdaptiveParams.simplify_prompt(prompt, attempt)

        _skills = skills_prompt

        # ── 从 Agent 注册信息获取模型配置 ────────────────
        agent_config = resolve_model_config(agent) if agent else None
        if agent_config is None:
            # 兜底：只找任务所属用户自己的智能体配置（看不到就用环境变量/报错）
            try:
                agent_config = await resolve_first_agent_config(
                    db, owner_id=owner_id or None
                )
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
            "sender_id": constants.ORCHESTRATOR_ID,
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
            "receiver_id": constants.ORCHESTRATOR_ID,
            "performative": "INFORM",
            "content": {"raw_response": raw[:2000]},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, in_reply_to=llm_req_id)
        logger.info(
            f"[MsgLog] {constants.ORCHESTRATOR_ID} → LLM({atype}) "
            f"temp={adaptive['temperature']}"
        )

        return _parse_output(raw, atype, fallback_language=language)

    async def _on_self_healing_attempt(ctx: AttemptContext, exc: Exception | None):
        if exc:
            # 自愈重试中 → healing（条件更新，取消写入的 cancelled 优先级更高）
            moved = await failures._set_subtask_state(
                db, subtask.id, ("running", "healing", "verifying"), "healing"
            )
            if moved:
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

    async def _request_group_help(ctx, failed_agent_ids: list[str]) -> dict | None:
        """动态成团模式下，节点失败后先在群内求助，由成员自行决定是否接手。

        有人接手时子任务已改绑给它；无人应答返回 None，继续走同类型备用链路。
        模式取子任务创建时的固化值（旧数据回退到任务级固化值），不看全局配置。
        """
        mode = team_mode_of_subtask(subtask) or team_mode_of_task(_task_row)
        if mode != TEAM_MODE_IOA:
            return None
        from app.core.group_negotiation import request_help

        helper = await request_help(
            db,
            subtask,
            owner_id=owner_id,
            failed_agent_ids=failed_agent_ids,
            reason=str(ctx.last_error)[:300] if ctx.last_error else (subtask.error_message or ""),
        )
        if helper is None:
            return None
        return {"id": helper.id, "name": getattr(helper, "name", helper.id)}

    try:
        # 可选并行竞速：同类型多个在线 Agent 同时执行，校验后择优。
        # 默认关闭（AGENT_RACE_ENABLED=false），避免成本与耗时翻倍。
        race_result = None
        if settings.agent_race_enabled:
            try:
                race_agents = (await db.execute(
                    select(Agent).where(
                        Agent.type == agent_type,
                        Agent.status.in_(["online", "busy"]),
                        agent_owner_scope(owner_id),
                    )
                )).scalars().all()
                race_agents = [
                    a for a in race_agents if a.endpoint
                ][: max(2, settings.agent_race_candidates)]
                if len(race_agents) >= 2:
                    from app.core.agent_race import budget_allows_race, run_race

                    # 成本护栏：竞速把同一子任务跑 N 次，成本线性上升。
                    # 剩余额度不足以覆盖增量时跳过竞速、走串行，避免月初就把
                    # 预算打穿（预算读不到时放行，护栏失败不改业务结果）。
                    allowed, reason = await budget_allows_race(
                        db, owner_id, len(race_agents)
                    )
                    if not allowed:
                        logger.warning(f"[Race] 预算不足，跳过竞速走串行：{reason}")
                        race_agents = []
                if len(race_agents) >= 2:
                    from app.core.agent_race import run_race

                    async def _race_validate(_aid, _output):
                        return await validate_execution_result(agent_type, _output)

                    race_result = await run_race(
                        [a.id for a in race_agents],
                        lambda aid: _dispatch_to_agent(
                            aid, agent_type, 0,
                            preloaded_agent=next(a for a in race_agents if a.id == aid),
                            log_messages=False,
                        ),
                        _race_validate,
                        min_agree=settings.agent_race_min_agree,
                        timeout=settings.execution_timeout,
                    )
                    logger.info(
                        f"[Race] {agent_type}: {race_result.passed_count}/{len(race_agents)} 通过，"
                        f"winner={race_result.winner_id[:8]} conflict={race_result.conflict}"
                    )
                    # 文件级冲突留痕：胜出者内容保留，冲突事件入库供人工裁决
                    if race_result.file_conflicts:
                        from app.models.race_conflict import RaceConflict

                        for conflict in race_result.file_conflicts:
                            db.add(RaceConflict(
                                task_id=subtask.task_id,
                                subtask_id=subtask.id,
                                agent_type=agent_type,
                                path=conflict.get("path", "")[:400],
                                winner_agent_id=conflict.get("winner_agent_id", ""),
                                other_agent_id=conflict.get("other_agent_id", ""),
                                resolution=conflict.get("resolution", "winner"),
                                detail={
                                    "candidates": [a.id for a in race_agents],
                                    # 语义级判定结果随冲突一起入库：人工裁决时
                                    # 先看 kind/mergeable，不用重新 diff 两份产物
                                    "kind": conflict.get("kind", ""),
                                    "mergeable": conflict.get("mergeable", False),
                                    "ranges": conflict.get("ranges", []),
                                    "symbols": conflict.get("symbols", []),
                                    "other_line_count": conflict.get("other_line_count", 0),
                                },
                            ))
                        await db.commit()

                    # 冲突策略：AGENT_RACE_CONFLICT_POLICY=rollback 时，只要出现
                    # 不可合并的真冲突（同名符号各写一套 / 整段重写），就丢弃
                    # 竞速结果回滚到串行自愈——那里有完整校验与失败回灌，
                    # 比"随机挑一个通过的候选"更可控。
                    from app.core.agent_race import rollback_recommended

                    if rollback_recommended(
                        race_result, settings.agent_race_conflict_policy
                    ):
                        logger.warning(
                            f"[Race] 检测到 {len(race_result.file_conflicts)} 处不可合并冲突，"
                            "按策略回滚串行执行"
                        )
                        race_result = None
            except Exception as race_exc:  # pragma: no cover - 竞速异常回退串行
                logger.warning(
                    f"[Race] 竞速失败，回退串行自愈链路: {race_exc}"
                )  # pragma: no cover
                race_result = None  # pragma: no cover

        if race_result is not None:
            output = race_result.output
        else:
            # 轮询取消信号，使取消能够中断正在进行的 Agent / LLM 调用
            output = await agent_stream._run_with_cancel(
                self_healing_execute(
                    primary_agent_id=subtask.agent_id,
                    agent_type=agent_type,
                    db=db,
                    execute_with_agent=_dispatch_to_agent,
                    execute_llm_fallback=_llm_fallback,
                    on_attempt=_on_self_healing_attempt,
                    query_text=subtask.description or "",
                    task_id=subtask.task_id,
                    find_backup=_request_group_help,
                    owner_id=owner_id,
                ),
                subtask.task_id,
            )

        # 自愈执行完成后再次检查取消信号
        if await check_cancellation(subtask.task_id):
            subtask.status = "cancelled"
            await db.commit()
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # running/healing → verifying（条件更新：取消可能已抢先把本子任务置为 cancelled）
        if not await failures._set_subtask_state(
            db, subtask.id, ("running", "healing", "verifying"), "verifying"
        ):
            await db.refresh(subtask)
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return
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

        # 索引前再次检查取消信号（避免浪费 RAG 资源）
        if await check_cancellation(subtask.task_id):
            await db.refresh(subtask)
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # 原子写终态：若 cancel 端点已抢先把本子任务置为 cancelled，这里不覆盖。
        # 必须在 ingest 之前落库，确保取消判定基于最新状态。
        finished = await failures._finish_subtask(
            db, subtask, "completed",
            output_data=output,
            completed_at=utcnow(),
        )
        if not finished:
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return
        from app.core.agent_metrics import record_attempt

        if subtask.agent_id:
            await record_attempt(subtask.agent_id, True)
        logger.info(
            f"[SubTask] {subtask.description[:30]}... "
            f"pending→waiting→running→{'healing→' if subtask.error_message and '自愈' in (subtask.error_message or '') else ''}"
            f"verifying→completed"
        )

        # 节点完成即落盘：后面任何节点挂掉都不该把这一份带走（部分落盘）。
        # 独立会话 + 内部吞异常：落盘失败不能反过来把已完成的节点判失败。
        await _flush_subtask_output(subtask.task_id, subtask.id)

        # 执行成功 → 产物写入 RAG 证据层（找依据，后续由 LLMWiki/Ontology 整理与对齐）。
        # 后台执行：模型冷启动要十几秒甚至更久，同步等待会把整条任务链卡在 running。
        evidence._schedule_evidence_index(
            agent_type=agent_type,
            description=subtask.description,
            output=output,
            task_id=subtask.task_id,
            owner_id=owner_id,
            node_id=node_id,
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
        except Exception as exc:  # pragma: no cover - 回滚失败属双故障
            log_swallowed(
                __name__, "_execute_subtask", exc, level="warning"
            )  # pragma: no cover
        from app.db import async_session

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
        failed_reason = (
            subtask.error_message + f" | 最终失败: {e}"
            if subtask.error_message
            else str(e)
        )
        # 同样用条件更新，避免失败状态覆盖 cancel 端点写入的 cancelled
        failed_ok = await failures._finish_subtask(
            db, subtask, "failed", error_message=failed_reason,
        )
        if failed_ok:
            await publish_subtask_status(
                subtask.task_id, subtask.id, "failed",
                extra={"error": failed_reason},
            )
        from app.core.agent_metrics import record_attempt

        if subtask.agent_id:
            await record_attempt(subtask.agent_id, False)
        # 标记 Agent 为 ERROR
        if agent and subtask.agent_id:
            await set_agent_error(db, subtask.agent_id, reason=str(e))
            logger.error(f"[AgentStatus] {agent.name}({agent.id[:8]}) → ERROR: {e}")
    else:
        # completed 分支已在 _finish_subtask 内 commit；其它路径统一在此提交
        await db.commit()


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
        timestamp=utcnow(),
    )
    db.add(msg)
