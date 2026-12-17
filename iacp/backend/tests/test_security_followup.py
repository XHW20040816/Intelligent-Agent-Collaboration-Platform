# -*- coding: utf-8 -*-
"""第二轮上线前安全清单修复的回归测试。

全部为静态契约检查，不依赖 Docker、真实集群或外部网络；防止后续改动把
修复悄悄回退。
"""
from __future__ import annotations

from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
REPO = Path(__file__).resolve().parents[2]   # iacp/
PROJECT = Path(__file__).resolve().parents[3]  # 仓库根（含 .github/）


def _src(rel: str) -> str:
    """读取 app 下源码；模块被拆成同名包时按文件名顺序拼接，便于整段断言。"""
    target = APP / rel
    if target.is_dir():
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted(target.rglob("*.py")))
    return target.read_text(encoding="utf-8")


def _repo(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


# ── P0：TLS 落地 ────────────────────────────────────────────────────

def test_prod_nginx_tls_is_real_not_template():
    compose = _repo("deploy/aliyun/docker-compose.prod.yml")
    assert "default.prod.conf" in compose, "生产 compose 未挂载 HTTPS 配置"
    assert '"443:8443"' in compose

    conf = _repo("deploy/nginx/default.prod.conf")
    assert "listen 8443 ssl;" in conf
    assert "return 301 https://$host$request_uri;" in conf
    assert "ssl_certificate     /etc/nginx/certs/fullchain.pem;" in conf
    # 关键：不能仍是注释模板
    assert "# server {" not in conf
    assert "#     listen 8443 ssl;" not in conf


def test_production_rejects_insecure_cookie():
    src = _src("config.py")
    assert "if is_production() and not settings.cookie_secure:" in src
    assert "生产环境必须设置 COOKIE_SECURE=true" in src


# ── 中危 2：超长密码 500 ────────────────────────────────────────────

def test_login_password_has_utf8_byte_guard():
    schema = _src("schemas/auth.py")
    assert "def _check_password_bytes" in schema
    assert "password: str = Field(..., min_length=1, max_length=72)" in schema
    assert "def validate_password_bytes" in schema
    assert "current_password: str = Field(..., min_length=1, max_length=72)" in schema

    service = _src("services/auth_service.py")
    assert "if len(raw) > 72:" in service
    assert "return False" in service
    assert "except ValueError:" in service, "bcrypt 抛错仍需兜底"


# ── 中危 3：共享令牌不能轮换内置 Agent ─────────────────────────────

def test_shared_agent_token_cannot_rotate_builtin_agent():
    src = _src("api/v1/agents.py")
    assert "_shared_token_matches" not in src, "共享令牌恢复分支必须移除"
    assert "is_admin = _verify_agent_self_service(request, agent)" in src
    assert "用共享令牌恢复专属令牌" not in src
    # 自注册仍会轮换令牌，但只能由专属令牌持有者触发
    assert "issued_token = secrets.token_urlsafe(32)" in src


# ── 中危 4：连接池预算 ─────────────────────────────────────────────

def test_prod_connection_pool_budget_documented_and_set():
    compose = _repo("deploy/aliyun/docker-compose.prod.yml")
    assert "DB_POOL_SIZE: ${DB_POOL_SIZE:-4}" in compose
    assert "DB_MAX_OVERFLOW: ${DB_MAX_OVERFLOW:-4}" in compose
    assert compose.count("DB_POOL_SIZE:") >= 2, "backend 与 Worker 都要设置"
    env = _repo("deploy/aliyun/.env.production.example")
    assert "DB_POOL_SIZE=4" in env
    assert "80" in env  # 预算说明：4×8 + 6×8


# ── 中危 5：alembic 漂移 ───────────────────────────────────────────

def test_alembic_schema_alignment_migrations_exist():
    versions = REPO / "backend" / "migrations" / "versions"
    names = {p.name for p in versions.glob("*.py")}
    assert any("refresh_rotation_grace" in n for n in names)
    assert any("align_schema_with_models" in n for n in names)
    agent = _src("models/agent.py")
    assert 'server_default=""' in agent, "base_url 的 server_default 需与迁移一致"
    intent = _src("models/intent.py")
    assert "ForeignKey" not in intent, "intents 模型不应声明历史外键"


# ── 中危 6：知识整理配额 ───────────────────────────────────────────

def test_knowledge_organize_has_quota():
    src = _src("api/v1/knowledge.py")
    assert "check_submit_quota" in src
    assert 'check_submit_quota(user["id"], "organize")' in src
    limits = _src("core/submit_limits.py")
    assert '"organize": settings.submit_organize_limit' in limits
    assert '"organize": "知识整理"' in limits
    assert "submit_organize_limit" in _src("config.py")


# ── 中危 7：refresh 重放检测 ───────────────────────────────────────

def test_refresh_rotation_detects_reuse():
    service = _src("services/auth_service.py")
    assert "rotated_at" in service
    assert "检测到 refresh token 重放" in service
    model = _src("models/refresh_token.py")
    assert "rotated_at = Column(DateTime, nullable=True)" in model
    # 重放时撤销该用户全部活跃 refresh token，同时覆盖旧 token 本身
    assert "RefreshToken.user_id == user.id" in service
    assert "RefreshToken.revoked.is_(False)" in service
    assert ".values(revoked=True, rotated_at=None)" in service
    # 兼容旧部署保留配置键，但不再有宽限分支
    assert "refresh_rotation_grace_seconds" in _src("config.py")
    assert '"refresh_token": ""' not in service


# ── 中危 8：测试库隔离 ─────────────────────────────────────────────

def test_tests_require_isolated_database():
    conftest = (REPO / "backend" / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "def _require_isolated_test_env" in conftest
    assert "pytest.fail(" in conftest
    assert "ALLOW_NON_ISOLATED_TESTS" in conftest
    ci = (PROJECT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "TEST_DATABASE_URL:" in ci


# ── 低危加固 ───────────────────────────────────────────────────────

def test_audit_chain_seal_is_locked():
    src = _src("core/audit.py")
    assert '"audit:chain:seal"' in src
    assert "acquire_lock(" in src and "release_lock(" in src
    # finally 必须释放锁，否则异常路径会残留 15s 锁
    assert "finally:" in src
    assert src.index("finally:") > src.index("acquire_lock(")


def test_captcha_local_store_is_pruned():
    src = _src("core/captcha.py")
    assert "def _prune_local" in src
    assert "_LOCAL_MAX_ENTRIES" in src
    # create_captcha 的 Redis 降级分支必须在写入 _local 前调用清理
    assert "_prune_local()" in src.split("async def create_captcha")[1].split("async def verify_captcha")[0]


def test_chunk_upload_streams_body():
    src = _src("api/v1/uploads.py")
    assert "async for piece in request.stream():" in src
    assert "body = await request.body()" not in src
    assert "received_bytes > limit" in src


def test_multi_file_upload_rejects_protected_dirs():
    projects = _src("api/v1/projects.py")
    assert "_check_archive_member(f.filename)" in projects
    assert '"node_modules"' in projects


def test_typecheck_never_executes_project_local_tsc():
    sandbox = _src("core/sandbox")
    assert 'shutil.which("tsc")' in sandbox
    # 只允许全局 tsc，不能再拼 node_modules/.bin 或 node_modules/typescript
    assert 'node_modules" / "typescript' not in sandbox
    assert 'node_modules" / ".bin' not in sandbox


def test_origin_guard_no_host_trust_in_production():
    src = _src("core/origin_guard.py")
    assert "is_production" in src
    assert "if host and not is_production():" in src


def test_websocket_rechecks_user_periodically():
    src = _src("api/v1/websocket.py")
    assert "_WS_PING_INTERVAL = 10.0" in src
    assert "_AUTH_CACHE_TTL = 10.0" in src
    assert "current = await _ws_user(token)" in src


def test_redis_degraded_mode_is_opt_in():
    config = _src("config.py")
    assert "limits_fail_open_on_redis_error: bool = False" in config
    redis = _src("core/redis_client.py")
    assert "DEGRADED MODE" in redis
    assert "not settings.limits_fail_open_on_redis_error" in redis
