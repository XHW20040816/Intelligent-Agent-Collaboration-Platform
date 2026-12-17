"""Pro 扩展能力接口：规划审查与多阶段文档生成。

这些接口只返回结构化结果，不直接写 Task/SubTask；要进入执行链路需由任务
（Pro 档）消费，避免"演示接口"绕过项目治理与验证体系。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_user
from app.config import settings
from app.core.llm_client import resolve_first_agent_config
from app.core.submit_limits import check_submit_quota
from app.pro.extensions import autogen_available, crewai_available, generate_document, plan_with_review

router = APIRouter(prefix="/pro", tags=["pro"])


class PlanDraftRequest(BaseModel):
    topic: str = Field(min_length=2, max_length=2000)
    context: str = Field(default="", max_length=20000)
    max_rounds: int = Field(default=3, ge=1, le=5)


class DocumentRequest(BaseModel):
    description: str = Field(min_length=2, max_length=2000)
    context: str = Field(default="", max_length=20000)
    filename: str | None = Field(default=None, max_length=200)


def _model_caller(db: AsyncSession):
    """Pro 演示接口的模型调用也经 LangChain 适配层（方案 7.2）。"""

    async def call(messages: list[dict]) -> str:
        from app.pro.llm_adapter import pro_chat_completion

        config = await resolve_first_agent_config(db)
        result = await pro_chat_completion(config, messages, temperature=0.2)
        return result.text

    return call


async def _extension_model_config(
    db: AsyncSession, enabled: bool, dependency_available: bool, owner_id: str = ""
):
    """扩展真实后端需要模型配置；未启用/依赖缺失/未配置时返回 None（走内置后端）。

    凭据只取前端 Agents 页注册并加密入库的配置，不读 backend/.env。
    注意：resolve_registered_agent_config 是 async，这里必须 await——
    漏写时返回的是协程对象（非 None），调用方会误判"已配置"并走进扩展分支，
    随后拿协程当 ModelConfig 用直接 AttributeError，被兜底 except 吞掉后
    静默降级成内置流程，日志里只剩 "coroutine was never awaited"。
    """
    if not enabled or not dependency_available:
        return None
    try:
        from app.core.llm_client import resolve_registered_agent_config

        return await resolve_registered_agent_config(db, owner_id=owner_id or None)
    except Exception:  # noqa: BLE001 - 模型未配置时内置后端仍可用
        return None


@router.post("/plans/draft")
async def draft_plan(
    body: PlanDraftRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    await check_submit_quota(user["id"], "intent")
    try:
        return await plan_with_review(
            body.topic,
            body.context,
            _model_caller(db),
            max_rounds=body.max_rounds,
            model_config=await _extension_model_config(
                db, settings.pro_autogen_enabled, autogen_available(), user["id"]
            ),
        )
    except Exception as _exc:  # noqa: BLE001 - 详细原因只进服务端日志
        import logging

        logging.getLogger(__name__).exception("规划模型调用失败")
        raise HTTPException(status_code=503, detail="规划模型不可用，请稍后重试") from _exc


@router.post("/documents/generate")
async def draft_document(
    body: DocumentRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    await check_submit_quota(user["id"], "intent")
    try:
        return await generate_document(
            body.description,
            body.context,
            _model_caller(db),
            filename=body.filename,
            model_config=await _extension_model_config(
                db, settings.pro_crewai_enabled, crewai_available(), user["id"]
            ),
        )
    except Exception as _exc:  # noqa: BLE001 - 详细原因只进服务端日志
        import logging

        logging.getLogger(__name__).exception("文档模型调用失败")
        raise HTTPException(status_code=503, detail="文档模型不可用，请稍后重试") from _exc
