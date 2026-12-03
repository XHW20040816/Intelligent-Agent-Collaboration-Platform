"""设备信誉与分级挑战：风险评估、挑战映射、信誉增减。"""
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.services import device_risk


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


def test_hash_device_masks_fingerprint():
    raw = "device-sensitive-value"
    h1 = device_risk.hash_device(raw)
    h2 = device_risk.hash_device(raw)
    assert h1 == h2 and len(h1) == 64
    assert raw not in h1
    assert device_risk.hash_device("") == device_risk.hash_device("unknown")


def test_decide_challenge_levels():
    assert device_risk.decide_challenge({"level": "deny"}, True) == "deny"
    assert device_risk.decide_challenge({"level": "deny"}, False) == "deny"
    assert device_risk.decide_challenge({"level": "high"}, True) == "mfa"
    assert device_risk.decide_challenge({"level": "high"}, False) == "captcha"
    assert device_risk.decide_challenge({"level": "medium"}, False) == "captcha"
    assert device_risk.decide_challenge({"level": "low"}, False) == "none"


@pytest.mark.asyncio
async def test_assess_levels_and_trust_updates(db):
    device = f"dev-{__import__('uuid').uuid4().hex[:8]}"
    # 无失败历史的新设备：低风险
    risk = await device_risk.assess(db, client_id="127.0.0.1", device_id=device)
    assert risk["level"] in ("low", "medium")
    assert risk["score"] < settings.device_risk_deny_score * 0.3

    # 多次失败登录拉低信誉分
    for _ in range(4):
        await device_risk.record_failure(db, device, ip="10.0.0.1")
    risk2 = await device_risk.assess(db, client_id="127.0.0.1", device_id=device)
    assert risk2["score"] > risk["score"]

    # 成功登录回升信誉
    for _ in range(20):
        await device_risk.record_success(db, device, ip="10.0.0.1")
    risk3 = await device_risk.assess(db, client_id="127.0.0.1", device_id=device)
    assert risk3["score"] < risk2["score"]


@pytest.mark.asyncio
async def test_assess_fail_closed_without_backend(db, monkeypatch):
    from app.core.redis_client import RateLimitBackendUnavailable

    async def _raise(key, window):
        raise RateLimitBackendUnavailable()

    monkeypatch.setattr(device_risk, "rate_limit_count", _raise)
    risk = await device_risk.assess(db, client_id="9.9.9.9", device_id="d")
    assert risk["level"] == "high"
    assert "risk backend unavailable" in risk["reasons"]
