"""负载感知的 Agent 调度评分。

原来只按 FAISS 语义相似度排序；当两个同类型 Agent 语义分接近时，会把新
子任务继续压给已经 busy 的实例。这里把实时负载（在跑子任务数）、心跳新鲜度
与语义分合成一个可解释的分数：

    score = semantic(0~1) - 0.15 * load - stale_penalty

容量默认 1（一个 Agent 一次只接一个子任务），可扩展按 capabilities 里的
``capacity`` 提升。评分函数是纯函数，便于单测与调参。
"""
from __future__ import annotations

from datetime import datetime, timezone


def _age_seconds(last_heartbeat, now: datetime | None = None) -> float:
    if not last_heartbeat:
        return 3600.0
    if last_heartbeat.tzinfo is None:
        last_heartbeat = last_heartbeat.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - last_heartbeat).total_seconds())


def capacity_of(agent) -> int:
    caps = getattr(agent, "capabilities", None) or []
    for item in caps if isinstance(caps, list) else []:
        if isinstance(item, dict) and item.get("capacity") is not None:
            try:
                return max(1, int(item["capacity"]))
            except (TypeError, ValueError):
                continue
    return 1


def _parse_version(value: str) -> tuple[int, ...]:
    parts = []
    for token in str(value).strip().lstrip("v").split("."):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0,)


def runtime_version_of(agent) -> str:
    """从 capabilities 里读运行时版本（心跳上报的动态能力，注册时为空）。"""
    caps = getattr(agent, "capabilities", None) or []
    for item in caps if isinstance(caps, list) else []:
        if isinstance(item, dict) and item.get("runtime_version"):
            return str(item["runtime_version"])
        if isinstance(item, dict) and item.get("version"):
            return str(item["version"])
    return ""


def supports_version(agent, required_version: str | None) -> bool:
    """版本协商：未要求或 Agent 未上报版本时默认兼容（向后兼容旧 Agent）。"""
    if not required_version:
        return True
    current = runtime_version_of(agent)
    if not current:
        return True
    try:
        return _parse_version(current) >= _parse_version(required_version)
    except Exception:
        return False


def load_of(agent, running_counts: dict[str, int] | None = None) -> int:
    running_counts = running_counts or {}
    if agent.id in running_counts:
        return max(0, int(running_counts[agent.id]))
    return 1 if getattr(agent, "status", "") == "busy" else 0


def score_agent(
    agent,
    semantic: float = 0.5,
    running_counts: dict[str, int] | None = None,
    heartbeat_timeout: int = 90,
    now: datetime | None = None,
    success_rates: dict[str, float] | None = None,
) -> float:
    load = load_of(agent, running_counts)
    cap = capacity_of(agent)
    load_ratio = load / cap
    stale = _age_seconds(getattr(agent, "last_heartbeat", None), now)
    stale_penalty = 0.2 if stale > heartbeat_timeout else 0.0
    # 在线成功率：只有样本足够（调用方传入）才参与，避免 1/1 偶然成功过度加权
    rate = (success_rates or {}).get(agent.id)
    success_bonus = 0.12 * (rate - 0.5) if rate is not None else 0.0
    # 负载超过容量时重罚，但仍保留一点点语义偏好
    return float(semantic) - 0.15 * load_ratio - stale_penalty + success_bonus


def rank_candidates(
    candidates: list,
    semantic_scores: dict[str, float] | None = None,
    running_counts: dict[str, int] | None = None,
    now: datetime | None = None,
    success_rates: dict[str, float] | None = None,
    required_version: str | None = None,
) -> list:
    semantic_scores = semantic_scores or {}
    # 扩缩容暂停的实例与版本不满足要求的实例不参与本轮调度
    eligible = [
        a for a in candidates
        if getattr(a, "status", "") != "paused"
        and supports_version(a, required_version)
    ]
    return sorted(
        eligible,
        key=lambda a: (
            score_agent(
                a, semantic_scores.get(a.id, 0.3), running_counts, now=now,
                success_rates=success_rates,
            ),
            semantic_scores.get(a.id, 0.3),
            -_age_seconds(getattr(a, "last_heartbeat", None), now),
        ),
        reverse=True,
    )
