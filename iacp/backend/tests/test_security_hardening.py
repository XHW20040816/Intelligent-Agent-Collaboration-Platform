# -*- coding: utf-8 -*-
"""上线前安全加固的回归测试。

逐条锁住外部安全清单里成立的问题所对应的修复，防止后续改动悄悄回退。
全部是静态契约/纯函数级检查，不依赖 Docker 或真实集群。
"""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"


def _src(rel: str) -> str:
    """读取 app 下源码；模块被拆成同名包时按文件名顺序拼接，便于整段断言。"""
    target = APP / rel
    if target.is_dir():
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted(target.rglob("*.py")))
    return target.read_text(encoding="utf-8")


# ── P0：文件写入 + 验证的 RCE 链 ────────────────────────────────────

def test_project_write_blocks_protected_dirs():
    """写入接口必须拒绝 node_modules 等保留目录（tsc 木马入口）。"""
    src = _src("api/v1/projects.py")
    assert "PROTECTED_PROJECT_DIRS" in src
    assert "node_modules" in src
    assert "_check_writable_path(file_path)" in src, "写入接口未调用保留目录校验"
    # 压缩包解压也必须拦，否则上传 zip 可绕过写入接口
    assert "for part in parts:" in src
    assert "_check_archive_member" in src


def test_agent_generated_files_block_protected_dirs():
    """Agent 生成文件的写盘路径同样不能写 node_modules。"""
    src = _src("core/project_files.py")
    assert "_PROTECTED_DIRS" in src
    assert "node_modules" in src
    assert "part.lower() in _PROTECTED_DIRS" in src


def test_typecheck_and_js_check_are_resource_limited():
    """tsc / node --check 执行用户可写目录脚本，必须限资源。"""
    src = _src("core/sandbox")
    # 定位 typecheck 的 _run_cmd 调用含 limited=True
    assert "limited=True" in src
    assert src.count("limited=True") >= 2, "tsc 与 node --check 都要限资源"


# ── P1-2：沙箱默认 fail-closed ─────────────────────────────────────

def test_sandbox_defaults_to_fail_closed():
    src = _src("config.py")
    assert 'sandbox_docker_isolation: str = "on"' in src


def test_container_run_hardened():
    """容器执行必须只读根、删 capabilities、禁提权、非 root。"""
    src = _src("core/container.py")
    for flag in ("--read-only", "--cap-drop", "ALL", "no-new-privileges", "--user"):
        assert flag in src, f"docker run 缺少加固参数 {flag}"
    # 构建阶段禁止执行 setup.py / postinstall
    assert "--only-binary=:all:" in src, "pip 构建阶段仍可执行 setup.py"
    assert "--ignore-scripts" in src, "npm 构建阶段仍可执行 postinstall"


# ── P1-3：Agent 端点 SSRF / base_url 外发 ───────────────────────────

def test_agent_endpoint_rejects_link_local():
    """169.254.169.254 不能被当成内网地址放行（云元数据 SSRF）。"""
    src = _src("api/v1/agents.py")
    endpoint_src = (
        src.split("def _validate_agent_endpoint")[1].split("def _validate_llm_base_url")[0]
    )
    assert "if ip.is_loopback or ip.is_private:" in endpoint_src
    # 模型 base_url 入口还要额外拦截链路本地/未指定/组播地址
    base_url_src = (
        src.split("def _validate_llm_base_url")[1].split("def _verify_agent_self_service")[0]
    )
    assert "is_link_local" in base_url_src


def test_anonymous_registration_ignores_base_url():
    """base_url 决定密钥发往何处，匿名自注册不得写入。"""
    src = _src("api/v1/agents.py")
    assert "raw_base_url = data.base_url.strip() if is_admin" in src
    assert "忽略匿名自注册提交的 base_url" in src
    assert "base_url=raw_base_url" in src


def test_agent_response_body_is_capped():
    src = _src("core/execution_engine")
    assert "_MAX_AGENT_RESPONSE_BYTES" in src
    assert "await agent_stream._read_response_json(resp)" in src
    assert "resp.json()" not in src


# ── P1-4：配额 / WS 连接数 ─────────────────────────────────────────

def test_upload_paths_have_quota():
    projects = _src("api/v1/projects.py")
    uploads = _src("api/v1/uploads.py")
    assert 'check_submit_quota(user["id"], "upload")' in projects
    assert 'check_submit_quota(user["id"], "upload")' in uploads


def test_websocket_has_connection_limit():
    src = _src("api/v1/websocket.py")
    assert "ws_max_connections_per_user" in _src("config.py")
    assert "_acquire_ws_slot" in src
    assert "_release_ws_slot" in src
    # accept 前必须占用名额，finally 必须释放
    assert "ws_slot = await _acquire_ws_slot" in src
    assert "await _release_ws_slot" in src


