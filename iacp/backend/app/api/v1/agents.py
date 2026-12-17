import asyncio
import ipaddress
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.config import settings
from app.core.observability import log_swallowed
from app.core.time_utils import iso_utc
from app.models.agent import Agent
from app.schemas.agent import (
    AgentCreate,
    AgentStatus,
    AgentUpdate,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
    mask_encrypted_key,
)
from app.services import agent_runtime_registry
from app.services.agent_runtime import runtime_manager, runtime_supported
from app.services.agent_service import (
    check_heartbeat_and_update,
    refresh_all_agent_status,
    schedule_discovery_index_rebuild,
)

router = APIRouter(prefix="/agents", tags=["agents"])


def _is_admin_request(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return bool(user and user.get("role") == "admin")


def _user_scope(request: Request) -> tuple[bool, str | None]:
    """返回 (是否管理员, 当前用户 id)。管理员可跨用户管理，普通用户只看自己。"""
    user = getattr(request.state, "user", None) or {}
    return user.get("role") == "admin", user.get("id")


def _ensure_agent_access(agent: Agent, request: Request) -> None:
    """普通用户只能访问自己的智能体；NULL 归属（内置/进程自注册）仅管理员。

    越权时统一返回 404 而不是 403，避免泄露"这个 id 确实存在"。
    """
    is_admin, uid = _user_scope(request)
    if is_admin:
        return
    if not agent.owner_id or agent.owner_id != uid:
        raise HTTPException(status_code=404, detail="Agent not found")


def _trusted_agent_names() -> set[str]:
    """读取 agents.json 中声明的内置 Agent 名称。

    这些名称由本地启动器拉起，属于已知拓扑；匿名自注册命中时自动通过，
    其他新名称一律进入 pending 待管理员审批，避免任意进程注册"新 Agent"
    后接收任务源码。
    """
    path = Path(__file__).resolve().parents[4] / "agents.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[AgentRegister] 读取 agents.json 失败，按无内置名单处理: {exc}")
        return set()
    if not isinstance(raw, list):
        return set()
    return {
        str(item.get("name") or "").strip()
        for item in raw
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    }


def _validate_agent_endpoint(endpoint: str) -> None:
    """匿名自注册端点只允许内网/回环地址。

    如果不校验，任一被攻破的 Agent 进程都可以注册一个指向自己服务的
    "新 Agent"，把后续任务源码与需求导流出去。
    """
    raw = (endpoint or "").strip()
    if not raw:
        return
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Agent 端点必须是 http(s) URL")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=400, detail="Agent 端点缺少主机名")

    from app.config import settings

    allowlist = {
        item.strip().lower()
        for item in (settings.agent_allowed_endpoint_hosts or "").split(",")
        if item.strip()
    }
    if host in allowlist:
        return
    if host in ("localhost", "::1"):
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        # link-local 必须先拦：169.254.169.254 是云元数据服务，放它等于
        # 把后端变成云主机凭证的 SSRF 代理。
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise HTTPException(status_code=400, detail="Agent 端点禁止使用链路本地/云元数据地址")
        if ip.is_loopback or ip.is_private:
            return
        raise HTTPException(status_code=400, detail="Agent 端点禁止使用公网 IP 与链路本地地址")

    # 无点号的主机名通常是容器/内网服务名（如 agent-code）；公网域名必须显式白名单
    if "." not in host:
        return
    raise HTTPException(
        status_code=400,
        detail="Agent 端点必须是内网地址；公网域名请加入 AGENT_ALLOWED_ENDPOINT_HOSTS",
    )


def _validate_llm_base_url(base_url: str) -> None:
    """模型 base_url 的 SSRF 下限校验。

    Agent 端点限制为内网，但模型 base_url 必须同时支持公网厂商和本地
    Ollama/vLLM，所以不能一刀切禁私网。这里只拦协议与云元数据地址：
    ``169.254.169.254``/IPv6 link-local 一旦被访问，等于把后端变成云主机
    凭证代理；``file://``/``gopher://`` 也不应出现在 HTTP 客户端配置里。
    """
    raw = (base_url or "").strip()
    if not raw:
        return
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="模型 base_url 必须是 http(s) URL")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=400, detail="模型 base_url 缺少主机名")
    if host in ("metadata.google.internal", "metadata"):
        raise HTTPException(status_code=400, detail="模型 base_url 禁止指向云元数据服务")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise HTTPException(status_code=400, detail="模型 base_url 禁止链路本地/未指定地址")


