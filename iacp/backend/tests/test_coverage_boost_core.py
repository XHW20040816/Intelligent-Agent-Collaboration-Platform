"""覆盖率补充：核心模块纯单元测试。

覆盖配置解析与生产环境校验、容器隔离的确定性辅助函数、执行引擎的
确定性小工具、执行路由的档位判定，以及权限矩阵与路径规则。

全部用例不连接 Docker / Kafka / Neo4j / Redis / 数据库，也不调用真实 LLM。
"""
import asyncio
import hashlib
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

import app.config as config_module
from app.config import Settings, settings
from app.core import container, execution_engine, execution_router, permissions
from app.core.time_utils import utcnow

# ─── app/config.py：环境变量解析与生产环境校验 ──────────────────────

def test_settings_bool_int_float_parsing(monkeypatch):
    """环境变量字符串按字段类型解析为 bool / int / float。"""
    monkeypatch.setenv("DOCS_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_RUN_ENABLED", "1")
    monkeypatch.setenv("CONCURRENCY_MAX_TASKS", "9")
    monkeypatch.setenv("SANDBOX_DOCKER_CPUS", "2.5")

    fresh = Settings(_env_file=None)

    assert fresh.docs_enabled is True
    assert fresh.sandbox_run_enabled is True
    assert fresh.concurrency_max_tasks == 9
    assert fresh.sandbox_docker_cpus == 2.5


def test_settings_bool_false_and_invalid_value(monkeypatch):
    """false 解析为 False；非法整数直接触发 pydantic 校验错误。"""
    monkeypatch.setenv("DOCS_ENABLED", "false")
    assert Settings(_env_file=None).docs_enabled is False

    monkeypatch.setenv("CONCURRENCY_MAX_TASKS", "not-a-number")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_cors_string_kept_and_stripped_by_consumer(monkeypatch):
    """CORS_ORIGINS 原样保留逗号串，由消费方负责 strip。"""
    monkeypatch.setenv(
        "CORS_ORIGINS", "https://a.example.com, https://b.example.com "
    )
    fresh = Settings(_env_file=None)
    parts = [p.strip() for p in fresh.cors_origins.split(",") if p.strip()]
    assert parts == ["https://a.example.com", "https://b.example.com"]


def test_is_production_variants(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    assert config_module.is_production() is True
    monkeypatch.setattr(settings, "environment", " PROD ")
    assert config_module.is_production() is True
    monkeypatch.setattr(settings, "environment", "development")
    assert config_module.is_production() is False
    monkeypatch.setattr(settings, "environment", None)
    assert config_module.is_production() is False


def test_apply_production_defaults_closes_registration(monkeypatch):
    """生产环境未显式配置时，公开注册默认关闭。"""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "__pydantic_fields_set__", set())
    monkeypatch.delenv("ALLOW_REGISTRATION", raising=False)

    config_module._apply_production_defaults()

    assert settings.allow_registration is False


def test_apply_production_defaults_respects_explicit_config(monkeypatch):
    """显式写进配置或环境变量的 ALLOW_REGISTRATION 以配置为准。"""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(
        settings, "__pydantic_fields_set__", {"allow_registration"}
    )
    config_module._apply_production_defaults()
    assert settings.allow_registration is True

    monkeypatch.setattr(settings, "__pydantic_fields_set__", set())
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    config_module._apply_production_defaults()
    assert settings.allow_registration is True


def test_apply_production_defaults_noop_in_development(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "allow_registration", True)
    config_module._apply_production_defaults()
    assert settings.allow_registration is True


def test_ensure_bootstrap_admin_token(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "bootstrap_admin_token", "")
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_TOKEN"):
        config_module._ensure_bootstrap_admin_token()

    monkeypatch.setattr(settings, "bootstrap_admin_token", "   ")
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_TOKEN"):
        config_module._ensure_bootstrap_admin_token()

    monkeypatch.setattr(settings, "bootstrap_admin_token", "bootstrap-token")
    config_module._ensure_bootstrap_admin_token()

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "bootstrap_admin_token", "")
    config_module._ensure_bootstrap_admin_token()


def test_ensure_jwt_secret_rejects_default_placeholder_in_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "jwt_secret_key", config_module.DEFAULT_JWT_SECRET)
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        config_module._ensure_jwt_secret()

    monkeypatch.setattr(settings, "jwt_secret_key", "x" * 48)
    config_module._ensure_jwt_secret()
    assert settings.jwt_secret_key == "x" * 48


def test_ensure_encryption_key_requires_value_in_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "encryption_key", "")
    with pytest.raises(RuntimeError, match="ENCRYPTION_KEY"):
        config_module._ensure_encryption_key()

    monkeypatch.setattr(settings, "encryption_key", "   ")
    with pytest.raises(RuntimeError, match="ENCRYPTION_KEY"):
        config_module._ensure_encryption_key()

    monkeypatch.setattr(settings, "encryption_key", "fernet-key")
    config_module._ensure_encryption_key()


