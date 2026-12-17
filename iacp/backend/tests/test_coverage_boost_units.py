"""覆盖率补充：纯函数/小单元测试。

覆盖输出解析、路径安全、病毒扫描协议、LLM 配置推断等确定性逻辑，
不依赖外部服务，避免为凑覆盖率引入脆弱的 mock 集成测试。
"""
import json
import socket
from types import SimpleNamespace

import pytest

from app.core import llm_client, output_parsing, project_files, virus_scan
from app.core.llm_client import ApiFormat, ModelConfig

# ─── 输出解析 ────────────────────────────────────────────────────────

def test_parse_output_review_doc_plan_are_text():
    assert output_parsing._parse_output("评审意见", "review_agent") == {"review": "评审意见"}
    assert output_parsing._parse_output("# 文档", "doc_agent") == {"documentation": "# 文档"}
    assert output_parsing._parse_output("1. 步骤", "plan_agent") == {"plan": "1. 步骤"}


def test_parse_output_json_files_and_code():
    raw_files = json.dumps({"files": {"a.py": "print(1)"}, "language": "python"})
    parsed = output_parsing._parse_output(raw_files, "code_agent")
    assert parsed["files"] == {"a.py": "print(1)"}
    assert parsed["language"] == "python"

    raw_code = json.dumps({"code": "print(2)", "language": "python"})
    assert output_parsing._parse_output(raw_code, "code_agent") == {
        "code": "print(2)",
        "language": "python",
    }


def test_parse_output_json_inside_fence():
    raw = '说明如下：\n```json\n{"files": {"main.py": "x = 1"}}\n```'
    parsed = output_parsing._parse_output(raw, "code_agent")
    assert parsed["files"] == {"main.py": "x = 1"}


def test_parse_output_file_markers_without_fence():
    raw = "### file: app/main.py\nprint(1)\n### file: app/util.py\nprint(2)"
    parsed = output_parsing._parse_output(raw, "code_agent")
    assert parsed["files"]["app/main.py"].strip() == "print(1)"
    assert parsed["files"]["app/util.py"].strip() == "print(2)"


def test_parse_output_malformed_json_contract_raises():
    with pytest.raises(output_parsing.MalformedAgentOutput):
        output_parsing._parse_output('{"files": {"a.py": ', "code_agent")


def test_parse_output_plain_code_block_falls_back():
    raw = "```python\nprint('hi')\n```"
    parsed = output_parsing._parse_output(raw, "code_agent")
    assert "print('hi')" in (parsed.get("code") or "")


def test_json_output_ignores_file_marker_and_non_dict():
    assert output_parsing._json_output('{"files": {}}\n### file: a.py') is None
    assert output_parsing._json_output("[1, 2]") is None
    assert output_parsing._json_output('{"other": 1}') is None


# ─── 路径安全与项目文件 ──────────────────────────────────────────────

def test_safe_project_path_blocks_traversal_and_protected_dirs(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    assert project_files._safe_project_path(root, "src/main.py") == root.resolve() / "src/main.py"
    with pytest.raises(ValueError):
        project_files._safe_project_path(root, "../escape.py")
    with pytest.raises(ValueError):
        project_files._safe_project_path(root, ".git/config")


def test_write_manifest_and_missing_entries(tmp_path):
    project_files._write_manifest(tmp_path, {"nodes": ["a"]})
    data = json.loads((tmp_path / ".iacp" / "manifest.json").read_text(encoding="utf-8"))
    assert data == {"nodes": ["a"]}

    (tmp_path / "main.py").write_text("print(1)", encoding="utf-8")
    missing, owners = project_files._missing_entry_files(
        [], tmp_path, {"entry_points": ["main.py", "app.py"]}
    )
    assert missing == ["app.py"]
    assert owners == []


def test_auto_project_name_sanitizes():
    intent = SimpleNamespace(user_input="我的 项目/演示\n第二行", title="", description="")
    name = project_files._auto_project_name(intent)
    assert name
    assert "\n" not in name


# ─── 病毒扫描协议 ────────────────────────────────────────────────────

def test_scan_bytes_skipped_without_host(monkeypatch):
    import asyncio

    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    assert asyncio.run(virus_scan.scan_bytes("a.txt", b"hello")) == "skipped"


class _FakeSock:
    def __init__(self, reply: bytes):
        self.reply = reply
        self.sent = b""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def sendall(self, data):
        self.sent += data

    def recv(self, _n):
        data, self.reply = self.reply, b""
        return data


def test_scan_sync_clean_and_found(monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock(b"stream: OK\0"))
    assert virus_scan._scan_sync(b"data") == "clean"

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock(b"stream: EICAR FOUND\0"))
    with pytest.raises(virus_scan.VirusFound):
        virus_scan._scan_sync(b"data")

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _FakeSock(b"garbage\0"))
    with pytest.raises(virus_scan.ScannerUnavailable):
        virus_scan._scan_sync(b"data")


# ─── LLM 配置推断与纯辅助 ───────────────────────────────────────────

def test_infer_base_url_variants():
    assert llm_client._infer_base_url("x", ApiFormat.OPENAI_CHAT, "deepseek").endswith("/v1")
    assert llm_client._infer_base_url("claude-3", ApiFormat.ANTHROPIC_MESSAGES) == "https://api.anthropic.com"
    assert llm_client._infer_base_url("gpt-4o", ApiFormat.OPENAI_CHAT) == "https://api.openai.com/v1"
    assert llm_client._infer_base_url("qwen-max", ApiFormat.OPENAI_CHAT).startswith("https://dashscope")
    with pytest.raises(ValueError):
        llm_client._infer_base_url("unknown-model", ApiFormat.OPENAI_CHAT)


def test_assert_safe_base_url_rejects_metadata_and_scheme():
    llm_client._assert_safe_base_url("http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError):
        llm_client._assert_safe_base_url("ftp://example.com")
    with pytest.raises(ValueError):
        llm_client._assert_safe_base_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(ValueError):
        llm_client._assert_safe_base_url("http://metadata.google.internal")


def test_split_anthropic_messages_and_headers():
    system, msgs = llm_client._split_anthropic_messages(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a"},
            {"role": "tool", "content": "ignored"},
        ]
    )
    assert system == "sys"
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    config = ModelConfig(provider="anthropic", api_key="k", base_url="https://api.anthropic.com", model="claude")
    headers = llm_client._anthropic_headers(config)
    assert headers["x-api-key"] == "k"
    assert headers["anthropic-version"]


def test_normalize_tool_calls():
    message = SimpleNamespace(
        tool_calls=[
            SimpleNamespace(id="c1", function=SimpleNamespace(name="read_file", arguments='{"path": "a"}'))
        ]
    )
    calls = llm_client._normalize_openai_tool_calls(message)
    assert calls[0].id == "c1"
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "a"}

    blocks = [
        {"type": "text", "text": "hi"},
        {"type": "tool_use", "id": "t1", "name": "write_file", "input": {"path": "b"}},
    ]
    calls = llm_client._normalize_anthropic_tool_use(blocks)
    assert calls[0].id == "t1"
    assert calls[0].arguments == {"path": "b"}
