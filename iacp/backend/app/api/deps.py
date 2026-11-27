from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from typing import Optional
from fastapi import Request, HTTPException
from app.config import settings

engine = create_async_engine(settings.database_url, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db():
    async with async_session() as session:
        yield session


def get_current_user(request: Request) -> Optional[dict]:
    """从 request.state 获取当前认证用户信息。匿名返回 None。"""
    return getattr(request.state, "user", None)


def require_user(request: Request) -> dict:
    """要求已登录（中间件已拦截匿名请求，这里做兜底）。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="需要认证")
    return user


def is_admin(user: dict | None) -> bool:
    return bool(user and user.get("role") == "admin")


def can_access_owned(owner_id: str | None, user: dict) -> bool:
    """资源访问判定：管理员可访问全部；普通用户仅能访问自己的资源。

    owner_id 为空的历史数据仅管理员可见，避免多用户后旧数据被越权访问。
    """
    if is_admin(user):
        return True
    return bool(owner_id) and owner_id == user.get("id")


def owner_query_filter(model, user: dict):
    """列表查询的 owner 过滤条件；管理员返回 None（不过滤）。"""
    if is_admin(user):
        return None
    return model.owner_id == user.get("id")


def require_admin(request: Request) -> dict:
    """要求管理员角色，否则返回 403。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="需要认证")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
