"""成本账本 / 预算闸门 / 告警通道 / 统计缓存的单元测试。

这四块都是"旁路机制"：正常路径要准，故障路径必须降级而不是把主流程带崩。
所以每个模块都同时测**正确性**与**降级行为**。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.core import llm_pricing
from app.models.alert import AlertRule
from app.services import alerting, stats_cache, usage_meter
from app.services.alerting import FiringAlert

# ─── 计价 ─────────────────────────────────────────────────────────────


def test_normalize_model_strips_vendor_and_case():
    assert llm_pricing.normalize_model("OpenAI/GPT-4o-Mini") == "gpt-4o-mini"
    assert llm_pricing.normalize_model("  deepseek-chat ") == "deepseek-chat"
    assert llm_pricing.normalize_model("") == ""


def test_price_for_exact_prefix_and_default():
    assert llm_pricing.price_for("deepseek-chat") is llm_pricing.PRICE_TABLE["deepseek-chat"]
    # 日期后缀走前缀匹配；且 gpt-4o 不能抢走 gpt-4o-mini 的价
    assert llm_pricing.price_for("gpt-4o-mini-2024-07-18").input_per_1k == Decimal("0.0011")
    assert llm_pricing.price_for("gpt-4o-2024-11-20").input_per_1k == Decimal("0.018")
    unknown = llm_pricing.price_for("some-unlisted-model")
    assert unknown.input_per_1k == llm_pricing.DEFAULT_INPUT_PER_1K
    assert unknown.output_per_1k == llm_pricing.DEFAULT_OUTPUT_PER_1K


def test_estimate_tokens_edges():
    assert llm_pricing.estimate_tokens("") == 0
    assert llm_pricing.estimate_tokens(None) == 0
    assert llm_pricing.estimate_tokens("abc") == 1
    assert llm_pricing.estimate_tokens("a" * 9) == 3
    # chars_per_token 非法值收敛到 1，绝不出现除零
    assert llm_pricing.estimate_tokens("abc", 0) == 3


def test_cost_of_quantizes_and_clamps():
    amount = llm_pricing.cost_of("deepseek-chat", 1000, 1000)
    assert amount == Decimal("0.003000")
    assert amount.as_tuple().exponent == -6
    # 负数/None 视为 0，不能算出负成本
    assert llm_pricing.cost_of("deepseek-chat", -5, None) == Decimal("0.000000")


# ─── 统计缓存 ─────────────────────────────────────────────────────────


class FakeRedis:
    """只实现本模块用到的方法，可按需注入故障。"""

    def __init__(self, *, fail_get=False, fail_set=False, fail_scan=False, data=None):
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.fail_scan = fail_scan
        self.data = dict(data or {})
        self.set_calls: list[tuple[str, str, int]] = []

    async def get(self, key):
        if self.fail_get:
            raise RuntimeError("redis down")
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if self.fail_set:
            raise RuntimeError("redis readonly")
        self.set_calls.append((key, value, ex))
        self.data[key] = value
        return True

    async def delete(self, key):
        self.data.pop(key, None)
        return 1

    async def scan_iter(self, match=None):
        if self.fail_scan:
            raise RuntimeError("scan failed")
        prefix = (match or "").rstrip("*")
        for key in list(self.data):
            if key.startswith(prefix):
                yield key


def test_cache_key_and_time_bucket():
    assert stats_cache.cache_key("ops_metrics", 7) == "stats:cache:ops_metrics:7"
    assert stats_cache.time_bucket(0) == 0
    assert stats_cache.time_bucket(-3) == 0
    assert stats_cache.time_bucket(10, now=25.0) == 2


@pytest.mark.asyncio
async def test_get_json_paths():
    redis = FakeRedis(data={"k": b'{"a": 1}', "s": '{"b": 2}', "bad": b"not-json"})
    assert await stats_cache.get_json(redis, "k") == {"a": 1}
    assert await stats_cache.get_json(redis, "s") == {"b": 2}
    assert await stats_cache.get_json(redis, "missing") is None
    assert await stats_cache.get_json(redis, "bad") is None
    assert await stats_cache.get_json(FakeRedis(fail_get=True), "k") is None


@pytest.mark.asyncio
async def test_set_json_paths():
    redis = FakeRedis()
    assert await stats_cache.set_json(redis, "k", {"x": 1}, 30) is True
    assert redis.set_calls[0][2] == 30
    assert await stats_cache.set_json(redis, "k", {"x": 1}, 0) is False
    assert await stats_cache.set_json(FakeRedis(fail_set=True), "k", {}, 30) is False


@pytest.mark.asyncio
async def test_cached_json_hit_miss_and_bypass():
    calls: list[int] = []

    async def produce():
        calls.append(1)
        return {"n": len(calls)}

    # redis 为 None / ttl<=0：直接回源，不碰缓存
    assert await stats_cache.cached_json(None, "n", 60, produce) == {"n": 1}
    assert await stats_cache.cached_json(FakeRedis(), "n", 0, produce) == {"n": 2}

    redis = FakeRedis()
    first = await stats_cache.cached_json(redis, "n", 60, produce, now=1000.0)
    second = await stats_cache.cached_json(redis, "n", 60, produce, now=1000.5)
    assert first == second == {"n": 3}
    assert len(calls) == 3  # 第二次命中缓存，没有再次回源


@pytest.mark.asyncio
async def test_cached_json_propagates_producer_error():
    async def boom():
        raise ValueError("query failed")

    with pytest.raises(ValueError):
        await stats_cache.cached_json(FakeRedis(), "n", 60, boom)


@pytest.mark.asyncio
async def test_invalidate_paths():
    assert await stats_cache.invalidate(None, "ops_metrics") == 0
    redis = FakeRedis(data={"stats:cache:ops_metrics:1": "x", "stats:cache:other:1": "y"})
    assert await stats_cache.invalidate(redis, "ops_metrics") == 1
    assert "stats:cache:other:1" in redis.data
    assert await stats_cache.invalidate(FakeRedis(fail_scan=True), "ops_metrics") == 0


# ─── 告警：判定 ───────────────────────────────────────────────────────


def _rule(**kwargs) -> AlertRule:
    base = {
        "name": "r1",
        "metric": "outbox.by_status.pending",
        "comparator": ">",
        "threshold": 10,
        "severity": "warning",
        "channels": ["email"],
        "on_call": ["ops@example.com"],
        "cooldown_seconds": 60,
        "enabled": True,
    }
    base.update(kwargs)
    return AlertRule(**base)


def test_dig_and_as_number():
    snapshot = {"a": {"b": {"0": {"c": 3}}}, "n": 5, "s": "7", "b": True}
    assert alerting.dig(snapshot, "a.b.0.c") == 3
    assert alerting.dig(snapshot, "a.b") == {"0": {"c": 3}}
    assert alerting.dig(snapshot, "a.b.0.c.d") is None
    assert alerting.dig(snapshot, "missing") is None
    assert alerting.dig({"a": 1}, "a.b") is None  # 中间层不是 dict
    assert alerting.dig({"a": [1]}, "a.0") is None  # 列表不按索引下钻
    assert alerting.dig(snapshot, "") is None
    assert alerting._as_number(True) == 1.0
    assert alerting._as_number(3) == 3.0
    assert alerting._as_number(2.5) == 2.5
    assert alerting._as_number("3") is None


@pytest.mark.parametrize(
    ("comparator", "value", "threshold", "expected"),
    [
        (">", 2, 1, True),
        (">=", 1, 1, True),
        ("<", 1, 2, True),
        ("<=", 2, 2, True),
        ("==", 2, 2, True),
        ("!=", 2, 2, False),
        (">=", 0, 1, False),
        ("~", 2, 1, False),  # 未知比较符一律不成立
    ],
)
def test_compare(comparator, value, threshold, expected):
    assert alerting.compare(value, comparator, threshold) is expected


def test_evaluate_rules_filters_and_fires():
    snapshot = {"outbox": {"by_status": {"pending": 60}}, "bad": "x", "flag": True}
    rules = [
        _rule(name="fire"),
        _rule(name="disabled", enabled=False),
        _rule(name="no_metric", metric="nope.missing"),
        _rule(name="not_number", metric="bad"),
        _rule(name="bool_metric", metric="flag", comparator="==", threshold=1),
        _rule(name="below", threshold=100),
        _rule(name="no_comparator", comparator=None, threshold=1),
    ]
    firing = alerting.evaluate_rules(rules, snapshot)
    assert [item.rule_name for item in firing] == ["fire", "bool_metric", "no_comparator"]
    assert firing[0].to_dict()["channels"] == ["email"]
    assert firing[0].value == 60.0


def test_firing_alert_to_dict_and_render():
    alert = FiringAlert(
        rule_name="r1",
        metric="m",
        value=3.0,
        threshold=1.0,
        comparator=">",
        severity="critical",
        channels=("email", "webhook"),
        on_call=("ops@example.com",),
    )
    assert alert.to_dict()["channels"] == ["email", "webhook"]
    subject, body = alerting.render_message(alert, datetime(2026, 12, 1, 0, 0, 0))
    assert "critical" in subject and "r1" in subject
    assert "ops@example.com" in body

    lonely = FiringAlert("r2", "m", 1.0, 0.0, ">", "warning", (), ())
    assert "未配置" in alerting.render_message(lonely)[1]


# ─── 告警：规则播种 / 冷却 / 投递 ─────────────────────────────────────


class FakeResult:
    def __init__(self, rows=None, scalar_value=None, first=None):
        self._rows = rows or []
        self._scalar = scalar_value
        self._first = first

    def all(self):
        return self._rows

    def scalars(self):
        return self

    def first(self):
        return self._first

    def scalar(self):
        return self._scalar


class FakeDB:
    """按调用顺序返回预置结果，并记录写入。"""

    def __init__(self, results=None):
        self._results = list(results or [])
        self.added: list[object] = []
        self.flushes = 0

    async def execute(self, _stmt):
        return self._results.pop(0) if self._results else FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushes += 1


@pytest.mark.asyncio
async def test_ensure_default_rules_seeds_once():
    db = FakeDB([FakeResult(scalar_value=0)])
    assert await alerting.ensure_default_rules(db) == 3
    assert len(db.added) == 3
    assert all(isinstance(item, AlertRule) for item in db.added)

    db2 = FakeDB([FakeResult(scalar_value=2)])
    assert await alerting.ensure_default_rules(db2) == 0
    assert db2.added == []


@pytest.mark.asyncio
async def test_acquire_cooldown_paths():
    assert await alerting._acquire_cooldown(None, "r", 0) is True
    assert await alerting._acquire_cooldown(None, "r", 60) is True

    class OkRedis:
        def __init__(self, value):
            self.value = value

        async def set(self, *_a, **_k):
            return self.value

    assert await alerting._acquire_cooldown(OkRedis(True), "r", 60) is True
    assert await alerting._acquire_cooldown(OkRedis(None), "r", 60) is False

    class BadRedis:
        async def set(self, *_a, **_k):
            raise RuntimeError("down")

    # 去重闸门故障时 fail-open：宁可重复提醒，也不能静默
    assert await alerting._acquire_cooldown(BadRedis(), "r", 60) is True


@pytest.mark.asyncio
async def test_post_webhook_paths(monkeypatch):
    assert await alerting._post_webhook("ftp://x", {}) is False

    class OkClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            return SimpleNamespace(status_code=204)

    monkeypatch.setattr(alerting.httpx, "AsyncClient", OkClient)
    assert await alerting._post_webhook("https://hook.example.com", {}) is True

    class BadStatus(OkClient):
        async def post(self, url, json=None):
            return SimpleNamespace(status_code=500)

    monkeypatch.setattr(alerting.httpx, "AsyncClient", BadStatus)
    assert await alerting._post_webhook("http://hook.example.com", {}) is False

    class Boom(OkClient):
        async def post(self, url, json=None):
            raise RuntimeError("timeout")

    monkeypatch.setattr(alerting.httpx, "AsyncClient", Boom)
    assert await alerting._post_webhook("http://hook.example.com", {}) is False


@pytest.mark.asyncio
async def test_default_email_send_paths(monkeypatch):
    from app.services import email_notifier

    monkeypatch.setattr(alerting.settings, "alert_email_enabled", False)
    assert await alerting._default_email_send("a@b.com", "s", "b") is False

    monkeypatch.setattr(alerting.settings, "alert_email_enabled", True)
    monkeypatch.setattr(email_notifier, "email_enabled", lambda: False)
    assert await alerting._default_email_send("a@b.com", "s", "b") is False

    monkeypatch.setattr(email_notifier, "email_enabled", lambda: True)
    monkeypatch.setattr(email_notifier, "is_valid_email", lambda _to: False)
    assert await alerting._default_email_send("bad", "s", "b") is False

    monkeypatch.setattr(email_notifier, "is_valid_email", lambda _to: True)

    async def ok_send(*_a, **_k):
        return True

    monkeypatch.setattr(email_notifier, "send_email", ok_send)
    assert await alerting._default_email_send("a@b.com", "s", "b") is True

    async def legacy_send(to, subject, body):
        return True

    monkeypatch.setattr(email_notifier, "send_email", legacy_send)
    # 历史三参签名：category 关键字触发 TypeError 后回退
    assert await alerting._default_email_send("a@b.com", "s", "b") is True

    async def boom_send(*_a, **_k):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(email_notifier, "send_email", boom_send)
    assert await alerting._default_email_send("a@b.com", "s", "b") is False


@pytest.mark.asyncio
async def test_dispatch_alerts_delivers_counts_and_suppresses():
    fired = FiringAlert("r1", "m", 5.0, 1.0, ">", "critical", ("email", "webhook"), ("ops@x.com", "https://h"))
    db = FakeDB([FakeResult(first=_rule(name="r1", cooldown_seconds=60)), FakeResult(first=None)])

    sent: list[tuple[str, str]] = []

    async def send_mail(to, subject, body):
        sent.append((to, subject))
        return True

    async def post_hook(url, payload):
        return True

    class AllowRedis:
        """模拟 SET NX EX：首次成功，重复命中返回 None。"""

        def __init__(self):
            self.keys: set[str] = set()

        async def set(self, key, value, nx=False, ex=None):
            if key in self.keys:
                return None
            self.keys.add(key)
            return True

    cooldown_redis = AllowRedis()
    result = await alerting.dispatch_alerts(
        db, [fired], redis=cooldown_redis, email_send=send_mail, webhook_post=post_hook
    )
    assert result["evaluated"] == 1
    assert result["delivered"] == 1
    assert result["failed_delivery"] == 0
    assert result["suppressed"] == 0
    assert result["alerts"][0]["notified"] == 2
    assert len(db.added) == 1
    assert db.added[0].notified == 2

    # 同一条规则第二次：冷却命中被压制，且不落事件
    dup = FiringAlert("r1", "m", 5.0, 1.0, ">", "critical", ("email",), ())
    db2 = FakeDB([FakeResult(first=_rule(name="r1"))])
    suppressed = await alerting.dispatch_alerts(
        db2, [dup], redis=cooldown_redis, email_send=send_mail
    )
    assert suppressed["suppressed"] == 1
    assert db2.added == []


@pytest.mark.asyncio
async def test_dispatch_alerts_all_channels_fail_marks_zero():
    fired = FiringAlert("r9", "m", 5.0, 1.0, ">", "warning", ("email", "webhook"), ("ops@x.com",))
    db = FakeDB([FakeResult(first=None)])

    async def fail(*_a, **_k):
        return False

    result = await alerting.dispatch_alerts(db, [fired], email_send=fail, webhook_post=fail)
    assert result["failed_delivery"] == 1
    assert result["delivered"] == 0
    assert db.added[0].notified == 0


@pytest.mark.asyncio
async def test_dispatch_alerts_ignores_unknown_channel():
    fired = FiringAlert("r3", "m", 1.0, 0.0, ">", "warning", ("pager",), ())
    db = FakeDB([FakeResult(first=None)])
    result = await alerting.dispatch_alerts(db, [fired])
    assert result["failed_delivery"] == 1


@pytest.mark.asyncio
async def test_evaluate_and_dispatch_end_to_end_with_fakes(monkeypatch):
    rules = [_rule(name="r1", threshold=1)]
    db = FakeDB(
        [
            FakeResult(scalar_value=0),  # ensure_default_rules: 空表
            FakeResult(rows=[], first=None),  # select(AlertRule).scalars().all()
        ]
    )
    db._results[1] = FakeResult(rows=rules)

    sent: list[str] = []

    async def send_mail(to, subject, body):
        sent.append(to)
        return True

    result = await alerting.evaluate_and_dispatch(
        db, {"outbox": {"by_status": {"pending": 9}}}, email_send=send_mail
    )
    assert result["rules_total"] == 1
    assert result["delivered"] == 1
    assert sent == ["ops@example.com"]


# ─── 用量账本与预算（纯函数 + 假 Redis） ─────────────────────────────


def test_month_helpers_and_as_decimal():
    moment = datetime(2026, 12, 13, 9, 30, 15, 123)
    assert usage_meter.month_start(moment) == datetime(2026, 12, 1, 0, 0, 0)
    assert usage_meter.month_key(moment) == "2026-12"
    assert usage_meter.mtd_key("u1", "2026-12") == "llm:usage:mtd:u1:2026-12"
    assert usage_meter.mtd_key(None, "2026-12").endswith(":anonymous:2026-12")
    assert usage_meter.as_decimal(Decimal("1.5")) == Decimal("1.5")
    assert usage_meter.as_decimal(None) == Decimal("0")
    assert usage_meter.as_decimal(2.5) == Decimal("2.5")
    assert usage_meter.as_decimal("3.25") == Decimal("3.25")


def test_budget_exceeded_message():
    exc = usage_meter.BudgetExceeded("u1", Decimal("10"), Decimal("12"))
    assert "u1" in str(exc)
    assert usage_meter.BudgetExceeded(None, Decimal("1"), Decimal("2")).owner_id is None


def test_state_to_dict_serializes_decimals():
    state = usage_meter.BudgetState("u1", Decimal("10"), Decimal("3"), Decimal("7"), True)
    assert usage_meter.state_to_dict(state) == {
        "owner_id": "u1",
        "limit": 10.0,
        "used": 3.0,
        "remaining": 7.0,
        "allowed": True,
    }
    unlimited = usage_meter.BudgetState(None, None, Decimal("0"), None, True)
    assert usage_meter.state_to_dict(unlimited)["limit"] is None


@pytest.mark.asyncio
async def test_month_spend_prefers_redis_then_falls_back_to_db():
    class HitRedis:
        async def get(self, key):
            return b"1.25"

    budget = await usage_meter.month_spend(None, "u1", redis=HitRedis())
    assert budget == Decimal("1.25")

    class BadRedis:
        async def get(self, key):
            raise RuntimeError("down")

    class StubDB:
        def __init__(self):
            self.statements: list[object] = []

        async def execute(self, stmt):
            self.statements.append(stmt)
            return FakeResult(scalar_value=Decimal("2.5"))

    stub = StubDB()
    assert await usage_meter.month_spend(stub, "u1", redis=BadRedis()) == Decimal("2.5")
    # owner_id 为空时按 IS NULL 过滤（匿名调用单独计量）
    stub2 = StubDB()
    await usage_meter.month_spend(stub2, None)
    assert "IS NULL" in str(stub2.statements[0]).upper()


@pytest.mark.asyncio
async def test_budget_state_and_check_budget_with_fakes():
    class DB:
        def __init__(self, budget):
            self.budget = budget

        async def execute(self, stmt):
            text = str(stmt).lower()
            if "tenant_budgets" in text:
                return FakeResult(first=self.budget)
            return FakeResult(scalar_value=Decimal("5"))

    no_budget = await usage_meter.budget_state(DB(None), "u1")
    assert no_budget.limit is None and no_budget.allowed is True

    disabled = await usage_meter.budget_state(
        DB(SimpleNamespace(enabled=False, monthly_limit=Decimal("1"))), "u1"
    )
    assert disabled.limit is None

    zero_limit = await usage_meter.budget_state(
        DB(SimpleNamespace(enabled=True, monthly_limit=Decimal("0"))), "u1"
    )
    assert zero_limit.limit is None

    exceeded = await usage_meter.budget_state(
        DB(SimpleNamespace(enabled=True, monthly_limit=Decimal("4"))), "u1"
    )
    assert exceeded.allowed is False
    assert exceeded.remaining == Decimal("-1")
    with pytest.raises(usage_meter.BudgetExceeded):
        await usage_meter.check_budget(
            DB(SimpleNamespace(enabled=True, monthly_limit=Decimal("4"))), "u1"
        )

    ok_state = await usage_meter.check_budget(
        DB(SimpleNamespace(enabled=True, monthly_limit=Decimal("100"))), "u1"
    )
    assert ok_state.allowed is True


@pytest.mark.asyncio
async def test_record_usage_survives_redis_failure():
    class DB:
        def __init__(self):
            self.added: list[object] = []

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            return None

    class BadRedis:
        async def incrbyfloat(self, key, value):
            raise RuntimeError("down")

    db = DB()
    record = await usage_meter.record_usage(
        db,
        owner_id="u1",
        model="deepseek-chat",
        prompt_tokens=1000,
        completion_tokens=1000,
        redis=BadRedis(),
    )
    assert record.amount == llm_pricing.cost_of("deepseek-chat", 1000, 1000)
    assert record.total_tokens == 2000
    assert record.source == "provider"
    assert db.added[0] is record

    # 负数用量被夹到 0，不允许出现负 token 账
    clamped = await usage_meter.record_usage(
        db, owner_id=None, model="deepseek-chat", prompt_tokens=-1, completion_tokens=None
    )
    assert clamped.total_tokens == 0


# ─── 用量账本与预算（真实数据库） ────────────────────────────────────


@pytest_asyncio.fixture
async def session():
    from app.db import async_session

    async with async_session() as db:
        yield db
        await db.rollback()


@pytest.mark.asyncio
async def test_usage_ledger_and_summary_against_db(session):
    owner = "u-ledger-test"
    await usage_meter.record_usage(
        session, owner_id=owner, model="deepseek-chat", prompt_tokens=1000, completion_tokens=0
    )
    await usage_meter.record_usage(
        session, owner_id=owner, model="gpt-4o", prompt_tokens=0, completion_tokens=1000
    )
    await session.commit()

    spent = await usage_meter.month_spend(session, owner)
    assert spent == Decimal("0.001000") + Decimal("0.072000")

    summary = await usage_meter.usage_summary(session, owner_id=owner, days=30)
    assert summary["owner_id"] == owner
    assert summary["calls"] == 2
    assert summary["prompt_tokens"] == 1000
    assert summary["completion_tokens"] == 1000
    models = {row["model"] for row in summary["by_model"]}
    assert models == {"deepseek-chat", "gpt-4o"}
    assert len(summary["by_day"]) == 1
    assert summary["by_day"][0]["calls"] == 2

    # 不带 owner：全局视图（至少包含刚写入的两条）
    everything = await usage_meter.usage_summary(session, owner_id=None, days=1)
    assert everything["calls"] >= 2

    budget = await usage_meter.get_budget(session, owner)
    assert budget is None
    assert await usage_meter.get_budget(session, None) is None


@pytest.mark.asyncio
async def test_budget_row_roundtrip(session):
    from app.models.billing import TenantBudget

    owner = "u-budget-test"
    session.add(TenantBudget(owner_id=owner, monthly_limit=Decimal("1.0"), note="初始"))
    await session.commit()

    state = await usage_meter.budget_state(session, owner)
    assert state.limit == Decimal("1.0")
    assert state.allowed is True

    await usage_meter.record_usage(
        session, owner_id=owner, model="gpt-4o", prompt_tokens=0, completion_tokens=1000
    )
    await session.commit()

    exceeded = await usage_meter.budget_state(session, owner)
    assert exceeded.used == Decimal("0.072000")
    assert exceeded.allowed is True  # 0.072 < 1.0

    session.add(TenantBudget(owner_id="u-budget-off", monthly_limit=Decimal("1"), enabled=False))
    await session.commit()
    off = await usage_meter.budget_state(session, "u-budget-off")
    assert off.limit is None and off.allowed is True


# ─── 只读会话工厂 ────────────────────────────────────────────────────


def test_build_read_session_without_url_reuses_primary():
    import app.db as db_module

    assert db_module.build_read_session("") is db_module.async_session
    assert db_module.build_read_session(None) is db_module.async_session


def test_build_read_session_with_url_creates_separate_factory():
    import app.db as db_module

    factory = db_module.build_read_session(
        "postgresql+asyncpg://reader:secret@127.0.0.1:5432/iacp"
    )
    assert factory is not db_module.async_session
    assert factory.kw["bind"].url.get_backend_name() == "postgresql"