def _is_internal_host(host: str) -> bool:
    """IP 是否属于内网/回环/链路本地；主机名与测试客户端无法判定时放行。"""
    candidate = (host or "").strip().strip("[]").lower()
    if not candidate:
        return True
    if candidate in ("localhost", "testclient"):
        return True
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        # 容器服务名（agent-code）或反向代理主机名：公网入站请求一定能在
        # X-Real-IP 里拿到真实公网 IP，这里不误伤内网部署。
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _request_is_internal(request: Request) -> bool:
    """请求是否来自内网。

    同时检查 socket 对端与代理头：只信 X-Real-IP 会让直连后端的人伪造
    "内网来源"；只看 socket 又会让经 Ingress 进来的公网请求显示为
    ingress-nginx 的 Pod IP（内网）。两者都必须是内网地址。
    """
    if request.client is not None and not _is_internal_host(request.client.host):
        return False
    if not settings.trust_proxy_headers:
        return True
    real = (request.headers.get("x-real-ip") or "").strip()
    if real and not _is_internal_host(real):
        return False
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        # 与登录限流一致取最后一跳：最左侧是客户端自报值，可伪造
        if hops and not _is_internal_host(hops[-1]):
            return False
    return True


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

    # 1) 该 Agent 的专属令牌：已注册过的 Agent 只认自己的令牌。
    # 共享令牌只用于"首次注册"，否则任一被攻破的 Agent 都能用共享令牌
    # 顶替已知 Agent 名称（轮换其令牌、抢走后续任务）。
    if agent is not None and getattr(agent, "auth_token_enc", ""):
        try:
            expected_self = decrypt_api_key(agent.auth_token_enc)
        except Exception:
            expected_self = ""
        if expected_self and provided and secrets.compare_digest(provided, expected_self):
            return False
        raise HTTPException(status_code=401, detail="invalid agent token")

    # 2) 共享令牌（新 Agent 首次注册，或管理员未为已有 Agent 配置专属令牌时）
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
        # 最后心跳属于运行期拓扑信息，非管理员不下发（Dashboard 只用 status 计数）
        "last_heartbeat": iso_utc(agent.last_heartbeat) if include_internal else None,
        # 本人自建智能体：可托管为独立进程（全局内置智能体不受影响）
        "managed": bool(agent.owner_id),
    }


