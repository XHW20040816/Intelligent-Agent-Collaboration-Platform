from fastapi import APIRouter

from app.api.deps import check_system_health
from app.api.v1.agents import router as agents_router
from app.api.v1.audit_logs import router as audit_router
from app.api.v1.auth import router as auth_router
from app.api.v1.config import router as config_router
from app.api.v1.conflicts import router as conflicts_router
from app.api.v1.executions import router as executions_router
from app.api.v1.intents import router as intents_router
from app.api.v1.knowledge import router as knowledge_router
from app.api.v1.messages import router as messages_router
from app.api.v1.ops import router as ops_router
from app.api.v1.permission_admin import router as permission_admin_router
from app.api.v1.pro import router as pro_router
from app.api.v1.projects import router as projects_router
from app.api.v1.roles import router as roles_router
from app.api.v1.skills import router as skills_router
from app.api.v1.storage_admin import router as storage_admin_router
from app.api.v1.tasks import router as tasks_router
from app.api.v1.uploads import router as uploads_router
from app.api.v1.users import router as users_router
from app.api.v1.websocket import router as ws_router

api_router = APIRouter()


@api_router.get("/health")
async def health():
    return await check_system_health()


api_router.include_router(agents_router)
api_router.include_router(intents_router)
api_router.include_router(tasks_router)
api_router.include_router(executions_router)
api_router.include_router(config_router)
api_router.include_router(knowledge_router)
api_router.include_router(pro_router)
api_router.include_router(ops_router)
api_router.include_router(ws_router)
api_router.include_router(messages_router)
api_router.include_router(skills_router)
api_router.include_router(projects_router)
api_router.include_router(auth_router)
api_router.include_router(users_router)
api_router.include_router(roles_router)
api_router.include_router(audit_router)
api_router.include_router(permission_admin_router)
api_router.include_router(conflicts_router)
api_router.include_router(storage_admin_router)
api_router.include_router(uploads_router)
