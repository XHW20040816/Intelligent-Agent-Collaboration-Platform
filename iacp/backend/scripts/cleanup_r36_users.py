"""一次性清理 r36-* 测试残留用户（用户管理页分页验证用）。

只在 ``__main__`` 下执行：这个脚本做的是真实删除，被测试或其它脚本
``import`` 时不能顺手清库。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.config import settings  # noqa: E402


async def main() -> None:
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as conn:
        result = await conn.execute(
            text("DELETE FROM users WHERE username LIKE 'r36-%'")
        )
        print("deleted:", result.rowcount)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
