"""智能体服务：心跳与在线状态刷新、批量激活、语义索引重建与状态流转。"""

import asyncio
import time
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.agent_scope import agent_owner_scope
from app.core.time_utils import utcnow
from app.models.agent import Agent

# 索引重建是重操作（加载 embedding 模型 + encode），放到后台单飞执行
_rebuild_task: asyncio.Task | None = None
# 重建期间又有新变更时置位，当前轮结束后再补一轮，避免丢更新
_rebuild_pending = False
# Agent 列表轮询的状态刷新节流（秒）
STATUS_REFRESH_INTERVAL = 10.0
_last_status_refresh = 0.0


async def rebuild_discovery_index(db: AsyncSession) -> None:
    """从数据库刷新 Agent 语义发现索引。faiss 未安装时静默跳过。"""
    try:
        from app.core.agent_discovery import build_index
        result = await db.execute(select(Agent).where(Agent.status.in_(["online", "busy"])))
        agents = result.scalars().all()
        agent_dicts = [
            {"id": a.id, "name": a.name, "type": a.type, "capabilities": a.capabilities}
            for a in agents
        ]
        await asyncio.to_thread(build_index, agent_dicts)
    except (ModuleNotFoundError, RuntimeError):
        pass  # faiss 未安装或加载失败，跳过索引重建
    except Exception:
        logger.exception("[AgentDiscovery] 索引重建失败")


async def _rebuild_discovery_index_worker() -> None:
    """后台任务：使用独立 session 重建索引，避免请求内同步等待。"""
    from app.db import async_session
    global _rebuild_task, _rebuild_pending
    try:
        while True:
            _rebuild_pending = False
            async with async_session() as session:
                await rebuild_discovery_index(session)
            if not _rebuild_pending:
                break
    finally:
        _rebuild_task = None
        # 处理「任务即将结束时有新请求」的竞态
        if _rebuild_pending:
            schedule_discovery_index_rebuild()


def schedule_discovery_index_rebuild() -> None:
    """调度一次后台索引重建；已有任务在跑时标记补跑，避免丢更新。"""
    global _rebuild_task, _rebuild_pending
    if _rebuild_task is not None and not _rebuild_task.done():
        _rebuild_pending = True
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _rebuild_task = loop.create_task(_rebuild_discovery_index_worker())


def _ensure_naive(dt):
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


async def check_heartbeat_and_update(db: AsyncSession, agent: Agent) -> str:
    """根据 Agent 的最后心跳时间判定在线状态。

    超时判定: 超过 settings.agent_offline_timeout 秒未收到心跳 → offline
    上线自动恢复: 已有心跳且在超时内 → 保持/恢复 online
    """
    if agent.last_heartbeat is None:
        was_active = agent.status in ("online", "busy", "error")
        if agent.status != "offline":
            agent.status = "offline"
            await db.commit()
        if was_active:
            schedule_discovery_index_rebuild()
        return "offline"

    now = utcnow()
    hb = _ensure_naive(agent.last_heartbeat)
    elapsed = (now - hb).total_seconds()

    if elapsed > settings.agent_offline_timeout:
        was_active = agent.status in ("online", "busy", "error")
        if was_active:
            agent.status = "offline"
        if was_active:
            await db.commit()
            schedule_discovery_index_rebuild()
        return "offline"

    return agent.status


async def refresh_all_agent_status(db: AsyncSession, force: bool = False) -> int:
    """批量刷新所有 Agent 在线状态。

    默认 10 秒节流，避免前端列表轮询持续写库。
    Returns:
        状态发生变更的 Agent 数量
    """
    global _last_status_refresh
    current = time.monotonic()
    if not force and current - _last_status_refresh < STATUS_REFRESH_INTERVAL:
        return 0
    _last_status_refresh = current

    now = utcnow()
    changed = 0
    result = await db.execute(
        select(Agent).where(Agent.status.in_(["online", "busy", "error"]))
    )
    for agent in result.scalars().all():
        if agent.last_heartbeat is None:
            agent.status = "offline"
            changed += 1
            continue
        hb = _ensure_naive(agent.last_heartbeat)
        elapsed = (now - hb).total_seconds()
        if elapsed > settings.agent_offline_timeout:
            agent.status = "offline"
            changed += 1
    if changed > 0:
        await db.commit()
        schedule_discovery_index_rebuild()
    return changed


