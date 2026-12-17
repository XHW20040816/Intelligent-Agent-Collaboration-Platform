"""成本/告警/只读统计的接口与接线测试。

覆盖三件事：
1. 新端点的权限、成功、校验与写入-读取闭环；
2. ``llm_proxy`` 的预算门禁与记账接线（402 / 降级 / estimate 回退）；
3. ``llm_client`` 把厂商 ``usage`` 透出到 sink 的三条分支。
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from app.api.v1 import llm_proxy, ops
from app.core import llm_client
from app.services import alerting, usage_meter


def _admin_headers(user) -> dict:
    from app.core import jwt_keys

    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": user.id, "type": "access", "role": user.role})
    }


def _user_headers() -> dict:
    from app.core import jwt_keys

    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": "u-not-exist", "type": "access", "role": "user"})
    }


def _client() -> httpx.AsyncClient:
    from app.main import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


@pytest_asyncio.fixture
async def session():
    from app.db import async_session

    async with async_session() as db:
        yield db
        await db.rollback()


# ─── /ops/metrics 缓存分支 ───────────────────────────────────────────


class _CacheRedis:
    def __init__(self, *, fail_get=False, fail_set=False):
        self.data: dict[str, str] = {}
        self.fail_get = fail_get
        self.fail_set = fail_set

    async def get(self, key):
        if self.fail_get:
            raise RuntimeError("down")
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        if self.fail_set:
            raise RuntimeError("readonly")
        self.data[key] = value
        return True

    async def scan_iter(self, match=None):
        for key in list(self.data):
            yield key

    async def delete(self, key):
        self.data.pop(key, None)


@pytest.mark.asyncio
async def test_ops_metrics_uses_cache_when_enabled(seed_users, monkeypatch):
    admin, _ = seed_users
    redis = _CacheRedis()

    async def fake_redis():
        return redis

    monkeypatch.setattr(ops, "_redis_or_none", fake_redis)
    monkeypatch.setattr(ops.settings, "ops_metrics_cache_ttl_seconds", 60)

    async with _client() as client:
        first = await client.get("/api/v1/ops/metrics", headers=_admin_headers(admin))
        assert first.status_code == 200
        assert redis.data, "首次访问应写入统计缓存"
        second = await client.get("/api/v1/ops/metrics", headers=_admin_headers(admin))
        assert second.status_code == 200
        assert second.json()["cross_profile_violations"] == 0

    # 缓存故障时回源，接口不跟着失败
    monkeypatch.setattr(ops, "_redis_or_none", fake_redis)
    redis.fail_get = True
    redis.fail_set = True
    async with _client() as client:
        third = await client.get("/api/v1/ops/metrics", headers=_admin_headers(admin))
    assert third.status_code == 200


@pytest.mark.asyncio
async def test_redis_or_none_degrades_on_import_or_connect_error(monkeypatch):
    import app.core.redis_client as redis_client

    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(redis_client, "get_redis", boom)
    assert await ops._redis_or_none() is None


@pytest.mark.asyncio
async def test_neo4j_sync_branches():
    from app.workers.neo4j_worker import NEO4J_LAST_SYNC_KEY

    assert await ops._neo4j_sync(None) is None

    class NoKey:
        async def get(self, _key):
            return None

    assert await ops._neo4j_sync(NoKey()) is None

    class WithKey:
        async def get(self, _key):
            assert _key == NEO4J_LAST_SYNC_KEY
            return b"2026-12-13T00:00:00"

    synced = await ops._neo4j_sync(WithKey())
    assert synced is not None and "lag_seconds" in synced

    class Boom:
        async def get(self, _key):
            raise RuntimeError("down")

    assert await ops._neo4j_sync(Boom()) is None


# ─── 用量与预算端点 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ops_usage_and_budget_roundtrip(seed_users):
    admin, _ = seed_users
    owner = "u-ops-api"
    headers = _admin_headers(admin)

    async with _client() as client:
        empty = await client.get("/api/v1/ops/usage", params={"owner_id": owner}, headers=headers)
        assert empty.status_code == 200
        body = empty.json()
        assert body["summary"]["owner_id"] == owner
        assert body["summary"]["calls"] == 0
        assert body["budget"]["limit"] is None
        assert body["budget"]["allowed"] is True

        created = await client.put(
            "/api/v1/ops/usage/budget",
            json={"owner_id": owner, "monthly_limit": 12.5, "note": "答辩演示"},
            headers=headers,
        )
        assert created.status_code == 200
        assert created.json()["monthly_limit"] == 12.5

        # 第二次 PUT 走"更新已有行"分支
        updated = await client.put(
            "/api/v1/ops/usage/budget",
            json={"owner_id": owner, "monthly_limit": 20, "currency": "USD"},
            headers=headers,
        )
        assert updated.status_code == 200
        assert updated.json()["currency"] == "USD"

        after = await client.get("/api/v1/ops/usage", params={"owner_id": owner}, headers=headers)
        assert after.json()["budget"]["limit"] == 20.0

        # 非法负载（禁止额外字段、负数上限）被 422 拦下
        bad_extra = await client.put(
            "/api/v1/ops/usage/budget",
            json={"owner_id": owner, "monthly_limit": 1, "unknown": 1},
            headers=headers,
        )
        assert bad_extra.status_code == 422
        bad_negative = await client.put(
            "/api/v1/ops/usage/budget",
            json={"owner_id": owner, "monthly_limit": -1},
            headers=headers,
        )
        assert bad_negative.status_code == 422

        # 非管理员一律拒绝
        assert (
            await client.get("/api/v1/ops/usage", headers=_user_headers())
        ).status_code in (401, 403)
        assert (
            await client.put(
                "/api/v1/ops/usage/budget",
                json={"owner_id": owner, "monthly_limit": 1},
                headers=_user_headers(),
            )
        ).status_code in (401, 403)


# ─── 告警端点 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_alert_rules_are_seeded_once(seed_users):
    admin, _ = seed_users
    headers = _admin_headers(admin)

    async with _client() as client:
        first = await client.get("/api/v1/ops/alerts/rules", headers=headers)
        assert first.status_code == 200
        body = first.json()
        names = {rule["name"] for rule in body["rules"]}
        assert {"outbox_pending_backlog", "cross_profile_violation"} <= names
        assert body["seeded"] in (0, 3)

        second = await client.get("/api/v1/ops/alerts/rules", headers=headers)
        assert second.json()["seeded"] == 0

        assert (
            await client.get("/api/v1/ops/alerts/rules", headers=_user_headers())
        ).status_code in (401, 403)


@pytest.mark.asyncio
async def test_alert_evaluate_fires_and_records_event(seed_users, session):
    admin, _ = seed_users
    headers = _admin_headers(admin)

    session.add(
        alerting.AlertRule(
            name="api_test_always_fire",
            metric="cross_profile_violations",
            comparator=">=",
            threshold=0,
            severity="warning",
            channels=["webhook"],
            on_call=[],
            cooldown_seconds=0,
            enabled=True,
        )
    )
    await session.commit()

    async with _client() as client:
        fired = await client.post("/api/v1/ops/alerts/evaluate", headers=headers)
        assert fired.status_code == 200
        result = fired.json()
        assert result["rules_total"] >= 1
        fired_rules = {item["rule"] for item in result["alerts"]}
        assert "api_test_always_fire" in fired_rules
        # webhook 通道没有可投递地址 → 计入投递失败而不是假装成功
        assert result["failed_delivery"] >= 1

        events = await client.get("/api/v1/ops/alerts/events", headers=headers)
        assert events.status_code == 200
        rows = events.json()["events"]
        assert any(row["rule"] == "api_test_always_fire" for row in rows)
        assert all(row["notified"] >= 0 for row in rows)

        limited = await client.get(
            "/api/v1/ops/alerts/events", params={"limit": 1}, headers=headers
        )
        assert len(limited.json()["events"]) == 1

        assert (
            await client.post("/api/v1/ops/alerts/evaluate", headers=_user_headers())
        ).status_code in (401, 403)
        assert (
            await client.get("/api/v1/ops/alerts/events", headers=_user_headers())
        ).status_code in (401, 403)

    # 清理，避免影响其他用例的规则计数
    from sqlalchemy import delete

    from app.models.alert import AlertEvent, AlertRule

    await session.execute(delete(AlertEvent).where(AlertEvent.rule_name == "api_test_always_fire"))
    await session.execute(delete(AlertRule).where(AlertRule.name == "api_test_always_fire"))
    await session.commit()


# ─── llm_proxy：预算门禁与记账 ──────────────────────────────────────


class _OwnerDB:
    """最小 db 替身：只覆盖 _agent_owner / _meter_usage 会碰到的方法。

    commit/rollback 必须存在——记账现在自己提交（请求会话关闭不提交，
    只 flush 会让账本永远为空），异常路径会回滚。
    """

    def __init__(self, owner_id="u-owner", *, boom=False):
        self.owner_id = owner_id
        self.boom = boom
        self.committed = 0

    async def get(self, _model, _key):
        if self.boom:
            raise RuntimeError("db down")
        return SimpleNamespace(owner_id=self.owner_id) if self.owner_id else None

    async def commit(self):
        if self.boom:
            raise RuntimeError("db down")
        self.committed += 1

    async def rollback(self):
        return None


@pytest.mark.asyncio
async def test_agent_owner_paths():
    assert await llm_proxy._agent_owner(None, "a1") is None
    assert await llm_proxy._agent_owner(_OwnerDB(), "") is None
    assert await llm_proxy._agent_owner(_OwnerDB(), "a1") == "u-owner"
    assert await llm_proxy._agent_owner(_OwnerDB(None), "a1") is None
    assert await llm_proxy._agent_owner(_OwnerDB(boom=True), "a1") is None


@pytest.mark.asyncio
async def test_enforce_budget_paths(monkeypatch):
    # 关闭计量：直接放行
    monkeypatch.setattr(llm_proxy.settings, "llm_usage_metering_enabled", False)
    await llm_proxy._enforce_budget(_OwnerDB(), "u1")

    monkeypatch.setattr(llm_proxy.settings, "llm_usage_metering_enabled", True)
    # 无主体/无会话：没有可校验的对象，放行
    await llm_proxy._enforce_budget(_OwnerDB(), None)
    await llm_proxy._enforce_budget(None, "u1")

    async def exceeded(*_a, **_k):
        raise usage_meter.BudgetExceeded("u1", Decimal("1"), Decimal("2"))

    monkeypatch.setattr(usage_meter, "check_budget", exceeded)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy._enforce_budget(_OwnerDB(), "u1")
    assert exc.value.status_code == 402

    async def broken(*_a, **_k):
        raise RuntimeError("db down")

    # 计量自身故障不能把调用链变成 500
    monkeypatch.setattr(usage_meter, "check_budget", broken)
    await llm_proxy._enforce_budget(_OwnerDB(), "u1")


def test_messages_text_handles_structured_content():
    text = llm_proxy._messages_text(
        [
            {"role": "user", "content": "纯文本"},
            {"role": "user", "content": [{"type": "text", "text": "片段"}]},
            {"role": "assistant", "content": None},
            "not-a-dict",
        ]
    )
    assert "纯文本" in text
    assert "片段" in text


@pytest.mark.asyncio
async def test_meter_usage_prefers_provider_then_estimates(session):
    provider = await llm_proxy._meter_usage(
        session,
        owner_id="u-meter",
        agent_id="a1",
        task_id="t1",
        model="deepseek-chat",
        profile="flash",
        messages=[{"role": "user", "content": "hi"}],
        content="hello",
        usage=[{"prompt_tokens": 7, "completion_tokens": 9}],
    )
    assert provider["source"] == "provider"
    assert provider["total_tokens"] == 16

    estimated = await llm_proxy._meter_usage(
        session,
        owner_id="u-meter",
        agent_id="",
        task_id="",
        model="deepseek-chat",
        profile="flash",
        messages=[{"role": "user", "content": "x" * 40}],
        content="y" * 8,
        usage=[],
    )
    assert estimated["source"] == "estimate"
    assert estimated["prompt_tokens"] == 10
    assert estimated["completion_tokens"] == 2

    # 计量关闭或没有会话：照常返回口径，但不落库
    no_db = await llm_proxy._meter_usage(
        None,
        owner_id=None,
        agent_id="",
        task_id="",
        model="m",
        profile="flash",
        messages=[{"role": "user", "content": "hi"}],
        content="ok",
        usage=[],
    )
    assert no_db["source"] == "estimate"

    from sqlalchemy import delete, select

    from app.models.billing import LLMUsageRecord

    rows = (
        (
            await session.execute(
                select(LLMUsageRecord).where(LLMUsageRecord.owner_id == "u-meter")
            )
        )
        .scalars()
        .all()
    )
    # 记账自己提交：前两次调用各留一行（provider 口径 + 估算口径），
    # db=None 那次只返回口径、不落库。若这里只剩 0 行，说明提交又漏了。
    assert len(rows) == 2
    assert {row.source for row in rows} == {"provider", "estimate"}

    await session.execute(
        delete(LLMUsageRecord).where(LLMUsageRecord.owner_id == "u-meter")
    )
    await session.commit()


@pytest.mark.asyncio
async def test_meter_usage_swallows_record_failure(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(usage_meter, "record_usage", boom)
    metered = await llm_proxy._meter_usage(
        _OwnerDB(),
        owner_id="u1",
        agent_id="a1",
        task_id="t1",
        model="m",
        profile="flash",
        messages=[{"role": "user", "content": "hi"}],
        content="ok",
        usage=[{"prompt_tokens": 1, "completion_tokens": 1}],
    )
    assert metered["total_tokens"] == 2


@pytest.mark.asyncio
async def test_agent_chat_records_usage_without_changing_contract(session, monkeypatch):
    token = llm_proxy.create_agent_llm_token("t-usage", "", 60)

    async def no_rate(_agent_id):
        return None

    async def cfg(_db, _agent_id):
        return SimpleNamespace(model="deepseek-chat")

    sink_seen: list[list] = []

    async def ok_completion(_config, _messages, **kwargs):
        sink_seen.append(kwargs.get("usage_sink") or [])
        return "hello"

    monkeypatch.setattr(llm_proxy, "_enforce_rate_limit", no_rate)
    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", cfg)
    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", ok_completion)

    result = await llm_proxy.agent_chat(
        llm_proxy.ChatRequest(messages=[{"role": "user", "content": "hi"}]),
        x_agent_task_token=token,
        db=session,
    )
    # 响应契约不变：只多不了键，也少不了键
    assert result == {"content": "hello", "model": "deepseek-chat"}
    assert sink_seen and isinstance(sink_seen[0], list)

    from sqlalchemy import select

    from app.models.billing import LLMUsageRecord

    row = (
        await session.execute(
            select(LLMUsageRecord)
            .where(LLMUsageRecord.model == "deepseek-chat")
            .order_by(LLMUsageRecord.created_at.desc())
        )
    ).scalars().first()
    assert row is not None
    assert row.source == "estimate"
    assert row.total_tokens == (
        llm_proxy.estimate_tokens("hi", llm_proxy.settings.llm_usage_chars_per_token)
        + llm_proxy.estimate_tokens("hello", llm_proxy.settings.llm_usage_chars_per_token)
    )
    await session.rollback()


@pytest.mark.asyncio
async def test_compat_endpoint_reports_real_usage(session, monkeypatch):
    token = llm_proxy.create_agent_llm_token("t-compat", "", 60)

    async def cfg(_db, _agent_id):
        return SimpleNamespace(model="deepseek-chat", api_format="openai_chat")

    async def ok_completion(_config, _messages, **kwargs):
        sink = kwargs.get("usage_sink")
        if sink is not None:
            sink.append({"prompt_tokens": 11, "completion_tokens": 5})
        return "hello"

    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", cfg)
    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", ok_completion)

    body = llm_proxy.OpenAICompatRequest(messages=[{"role": "user", "content": "hi"}])
    result = await llm_proxy.agent_chat_completions(
        body, authorization=f"Bearer {token}", x_agent_task_token="", db=session
    )
    assert result["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 5,
        "total_tokens": 16,
    }
    await session.rollback()


# ─── llm_client：厂商 usage 透出 ────────────────────────────────────


class _FakeCompletions:
    def __init__(self, result):
        self._result = result
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._result


class _FakeOpenAIClient:
    def __init__(self, result):
        self.completions = _FakeCompletions(result)
        self.chat = SimpleNamespace(completions=self.completions)


def _completion(content="hi", usage=None):
    message = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")],
    )
    if usage is not None:
        message.usage = usage
    return message


def _config():
    return llm_client.ModelConfig(
        provider="custom",
        api_key="sk-test",
        base_url="https://llm.example.com/v1",
        model="test-model",
        api_format=llm_client.ApiFormat.OPENAI_CHAT,
    )


@pytest.mark.asyncio
async def test_chat_openai_writes_usage_sink(monkeypatch):
    client = _FakeOpenAIClient(
        _completion(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=34))
    )
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda _cfg: client)

    sink: list[dict] = []
    assert (
        await llm_client._chat_openai(
            _config(), [{"role": "user", "content": "hi"}], 0.2, sink
        )
        == "hi"
    )
    assert sink == [{"prompt_tokens": 12, "completion_tokens": 34}]


@pytest.mark.asyncio
async def test_chat_openai_without_usage_or_sink(monkeypatch):
    client = _FakeOpenAIClient(_completion())
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda _cfg: client)

    sink: list[dict] = []
    assert await llm_client._chat_openai(_config(), [{"role": "user", "content": "hi"}], 0.2, sink) == "hi"
    assert sink == []
    # sink 为 None 时不能因为缺 usage 抛错
    assert await llm_client._chat_openai(_config(), [{"role": "user", "content": "hi"}], 0.2) == "hi"


def test_record_usage_sink_ignores_none_and_clamps():
    llm_client._record_usage_sink(None, 5, 5)  # 不抛
    sink: list[dict] = []
    llm_client._record_usage_sink(sink, -3, None)
    assert sink == [{"prompt_tokens": 0, "completion_tokens": 0}]


class _AnthropicClient:
    instance = None

    def __init__(self, payload, *a, **k):
        self.payload = payload
        self.posts: list[dict] = []
        _AnthropicClient.instance = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None):
        self.posts.append({"url": url, "json": json})
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: self.payload
        )


@pytest.mark.asyncio
async def test_chat_anthropic_writes_usage_sink(monkeypatch):
    payload = {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 8, "output_tokens": 2},
    }
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _AnthropicClient(payload, *a, **k))

    config = llm_client.ModelConfig(
        provider="anthropic",
        api_key="sk-ant",
        base_url="https://api.anthropic.com",
        model="claude-3",
        api_format=llm_client.ApiFormat.ANTHROPIC_MESSAGES,
    )
    sink: list[dict] = []
    text = await llm_client._chat_anthropic(
        config, [{"role": "user", "content": "hi"}], 0.2, sink
    )
    assert text == "ok"
    assert sink == [{"prompt_tokens": 8, "completion_tokens": 2}]


@pytest.mark.asyncio
async def test_call_once_passes_sink_to_both_formats(monkeypatch):
    seen: list[object] = []

    async def fake_openai(_config, _messages, _temperature, sink=None):
        seen.append(sink)
        return "openai"

    async def fake_anthropic(_config, _messages, _temperature, sink=None):
        seen.append(sink)
        return "anthropic"

    monkeypatch.setattr(llm_client, "_chat_openai", fake_openai)
    monkeypatch.setattr(llm_client, "_chat_anthropic", fake_anthropic)

    openai_cfg = _config()
    sink: list[dict] = []
    assert (
        await llm_client._call_once(openai_cfg, [{"role": "user", "content": "hi"}], 0.1, "flash", sink)
        == "openai"
    )

    anthropic_cfg = llm_client.ModelConfig(
        provider="anthropic",
        api_key="k",
        base_url="https://api.anthropic.com",
        model="claude-3",
        api_format=llm_client.ApiFormat.ANTHROPIC_MESSAGES,
    )
    assert (
        await llm_client._call_once(
            anthropic_cfg, [{"role": "user", "content": "hi"}], 0.1, "flash", sink
        )
        == "anthropic"
    )
    assert seen == [sink, sink]
