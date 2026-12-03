from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select, update
from datetime import datetime, timezone
import asyncio
import secrets
from loguru import logger
from app.api.deps import get_db
from app.models.agent import Agent
from app.schemas.agent import (
    AgentCreate, AgentUpdate, AgentStatus,
    ApiFormat, hash_api_key, encrypt_api_key, decrypt_api_key,
    mask_encrypted_key, mask_api_key,
)
from app.core.time_utils import iso_utc
from app.services.agent_service import (
    refresh_all_agent_status,
    check_heartbeat_and_update,
    schedule_discovery_index_rebuild,
)

router = APIRouter(prefix="/agents", tags=["agents"])


def _is_admin_request(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return bool(user and user.get("role") == "admin")


def _verify_agent_self_service(request: Request, agent: Agent | None = None) -> bool:
    """Agent 自注册/心跳的令牌校验。

    优先校验 Agent 专属令牌（每个 Agent 独立，泄露只影响自身）；未配置专属
    令牌时回退到共享 AGENT_TOKEN。比较统一使用 secrets.compare_digest，
    fail-closed：未配置 AGENT_TOKEN 时匿名自注册/心跳一律拒绝。

    Returns:
        是否为管理员请求（决定 upsert 的权限范围）。
    """
    from app.config import settings

    if _is_admin_request(request):
        return True

    provided = request.headers.get("X-Agent-Token", "").strip()

    # 1) 该 Agent 的专属令牌
    if agent is not None and getattr(agent, "auth_token_enc", ""):
        try:
            expected_self = decrypt_api_key(agent.auth_token_enc)
        except Exception:
            expected_self = ""
        if expected_self and provided and secrets.compare_digest(provided, expected_self):
            return False

    # 2) 共享令牌（新 Agent 首次注册或管理员未配置专属令牌时）
    expected = (settings.agent_token or "").strip()
    if not expected:
        raise HTTPException(
            status_code=401,
            detail="Agent 自注册已禁用：请配置 AGENT_TOKEN，或使用管理员账号登录",
        )
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="invalid agent token")
    return False


def _to_response(
    agent: Agent,
    effective_status: str | None = None,
    include_internal: bool = True,
) -> dict:
    status_val = (effective_status or agent.status)
    # 对加密存储的密钥，用前缀显示；对旧版哈希值，用 mask_api_key
    if agent.api_key_hash and not agent.api_key_hash.startswith("sha256:"):
        import app.schemas.agent as agent_schema
        key_masked = agent_schema.mask_encrypted_key(agent.api_key_hash, agent.api_key_prefix or "")
    else:
        import app.schemas.agent as agent_schema
        key_masked = agent_schema.mask_api_key(agent.api_key_hash) if agent.api_key_hash else ""
    return {
        "id": agent.id,
        "name": agent.name,
        "type": agent.type,
        "model": agent.model or "",
        "api_format": agent.api_format or "openai_chat",
        # 内部地址仅管理员可见，普通用户只看运行状态
        "base_url": (agent.base_url or "") if include_internal else "",
        "api_key_masked": key_masked if include_internal else "",
        "capabilities": agent.capabilities or [],
        "description": agent.description or "",
        "status": status_val.value if isinstance(status_val, AgentStatus) else status_val,
        "endpoint": (agent.endpoint or "") if include_internal else "",
        "registered_at": iso_utc(agent.created_at),
        "last_heartbeat": iso_utc(agent.last_heartbeat),
    }


