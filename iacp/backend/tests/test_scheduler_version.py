"""调度器版本协商与扩缩容暂停过滤。"""
from datetime import datetime, timedelta, timezone

from app.core.agent_scheduler import (
    rank_candidates,
    runtime_version_of,
    supports_version,
)


class _FakeAgent:
    def __init__(self, agent_id: str, status: str = "online", caps: list | None = None):
        self.id = agent_id
        self.status = status
        self.last_heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)
        self.capabilities = caps or []


def test_version_negotiation():
    new_agent = _FakeAgent("v2", caps=[{"name": "runtime", "runtime_version": "2.1.0"}])
    old_agent = _FakeAgent("v1", caps=[{"name": "runtime", "runtime_version": "1.0.0"}])
    legacy_agent = _FakeAgent("legacy", caps=[])
    assert supports_version(new_agent, "2.0.0") is True
    assert supports_version(old_agent, "2.0.0") is False
    # 未上报版本的旧 Agent 默认兼容（平滑升级）
    assert supports_version(legacy_agent, "2.0.0") is True
    assert runtime_version_of(new_agent) == "2.1.0"


def test_rank_filters_paused_and_incompatible():
    healthy = _FakeAgent("healthy")
    paused = _FakeAgent("paused", status="paused")
    incompatible = _FakeAgent("old", caps=[{"name": "runtime", "runtime_version": "1.0.0"}])
    ranked = rank_candidates(
        [paused, incompatible, healthy],
        semantic_scores={"healthy": 0.5, "paused": 0.9, "old": 0.9},
        required_version="2.0.0",
    )
    assert [a.id for a in ranked] == ["healthy"]


def test_rank_without_version_keeps_compatible():
    a = _FakeAgent("a")
    b = _FakeAgent("b")
    ranked = rank_candidates([a, b], semantic_scores={"a": 0.4, "b": 0.6})
    assert ranked[0].id == "b"
