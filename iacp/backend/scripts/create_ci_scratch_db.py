# -*- coding: utf-8 -*-
"""创建 iacp_ci 空库（CI 复现用）。

只在 ``__main__`` 下执行，``import`` 时不产生任何副作用。
"""
import asyncio

import asyncpg


async def main() -> None:
    conn = await asyncpg.connect(
        "postgresql://postgres:postgres@localhost:5432/postgres"
    )
    exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname='iacp_ci'")
    if not exists:
        await conn.execute("CREATE DATABASE iacp_ci")
        print("created iacp_ci")
    else:
        print("iacp_ci exists")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