def test_ensure_cookie_security(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "cookie_secure", False)
    with pytest.raises(RuntimeError, match="COOKIE_SECURE"):
        config_module._ensure_cookie_security()

    monkeypatch.setattr(settings, "cookie_secure", True)
    config_module._ensure_cookie_security()

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "cookie_secure", False)
    config_module._ensure_cookie_security()


def test_ensure_event_signing_key(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(settings, "agent_task_token", "")
    with pytest.raises(RuntimeError, match="EVENT_SIGNING_KEY"):
        config_module._ensure_event_signing_key()

    monkeypatch.setattr(settings, "event_signing_key", "sign-key")
    config_module._ensure_event_signing_key()

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(settings, "agent_task_token", "agent-token")
    config_module._ensure_event_signing_key()

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "agent_task_token", "")
    config_module._ensure_event_signing_key()


def test_warn_loopback_only_cors(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(
        config_module.logger, "warning", lambda message: warnings.append(message)
    )

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "cors_origins", "http://localhost:5173")
    monkeypatch.setattr(settings, "frontend_base_url", "http://127.0.0.1:5173")
    config_module._warn_loopback_only_cors()
    assert len(warnings) == 1
    assert "回环地址" in warnings[0]

    warnings.clear()
    monkeypatch.setattr(
        settings, "frontend_base_url", "https://app.example.com"
    )
    config_module._warn_loopback_only_cors()
    assert warnings == []

    warnings.clear()
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "cors_origins", "")
    monkeypatch.setattr(settings, "frontend_base_url", "")
    config_module._warn_loopback_only_cors()
    assert warnings == []


def test_get_worker_count(monkeypatch):
    for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        monkeypatch.delenv(key, raising=False)
    assert config_module.get_worker_count() == 1

    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert config_module.get_worker_count() == 4

    monkeypatch.setenv("WEB_CONCURRENCY", "abc")
    monkeypatch.setenv("UVICORN_WORKERS", "3")
    assert config_module.get_worker_count() == 3

    monkeypatch.setenv("UVICORN_WORKERS", "0")
    monkeypatch.setenv("GUNICORN_WORKERS", "2")
    assert config_module.get_worker_count() == 1


# ─── app/core/container.py：隔离模式与构建输入 ──────────────────────

def test_isolation_mode_normalization(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_docker_isolation", " AUTO ")
    assert container.isolation_mode() == "auto"
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "ON")
    assert container.isolation_mode() == "on"
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "")
    assert container.isolation_mode() == "off"
    monkeypatch.setattr(settings, "sandbox_docker_isolation", None)
    assert container.isolation_mode() == "off"


def test_docker_bin_falls_back_to_name(monkeypatch):
    monkeypatch.setattr(container.shutil, "which", lambda _name: None)
    assert container._docker_bin() == "docker"
    monkeypatch.setattr(container.shutil, "which", lambda _name: "/usr/bin/docker")
    assert container._docker_bin() == "/usr/bin/docker"


def test_truncate_err(monkeypatch):
    assert container._truncate_err("  a\n b\tc  ", 100) == "a b c"
    assert container._truncate_err("x" * 50, 10) == "x" * 10
    assert container._truncate_err(None) == ""