async def activate_all_agents(
    db: AsyncSession,
    agent_ids: list[str] | None = None,
) -> int:
    """管理员批量审批 pending Agent。

    旧实现把所有 Agent 直接置为 online 并刷新心跳，会让已经死掉的 Agent
    在页面上"复活"，调度器随后把任务派给它。现在只处理待审批实例，
    已在线/离线状态由真实心跳决定，UI 不伪造运行状态。

    agent_ids 仅用于限定审批范围（测试或定向审批）；为空表示全部 pending。
    """
    count = 0
    stmt = select(Agent).where(Agent.status == "pending")
    if agent_ids is not None:
        stmt = stmt.where(Agent.id.in_(agent_ids))
    result = await db.execute(stmt)
    for agent in result.scalars().all():
        if not agent.endpoint:
            continue
        agent.status = "online"
        agent.last_error = None
        count += 1
    if count:
        await db.commit()
        schedule_discovery_index_rebuild()
    return count


async def list_online_agents(db: AsyncSession, owner_id: str = "") -> list[dict]:
    """刷新在线状态后返回在线智能体列表，可按归属过滤。"""
    await refresh_all_agent_status(db)
    result = await db.execute(
        select(Agent).where(
            Agent.status.in_(["online", "busy"]),
            agent_owner_scope(owner_id),
        )
    )
    agents = result.scalars().all()
    return [
        {"id": a.id, "name": a.name, "type": a.type, "capabilities": a.capabilities}
        for a in agents
    ]


async def get_agent(db: AsyncSession, agent_id: str) -> dict | None:
    """按 ID 读取智能体。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        return None
    await check_heartbeat_and_update(db, agent)
    return {
        "id": agent.id, "name": agent.name, "type": agent.type,
        "endpoint": agent.endpoint, "capabilities": agent.capabilities,
    }


# ─── Agent 状态写入辅助函数 ─────────────────────────────────────────

async def set_agent_busy(db: AsyncSession, agent_id: str) -> bool:
    """把智能体状态置为忙碌。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        return False
    agent.status = "busy"
    await db.commit()
    return True


def heartbeat_status_case(now: datetime):
    """SQL 表达式：按心跳新鲜度给出"释放后"的状态（新鲜 online，否则 offline）。

    任务结束/取消/失败后把 Agent 从 busy 放回在线时会用到。心跳缺失或过期
    说明 Agent 进程已经不在了：无条件置 online 会让前端短暂假在线，调度器
    还可能把新任务派给一个死实例。
    """
    deadline = now - timedelta(seconds=settings.agent_offline_timeout)
    return case(
        (
            Agent.last_heartbeat.is_not(None) & (Agent.last_heartbeat >= deadline),
            "online",
        ),
        else_="offline",
    )


def heartbeat_is_fresh(agent: Agent, now: datetime | None = None) -> bool:
    """Agent 心跳是否仍在超时窗口内（ORM 对象版，语义与上面的 SQL 表达式一致）。"""
    if agent.last_heartbeat is None:
        return False
    deadline = (now or utcnow()) - timedelta(seconds=settings.agent_offline_timeout)
    return agent.last_heartbeat >= deadline


async def set_agent_online(db: AsyncSession, agent_id: str) -> bool:
    """把智能体状态置为在线并刷新空闲计时。

    只有心跳仍新鲜的 Agent 才真的回到 online；心跳缺失/过期说明进程已掉线，
    直接置 offline（等待其重新注册或心跳）。
    """
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        return False
    agent.status = "online" if heartbeat_is_fresh(agent) else "offline"
    agent.last_error = None
    # 任务结束才回到 online：这里刷新空闲计时起点，供自动缩容判断真空闲
    agent.last_task_finished_at = utcnow()
    await db.commit()
    return True


async def set_agent_error(db: AsyncSession, agent_id: str, reason: str = "") -> bool:
    """把智能体状态置为错误，并记录原因。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        return False
    agent.status = "error"
    if reason:
        agent.last_error = reason[:1000]
    await db.commit()
    return True
