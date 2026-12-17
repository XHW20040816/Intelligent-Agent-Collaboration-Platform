"""数据库引擎与会话工厂——分层基座。

core / api / scripts 三层共同依赖本模块，core 层不得反向 import
app.api.*（async_session 定义在 app.api.deps 会造成 core→api 反向依赖、
core 无法脱离 FastAPI 复用）。路由依赖 get_db 仍在 app.api.deps。
"""
import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings


# 连接池显式配置：
# - pool_pre_ping：云数据库/中间件会掐掉空闲连接，不探活的话空闲一段时间后的
#   第一个请求会直接抛 InterfaceError/ConnectionDoesNotExist（500）；
# - pool_recycle：避免连接寿命超过服务端 wait_timeout 后被单向关闭；
# - pool_timeout：池耗尽时快速失败，而不是让请求线程无限挂起。
# SQLite（测试/本地）不支持这些池参数，只在网络型数据库上启用。
def _build_engine_kwargs(url: str) -> dict:
    kwargs: dict = {"echo": False}
    if url.startswith("sqlite"):
        return kwargs
    # pytest-asyncio 每个用例一个事件循环。连接池跨循环复用会把上一个已关闭
    # 循环的 asyncpg 连接带进新用例，触发 "Event loop is closed"；测试库直接
    # 禁用池化，每次新建/关闭连接。
    if os.environ.get("TEST_DATABASE_URL") and url == os.environ["TEST_DATABASE_URL"]:
        kwargs["poolclass"] = NullPool
        return kwargs
    kwargs.update(
        # 默认 8+12=20/worker；4 worker 共 80，低于 PostgreSQL 默认 max_connections=100
        pool_size=int(os.environ.get("DB_POOL_SIZE", "8")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "12")),
        pool_timeout=float(os.environ.get("DB_POOL_TIMEOUT", "30")),
        pool_recycle=int(os.environ.get("DB_POOL_RECYCLE", "1800")),
        pool_pre_ping=True,
    )
    return kwargs


engine = create_async_engine(
    settings.database_url, **_build_engine_kwargs(settings.database_url)
)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def build_read_session(url: str | None = None):
    """只读会话工厂：配了 DATABASE_READ_URL 才建独立引擎，否则复用主库。

    聚合类查询（/ops 报表）与业务写入抢同一个连接池时，一次全表 group by 就能把
    写入的等待时间拉长。这里给报表一条独立的连接通道；没配从库时保持原行为，
    不额外开连接，也不改变任何事务语义。
    """
    target = (url if url is not None else settings.database_read_url) or ""
    if not target:
        return async_session
    read_engine = create_async_engine(target, **_build_engine_kwargs(target))
    return async_sessionmaker(read_engine, class_=AsyncSession, expire_on_commit=False)


read_session = build_read_session()