def test_dockerfile_for_python_and_node(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sandbox_docker_python_image", "py:test")
    monkeypatch.setattr(settings, "sandbox_docker_node_image", "node:test")

    with_req = tmp_path / "with_req"
    with_req.mkdir()
    (with_req / "requirements.txt").write_text("requests==2.31.0", encoding="utf-8")
    text = container._dockerfile_for("python", with_req)
    assert text.startswith("FROM py:test")
    assert "COPY requirements.txt ./" in text
    assert "pytest" in text

    no_req = tmp_path / "no_req"
    no_req.mkdir()
    text_no_req = container._dockerfile_for("python", no_req)
    assert text_no_req.startswith("FROM py:test")
    assert "COPY requirements.txt ./" not in text_no_req

    no_pkg = tmp_path / "no_pkg"
    no_pkg.mkdir()
    assert container._dockerfile_for("javascript", no_pkg) is None

    with_pkg = tmp_path / "with_pkg"
    with_pkg.mkdir()
    (with_pkg / "package.json").write_text("{}", encoding="utf-8")
    node_text = container._dockerfile_for("typescript", with_pkg)
    assert node_text.startswith("FROM node:test")
    assert "npm install" in node_text

    assert container._dockerfile_for("go", with_pkg) is None


def test_walk_and_content_fingerprint(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("print(1)", encoding="utf-8")
    sub = root / "pkg"
    sub.mkdir()
    (sub / "b.txt").write_text("b", encoding="utf-8")
    skipped = root / "node_modules"
    skipped.mkdir()
    (skipped / "dep.js").write_text("x", encoding="utf-8")

    walked = {
        str(Path(base).relative_to(root)) for base, _dirs, _names in container._walk(root)
    }
    assert "node_modules" not in walked
    assert "pkg" in walked

    first = container._content_fingerprint(root)
    second = container._content_fingerprint(root)
    assert first == second
    assert len(first) == 16

    (root / "a.py").write_text("print(2)", encoding="utf-8")
    assert container._content_fingerprint(root) != first

    changed = container._content_fingerprint(root)
    (skipped / "new_dep.js").write_text("ignored", encoding="utf-8")
    assert container._content_fingerprint(root) == changed


def test_requirement_line_reason():
    assert container._requirement_line_reason("") == ""
    assert container._requirement_line_reason("   ") == ""
    assert container._requirement_line_reason("# comment") == ""
    assert container._requirement_line_reason("-i https://pypi.org/simple") == "-i"
    assert (
        container._requirement_line_reason("--extra-index-url https://evil")
        == "--extra-index-url"
    )
    assert container._requirement_line_reason("requests==2.31.0") == ""
    assert container._requirement_line_reason("pkg @ git+https://example.com/x")
    assert container._requirement_line_reason("./local-pkg") == "./local-pkg"
    assert container._requirement_line_reason("\\local-pkg") == "\\local-pkg"


def test_dependency_manifest_reason_python(tmp_path):
    root = tmp_path / "py"
    root.mkdir()
    assert container._dependency_manifest_reason("python", root) == ""

    (root / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    assert container._dependency_manifest_reason("python", root) == ""

    (root / "requirements.txt").write_text("-e .\n", encoding="utf-8")
    reason = container._dependency_manifest_reason("python", root)
    assert "requirements.txt" in reason
    assert "-e" in reason


def test_dependency_manifest_reason_node(tmp_path):
    root = tmp_path / "node"
    root.mkdir()
    assert container._dependency_manifest_reason("javascript", root) == ""

    pkg = root / "package.json"
    pkg.write_text("{not json", encoding="utf-8")
    assert container._dependency_manifest_reason("javascript", root) == ""

    pkg.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert container._dependency_manifest_reason("javascript", root) == ""

    pkg.write_text(json.dumps({"dependencies": "nope"}), encoding="utf-8")
    assert container._dependency_manifest_reason("javascript", root) == ""

    pkg.write_text(json.dumps({"dependencies": {"left-pad": "1.0.0"}}), encoding="utf-8")
    assert container._dependency_manifest_reason("javascript", root) == ""

    pkg.write_text(
        json.dumps({"dependencies": {"evil": "file:../evil"}}), encoding="utf-8"
    )
    reason = container._dependency_manifest_reason("typescript", root)
    assert "package.json" in reason
    assert "evil" in reason

    pkg.write_text(
        json.dumps({"devDependencies": {"evil": "git+https://x/y"}}), encoding="utf-8"
    )
    assert "devDependencies.evil" in container._dependency_manifest_reason(
        "javascript", root
    )

    assert container._dependency_manifest_reason("go", root) == ""


class _FakeProc:
    def __init__(self, code=0, out=b"", err=b"", kill_error=None, wait_error=None):
        self.returncode = code
        self._out = out
        self._err = err
        self._kill_error = kill_error
        self._wait_error = wait_error
        self.killed = False
        self.waited = False

    async def communicate(self, _data=None):
        return self._out, self._err

    def kill(self):
        self.killed = True
        if self._kill_error:
            raise self._kill_error

    async def wait(self):
        self.waited = True
        if self._wait_error:
            raise self._wait_error


@pytest.mark.asyncio
async def test_docker_cmd_success_and_decode(monkeypatch):
    proc = _FakeProc(0, b"\xffok", b"err")

    async def fake_exec(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)
    code, out, err = await container._docker_cmd(["info"], 5)
    assert code == 0
    assert "ok" in out
    assert err == "err"


@pytest.mark.asyncio
async def test_docker_cmd_start_failure(monkeypatch):
    async def fake_exec(*_args, **_kwargs):
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)
    code, out, err = await container._docker_cmd(["info"], 5)
    assert code == 127
    assert out == ""
    assert "docker 无法启动" in err


@pytest.mark.asyncio
async def test_docker_cmd_timeout_kills_process(monkeypatch):
    proc = _FakeProc(kill_error=ProcessLookupError(), wait_error=RuntimeError("gone"))

    async def fake_exec(*_args, **_kwargs):
        return proc

    async def fake_wait_for(coro, timeout):
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(container.asyncio, "wait_for", fake_wait_for)
    code, out, err = await container._docker_cmd(["info"], 1)
    assert code == 124
    assert out == ""
    assert "超时" in err
    assert proc.killed is True
    assert proc.waited is True


@pytest.mark.asyncio
async def test_docker_ready_caches_result(monkeypatch):
    calls: list[list[str]] = []

    async def fake_cmd(args, timeout):
        calls.append(args)
        return 0, "", ""

    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_ready_cache", (0.0, False))

    assert await container.docker_ready() is True
    assert await container.docker_ready() is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_docker_ready_caches_failure(monkeypatch):
    calls: list[list[str]] = []

    async def fake_cmd(args, timeout):
        calls.append(args)
        return 1, "", "Cannot connect to the Docker daemon"

    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_ready_cache", (0.0, False))

    assert await container.docker_ready() is False
    assert await container.docker_ready() is False
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ensure_image_returns_when_docker_unavailable(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return False

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    tag, reason = await container.ensure_image("python", tmp_path, 10)
    assert tag is None
    assert reason == "Docker 不可用"


@pytest.mark.asyncio
async def test_ensure_image_rejects_untrusted_manifest(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    (tmp_path / "requirements.txt").write_text(
        "--extra-index-url https://evil.example\n", encoding="utf-8"
    )
    monkeypatch.setattr(container, "docker_ready", fake_ready)

    tag, reason = await container.ensure_image("python", tmp_path, 10)
    assert tag is None
    assert "requirements.txt" in reason


@pytest.mark.asyncio
async def test_ensure_image_missing_manifest(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    monkeypatch.setattr(container, "docker_ready", fake_ready)

    tag, reason = await container.ensure_image("javascript", tmp_path, 10)
    assert tag is None
    assert "缺少依赖清单" in reason


@pytest.mark.asyncio
async def test_ensure_image_reuses_existing_image(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    async def fake_cmd(args, timeout):
        assert args[:2] == ["image", "inspect"]
        return 0, "", ""

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_build_fail_cache", {})

    tag, reason = await container.ensure_image("python", tmp_path, 10)

    dockerfile = container._dockerfile_for("python", tmp_path)
    expected = "iacp-sbx:" + hashlib.sha1(
        (dockerfile + container._content_fingerprint(tmp_path)).encode("utf-8")
    ).hexdigest()[:16]
    assert tag == expected
    assert reason == ""


@pytest.mark.asyncio
async def test_ensure_image_build_success(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    async def fake_cmd(args, timeout):
        return 1, "", "no such image"

    built: list[list[str]] = []
    proc = _FakeProc(0, b"", b"")

    async def fake_exec(*args, **_kwargs):
        built.append(list(args))
        return proc

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_build_fail_cache", {})
    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)

    tag, reason = await container.ensure_image("python", tmp_path, 10)
    assert tag is not None and tag.startswith("iacp-sbx:")
    assert reason == ""
    assert built and built[0][1] == "build"


@pytest.mark.asyncio
async def test_ensure_image_build_failure_is_cached(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    async def fake_cmd(args, timeout):
        return 1, "", "no such image"

    built: list[list[str]] = []
    proc = _FakeProc(1, "", "boom")

    async def fake_exec(*args, **_kwargs):
        built.append(list(args))
        return proc

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_build_fail_cache", {})
    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)

    tag, reason = await container.ensure_image("python", tmp_path, 10)
    assert tag is None
    assert reason.startswith("镜像构建失败:")
    assert "boom" in reason

    tag2, reason2 = await container.ensure_image("python", tmp_path, 10)
    assert tag2 is None
    # 缓存里存的是截断后的原始错误，复用时不再补“镜像构建失败:”前缀
    assert reason2 == "boom"
    assert len(built) == 1


@pytest.mark.asyncio
async def test_ensure_image_build_timeout(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    async def fake_cmd(args, timeout):
        return 1, "", "no such image"

    proc = _FakeProc(kill_error=ProcessLookupError(), wait_error=RuntimeError("gone"))

    async def fake_exec(*_args, **_kwargs):
        return proc

    async def fake_wait_for(coro, timeout):
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_build_fail_cache", {})
    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(container.asyncio, "wait_for", fake_wait_for)

    tag, reason = await container.ensure_image("python", tmp_path, 7)
    assert tag is None
    assert "镜像构建超时" in reason
    assert "7" in reason


@pytest.mark.asyncio
async def test_ensure_image_build_start_oserror(tmp_path, monkeypatch):
    async def fake_ready(_timeout=12):
        return True

    async def fake_cmd(args, timeout):
        return 1, "", "no such image"

    class _RaisingProc:
        returncode = 1

        async def communicate(self, _data=None):
            raise OSError("cannot read build output")

    async def fake_exec(*_args, **_kwargs):
        return _RaisingProc()

    monkeypatch.setattr(container, "docker_ready", fake_ready)
    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(container, "_build_fail_cache", {})
    monkeypatch.setattr(container.asyncio, "create_subprocess_exec", fake_exec)

    tag, reason = await container.ensure_image("python", tmp_path, 10)
    assert tag is None
    assert "docker build 启动失败" in reason


@pytest.mark.asyncio
async def test_run_in_container_builds_hardened_args(monkeypatch):
    calls: list[list[str]] = []

    async def fake_cmd(args, timeout):
        calls.append(args)
        return 0, "ok", ""

    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)
    monkeypatch.setattr(settings, "sandbox_memory_mb", 32)
    monkeypatch.setattr(settings, "sandbox_docker_cpus", 0.1)
    monkeypatch.setattr(settings, "sandbox_max_processes", 4)

    code, out, err = await container.run_in_container(
        "tag:1",
        ["main.py"],
        30,
        {
            "PYTHONPATH": "/w",
            "NODE_ENV": "dev",
            "IACP_X": "1",
            "HOME": "/root",
            "MIXED": "no",
        },
    )

    assert (code, out, err) == (0, "ok", "")
    run_args = calls[0]
    assert run_args[:3] == ["run", "--rm", "--name"]
    assert run_args[run_args.index("--network") + 1] == "none"
    assert "--read-only" in run_args
    assert run_args[run_args.index("--cap-drop") + 1] == "ALL"
    assert run_args[run_args.index("--user") + 1] == "65534:65534"
    assert run_args[run_args.index("--memory") + 1] == "64m"
    assert run_args[run_args.index("--cpus") + 1] == "0.5"
    assert run_args[run_args.index("--pids-limit") + 1] == "8"
    assert "IACP_SANDBOX=1" in run_args
    assert "PYTHONPATH=/w" in run_args
    assert "NODE_ENV=dev" in run_args
    assert "IACP_X=1" in run_args
    assert "HOME=/root" not in run_args
    assert "MIXED=no" not in run_args


@pytest.mark.asyncio
async def test_run_in_container_timeout_removes_container(monkeypatch):
    calls: list[list[str]] = []

    async def fake_cmd(args, timeout):
        calls.append(args)
        if args[0] == "run":
            return 124, "out", "err"
        return 0, "", ""

    monkeypatch.setattr(container, "_docker_cmd", fake_cmd)

    code, out, err = await container.run_in_container("tag:2", ["main.py"], 5)
    assert (code, out, err) == (124, "out", "err")
    assert calls[-1][0] == "rm"
    assert "-f" in calls[-1]


# ─── app/core/execution_engine.py：确定性辅助函数 ───────────────────

@pytest.mark.parametrize(
    ("status", "completed", "total", "expected"),
    [
        ("ready", 3, 3, "全部 3 个节点完成，编译验证通过"),
        ("unverified", 3, 3, "全部 3 个节点完成，但没有完成完整验证（详见验证结论）"),
        ("broken", 2, 3, "2/3 个节点完成，但编译验证未通过"),
        ("partial", 1, 3, "半成品：1/3 个节点完成，已完成的代码已保留"),
        ("building", 1, 3, "生成中：1/3 个节点完成"),
    ],
)
def test_status_message(status, completed, total, expected):
    assert execution_engine._status_message(status, completed, total) == expected


def test_node_label():
    truncated = SimpleNamespace(node_id="n1", id="i1", description="a" * 50)
    assert execution_engine._node_label(truncated) == "n1(" + "a" * 40 + ")"

    fallback = SimpleNamespace(node_id=None, id="i2", description="")
    assert execution_engine._node_label(fallback) == "i2"

    empty = SimpleNamespace(node_id="", id="", description=None)
    assert execution_engine._node_label(empty) == ""


def test_utcnow_is_utc_without_tzinfo():
    # 统一实现已下沉到 time_utils.utcnow()（库内 naive UTC 口径）
    now = utcnow()
    assert now.tzinfo is None
    expected = datetime.now(timezone.utc).replace(tzinfo=None)
    assert abs((expected - now).total_seconds()) < 5


@pytest.mark.asyncio
async def test_read_response_json_ok():
    resp = httpx.Response(200, content=b'{"a": 1, "b": [2]}')
    assert await execution_engine._read_response_json(resp) == {"a": 1, "b": [2]}


@pytest.mark.asyncio
async def test_read_response_json_invalid_json():
    resp = httpx.Response(200, content=b"{not-json")
    with pytest.raises(json.JSONDecodeError):
        await execution_engine._read_response_json(resp)


@pytest.mark.asyncio
async def test_read_response_json_rejects_oversized_body(monkeypatch):
    monkeypatch.setattr(execution_engine, "_MAX_AGENT_RESPONSE_BYTES", 8)
    resp = httpx.Response(200, content=b'{"payload": "too large"}')
    with pytest.raises(ValueError, match="已拒绝"):
        await execution_engine._read_response_json(resp)


def _subtask(node_id="n1", subtask_id="id1", status="completed", description="", output_data=None):
    return SimpleNamespace(
        node_id=node_id,
        id=subtask_id,
        status=status,
        description=description,
        output_data=output_data,
    )


def test_collect_planned_filters_and_normalizes_paths():
    subtasks = [
        _subtask(
            node_id="n1",
            description="实现主程序",
            output_data={
                "language": "python",
                "files": {
                    "main.py": "print(1)",
                    "_language": "python",
                    "bad.py": 123,
                    "empty.py": "   ",
                    "../escape.py": "x",
                    "src\\util.py": "y",
                },
            },
        ),
        _subtask(status="failed", output_data={"files": {"fail.py": "x"}}),
        _subtask(output_data=None),
        _subtask(output_data={"plan": "1. 步骤"}),
    ]

    planned, node_files = execution_engine._collect_planned(subtasks)

    assert set(planned) == {"main.py", "src/util.py"}
    assert planned["main.py"]["language"] == "python"
    assert planned["main.py"]["owners"] == ["n1(实现主程序)"]
    assert "main.py" in node_files["n1"]
    assert "fail.py" not in planned


def test_collect_planned_marks_conflicting_content():
    subtasks = [
        _subtask(node_id="n1", output_data={"files": {"a.py": "one"}}),
        _subtask(node_id="n2", output_data={"files": {"a.py": "two"}}),
        _subtask(node_id="n1", output_data={"files": {"a.py": "one"}}),
    ]

    planned, _node_files = execution_engine._collect_planned(subtasks)
    slot = planned["a.py"]

    assert slot["content"] == "one"
    assert slot["conflict"] is True
    assert slot["conflict_nodes"] == ["n1", "n2"]
    assert slot["nodes"] == ["n1", "n2"]
    assert slot["owners"] == ["n1", "n2"]


def test_collect_planned_code_fallback_and_filename_safety():
    subtasks = [
        _subtask(
            node_id="node id!",
            output_data={"code": "print(1)", "language": "javascript"},
        ),
        _subtask(node_id="n9", output_data={"tests": "def test(): pass", "language": "ruby"}),
        _subtask(node_id=None, subtask_id="fallback", output_data={"code": "x = 1"}),
        _subtask(node_id="n10", output_data={"code": "", "tests": ""}),
    ]

    planned, node_files = execution_engine._collect_planned(subtasks)

    assert planned["node_id_.js"]["content"] == "print(1)"
    assert planned["n9.rb"]["content"] == "def test(): pass"
    assert planned["fallback.py"]["content"] == "x = 1"
    assert "n10" not in node_files


def test_collect_planned_empty_statuses_includes_all():
    subtasks = [
        _subtask(status="failed", output_data={"files": {"a.py": "x"}}),
        _subtask(status="running", output_data={"files": {"b.py": "y"}}),
    ]

    planned, _node_files = execution_engine._collect_planned(subtasks, statuses=())

    assert set(planned) == {"a.py", "b.py"}


# ─── app/core/execution_router.py：档位与分发 ────────────────────────

def test_normalize_profile(monkeypatch):
    monkeypatch.setattr(settings, "default_runtime_profile", "pro")
    assert execution_router.normalize_profile(None) == "pro"
    assert execution_router.normalize_profile(" PRO ") == "pro"

    monkeypatch.setattr(settings, "default_runtime_profile", "")
    assert execution_router.normalize_profile(None) == "flash"
    assert execution_router.normalize_profile("flash") == "flash"

    with pytest.raises(execution_router.InvalidRuntimeProfile):
        execution_router.normalize_profile("turbo")


def test_engine_version_and_trace_id():
    assert execution_router.engine_version_for("flash") == "flash-dag-v1"
    assert execution_router.engine_version_for("pro") == "pro-langgraph-v1"
    with pytest.raises(KeyError):
        execution_router.engine_version_for("turbo")

    trace_id = execution_router.new_trace_id()
    assert trace_id.startswith("trace_")
    assert len(trace_id) == len("trace_") + 32


def test_is_external_mode(monkeypatch):
    monkeypatch.setattr(settings, "execution_mode", "EXTERNAL")
    assert execution_router.is_external_mode() is True
    monkeypatch.setattr(settings, "execution_mode", "embedded")
    assert execution_router.is_external_mode() is False
    monkeypatch.setattr(settings, "execution_mode", "")
    assert execution_router.is_external_mode() is False


def test_reset_task_for_rerun_pro(monkeypatch):
    task = SimpleNamespace(
        runtime_profile="pro",
        status="ready",
        engine_version="old",
        state_version=2,
        dispatch_attempts=5,
    )
    execution_router.reset_task_for_rerun(task, keep_completed=True)
    assert task.status == "pending"
    assert task.engine_version == "pro-langgraph-v1"
    assert task.state_version == 3
    assert task.dispatch_attempts == 5

    execution_router.reset_task_for_rerun(task, keep_completed=False)
    assert task.dispatch_attempts == 0
    assert task.state_version == 4


def test_reset_task_for_rerun_flash_keeps_state_version():
    task = SimpleNamespace(
        runtime_profile=None,
        status="failed",
        engine_version="old",
        state_version=7,
        dispatch_attempts=1,
    )
    execution_router.reset_task_for_rerun(task, keep_completed=False)
    assert task.status == "pending"
    assert task.engine_version == "flash-dag-v1"
    assert task.state_version == 7
    assert task.dispatch_attempts == 0


def test_enqueue_pro_command_builds_outbox_payload():
    added: list[object] = []
    db = SimpleNamespace(add=added.append)
    task = SimpleNamespace(
        id="task-1",
        owner_id="u1",
        execution_id="e1",
        engine_version="",
        state_version=None,
        trace_id="",
        runtime_profile="pro",
    )

    execution_router.enqueue_pro_command(db, task, extra={"foo": "bar"})

    assert len(added) == 1
    row = added[0]
    assert row.event_type == "execution.requested"
    assert row.aggregate_id == "task-1"
    payload = row.payload
    assert payload["task_id"] == "task-1"
    assert payload["owner_id"] == "u1"
    assert payload["engine_version"] == execution_router.ENGINE_VERSIONS["pro"]
    assert payload["state_version"] == 0
    assert payload["trace_id"].startswith("trace_")
    assert payload["foo"] == "bar"


def test_enqueue_pro_command_keeps_existing_trace_and_event_type():
    added: list[object] = []
    db = SimpleNamespace(add=added.append)
    task = SimpleNamespace(
        id="task-2",
        owner_id="u2",
        execution_id="e2",
        engine_version="custom-engine",
        state_version=4,
        trace_id="trace_fixed",
        runtime_profile="pro",
    )

    execution_router.enqueue_pro_command(
        db, task, event_type="execution.cancel_requested"
    )

    payload = added[0].payload
    assert added[0].event_type == "execution.cancel_requested"
    assert payload["trace_id"] == "trace_fixed"
    assert payload["engine_version"] == "custom-engine"
    assert payload["state_version"] == 4


@pytest.mark.asyncio
async def test_dispatch_after_commit_external_flash_queue(monkeypatch):
    monkeypatch.setattr(settings, "execution_mode", "external")

    pushed: list[str] = []

    async def fake_push(task_id):
        pushed.append(task_id)
        return False

    monkeypatch.setattr(execution_router, "push_flash_task", fake_push)
    await execution_router.dispatch_after_commit(
        SimpleNamespace(id="task-12345678", runtime_profile="flash")
    )
    assert pushed == ["task-12345678"]


@pytest.mark.asyncio
async def test_dispatch_after_commit_external_pro_skips_queue(monkeypatch):
    monkeypatch.setattr(settings, "execution_mode", "external")
    called: list[str] = []

    async def fake_push(task_id):
        called.append(task_id)
        return True

    monkeypatch.setattr(execution_router, "push_flash_task", fake_push)
    await execution_router.dispatch_after_commit(
        SimpleNamespace(id="task-pro", runtime_profile="pro")
    )
    assert called == []


@pytest.mark.asyncio
async def test_dispatch_after_commit_embedded_dispatch(monkeypatch):
    monkeypatch.setattr(settings, "execution_mode", "embedded")
    flash_calls: list[tuple[str, bool]] = []
    pro_calls: list[tuple[str, bool]] = []

    monkeypatch.setattr(
        execution_router,
        "dispatch_background",
        lambda task_id, preclaimed=True: flash_calls.append((task_id, preclaimed)),
    )
    monkeypatch.setattr(
        execution_router,
        "dispatch_pro_background",
        lambda task_id, preclaimed=False: pro_calls.append((task_id, preclaimed)),
    )

    await execution_router.dispatch_after_commit(
        SimpleNamespace(id="t-flash", runtime_profile="flash"), preclaimed=True
    )
    await execution_router.dispatch_after_commit(
        SimpleNamespace(id="t-pro", runtime_profile="pro"), preclaimed=False
    )

    assert flash_calls == [("t-flash", True)]
    assert pro_calls == [("t-pro", False)]


@pytest.mark.asyncio
async def test_dispatch_pro_background_tracks_and_cleans(monkeypatch):
    monkeypatch.setattr(execution_router, "_pro_background_tasks", set())
    calls: list[tuple[str, bool]] = []

    async def fake_run(task_id, preclaimed=False):
        calls.append((task_id, preclaimed))

    fake_module = types.ModuleType("app.pro.graph")
    fake_module.run_pro_execution = fake_run
    monkeypatch.setitem(sys.modules, "app.pro.graph", fake_module)

    bg = execution_router.dispatch_pro_background("task-pro", preclaimed=True)
    assert bg in execution_router._pro_background_tasks

    await bg
    assert calls == [("task-pro", True)]
    assert execution_router._pro_background_tasks == set()


@pytest.mark.asyncio
async def test_dispatch_pro_background_logs_exception(monkeypatch):
    monkeypatch.setattr(execution_router, "_pro_background_tasks", set())

    async def boom(_task_id, preclaimed=False):
        raise RuntimeError("pro failed")

    fake_module = types.ModuleType("app.pro.graph")
    fake_module.run_pro_execution = boom
    monkeypatch.setitem(sys.modules, "app.pro.graph", fake_module)

    bg = execution_router.dispatch_pro_background("task-bad")
    result = await asyncio.gather(bg, return_exceptions=True)

    assert isinstance(result[0], RuntimeError)
    assert execution_router._pro_background_tasks == set()


# ─── app/core/permissions.py：权限矩阵与路径规则 ────────────────────

def test_permissions_for_role(monkeypatch):
    monkeypatch.setattr(permissions, "_CUSTOM_ROLES", {})
    monkeypatch.setattr(permissions, "_CUSTOM_LABELS", {})

    admin_perms = permissions.permissions_for_role("admin")
    assert admin_perms[0] == "*"
    assert set(admin_perms[1:]) == (
        permissions.ROLE_PERMISSIONS["ops_admin"]
        | permissions.ROLE_PERMISSIONS["biz_admin"]
        | {"user:manage"}
    )
    assert admin_perms[1:] == sorted(admin_perms[1:])

    assert permissions.permissions_for_role("user") == []
    assert permissions.permissions_for_role(None) == []
    assert permissions.permissions_for_role("unknown") == []


def test_custom_role_lifecycle(monkeypatch):
    monkeypatch.setattr(permissions, "_CUSTOM_ROLES", {})
    monkeypatch.setattr(permissions, "_CUSTOM_LABELS", {})

    permissions.apply_custom_roles(
        [
            {"name": "auditor", "permissions": ["audit:read"], "label": "审计员"},
            {"name": "admin", "permissions": ["*"]},
            {"name": "", "permissions": []},
            {"name": "viewer", "permissions": ["a"], "label": ""},
        ]
    )

    assert set(permissions._CUSTOM_ROLES) == {"auditor", "viewer"}
    assert permissions._CUSTOM_LABELS["viewer"] == "viewer"
    assert permissions.permissions_for_role("auditor") == ["audit:read"]
    assert permissions.has_permission("auditor", "audit:read") is True
    assert permissions.has_permission("auditor", "user:manage") is False

    permissions.upsert_custom_role("auditor", ["audit:read", "message:read"], "审计")
    assert permissions._CUSTOM_LABELS["auditor"] == "审计"
    assert permissions.permissions_for_role("auditor") == [
        "audit:read",
        "message:read",
    ]

    with pytest.raises(ValueError, match="内置角色不可覆盖"):
        permissions.upsert_custom_role("admin", ["*"])

    roles = permissions.all_roles()
    builtin = [r for r in roles if r["builtin"]]
    assert len(builtin) == len(permissions.ROLE_PERMISSIONS)
    custom = [r for r in roles if not r["builtin"]]
    assert [r["name"] for r in custom] == ["auditor", "viewer"]
    assert custom[0]["label"] == "审计"

    assignable = permissions.assignable_roles()
    assert assignable[:3] == permissions.ASSIGNABLE_ROLES
    assert assignable[3:] == ("auditor", "viewer")

    permissions.remove_custom_role("viewer")
    permissions.remove_custom_role("does-not-exist")
    assert "viewer" not in permissions._CUSTOM_ROLES


def test_has_permission_matrix(monkeypatch):
    monkeypatch.setattr(permissions, "_CUSTOM_ROLES", {})
    monkeypatch.setattr(permissions, "_CUSTOM_LABELS", {})

    assert permissions.has_permission("admin", "anything") is True
    assert permissions.has_permission("ops_admin", "agent:manage") is True
    assert permissions.has_permission("ops_admin", "user:manage") is False
    assert permissions.has_permission("biz_admin", "user:manage") is True
    assert permissions.has_permission("biz_admin", "config:manage") is False
    assert permissions.has_permission("user", "agent:manage") is False
    assert permissions.has_permission(None, "agent:manage") is False


def test_required_permission_prefers_dynamic_rule(monkeypatch):
    monkeypatch.setattr(
        "app.services.permission_registry.dynamic_required_permission",
        lambda path, method: (True, None),
    )
    assert permissions.required_permission("/api/v1/users", "POST") is None

    monkeypatch.setattr(
        "app.services.permission_registry.dynamic_required_permission",
        lambda path, method: (True, "custom:read"),
    )
    assert permissions.required_permission("/api/v1/users", "POST") == "custom:read"

    monkeypatch.setattr(
        "app.services.permission_registry.dynamic_required_permission",
        lambda path, method: (False, None),
    )
    assert permissions.required_permission("/api/v1/users", "POST") == "user:manage"


@pytest.mark.parametrize(
    ("path", "method", "expected"),
    [
        ("/api/v1/audit-logs", "GET", "audit:read"),
        ("/api/v1/messages", "GET", None),
        ("/api/v1/users", "GET", "user:manage"),
        ("/api/v1/users/me", "GET", None),
        ("/api/v1/projects", "GET", None),
        ("/api/v1/auth/login", "POST", None),
        ("/api/v1/audit-logs/purge/", "POST", "audit:purge"),
        ("/api/v1/users/me", "PATCH", None),
        ("/api/v1/users", "DELETE", "user:manage"),
        ("/api/v1/config", "PUT", "config:manage"),
        ("/api/v1/agents/mine", "POST", None),
        ("/api/v1/agents", "POST", "agent:manage"),
        ("/api/v1/skills", "DELETE", "agent:manage"),
        ("/api/v1/knowledge/articles", "POST", None),
        ("/api/v1/knowledge", "POST", "knowledge:manage"),
        ("/api/v1/knowledge/organize", "POST", None),
        ("/api/v1/audit-logs", "DELETE", "audit:read"),
        ("/api/v1/projects", "DELETE", None),
    ],
)
def test_builtin_required_permission(path, method, expected):
    # _builtin_rule 返回 (是否显式登记, 所需权限)，这里只关心权限值
    assert permissions._builtin_rule(path, method)[1] == expected
