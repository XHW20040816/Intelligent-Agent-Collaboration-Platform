"""一次性修复：重置审计哈希链（清空旧盖戳与锚点），让链从下一条记录重新开始。

适用场景：启用哈希链前的历史数据、或 seal 逻辑修复后的存量不对齐数据。
"""
import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings


async def main():
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        await db.execute(text("UPDATE audit_logs SET prev_hash = '', hash = ''"))
        await db.execute(
            text("DELETE FROM system_config WHERE key = 'audit_chain_anchor'")
        )
        await db.commit()
        print("audit chain reset done")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
