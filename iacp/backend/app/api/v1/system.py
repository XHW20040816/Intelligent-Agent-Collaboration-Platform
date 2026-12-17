"""登录态系统健康明细。

公开探活 ``/health`` 与 ``/api/v1/health`` 只返回整体状态，避免未认证访问者
拿到依赖拓扑；系统健康检查页面在登录后调用本接口，拿到数据库、Redis、
存储、并发闸门与图投影三态。

存储只回传后端类型与可用性，不回传 bucket/endpoint/错误详情，避免把部署
细节暴露给普通登录用户。
"""
from fastapi import APIRouter, Request

from app.api.deps import check_system_health, require_user

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health")
async def system_health(request: Request):
    require_user(request)
    result = await check_system_health()
    storage = result.get("storage") or {}
    # Redis 的原始异常可能带主机名/端口/密码提示（如 redis://:pass@host:6379），
    # 普通登录用户只需要知道通断，不需要部署拓扑。
    redis_raw = str(result.get("redis") or "")
    return {
        **result,
        "redis": "connected" if redis_raw == "connected" else "disconnected",
        "storage": {
            "backend": storage.get("backend", "unknown"),
            "ok": bool(storage.get("ok", storage.get("writable", False))),
        },
    }
