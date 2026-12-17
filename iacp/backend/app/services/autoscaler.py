"""按队列深度自动扩缩容 Agent 实例。

机制：
- 看门狗周期统计排队中的子任务数（queue depth）；
- 深度超过 scale_up_threshold → 把 paused 的同类型 Agent 恢复 online（扩容）；
- 深度低于 scale_down_threshold 且 Agent 真正空闲超过 idle_minutes → 暂停为
  paused（缩容）：判据是「没有在跑的子任务」+「最近一次任务结束已超阈值」，
  心跳保持、调度器跳过，不销毁进程，扩容时立即恢复；
- 动作事件写入 Redis 列表（TTL 保留），供运维接口/前端查看。

 paused 是调度器感知的"软下线"：单机部署下自动拉起/杀掉 Agent 进程
不属于后端职责，由 compose/systemd 层按 desired 状态执行。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.redis_client import get_redis
from app.models.agent import Agent
from app.models.task import SubTask
from app.schemas.agent import AgentStatus

EVENTS_KEY = "autoscaler:events"
EVENTS_TTL = 7 * 86400


async def _is_managed(agent_id: str) -> bool:
    """该实例是否由后端托管（可被拉起/停止）。

    只托管实例才归 autoscaler 管。静态拓扑（compose 里 launch_agents 固定拉起的
    五个 Agent 进程）进程一直在跑，把它标 paused 不会停掉任何东西，只会让调度器
    跳过它——平台侧于是"看起来一个 Agent 都没有"，意图解析和分发同时失血。

    Redis 判不了时按"非托管"处理：缩容会降低可用性，判不了就不做（fail-closed）。
    """
    from app.services import agent_runtime_registry

    return await agent_runtime_registry.has_entry(agent_id) is True


async def queue_depth(db: AsyncSession) -> int:
    """排队中的子任务数（pending + queued，尚未分发的部分）。"""
    result = await db.execute(
        select(func.count()).select_from(SubTask).where(
            SubTask.status.in_(["pending", "queued"])
        )
    )
    return int(result.scalar_one())


async def _record_event(event: dict) -> None:
    import json
    import time

    try:
        r = await get_redis()
        event["ts"] = time.time()
        await r.lpush(EVENTS_KEY, json.dumps(event, ensure_ascii=False))
        await r.ltrim(EVENTS_KEY, 0, 199)
        await r.expire(EVENTS_KEY, EVENTS_TTL)
    except Exception as exc:
        logger.debug(f"[Autoscaler] 事件写入失败: {exc}")


async def evaluate(db: AsyncSession) -> dict:
    """执行一轮评估并落地扩缩容动作，返回摘要。"""
    depth = await queue_depth(db)
    actions: list[dict] = []
    if depth >= settings.autoscaler_scale_up_threshold:
        # 扩容：恢复 paused 的托管实例（静态拓扑不参与，管理员的手动暂停不被覆盖）
        paused = (
            await db.execute(
                select(Agent).where(Agent.status == "paused")
            )
        ).scalars().all()
        restored = 0
        for agent in paused:
            if restored >= max(1, depth // max(1, settings.autoscaler_scale_up_threshold)):
                break
            if not await _is_managed(agent.id):
                continue
            agent.status = AgentStatus.ONLINE.value
            actions.append({"action": "scale_up", "agent_id": agent.id, "queue_depth": depth})
            restored += 1
        if actions:
            await db.commit()
            logger.warning(f"[Autoscaler] 队列积压 {depth}，已恢复 {len(actions)} 个暂停实例")
    elif depth <= settings.autoscaler_scale_down_threshold:
        # 缩容：真正空闲的 online 实例暂停（每轮至多 1 个，避免振荡）。
        # 空闲判据不能用心跳：正常 Agent 会持续续心跳，"在线且很久没心跳"
        # 不存在。改为「没有在跑的子任务」+「最近一次任务结束已超过空闲阈值」，
        # 从未跑过任务的实例以创建时间起算，避免刚上线就被暂停。
        idle_before = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            minutes=settings.autoscaler_idle_minutes
        )
        busy_subtask = (
            select(SubTask.id)
            .where(
                SubTask.agent_id == Agent.id,
                SubTask.status.in_(("pending", "queued", "running", "healing", "verifying", "waiting")),
            )
            .exists()
        )
        idle_since = func.coalesce(Agent.last_task_finished_at, Agent.created_at)
        # 多取几个候选：静态拓扑的实例要跳过，limit(1) 会被它们占满。
        candidates = (
            await db.execute(
                select(Agent)
                .where(
                    Agent.status == AgentStatus.ONLINE.value,
                    ~busy_subtask,
                    idle_since < idle_before,
                )
                .order_by(idle_since.asc())  # 最久没干活的先暂停
                .limit(10)
            )
        ).scalars().all()
        idle = None
        for candidate in candidates:
            if await _is_managed(candidate.id):
                idle = candidate
                break
        if idle is not None:
            idle.status = AgentStatus.PAUSED.value
            actions.append({"action": "scale_down", "agent_id": idle.id, "queue_depth": depth})
            await db.commit()
            logger.info(f"[Autoscaler] 低负载（深度 {depth}），暂停空闲实例 {idle.id[:8]}")
    if actions:
        for action in actions:
            await _record_event(action)
    return {"queue_depth": depth, "actions": actions}
