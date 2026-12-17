"""提交前密钥扫描器（``iacp/scripts/check_secrets.py``）的行为测试。

这个钩子是"别把 key 提交上去"的最后一道人工防线，它的价值全在两头：
**真密钥必须拦住**，**测试夹具和占位符必须放过**——后者一旦误报，钩子
就会被 ``--no-verify`` 长期绕过，等于没装。

脚本只依赖标准库与 git，不碰 DB / Redis / 网络，因此全部用 ``tmp_path``
造文件，按文件路径导入后直接调 ``main()``。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

IACP_DIR = Path(__file__).resolve().parents[2]
SCRIPT = IACP_DIR / "scripts" / "check_secrets.py"

# 夹具密钥在运行时拼出来，不在源码里写成完整串：这个测试文件本身也在
# `--all` 的扫描范围内，写死就会逼着给扫描器加"豁免自己"的白名单——
# 那等于给真正的泄漏也留了后门。拼接后整行不含可命中的完整特征。
FAKE_SK = "sk-" + "proj-9f2a8b7c6d5e4f3a2b1c0d9e8f7a6b5c"
FAKE_AK = "AKIA" + "Z7X4Q2LMNOPQRSTU"
FAKE_GH = "ghp_" + "9dK2mQ7xR4tB1vN8sL5pW3zY6cH0jF2aE7gD"
FAKE_ALIYUN = "LTAI" + "5tQ9wEr7Ty2Ui4Op6As8"
FAKE_SLACK = "xoxb" + "-1234567890-abcdefghijkl"
FAKE_GOOGLE = "AIza" + "SyD4fGh2Jk9Lm3Np6Qr8St0Uv1Wx4Yz7Ab"
FAKE_PEM = "-----BEGIN RSA" + " PRIVATE KEY-----"
FAKE_ASSIGNED = "Q7m2Lp9Rt4Vw" + "1Yx8"
STRONG_DB_PWD = "Str0ngPr0dP4ssw0rd99"


def _load_module():
    """按文件路径导入（``iacp/scripts`` 是运维脚本目录，不是包）。"""
    name = "check_secrets_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    return _load_module()


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# ─── 必须拦住 ────────────────────────────────────────────────────────


def test_flags_openai_style_key(mod, tmp_path):
    path = _write(tmp_path, "leak.py", f'key = "{FAKE_SK}"\n')

    assert mod.main([str(path)]) == 1
    assert mod.scan_file(path)[0].startswith(f"{path}:1: [openai-sk]")


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        (f'x = "{FAKE_AK}"', "aws-ak"),
        (f'x = "{FAKE_GH}"', "github-token"),
        (f'x = "{FAKE_ALIYUN}"', "aliyun-ak"),
        (f't = "{FAKE_SLACK}"', "slack-token"),
        (f'k = "{FAKE_GOOGLE}"', "google-api-key"),
        (f'h = "{FAKE_PEM}"', "private-key"),
    ],
)
def test_flags_provider_specific_credentials(mod, tmp_path, value, rule):
    path = _write(tmp_path, "leak.txt", value + "\n")

    hits = mod.scan_file(path)

    assert hits and f"[{rule}]" in hits[0]


def test_flags_strong_password_in_connection_string(mod, tmp_path):
    path = _write(
        tmp_path,
        "conf.yaml",
        f"url: postgresql://admin:{STRONG_DB_PWD}@db.internal.corp:5432/app\n",
    )

    assert "[db-url-password]" in mod.scan_file(path)[0]


def test_flags_assigned_secret(mod, tmp_path):
    path = _write(tmp_path, "settings.py", f'api_key = "{FAKE_ASSIGNED}"\n')

    assert "[assigned-secret]" in mod.scan_file(path)[0]


@pytest.mark.parametrize("name", [".env", ".jwt_secret", "server.pem", "id_rsa"])
def test_blocks_sensitive_filenames(mod, tmp_path, name):
    path = _write(tmp_path, name, "harmless=1\n")

    assert "敏感文件不应提交" in mod.scan_file(path)[0]
    assert mod.main([str(path)]) == 1


def test_output_is_masked(mod, tmp_path, capsys):
    path = _write(tmp_path, "leak.py", f'key = "{FAKE_SK}"\n')

    mod.main([str(path)])
    err = capsys.readouterr().err

    assert FAKE_SK not in err  # 打印到终端/CI 日志里的必须是脱敏值
    assert "sk-p***" in err


# ─── 必须放过（否则钩子会被绕过） ───────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        'key = "sk-SECRET-SHOULD-NOT-LEAK"',
        'ak = "LTAI5tExample1234"',
        "forged_signature = 'forged_signature'",
        "token = 'abcdefghijklmnopqrstuvwx'",
        'password = "${POSTGRES_PASSWORD}"',
        'secret: "CHANGE_ME"',
        "DATABASE_URL=postgresql+asyncpg://iacp:iacp_dev@localhost:5432/iacp",
        "DATABASE_URL=postgresql+asyncpg://postgres:ci-pass@postgres:5432/iacp",
        'resp = await _login(client, password="WrongPassword@999")',
    ],
)
def test_allows_fixtures_and_placeholders(mod, tmp_path, line):
    path = _write(tmp_path, "fixture.py", line + "\n")

    assert mod.scan_file(path) == []


def test_clean_file_passes(mod, tmp_path):
    path = _write(tmp_path, "ok.py", 'NAME = "iacp"\n')

    assert mod.main([str(path)]) == 0


def test_skips_binary(mod, tmp_path):
    path = tmp_path / "blob.bin"
    path.write_bytes(FAKE_SK.encode() + b"\0\x00\x01")

    assert mod.scan_file(path) == []


def test_full_repo_scan_is_clean(mod):
    """仓库自身必须干净：否则钩子一装上就把所有人堵在门口。"""
    assert mod.main(["--all"]) == 0


# ─── gitleaks 接线 ───────────────────────────────────────────────────


class _Probe:
    """冒充 subprocess.run 的返回值，只用于版本探测。"""

    def __init__(self, text: str):
        self.stdout = text
        self.stderr = ""
        self.returncode = 0


@pytest.mark.parametrize(
    ("output", "expected_head"),
    [
        ("8.30.1", ["gitleaks", "git", "--staged"]),
        ("v8.19.0", ["gitleaks", "git", "--staged"]),
        ("8.18.0", ["gitleaks", "protect", "--staged"]),
    ],
)
def test_gitleaks_command_matches_version(mod, monkeypatch, output, expected_head):
    """8.19 起 `protect` 换成 `git --staged`；老版本仍要用 protect。"""
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _Probe(output))

    cmd = mod._gitleaks_staged_cmd("gitleaks")

    assert cmd[:3] == expected_head
    assert "--redact" in cmd and "--exit-code" in cmd


def test_gitleaks_absent_is_silent(mod, monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda _name: None)

    assert mod.run_gitleaks_if_available() == []


def test_gitleaks_failure_is_reported(mod, monkeypatch):
    """gitleaks 报泄漏时要把结果带出来，而不是静默当通过。"""

    class _Leak:
        returncode = 1
        stdout = ""
        stderr = "leaks found: 1"

    def fake_run(cmd, **kwargs):
        return _Probe("8.30.1") if cmd[1] == "version" else _Leak()

    monkeypatch.setattr(mod.shutil, "which", lambda _name: "gitleaks")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    hits = mod.run_gitleaks_if_available()

    assert hits and "gitleaks 命中" in hits[0]