def test_multipart_complete_uses_distributed_lock():
    src = _src("api/v1/uploads.py")
    assert "upload:complete:" in src
    assert "acquire_lock" in src and "release_lock" in src
    assert "finally:" in src  # 保证异常路径也放锁


# ── P1-5：登录锁定按 IP 维度 + 时序恒定 ────────────────────────────

def test_login_lock_key_includes_client_id():
    src = _src("services/auth_service.py")
    assert 'return f"login:{username}:{client_id' in src
    assert "_check_login_rate_limit(username, client_id)" in src
    assert "_clear_login_failures(username, client_id)" in src
    # 验证码判定用独立的账号全局计数，不参与锁定
    assert 'login_account:{username}' in src


def test_login_uses_constant_time_dummy_hash():
    src = _src("services/auth_service.py")
    assert "_DUMMY_PASSWORD_HASH" in src
    assert src.count("_DUMMY_PASSWORD_HASH") >= 3, "两个登录入口 + 定义"


# ── P2-6 / P2-7：权限自破 / 消息归属 ───────────────────────────────

def test_dynamic_path_rules_cannot_override_builtin():
    src = _src("services/permission_registry.py")
    assert "_PROTECTED_PREFIXES" in src
    assert "_assert_rule_allowed(prefix, enabled)" in src
    assert "禁止创建禁用状态的路径规则" in src


def test_messages_filtered_by_owner():
    src = _src("api/v1/messages.py")
    assert "require_user(request)" in src
    assert "is_admin(user)" in src
    assert "Task.owner_id == user.get" in src
    # 中间件不再用 message:read 一刀切拦普通用户
    perms = _src("core/permissions.py")
    assert 'path.startswith("/api/v1/messages"):\n            return True, None' in perms


# ── P2-10 / P3：部署与工程缺陷 ─────────────────────────────────────

def test_forwarded_allow_ips_trusts_private_networks():
    entrypoint = (Path(__file__).resolve().parents[2] / "backend/entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "10.0.0.0/8" in entrypoint
    assert "172.16.0.0/12" in entrypoint


def test_image_keeps_pytest_so_container_can_run_tests():
    """镜像自带 pytest，并且构建期自证可用。

    反向契约：以前是"装完再卸掉"，结果容器里跑不了测试，验证阶段只能降级成
    "未执行"。现在 pytest 留在镜像里，Dockerfile 里不能再出现卸载动作，且必须
    有一条构建期 --version 自证。
    """
    dockerfile = (Path(__file__).resolve().parents[2] / "backend/Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "pip uninstall" not in dockerfile, "镜像不应再卸载 pytest"
    assert "python -m pytest --version" in dockerfile, "缺少构建期 pytest 可用性自证"


def test_zip_probe_uses_system_tempdir():
    src = _src("services/zip_inspect.py")
    assert "import tempfile" in src
    assert "NamedTemporaryFile" in src
    assert 'Path(".")' not in src, "探针仍在写进程 CWD"


def test_jwt_rotation_handles_missing_created_at():
    src = _src("core/jwt_keys.py")
    # 缺 created_at 的旧 key 不能再返回 0（永不轮换）
    assert "return 10**9" in src


def test_compose_pro_switches_not_hardcoded_false():
    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    assert "${PRO_AUTOGEN_ENABLED:-false}" not in compose
    assert "${PRO_CREWAI_ENABLED:-false}" not in compose


def test_conftest_fails_fast_in_production():
    src = (Path(__file__).resolve().parents[1] / "tests/conftest.py").read_text(encoding="utf-8")
    # conftest 已升级：不再只对生产 fail-fast，而是所有环境强制隔离检查
    assert "_require_isolated_test_env" in src
    assert "pytest.fail(" in src
    assert "ALLOW_NON_ISOLATED_TESTS" in src


def test_no_orphan_but_syntax_valid():
    """所有改动模块都必须能被 AST 解析（防止游离 except 之类的编辑事故）。"""
    files = [
        "api/v1/projects.py", "api/v1/uploads.py", "api/v1/agents.py",
        "api/v1/messages.py", "api/v1/websocket.py", "core/sandbox",
        "core/container.py", "core/execution_engine", "core/jwt_keys.py",
        "core/permissions.py", "core/submit_limits.py",
        "services/auth_service.py", "services/permission_registry.py",
        "services/zip_inspect.py", "config.py",
    ]
    for rel in files:
        ast.parse(_src(rel), filename=rel)
