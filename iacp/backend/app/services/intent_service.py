import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.intent_parser import parse_intent
from app.models.intent import Intent
from app.models.project import Project


async def create_intent(
    db: AsyncSession,
    user_input: str,
    owner_id: str | None = None,
    project_id: str = None,
    new_project_name: str = None,
    request_key: str | None = None,
    runtime_profile: str | None = None,
) -> Intent:
    # 未选已有项目但提供了新项目名称 → 自动创建项目
    if not project_id and new_project_name:
        project = Project(
            id=str(uuid.uuid4()),
            name=new_project_name.strip(),
            owner_id=owner_id,
            files=[],
            file_count=0,
            total_size=0,
        )
        db.add(project)
        await db.flush()
        project_id = project.id

    intent = Intent(
        user_input=user_input,
        status="parsing",
        project_id=project_id,
        owner_id=owner_id,
        request_key=request_key,
    )
    db.add(intent)
    await db.commit()
    await db.refresh(intent)

    try:
        parsed = await parse_intent(
            user_input, db, owner_id=owner_id,
            runtime_profile=runtime_profile or "flash",
        )
    except asyncio.CancelledError:
        # 客户端断开导致协程被取消：当前会话已不可用，用独立会话落库，避免意图永久停留在 parsing
        logger.warning(f"意图解析被取消，标记为 failed: {intent.id}")
        await _mark_intent_failed(intent.id, "请求被取消")
        raise
    except Exception as e:
        logger.error(f"意图解析失败: {e}")
        intent.status = "failed"
        intent.parsed = {"error": str(e), "subtasks": []}
        await db.commit()
        await db.refresh(intent)
        return intent

    intent.parsed = parsed
    intent.intent_type = parsed.get("intent_type")
    confidence = parsed.get("confidence")
    intent.confidence = confidence if isinstance(confidence, (int, float)) else 0.7
    intent.semantic_context = parsed.get("semantic_context")
    intent.status = "parsed"
    await db.commit()
    await db.refresh(intent)
    return intent


async def _mark_intent_failed(intent_id: str, reason: str) -> None:
    """用独立会话把意图标记为失败，避免请求协程取消后会话不可用。"""
    from app.db import async_session

    try:
        async with async_session() as session:
            result = await session.execute(select(Intent).where(Intent.id == intent_id))
            target = result.scalar_one_or_none()
            if not target or target.status != "parsing":
                return
            target.status = "failed"
            target.parsed = {"error": reason, "subtasks": []}
            await session.commit()
    except Exception as e:
        logger.error(f"标记意图失败状态时出错: {e}")


async def fail_stale_parsing_intents(max_age_minutes: int = 10) -> int:
    """启动兜底：把超时仍停留在 parsing 的意图标记为 failed。

    多 worker 启动时每个进程都会执行这段，用 Redis 锁串行化，
    避免重复标记（虽然结果幂等，但会产生无谓的写竞争）。
    """
    from app.core.redis_client import acquire_lock, release_lock
    from app.db import async_session

    lock_name = "intent:stale-parsing-recovery"
    lock_token = await acquire_lock(lock_name, ttl_seconds=120, retry_times=0)
    if lock_token is None:
        logger.debug("其它 worker 正在清理超时 parsing 意图，跳过")
        return 0

    try:
        # 列存的是 naive UTC（见 models/base.py）；datetime.utcnow() 在 3.12 已弃用，
        # 用同样语义的写法替换，避免 aware/naive 混用导致 asyncpg 比较报错。
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            minutes=max_age_minutes
        )
        fixed = 0
        async with async_session() as session:
            result = await session.execute(
                select(Intent).where(Intent.status == "parsing", Intent.created_at < cutoff)
            )
            for intent in result.scalars().all():
                intent.status = "failed"
                intent.parsed = {"error": "解析超时或服务中断", "subtasks": []}
                fixed += 1
            if fixed:
                await session.commit()
        return fixed
    finally:
        await release_lock(lock_name, lock_token)
