from sqlalchemy import JSON, Column, DateTime, String

from app.models.base import Base, TimestampMixin


class Agent(Base, TimestampMixin):
    __tablename__ = "agents"
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)
    model = Column(String, nullable=False, default="")
    api_format = Column(String, nullable=False, default="openai_chat")
    api_key_hash = Column(String, nullable=False, default="")        # 加密存储的 API 密钥
    api_key_prefix = Column(String, nullable=False, default="")       # API 密钥末4位（用于前端显示）
    # server_default 与迁移 5c7d9e1f2a3b 保持一致，否则 alembic check 报差异
    base_url = Column(String, nullable=False, default="", server_default="")  # LLM API 端点
    capabilities = Column(JSON, default=[])
    description = Column(String)
    status = Column(String, default="online")
    endpoint = Column(String, nullable=False)
    last_heartbeat = Column(DateTime)
    # 最近一次子任务结束（成功/失败）的时间。自动缩容用它判断"真空闲"：
    # 心跳只能说明进程活着，正常 Agent 会持续续心跳，不能作为空闲判据。
    last_task_finished_at = Column(DateTime, nullable=True)
    last_error = Column(String, nullable=True)
    # 每个 Agent 的专属令牌（加密存储），空字符串表示沿用共享 AGENT_TOKEN
    auth_token_enc = Column(String, nullable=False, default="")
    # 归属用户：新用户注册时拷贝 4 个默认智能体，模型与密钥由本人配置。
    # NULL 表示系统内置/进程自注册的全局智能体，仅管理员可见可改。
    owner_id = Column(String, nullable=True, index=True)
