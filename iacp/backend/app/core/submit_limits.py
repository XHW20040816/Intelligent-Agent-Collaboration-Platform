"""按用户限制高成本提交的频率。

并发闸门（task_gate）只决定"同时能跑几个"，排队中的任务最终仍会执行并消耗
LLM token。一个登录账号可以无限 POST /intents 和 /executions/{id}/start，
把成本转嫁给服务端。这里在提交入口按用户计数，多 worker 走 Redis 共享窗口；
单 worker 且 Redis 不可用时沿用进程内降级；多 worker 且 Redis 不可用时
fail-closed（拒绝提交），与登录限流的策略一致。
"""
from __future__ import annotations

from fastapi import HTTPException
from loguru import logger

from app.config import settings
from app.core.redis_client import (
    RateLimitBackendUnavailable,
    rate_limit_sliding_count,
    rate_limit_sliding_hit,
)


async def check_submit_quota(user_id: str, action: str, limit: int | None = None) -> None:
    """检查并消耗一次提交额度。limit<=0 表示关闭该限制。

    用滑动窗口而不是固定窗口：固定窗口在边界处有 2 倍突刺
    （本窗口尾部 + 下窗口头部可以连发 2×limit 次）。
    """
    if limit is None:
        limits = {
            "intent": settings.submit_intent_limit,
            "verify": settings.submit_verify_limit,
            "upload": settings.submit_upload_limit,
            "organize": settings.submit_organize_limit,
        }
        limit = limits.get(action, settings.submit_task_limit)
    if limit <= 0:
        return

    window = max(60, settings.submit_limit_window_seconds)
    key = f"submit:{action}:{user_id}"
    action_label = {
        "intent": "意图",
        "verify": "项目验证",
        "upload": "文件上传",
        "organize": "知识整理",
    }.get(action, "任务")
    try:
        used = await rate_limit_sliding_count(key, window)
        if used >= limit:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"提交过于频繁：最近 {window // 60} 分钟内已提交 {used} 次"
                    f"（上限 {limit} 次{action_label}），请稍后再试"
                ),
            )
        await rate_limit_sliding_hit(key, window)
    except RateLimitBackendUnavailable as exc:
        logger.error(f"[SubmitLimit] 限流后端不可用，拒绝提交: {exc}")
        raise HTTPException(status_code=503, detail="提交服务暂不可用，请稍后重试") from exc
