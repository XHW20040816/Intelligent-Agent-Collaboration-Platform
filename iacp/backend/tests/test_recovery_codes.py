"""TOTP 恢复码：生成、单次消费、再生成作废。"""
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.services import recovery_code


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_generate_and_consume_once(db):
    user = f"u-{__import__('uuid').uuid4().hex[:8]}"
    codes = await recovery_code.generate(db, user)
    assert len(codes) == recovery_code.CODE_COUNT
    assert all("-" in c for c in codes)

    status = await recovery_code.list_status(db, user)
    assert status["remaining"] == recovery_code.CODE_COUNT

    assert await recovery_code.consume(db, user, codes[0]) is True
    # 已消费不能复用
    assert await recovery_code.consume(db, user, codes[0]) is False
    status = await recovery_code.list_status(db, user)
    assert status["remaining"] == recovery_code.CODE_COUNT - 1
    # 错误码不通过
    assert await recovery_code.consume(db, user, "zzzz-zzzz") is False


@pytest.mark.asyncio
async def test_regenerate_invalidates_old_codes(db):
    user = f"u-{__import__('uuid').uuid4().hex[:8]}"
    first = await recovery_code.generate(db, user)
    second = await recovery_code.generate(db, user)
    # 旧码全部作废
    for code in first:
        assert await recovery_code.consume(db, user, code) is False
    assert await recovery_code.consume(db, user, second[0]) is True


@pytest.mark.asyncio
async def test_recover_login_rejects_bad_code(db):
    from fastapi import HTTPException

    user = f"u-{__import__('uuid').uuid4().hex[:8]}"
    with pytest.raises(HTTPException) as exc:
        await recovery_code.recover_login(db, user, "nope-nope")
    assert exc.value.status_code == 401
