from pydantic_settings import BaseSettings
from loguru import logger
import os
import sys


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/iacp"
    redis_url: str = "redis://localhost:6379/0"

    # ── 安全 ────────────────────────────────────────────────────────
    encryption_key: str = ""
    api_token: str = ""

    # ── CORS ────────────────────────────────────────────────────────
    cors_origins: str = "http://localhost:5173"

    # ── Agent 配置 ──────────────────────────────────────────────────
    agent_heartbeat_interval: int = 30
    agent_offline_timeout: int = 90
    execution_timeout: int = 300
    task_timeout: int = 3600
    max_retries: int = 3
    # Agent 注册/心跳共享令牌（为空则拒绝匿名自注册）
    agent_token: str = ""
    # 编排器调用 Agent /task 的任务令牌（为空则回退 agent_token）
    agent_task_token: str = ""

    # ── 首次管理员引导 ──────────────────────────────────────────────
    # 非空时，首个管理员注册必须携带 X-Bootstrap-Token，防止公网部署被抢占
    bootstrap_admin_token: str = ""

    # ── JWT 认证 ──────────────────────────────────────────────────────
    jwt_secret_key: str = "change-me-to-a-random-secret"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7

    model_config = {"env_file": ".env"}


settings = Settings()

DEFAULT_JWT_SECRET = "change-me-to-a-random-secret"


def _ensure_jwt_secret() -> None:
    """避免使用公开的默认 JWT 密钥。

    未配置 JWT_SECRET_KEY 时，生成一次随机密钥并持久化到 backend/.jwt_secret，
    保证重启后 token 仍然有效；该文件已被 .gitignore 排除。
    """
    if settings.jwt_secret_key and settings.jwt_secret_key != DEFAULT_JWT_SECRET:
        return

    import secrets as _secrets

    secret_path = os.path.join(os.path.dirname(__file__), "..", ".jwt_secret")
    for _ in range(2):
        try:
            with open(secret_path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                settings.jwt_secret_key = existing
                return
        except FileNotFoundError:
            pass
        try:
            fd = os.open(secret_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(_secrets.token_urlsafe(48))
            print("[config] 未配置 JWT_SECRET_KEY，已生成 backend/.jwt_secret")
        except FileExistsError:
            continue
        except OSError as e:
            logger.warning(f"[config] 无法写入 .jwt_secret，将使用进程内随机密钥: {e}")
            settings.jwt_secret_key = _secrets.token_urlsafe(48)
            return

    # 理论上不可达；兜底避免继续使用默认值
    settings.jwt_secret_key = _secrets.token_urlsafe(48)


# ─── 日志轮转配置 ────────────────────────────────────────────────────

LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger.remove()
logger.add(
    sys.stderr,
    format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan> - <level>{message}</level>",
    level="DEBUG",
    colorize=True,
)
logger.add(
    os.path.join(LOG_DIR, "iacp_{time:YYYY-MM-DD}.log"),
    rotation="10 MB",
    retention="7 days",
    compression="zip",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}",
    level="INFO",
)

_ensure_jwt_secret()