@router.post("", status_code=201)
async def register_agent(data: AgentCreate, request: Request, db: AsyncSession = Depends(get_db)):
    """注册新智能体。

    Agent 自动注册时可不带 api_key/model（留空），用户稍后通过 PUT 或前端填写。
    用户通过 API 注册时应提供完整的 model/api_key（用于 LLM 调用）。
    """
    # 先按名称载入已有记录，才能用它的专属令牌做校验。
    # 只匹配全局智能体（owner_id 为空）：每个用户都有同名的 CodeAgent-01，
    # 不限定归属就会拿到别人的记录、用别人的令牌做校验。
    existing = await db.execute(
        select(Agent).where(Agent.name == data.name, Agent.owner_id.is_(None))
    )
    agent = existing.scalars().first()
    endpoint = data.endpoint.strip() if data.endpoint else ""

    # 共享 AGENT_TOKEN 仅用于首次注册：已持有专属令牌的 Agent 只认自己的令牌。
    # 若继续允许"内置名称 + 端点未变 + 共享令牌"恢复，任何拿到共享令牌的一方
    # 都能反复轮换五个内置 Agent 的专属令牌，让真 Agent 心跳全部 401。
    is_admin = _verify_agent_self_service(request, agent)

    # 匿名自注册的门槛不止 AGENT_TOKEN：共享令牌泄露时，公网调用方也能拿它
    # 抢占尚未注册的内置 Agent 名称（随后收到任务源码）。默认只允许内网来源。
    if not is_admin and settings.agent_register_internal_only and not _request_is_internal(request):
        logger.warning(
            f"[AgentRegister] 拒绝来自非内网地址的 Agent 注册: {data.name} "
            f"client={getattr(request.client, 'host', '')}"
        )
        raise HTTPException(
            status_code=403,
            detail="Agent 注册仅允许集群内网调用（AGENT_REGISTER_INTERNAL_ONLY=false 可关闭）",
        )

    # 匿名自注册不得写入 API Key：密钥由 Agent 本地 .env 提供，避免被劫持注入
    raw_key = data.api_key.strip() if is_admin else ""
    if not is_admin and data.api_key.strip():
        logger.warning(f"[AgentRegister] 忽略匿名自注册提交的 api_key: {data.name}")
    encrypted_key = ""
    key_prefix = ""
    if raw_key:
        encrypted_key, key_prefix = encrypt_api_key(raw_key)

    # base_url 决定模型密钥发往哪个地址。匿名自注册若可填，攻击者注册一个
    # "新 Agent" 把 base_url 指向自己的服务器，管理员补上密钥后即被外发。
    # 与 api_key 一致：只有管理员能指定，自注册一律忽略。
    raw_base_url = data.base_url.strip() if is_admin and data.base_url else ""
    if not is_admin and data.base_url and data.base_url.strip():
        logger.warning(f"[AgentRegister] 忽略匿名自注册提交的 base_url: {data.name}")

    # 端点校验必须覆盖管理员路径：PUT/管理员注册同样能把任务流量和密钥
    # 导到任意地址。模型 base_url 额外走 SSRF 下限校验。
    _validate_agent_endpoint(endpoint)
    if raw_base_url:
        _validate_llm_base_url(raw_base_url)

    # 内置拓扑（agents.json）自动通过；其他新名称进入 pending 待管理员审批
    auto_approved = is_admin or data.name in _trusted_agent_names()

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
            if raw_base_url:
                agent.base_url = raw_base_url
            if endpoint:
                agent.endpoint = endpoint
        else:
            # 自注册 upsert 只允许更新运行态信息，禁止改写端点/类型/模型/密钥，
            # 否则知道 Agent 名称即可把任务流量劫持到自己的服务。
            # 例外：用户注册时会落库 4 条默认智能体占位行（endpoint 为空），
            # 真实 Agent 首次自注册必须能绑定端点；已有非空端点仍然不可改写。
            if endpoint and not agent.endpoint:
                agent.endpoint = endpoint
            elif endpoint and endpoint != agent.endpoint:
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
        # 新注册的匿名 Agent 只有内置拓扑才直接上线；其余保持 pending，
        # 避免任意进程注册后立刻接收任务。
        if auto_approved:
            agent.status = AgentStatus.ONLINE.value
        elif agent.status in (
            AgentStatus.OFFLINE.value,
            AgentStatus.ERROR.value,
            AgentStatus.BUSY.value,
        ):
            # 只有掉线/报错的实例允许在重新注册时恢复；pending 仍需管理员
            # 审批，paused 是扩缩容/管理员的软下线意图，不能被进程重启覆盖。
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
            base_url=raw_base_url,
            capabilities=[c.model_dump() for c in caps],
            description=data.description,
            endpoint=endpoint,
            status=(
                AgentStatus.ONLINE.value if auto_approved else AgentStatus.PENDING.value
            ),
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


class MyAgentCreate(BaseModel):
    """用户自建智能体：模型与密钥由本人填写。"""

    name: str = Field(..., min_length=1, max_length=100)
    type: str = "code"
    description: str = ""
    model: str = ""
    api_key: str = ""
    base_url: str = ""
    api_format: str = "openai_chat"


