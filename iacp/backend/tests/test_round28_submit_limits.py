"""第 28 轮：任务/意图提交没有按用户限流。

并发闸门只决定"同时跑几个"，排队中的任务最终仍会执行并消耗 LLM token。
登录账号可以无限提交，把成本转嫁给服务端。这里验证按用户、按动作的滑动窗口
限流，以及限流后端不可用时 fail-closed 的行为。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core import submit_limits
from app.core.redis_client import RateLimitBackendUnavailable
from app.core.submit_limits import check_submit_quota


@pytest.fixture
def fake_counter(monkeypatch):
    hits: dict[str, list[float]] = {}

    async def count(key: str, window: int) -> int:
        return len(hits.get(key, []))

    async def hit(key: str, window: int) -> None:
        hits.setdefault(key, []).append(0.0)

    monkeypatch.setattr(submit_limits, "rate_limit_sliding_count", count)
    monkeypatch.setattr(submit_limits, "rate_limit_sliding_hit", hit)
    return hits


@pytest.mark.asyncio
async def test_quota_blocks_after_limit(fake_counter):
    for _ in range(3):
        await check_submit_quota("u1", "intent", limit=3)
    with pytest.raises(HTTPException) as exc:
        await check_submit_quota("u1", "intent", limit=3)
    assert exc.value.status_code == 429
    assert "30" not in exc.value.detail  # 用的是测试给的 limit，不是硬编码文案


@pytest.mark.asyncio
async def test_quota_is_per_user_and_per_action(fake_counter):
    await check_submit_quota("u1", "intent", limit=1)
    with pytest.raises(HTTPException):
        await check_submit_quota("u1", "intent", limit=1)

    # 另一个用户不受影响
    await check_submit_quota("u2", "intent", limit=1)
    # 同一用户的任务提交与意图提交分开计数
    await check_submit_quota("u1", "task", limit=1)


@pytest.mark.asyncio
async def test_quota_can_be_disabled(fake_counter):
    for _ in range(20):
        await check_submit_quota("u1", "intent", limit=0)
    assert fake_counter == {}


@pytest.mark.asyncio
async def test_quota_fails_closed_when_backend_unavailable(monkeypatch):
    async def unavailable(key: str, window: int):
        raise RateLimitBackendUnavailable("redis down")

    monkeypatch.setattr(submit_limits, "rate_limit_sliding_count", unavailable)
    with pytest.raises(HTTPException) as exc:
        await check_submit_quota("u1", "intent", limit=5)
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_limit_is_configurable(monkeypatch, fake_counter):
    monkeypatch.setattr(submit_limits.settings, "submit_task_limit", 2)
    for _ in range(2):
        await check_submit_quota("u1", "task")
    with pytest.raises(HTTPException) as exc:
        await check_submit_quota("u1", "task")
    assert exc.value.status_code == 429