@router.post("", status_code=201)
async def register_agent(data: AgentCreate, request: Request, db: AsyncSession = Depends(get_db)):
    """注册新智能体。

    Agent 自动注册时可不带 api_key/model（留空），用户稍后通过 PUT 或前端填写。
    用户通过 API 注册时应提供完整的 model/api_key（用于 LLM 调用）。
    """
    # 先按名称载入已有记录，才能用它的专属令牌做校验
    existing = await db.execute(select(Agent).where(Agent.name == data.name))
    agent = existing.scalars().first()
    is_admin = _verify_agent_self_service(request, agent)

    # 匿名自注册不得写入 API Key：密钥由 Agent 本地 .env 提供，避免被劫持注入
    raw_key = data.api_key.strip() if is_admin else ""
    if not is_admin and data.api_key.strip():
        logger.warning(f"[AgentRegister] 忽略匿名自注册提交的 api_key: {data.name}")
    encrypted_key = ""
    key_prefix = ""
    if raw_key:
        encrypted_key, key_prefix = encrypt_api_key(raw_key)

    endpoint = data.endpoint.strip() if data.endpoint else ""

    caps = data.capabilities or []
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # 自注册的 Agent 每次注册轮换专属令牌，返回后仅该进程持有
    issued_token = ""
    if not is_admin:
        issued_token = secrets.token_urlsafe(32)
        token_enc, _ = encrypt_api_key(issued_token)

    if agent:
        if is_admin:
            agent.type = data.type
            if data.model:
                agent.model = data.model
            if data.api_format:
                agent.api_format = data.api_format.value
            if encrypted_key:
                agent.api_key_hash = encrypted_key
                agent.api_key_prefix = key_prefix
            if data.base_url:
                agent.base_url = data.base_url.strip()
            if endpoint:
                agent.endpoint = endpoint
        else:
            # 自注册 upsert 只允许更新运行态信息，禁止改写端点/类型/模型/密钥，
            # 否则知道 Agent 名称即可把任务流量劫持到自己的服务。
            if endpoint and endpoint != agent.endpoint:
                logger.warning(
                    f"[AgentRegister] 拒绝匿名修改 {data.name} 的 endpoint: "
                    f"{agent.endpoint} -> {endpoint}"
                )
            if data.type and data.type != agent.type:
                logger.warning(f"[AgentRegister] 拒绝匿名修改 {data.name} 的 type")
            if data.model and data.model != agent.model:
                logger.warning(f"[AgentRegister] 拒绝匿名修改 {data.name} 的 model")
        if caps:
            agent.capabilities = [c.model_dump() for c in caps]
        if data.description:
            agent.description = data.description
        if issued_token:
            agent.auth_token_enc = token_enc
        agent.status = AgentStatus.ONLINE.value
        agent.last_heartbeat = now
    else:
        agent = Agent(
            name=data.name,
            type=data.type,
            model=data.model,
            api_format=data.api_format.value,
            api_key_hash=encrypted_key,
            api_key_prefix=key_prefix,
            base_url=data.base_url.strip() if data.base_url else "",
            capabilities=[c.model_dump() for c in caps],
            description=data.description,
            endpoint=endpoint,
            status=AgentStatus.ONLINE.value,
            last_heartbeat=now,
            auth_token_enc=token_enc if issued_token else "",
        )
        db.add(agent)

    await db.commit()
    await db.refresh(agent)
    schedule_discovery_index_rebuild()

    result = _to_response(agent)
    if is_admin and raw_key:
        result["api_key"] = raw_key  # 仅管理员注册时返回明文
    if issued_token:
        # 仅本次注册返回；Agent 进程保存后用于后续心跳与 /task 校验
        result["agent_token"] = issued_token
    return result


