"""TOTP 恢复码服务：验证器丢失时的备用登录因子。

- 生成：一次产出 N 个 ``xxxx-xxxx`` 明文码，响应里唯一一次返回明文，
  库里只存 sha256；
- 校验：常数时间比较（先哈希后 secrets.compare_digest）+ 一次性消费；
- 再生成：写新批次前删除该用户全部未用旧码，防止旧码残留。
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recovery_code import RecoveryCode

CODE_COUNT = 8


def _new_code() -> str:
    raw = secrets.token_hex(4)  # 8 个十六进制字符
    return f"{raw[:4]}-{raw[4:]}"


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


async def generate(db: AsyncSession, user_id: str) -> list[str]:
    """生成新一批恢复码；旧未用码全部作废。返回明文列表（仅此一次）。"""
    await db.execute(
        delete(RecoveryCode).where(
            RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)
        )
    )
    codes = [_new_code() for _ in range(CODE_COUNT)]
    for code in codes:
        db.add(RecoveryCode(user_id=user_id, code_hash=_hash(code)))
    await db.commit()
    return codes


async def list_status(db: AsyncSession, user_id: str) -> dict:
    """剩余可用数量（不返回明文）。"""
    result = await db.execute(
        select(RecoveryCode).where(
            RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)
        )
    )
    return {"remaining": len(result.scalars().all())}


async def consume(db: AsyncSession, user_id: str, code: str) -> bool:
    """校验并消费一个恢复码；成功返回 True 并标记 used_at。"""
    code_hash = _hash(code)
    result = await db.execute(
        select(RecoveryCode).where(
            RecoveryCode.user_id == user_id,
            RecoveryCode.used_at.is_(None),
        )
    )
    for row in result.scalars().all():
        if secrets.compare_digest(row.code_hash, code_hash):
            row.used_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
            return True
    return False


async def recover_login(
    db: AsyncSession,
    user_id: str,
    code: str,
) -> None:
    """恢复码不匹配时抛 401，调用方负责失败计数。"""
    if not await consume(db, user_id, code):
        raise HTTPException(
            status_code=401,
            detail={"code": "recovery_invalid", "message": "恢复码无效或已使用"},
        )