@router.post("/mine", status_code=201)
async def create_my_agent(
    data: MyAgentCreate, request: Request, db: AsyncSession = Depends(get_db)
):
    """在当前用户名下新增一个智能体（私有），可同时写入该智能体的模型配置。

    与 POST /agents 的区别：那条路径是 Agent 进程自注册（走 X-Agent-Token），
    这条走登录态并按 owner_id 归属，普通用户因此可以自由增删改自己的智能体。
    """
    _is_admin, uid = _user_scope(request)
    if not uid:
        raise HTTPException(status_code=401, detail="未登录")
    name = (data.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="名称不能为空")
    dup = await db.execute(
        select(Agent.id).where(Agent.owner_id == uid, Agent.name == name).limit(1)
    )
    if dup.first() is not None:
        raise HTTPException(status_code=400, detail="同名智能体已存在")

    base_url = (data.base_url or "").strip()
    if base_url:
        _validate_llm_base_url(base_url)
    api_key = (data.api_key or "").strip()
    encrypted_key, key_prefix = encrypt_api_key(api_key) if api_key else ("", "")

    agent = Agent(
        name=name,
        type=(data.type or "code").strip().lower(),
        description=data.description or "",
        capabilities=[],
        model=(data.model or "").strip(),
        api_format=data.api_format or "openai_chat",
        api_key_hash=encrypted_key,
        api_key_prefix=key_prefix,
        base_url=base_url,
        # 没有独立 Agent 进程，只有模型配置：默认离线，不参与调度器派单
        status=AgentStatus.OFFLINE.value,
        endpoint="",
        owner_id=uid,
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    schedule_discovery_index_rebuild()
    return _to_response(agent)


@router.get("")
async def list_agents(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    await refresh_all_agent_status(db)
    offset = (page - 1) * page_size
    is_admin, uid = _user_scope(request)
    stmt = (
        select(Agent).order_by(Agent.created_at.desc()).offset(offset).limit(page_size)
    )
    if not is_admin:
        # 普通用户只看自己的智能体；NULL 归属的系统内置智能体不对其可见
        if not uid:
            return []
        stmt = stmt.where(Agent.owner_id == uid)
    result = await db.execute(stmt)
    agents = result.scalars().all()
    include_internal = _is_admin_request(request)
    return [_to_response(a, include_internal=include_internal) for a in agents]


@router.get("/{agent_id}")
async def get_agent(agent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    _ensure_agent_access(agent, request)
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
    _ensure_agent_access(agent, request)

    try:
        if data.endpoint is not None and data.endpoint.strip():
            _validate_agent_endpoint(data.endpoint)
        if data.base_url is not None:
            _validate_llm_base_url(data.base_url)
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
    except HTTPException:
        # _validate_agent_endpoint / _validate_llm_base_url 抛的 400 是给用户看的
        # 真实原因，不能被下面的兜底改写成 500，否则排障时只看到"更新失败"。
        await db.rollback()
        raise
    except Exception as _exc:
        await db.rollback()
        logger.exception(f"PUT {agent_id} 更新失败")
        raise HTTPException(status_code=500, detail="更新失败，请稍后重试") from _exc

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
    except Exception as _exc:
        logger.exception(f"PUT {agent_id} 响应构建失败")
        raise HTTPException(status_code=500, detail="更新成功但响应生成失败，请刷新列表") from _exc


@router.post("/{agent_id}/heartbeat")
async def agent_heartbeat(agent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if _verify_agent_self_service(request, agent):
        # 心跳只允许 Agent 自己用专属令牌上报。浏览器/管理员令牌不能替
        # Agent 刷新存活状态，否则页面开着就能让已经死掉的实例一直显示在线，
        # 调度器会把任务派给不存在的实例。
        raise HTTPException(status_code=403, detail="heartbeat 只能由 Agent 自身上报")

    agent.last_heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)
    # runner 声明 managed=true 才参与 keepalive 判定（见响应体构造处）
    managed_heartbeat = False
    # 只有 Agent 自己的专属令牌心跳才能把 offline/error 恢复为 online；
    # pending 未审批前始终保持 pending；paused 只有管理员或托管实例的扩缩容能恢复
    # （静态拓扑实例不会被 autoscaler 暂停，见 services/autoscaler.py::_is_managed）。
    status_changed = False
    if agent.status in (AgentStatus.OFFLINE.value, AgentStatus.ERROR.value):
        agent.status = AgentStatus.ONLINE.value
        agent.last_error = None
        status_changed = True
    # 心跳可携带运行期能力探测与版本：调度器据此做版本协商过滤
    try:
        body = await request.json()
        if isinstance(body, dict):
            managed_heartbeat = bool(body.get("managed"))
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
    except Exception as exc:
        log_swallowed(__name__, "agent_heartbeat", exc, level="warning")
    await db.commit()
    if status_changed:
        schedule_discovery_index_rebuild()
    # 托管进程的 keepalive 判定：只有 runner 显式声明 managed=true 的心跳
    # 才参与（launch_agents.py 独立启动的 Agent 无注册表条目，不受影响）。
    # 注册表查询未知（Redis 故障）时 fail-open，不能把"判不了"当"失主"。
    keepalive = True
    if managed_heartbeat:
        entry_known = await agent_runtime_registry.has_entry(agent_id)
        if entry_known is False:
            keepalive = False
    return {
        "status": "ok",
        "agent_id": agent_id,
        **({"keepalive": keepalive} if managed_heartbeat else {}),
    }


async def _load_agent_for_runtime(
    agent_id: str, request: Request, db: AsyncSession
) -> Agent:
    """加载智能体并做归属校验；越权与不存在都返回 404。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    _ensure_agent_access(agent, request)
    return agent


async def _ensure_runtime_quota(db: AsyncSession, agent: Agent) -> None:
    """托管进程数量闸门：全局与单用户两层，超限直接 429。

    不做限制时，普通用户可以把「我的智能体」无限建、无限 start；每个实例
    都是独立的 Python + uvicorn 进程（含 sentence-transformers 之类的模型），
    四五台就能把开发机内存吃满。
    """
    # 多 worker 部署下配额按"全集群"统计：本 worker 的句柄 + 注册表里
    # 其它 worker 持有的条目，否则每个 worker 都只看见自己那一份。
    running = set(runtime_manager.running_ids()) | await agent_runtime_registry.running_ids()

    global_cap = max(1, int(settings.managed_agent_max_processes))
    if len(running) >= global_cap:
        raise HTTPException(
            status_code=429,
            detail=(
                f"托管服务已达全局上限（{global_cap} 个进程），"
                "请先停止其它智能体再启动"
            ),
        )

    if not agent.owner_id:
        # 无归属的内置智能体由本地启动器拉起，不占用用户的托管名额
        return

    owned = await db.execute(select(Agent.id).where(Agent.owner_id == agent.owner_id))
    owned_ids = {row[0] for row in owned.all()}
    per_user_cap = max(1, int(settings.managed_agent_max_per_user))
    if len(running & owned_ids) >= per_user_cap:
        raise HTTPException(
            status_code=429,
            detail=f"你已运行 {per_user_cap} 个托管智能体，请先停止其中一个",
        )


@router.get("/{agent_id}/runtime")
async def get_agent_runtime(
    agent_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """查询本人智能体托管进程的运行状态（跨 worker）。

    本 worker 持有句柄时返回本地实况（含 exit_code）；句柄不在本进程时查
    Redis 注册表——属主 worker 的条目还在即"运行中（remote）"，条目消失
    则如实报告未运行。
    """
    agent = await _load_agent_for_runtime(agent_id, request, db)
    supported, reason = runtime_supported()
    if not supported:
        return {"running": False, "supported": False, "reason": reason}
    info = runtime_manager.info(agent.id)
    if info.get("running") or info.get("pid") is not None:
        # 本进程持有记录（无论是否已退出）：本进程的观测是权威的
        return {**info, "supported": True}
    entry = await agent_runtime_registry.get_entry(agent.id)
    if entry:
        return {
            "running": entry.get("state") == "running",
            "starting": entry.get("state") == "starting",
            "remote": True,
            "pid": entry.get("pid"),
            "endpoint": entry.get("endpoint"),
            "started_at": entry.get("started_at"),
            "worker": entry.get("worker"),
            "supported": True,
        }
    return {"running": False, "supported": True}


@router.post("/{agent_id}/runtime/start")
async def start_agent_runtime(
    agent_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """用该智能体的模型配置拉起独立 Agent 进程，并记录端点供调度器派单。"""
    agent = await _load_agent_for_runtime(agent_id, request, db)
    supported, reason = runtime_supported()
    if not supported:
        raise HTTPException(status_code=409, detail=reason)

    model = (agent.model or "").strip()
    if not model:
        raise HTTPException(
            status_code=400, detail="启动托管服务前请先配置模型（model）"
        )

    api_key = ""
    if agent.api_key_hash and not agent.api_key_hash.startswith("sha256:"):
        try:
            api_key = decrypt_api_key(agent.api_key_hash)
        except Exception:  # noqa: BLE001 - 解密失败按未配置处理
            api_key = ""
    base_url = (agent.base_url or "").strip()
    if not api_key and not base_url:
        raise HTTPException(
            status_code=400,
            detail="启动托管服务前请先配置 API Key（本地模型可只填 base_url）",
        )

    # 进程上限：每个托管实例是一整套 Python + uvicorn，无上限时单个账号
    # 连点几次就能把宿主机内存吃干净。先按全局与按用户两道闸门拦。
    await _ensure_runtime_quota(db, agent)

    # 跨 worker 双启防护：进程内 _pending 只覆盖本进程，两个 worker 并发
    # start 必须靠 Redis SET NX 预留挡住。预留失败 = 已被其它 worker 占用。
    if not await agent_runtime_registry.reserve(agent.id):
        entry = await agent_runtime_registry.get_entry(agent.id)
        detail = "该智能体服务已在其它 worker 上运行或正在启动"
        if entry:
            detail += f"（worker pid={entry.get('worker')}，state={entry.get('state')}）"
        raise HTTPException(status_code=409, detail=detail)

    plan = None
    # 上一次落库的令牌：启动失败要原样还回去，不能把正在跑的另一份令牌清掉。
    previous_token_enc = agent.auth_token_enc or ""
    token_committed = False
    try:
        plan = runtime_manager.allocate(agent.id)
        # 顺序关键：先落库运行期令牌，再拉起子进程。
        # 子进程起来的第一件事就是打 /heartbeat，而心跳鉴权只认库里的专属
        # 令牌（见 _verify_agent_self_service）。若反过来写——先 launch、后
        # commit——首轮心跳会撞上空令牌（首次启动）或上一轮的旧令牌（重启），
        # 401 → 子进程按"令牌失效"的语义自行退出，接口却回报"启动成功"，
        # endpoint 落库后指向一个已经死掉的进程。
        token_enc, _token_prefix = encrypt_api_key(plan.token)
        agent.auth_token_enc = token_enc
        token_committed = True
        await db.commit()
        # Popen + 启动自检是阻塞调用，放线程池避免卡住事件循环
        await asyncio.to_thread(
            runtime_manager.launch,
            agent.id,
            plan,
            name=agent.name,
            agent_type=agent.type,
            model=model,
            api_format=agent.api_format or "openai_chat",
            api_key=api_key,
            base_url=base_url,
        )
    except RuntimeError as exc:
        await _rollback_runtime_start(db, agent, previous_token_enc, token_committed)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BaseException:
        # 启动失败必须释放跨 worker 预留，否则 TTL 期间这个 Agent 谁都启不了
        await _rollback_runtime_start(db, agent, previous_token_enc, token_committed)
        raise

    # 注册到 Redis 注册表：其它 worker 的状态查询、停止路由与配额统计都
    # 依赖这条目；条目由 lifespan 循环按本地句柄存活情况续期。
    info = runtime_manager.info(agent.id)
    await agent_runtime_registry.register(
        agent.id,
        {
            "pid": info.get("pid"),
            "endpoint": info.get("endpoint"),
            "port": plan.port if plan else None,
            "started_at": info.get("started_at"),
        },
    )

    # 运行期令牌已在 launch 之前落库（见上），此处不再重复写入：
    # 重新 encrypt 一次会生成新密文，与子进程手里的令牌不一定等价（Fernet
    # 每次加密都带随机 IV，解密后才相等），白白多一次写库与一次 401 风险。
    # 这里只补端点；进程心跳成功后会由 heartbeat 把 offline 恢复为 online。
    # 端口冲突时 launch 内部会换端口重试，所以实际端点以 manager 为准。
    info = runtime_manager.info(agent.id)
    agent.endpoint = info.get("endpoint") or plan.endpoint
    await db.commit()
    return {"managed": True, "runtime": info}


async def _rollback_runtime_start(
    db: AsyncSession, agent: Agent, previous_token_enc: str, token_committed: bool
) -> None:
    """启动失败时回收预留与令牌，避免留下"有钥匙没进程"的中间态。

    只有确实写过令牌才回滚：``allocate`` 在"进程已在运行"时也会抛错，那种
    情况下库里的令牌属于正在服务的那个进程，清掉等于把活着的进程踢下线。
    """
    if token_committed:
        agent.auth_token_enc = previous_token_enc
        try:
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - 回滚失败不能盖住原始异常
            logger.warning(f"[ManagedAgent] 启动失败后回滚令牌失败: {exc}")
    await agent_runtime_registry.delete_entry(agent.id)


async def _stop_managed_process(
    agent: Agent, db: AsyncSession
) -> dict:
    """停掉托管进程并清理端点/令牌；句柄在其它 worker 时经 Redis 路由。

    返回 {"stopped": bool, ...}。跨 worker 停止依赖属主 ACK：超时未确认
    直接 503，绝不只清 DB 端点假装停掉——那样调度器还会向活着的进程派单。
    """
    # terminate/wait 最多阻塞数秒，必须离开事件循环
    stopped = await asyncio.to_thread(runtime_manager.stop, agent.id)
    if stopped:
        await agent_runtime_registry.delete_entry(agent.id)
        agent.endpoint = ""
        # 运行期令牌随进程一起作废：留在库里等于给一个不存在的进程留了钥匙
        if agent.owner_id:
            agent.auth_token_enc = ""
        await db.commit()
        return {"stopped": True}

    entry = await agent_runtime_registry.get_entry(agent.id)
    if entry is None:
        # 不在本进程、也不在注册表：本来就是停止态（与旧语义一致）
        return {"stopped": False}

    ack = await agent_runtime_registry.request_remote_stop(agent.id, entry)
    if not ack or not ack.get("ok"):
        raise HTTPException(
            status_code=503,
            detail=(
                "停止指令已下发但属主 worker 未确认（可能正在退出或已崩溃），"
                "请稍后重试；注册表条目过期后可重新启动"
            ),
        )
    # 属主已回收进程；DB 端点与运行期令牌由本次请求方负责清理
    agent.endpoint = ""
    if agent.owner_id:
        agent.auth_token_enc = ""
    await db.commit()
    return {"stopped": True, "remote": True, "worker": entry.get("worker")}


@router.post("/{agent_id}/runtime/stop")
async def stop_agent_runtime(
    agent_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """停止托管进程并清空端点，避免调度器继续向已退出实例派单（跨 worker）。"""
    agent = await _load_agent_for_runtime(agent_id, request, db)
    supported, reason = runtime_supported()
    if not supported:
        raise HTTPException(status_code=409, detail=reason)
    return await _stop_managed_process(agent, db)


@router.post("/{agent_id}/approve")
async def approve_agent(agent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """管理员审批待上线的自注册 Agent（pending → online）。"""
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="仅管理员可审批 Agent")
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.endpoint:
        raise HTTPException(status_code=400, detail="Agent 尚未上报端点，无法审批")
    agent.status = AgentStatus.ONLINE.value
    agent.last_error = None
    await db.commit()
    await db.refresh(agent)
    schedule_discovery_index_rebuild()
    return _to_response(agent)


@router.delete("/{agent_id}")
async def delete_agent(
    agent_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """强制删除 Agent 及其关联的子任务和消息记录。"""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    # 用户只能删自己的智能体；全局智能体只有管理员能删
    _ensure_agent_access(agent, request)

    from app.models.message import Message
    from app.models.task import SubTask

    # 有正在执行的节点时拒绝删除：执行引擎还持有旧对象在调用该端点，
    # 直接删掉会让任务只能等超时失败，且审计链出现空引用。
    busy = await db.execute(
        select(SubTask.id).where(
            SubTask.agent_id == agent_id,
            SubTask.status.in_(("running", "healing", "verifying")),
        ).limit(1)
    )
    if busy.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=409,
            detail="Agent 正在执行任务，请先取消任务或等待其完成后再删除",
        )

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
    # 群成员记录外键指向 agents：不先清掉会让删除 Agent 直接触发外键约束失败。
    # 群聊消息与群公约保留，历史协商记录里仍能看到它发过言。
    from app.models.group import GroupMember

    await db.execute(delete(GroupMember).where(GroupMember.agent_id == agent_id))

    name = agent.name
    # 删除前回收托管进程，避免留下无主的 Agent 子进程继续占端口与心跳。
    # 跨 worker：句柄在其它 worker 时经 Redis 路由并等待 ACK，未确认则
    # 中止删除——删了 DB 行却停不掉进程，比删不掉更糟。
    await _stop_managed_process(agent, db)
    await db.delete(agent)
    await db.commit()
    schedule_discovery_index_rebuild()
    return {"deleted": agent_id, "name": name}
