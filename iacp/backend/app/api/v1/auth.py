from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db
from app.schemas.auth import RegisterRequest, LoginRequest, RefreshRequest
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", status_code=201)
async def register(
    data: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """公开注册；系统首个用户成为管理员（可要求引导令牌）。"""
    client_id = request.client.host if request.client else "unknown"
    return await auth_service.register(
        db,
        data.username,
        data.password,
        data.nickname,
        bootstrap_token=request.headers.get("X-Bootstrap-Token"),
        client_id=client_id,
    )


@router.post("/login")
async def login(data: LoginRequest, db: AsyncSession = Depends(get_db)):
    """管理员登录，返回 access_token + refresh_token。"""
    return await auth_service.login(db, data.username, data.password)


@router.post("/refresh")
async def refresh_token(data: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """刷新 access_token（使用 refresh_token）。"""
    return await auth_service.refresh(db, data.refresh_token)


@router.post("/logout")
async def logout(data: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """注销，撤销 refresh_token。"""
    await auth_service.logout(db, data.refresh_token)
    return {"detail": "已注销"}
