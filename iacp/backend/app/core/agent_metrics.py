"""Agent 在线成功率统计（Redis 计数，供调度评分使用）。"""
from __future__ import annotations

from app.core.redis_client import get_redis

_TTL = 7 * 86400


def _key(agent_id: str, kind: str) -> str:
    return f"agent:metrics:{agent_id}:{kind}"


async def record_attempt(agent_id: str, success: bool) -> None:
    if not agent_id:
        return
    try:
        r = await get_redis()
        pipe = r.pipeline()
        pipe.incr(_key(agent_id, "attempts"))
        pipe.expire(_key(agent_id, "attempts"), _TTL)
        if success:
            pipe.incr(_key(agent_id, "successes"))
            pipe.expire(_key(agent_id, "successes"), _TTL)
        await pipe.execute()
    except Exception:
        # 统计失败不影响任务执行
        return


async def success_rates(agent_ids: list[str]) -> dict[str, float]:
    if not agent_ids:
        return {}
    try:
        r = await get_redis()
        rates: dict[str, float] = {}
        for agent_id in agent_ids:
            attempts = int(await r.get(_key(agent_id, "attempts")) or 0)
            successes = int(await r.get(_key(agent_id, "successes")) or 0)
            if attempts > 0:
                rates[agent_id] = successes / attempts
        return rates
    except Exception:
        return {}
