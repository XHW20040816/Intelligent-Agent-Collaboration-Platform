"""Agent 在线成功率统计（Redis 计数，供调度评分使用）。

评分使用 Beta 平滑（Laplace 先验）：raw = s/n 在样本极少时抖动剧烈
（1/1 → 1.0、0/1 → 0.0），平滑后向 0.5 收敛，冷启动/低样本 Agent 的
权重不再大起大落。
"""
from __future__ import annotations

from app.config import settings
from app.core.redis_client import get_redis

_TTL = 7 * 86400


def _key(agent_id: str, kind: str) -> str:
    return f"agent:metrics:{agent_id}:{kind}"


def smoothed_rate(attempts: int, successes: int, alpha: float | None = None, beta: float | None = None) -> float:
    """Beta(alpha, beta) 先验平滑的成功率。"""
    a = settings.agent_metrics_prior_alpha if alpha is None else alpha
    b = settings.agent_metrics_prior_beta if beta is None else beta
    return (successes + a) / (attempts + a + b)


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


async def success_rates(agent_ids: list[str], smoothed: bool = True) -> dict[str, float]:
    """返回各 Agent 的成功率；默认平滑，attempts=0 的 Agent 不参与（None 缺省语义由调用方兜底）。"""
    if not agent_ids:
        return {}
    try:
        r = await get_redis()
        rates: dict[str, float] = {}
        for agent_id in agent_ids:
            attempts = int(await r.get(_key(agent_id, "attempts")) or 0)
            successes = int(await r.get(_key(agent_id, "successes")) or 0)
            if attempts > 0:
                if smoothed:
                    rates[agent_id] = smoothed_rate(attempts, successes)
                else:
                    rates[agent_id] = successes / attempts
        return rates
    except Exception:
        return {}
