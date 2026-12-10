# -*- coding: utf-8 -*-
"""一次性修复：重建审计哈希链，恢复全链可校验。

背景：_canonical 曾短暂改为 iso_utc 口径，该窗口内盖章的行与历史链哈希
不一致；事后按"删除不匹配行"修复会留下指向已删行的锚点，verify 报
"anchor row missing"。本脚本把所有盖章行按 (created_at, id) 顺序重建
prev_hash/hash 链，并把锚点归零（从链头开始回放）。内容不改，只重算链。

用法（在 iacp/backend 下）：
    python scripts/fix_audit_chain_canonical.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.audit_log import AuditLog
from app.models.config import SystemConfig
from app.services.audit_chain import ANCHOR_KEY, compute_hash


async def main() -> None:
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            rows = (
                await db.execute(
                    select(AuditLog)
                    .where(AuditLog.hash != "")
                    .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
                )
            ).scalars().all()
            prev = ""
            for row in rows:
                row.prev_hash = prev
                row.hash = compute_hash(prev, row)
                prev = row.hash
            # 锚点归零：回放从链头开始
            anchor = (
                await db.execute(select(SystemConfig).where(SystemConfig.key == ANCHOR_KEY))
            ).scalars().first()
            if anchor is not None:
                anchor.value = ""
            else:
                db.add(SystemConfig(key=ANCHOR_KEY, value=""))
            await db.commit()
            print(f"re-chained {len(rows)} sealed rows, anchor reset")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