@router.get("")
async def list_agents(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    await refresh_all_agent_status(db)
    offset = (page - 1) * page_size
    result = await db.execute(
        select(Agent).order_by(Agent.created_at.desc()).offset(offset).limit(page_size)
    )
    agents = result.scalars().all()
    include_internal = _is_admin_request(request)
    return [_to_response(a, include_internal=include_internal) for a in agents]


@router.get("/{agent_id}")
async def get_agent(agent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    effective = await check_heartbeat_and_update(db, agent)
    return _to_response(
        agent,
        effective_status=effective,
        include_internal=_is_admin_request(request),
    )


@router.put("/{agent_id}")
async def update_agent(agent_id: str, data: AgentUpdate, request: Request, db: AsyncSession = Depends(get_db)):
    """更新智能体配置。若提供 api_key 则重新哈希。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    try:
        if data.name is not None and data.name.strip():
            agent.name = data.name.strip()
        if data.type is not None and data.type.strip():
            agent.type = data.type.strip().lower()
        if data.model is not None:
            agent.model = data.model
        if data.api_format is not None:
            agent.api_format = data.api_format.value
        if data.api_key is not None and data.api_key.strip():
            encrypted_key, key_prefix = encrypt_api_key(data.api_key.strip())
            agent.api_key_hash = encrypted_key
            agent.api_key_prefix = key_prefix
        if data.description is not None:
            agent.description = data.description
        if data.endpoint is not None and data.endpoint.strip():
            agent.endpoint = data.endpoint
        if data.base_url is not None:
            agent.base_url = data.base_url.strip() if data.base_url else ""
        if data.capabilities is not None:
            agent.capabilities = [c.model_dump() for c in data.capabilities]

        await db.commit()
        await db.refresh(agent)
    except Exception as e:
        await db.rollback()
        logger.error(f"PUT {agent_id} db error: {e}")
        raise HTTPException(status_code=500, detail=f"更新失败: {e}")

    schedule_discovery_index_rebuild()

    # 手动构建纯 JSON 可序列化的响应
    try:
        resp = jsonable_encoder({
            "id": str(agent.id) if agent.id else "",
            "name": str(agent.name) if agent.name else "",
            "type": str(agent.type) if agent.type else "",
            "model": str(agent.model) if agent.model else "",
            "api_format": str(agent.api_format) if agent.api_format else "openai_chat",
            "base_url": str(agent.base_url) if getattr(agent, "base_url", None) else "",
            "api_key_masked": (
                mask_encrypted_key(str(agent.api_key_hash), agent.api_key_prefix or "")
                if agent.api_key_hash and not str(agent.api_key_hash).startswith("sha256:")
                else (mask_api_key(str(agent.api_key_hash)) if agent.api_key_hash else "")
            ),
            "capabilities": agent.capabilities or [],
            "description": str(agent.description) if agent.description else "",
            "status": str(agent.status) if agent.status else "online",
            "endpoint": str(agent.endpoint) if agent.endpoint else "",
            "registered_at": iso_utc(agent.created_at),
            "last_heartbeat": iso_utc(agent.last_heartbeat),
        })
        return resp
    except Exception as e:
        logger.error(f"PUT {agent_id} response error: {e}")
        raise HTTPException(status_code=500, detail=f"响应构建失败: {e}")


@router.post("/{agent_id}/heartbeat")
async def agent_heartbeat(agent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    _verify_agent_self_service(request, agent)
    agent.last_heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)
    status_changed = agent.status in (AgentStatus.OFFLINE.value, AgentStatus.ERROR.value)
    if status_changed:
        agent.status = AgentStatus.ONLINE.value
        agent.last_error = None
    # 心跳可携带运行期能力探测与版本：调度器据此做版本协商过滤
    try:
        body = await request.json()
        if isinstance(body, dict):
            caps = body.get("capabilities")
            if isinstance(caps, list) and caps:
                merged = [c for c in (agent.capabilities or []) if isinstance(c, dict)]
                names = {c.get("name") for c in merged if c.get("name")}
                for item in caps:
                    if isinstance(item, dict) and item.get("name") not in names:
                        merged.append(item)
                agent.capabilities = merged
            version = body.get("runtime_version") or body.get("version")
            if version:
                runtime_caps = [
                    c for c in (agent.capabilities or [])
                    if isinstance(c, dict) and not c.get("runtime_version")
                ]
                runtime_caps.append({
                    "name": "runtime",
                    "runtime_version": str(version)[:40],
                })
                agent.capabilities = runtime_caps
            # 扩缩容指令：被暂停的实例上报心跳时被告知保持 paused
            if body.get("desired_status") == "paused" and not status_changed:
                agent.status = AgentStatus.PAUSED.value
    except Exception:
        pass  # 无 body 或非法 JSON 仍视为纯心跳
    await db.commit()
    if status_changed:
        schedule_discovery_index_rebuild()
    return {"status": "ok", "agent_id": agent_id}


@router.delete("/{agent_id}")
async def delete_agent(agent_id: str, db: AsyncSession = Depends(get_db)):
    """强制删除 Agent 及其关联的子任务和消息记录。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    from app.models.task import SubTask
    from app.models.message import Message

    # 批量删除，避免消息较多时逐行 IO 导致请求超时
    await db.execute(
        delete(Message).where(
            (Message.sender_id == agent_id) | (Message.receiver_id == agent_id)
        )
    )
    # 子任务属于历史任务记录，删除 Agent 时只解绑，不销毁任务执行历史
    await db.execute(
        update(SubTask).where(SubTask.agent_id == agent_id).values(agent_id=None)
    )

    name = agent.name
    await db.delete(agent)
    await db.commit()
    schedule_discovery_index_rebuild()
    return {"deleted": agent_id, "name": name}

