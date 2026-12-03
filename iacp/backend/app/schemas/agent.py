import hashlib
import secrets
import base64
import os
from pydantic import BaseModel, Field, field_validator, field_serializer
from enum import Enum
from datetime import datetime
from typing import Optional


class AgentStatus(str, Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    BUSY = "busy"
    ERROR = "error"
    # 扩缩容软下线：心跳保持、调度器跳过，扩容时恢复 online
    PAUSED = "paused"


class ApiFormat(str, Enum):
    OPENAI_CHAT = "openai_chat"
    ANTHROPIC_MESSAGES = "anthropic_messages"


def _get_cipher():
    """获取 Fernet 加密器。密钥通过 .env / 环境变量中的 ENCRYPTION_KEY 配置。

    pydantic-settings 会把 .env 读入 settings，但不会写入 os.environ，
    因此这里必须从 settings 读取，而不是 os.environ。

    Raises:
        RuntimeError: ENCRYPTION_KEY 未配置或无效
    """
    from cryptography.fernet import Fernet
    from app.config import settings

    key = (settings.encryption_key or "").strip()
    if not key:
        raise RuntimeError(
            "ENCRYPTION_KEY 未配置。请在 .env 中设置:\n"
            "ENCRYPTION_KEY=<随机密钥>\n"
            "生成方式: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    # 兼容历史短密钥：非 44 字符的 Fernet key 通过 sha256 派生
    if len(key) < 44:
        key = base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()).decode()
    try:
        return Fernet(key.encode())
    except Exception:
        raise RuntimeError(
            f"ENCRYPTION_KEY 格式无效，请使用有效的 Fernet 密钥。"
            f"\n生成方式: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )


def encrypt_api_key(key: str) -> tuple[str, str]:
    """对称加密 API 密钥，返回 (加密后的密钥, 前缀4位用于显示)。"""
    cipher = _get_cipher()
    encrypted = cipher.encrypt(key.encode()).decode()
    prefix = key[-4:] if len(key) >= 4 else key
    return encrypted, prefix


def decrypt_api_key(encrypted: str) -> str:
    """解密 API 密钥。"""
    cipher = _get_cipher()
    return cipher.decrypt(encrypted.encode()).decode()


def hash_api_key(key: str) -> str:
    """SHA-256 哈希 API 密钥（保留兼容，新代码应使用 encrypt_api_key）。"""
    salt = secrets.token_hex(8)
    digest = hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()
    return f"sha256:{salt}:{digest}"


def mask_api_key(key: str) -> str:
    """遮蔽 API 密钥，只显示前后各 4 位。"""
    if len(key) <= 8:
        return key[:2] + "****" + key[-2:]
    return key[:4] + "****" + key[-4:]


def mask_encrypted_key(encrypted: str, prefix: str = "") -> str:
    """对加密存储的密钥生成可显示形式。"""
    if prefix:
        return "****" + prefix
    return "已加密"


class AgentCapability(BaseModel):
    name: str
    description: str
    language: Optional[str] = None
    framework: Optional[str] = None
    tags: list[str] = []
    input_schema: dict = {}
    output_schema: dict = {}


class AgentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="智能体名称")
    type: str = Field(..., min_length=1, max_length=50, description="智能体类型（手动输入）")
    model: str = Field(default="", max_length=200, description="LLM 模型（用户通过 API 设置时填写）")
    api_format: ApiFormat = Field(default=ApiFormat.OPENAI_CHAT, description="API 格式")
    api_key: str = Field(default="", max_length=500, description="API 密钥（用户通过 API 注册时填写，Agent 自动注册时留空）")
    base_url: str = Field(default="", max_length=500, description="LLM API 端点 URL（留空则自动推断，如 Groq/OpenRouter 等需显式填写）")
    description: str = Field(default="", max_length=500)
    capabilities: list[AgentCapability] = Field(default_factory=list)
    endpoint: str = Field(default="", description="Agent 服务端点")

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("智能体名称不能为空")
        return v.strip()

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("智能体类型不能为空")
        return v.strip().lower()


class AgentUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=100)
    type: Optional[str] = Field(default=None, max_length=50)
    model: Optional[str] = Field(default=None, max_length=200)
    api_format: Optional[ApiFormat] = None
    api_key: Optional[str] = Field(default=None, max_length=500)
    base_url: Optional[str] = Field(default=None, max_length=500)
    description: Optional[str] = Field(default=None, max_length=500)
    capabilities: Optional[list[AgentCapability]] = None
    endpoint: Optional[str] = None


class AgentResponse(BaseModel):
    id: str
    name: str
    type: str
    model: str
    api_format: str
    api_key_masked: str = ""
    capabilities: list[AgentCapability]
    description: str
    status: AgentStatus
    endpoint: str
    registered_at: datetime
    last_heartbeat: Optional[datetime] = None

    model_config = {"from_attributes": True}

    # 库里是 naive UTC，直接序列化会让前端按本地时间解析（差 8 小时）
    @field_serializer("registered_at", "last_heartbeat")
    def _serialize_utc(self, value: Optional[datetime]):
        from app.core.time_utils import iso_utc

        return iso_utc(value)


class AgentCreateResponse(AgentResponse):
    """注册成功后返回，含明文 API 密钥（仅此一次）。"""
    api_key: str = ""
