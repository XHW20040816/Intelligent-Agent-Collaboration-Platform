"""``shared.agent_server`` 的产物解析与 IoA 信封层。

这一层的职责是"把模型输出翻译成编排器能落盘的产物"，也是最容易出错的边界：
模型不按格式说话、JSON 被包在围栏里、多文件靠 `### file:` 分段等。
"""
from __future__ import annotations

import json

import pytest
from shared import agent_server as srv

# ─── 文件标记 ────────────────────────────────────────────────────────


def test_file_marker_reads_last_non_blank_line():
    text = "### file: a.py\ncode\n### file: b.py\n"

    # 取最后一个非空行里的标记（围栏前那段文字里通常只有一个）
    assert srv._file_marker_from_text(text) == "b.py"


def test_file_marker_ignores_non_marker_lines():
    assert srv._file_marker_from_text("###\n只有解释文字\n\n") == ""
    assert srv._file_marker_from_text("") == ""


@pytest.mark.parametrize("prefix", srv.FILE_MARKER_PREFIXES)
def test_file_marker_accepts_each_prefix(prefix):
    assert srv._file_marker_from_text(f"{prefix} pkg/x.py") == "pkg/x.py"


def test_split_by_file_marker_builds_multi_file_map():
    raw = (
        "### file: app/main.py\nimport os\n\nprint(os.name)\n"
        "### file: app/util.py\n\n\ndef f():\n    return 1\n"
        "### file: empty.py\n"
    )

    files = srv._split_by_file_marker(raw)

    assert files["app/main.py"] == "import os\n\nprint(os.name)"
    assert files["app/util.py"] == "def f():\n    return 1"
    # 只有标记没有正文的文件不产出，避免落一个空文件
    assert "empty.py" not in files


def test_split_by_file_marker_ignores_text_before_first_marker():
    assert srv._split_by_file_marker("前言\n### file: a.py\nx = 1") == {"a.py": "x = 1"}


# ─── JSON 契约 ───────────────────────────────────────────────────────


def test_json_output_reads_fenced_block():
    raw = '先说明一句：\n```json\n{"files": {"a.py": "x = 1"}}\n```\n完毕'

    assert srv._json_output(raw) == {"files": {"a.py": "x = 1"}}


def test_json_output_reads_plain_and_embedded_object():
    assert srv._json_output('{"code": "print(1)"}') == {"code": "print(1)"}
    assert srv._json_output('结果如下 {"code": "print(2)"} 以上') == {"code": "print(2)"}


def test_json_output_skips_file_marker_output():
    raw = '### file: a.py\n{"files": {"a.py": "x"}}'

    # 有 file 标记说明是"分段代码"而不是 JSON 契约，交给分段解析器
    assert srv._json_output(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "```json\nnot json\n```",
        "[1, 2, 3]",
        '{"other": 1}',
        "纯文本",
    ],
)
def test_json_output_returns_none_for_non_contract(raw):
    assert srv._json_output(raw) is None


def test_looks_like_json_contract_detects_common_shapes():
    assert srv._looks_like_json_contract('{"files": {}}')
    assert srv._looks_like_json_contract('{"code": "x"}')
    assert srv._looks_like_json_contract('```json\n{"files": {"a": "b"}}')
    # 非 json 围栏、或开头不是契约字段，都不算"声称是 JSON"
    assert not srv._looks_like_json_contract("```python\nprint(1)\n```")
    assert not srv._looks_like_json_contract("说明文字")


def test_parse_output_rejects_broken_json_contract():
    with pytest.raises(srv.MalformedAgentOutput, match="疑似 JSON 契约但解析失败"):
        srv._parse_output('{"files": {"a.py": "x = 1"', "code_agent")


# ─── 产物解析 ────────────────────────────────────────────────────────


def test_parse_output_plan_agent_keeps_text():
    assert srv._parse_output("  step1\nstep2  ", "plan_agent") == {"plan": "step1\nstep2"}


def test_parse_output_json_files_contract():
    raw = '```json\n{"files": {"a.py": "x"}, "language": "python"}\n```'

    assert srv._parse_output(raw, "code_agent") == {
        "files": {"a.py": "x"},
        "language": "python",
    }


def test_parse_output_json_code_contract_uses_fallback_language():
    assert srv._parse_output('{"code": "print(1)"}', "code_agent", "go") == {
        "code": "print(1)",
        "language": "go",
    }


def test_parse_output_review_and_doc_do_not_produce_files():
    assert srv._parse_output("审查意见", "review_agent") == {"review": "审查意见"}
    assert srv._parse_output("文档正文", "doc_agent") == {"documentation": "文档正文"}


def test_parse_output_splits_marker_only_output_into_files():
    raw = "### file: app/a.py\nx = 1\n### file: app/b.py\ny = 2"

    result = srv._parse_output(raw, "code_agent", "python")

    assert result["files"]["app/a.py"] == "x = 1"
    assert result["files"]["app/b.py"] == "y = 2"
    assert result["files"]["_language"] == "python"
    assert result["language"] == "python"


def test_parse_output_assigns_fenced_blocks_to_preceding_marker():
    raw = (
        "### file: app/main.py\n"
        "```python\nprint('main')\n```\n"
        "### file: tests/test_main.py\n"
        "```python\nassert True\n```\n"
    )

    result = srv._parse_output(raw, "test_agent")

    assert result["files"]["app/main.py"] == "print('main')"
    assert result["files"]["tests/test_main.py"] == "assert True"
    assert result["language"] == "python"


def test_parse_output_reads_marker_inside_fence():
    raw = "```python\n### file: pkg/mod.py\nvalue = 1\n```"

    result = srv._parse_output(raw, "code_agent")

    assert result["files"]["pkg/mod.py"] == "value = 1"


def test_parse_output_numbers_anonymous_fenced_blocks():
    raw = "```python\nprint(1)\n```\n```python\nprint(2)\n```\n```python\nprint(3)\n```"

    result = srv._parse_output(raw, "code_agent")

    # 第一段没有文件名时作为主产物，后续匿名块编号保存，内容不丢
    assert result["files"]["main.py"] == "print(1)"
    assert result["files"]["code_1.py"] == "print(2)"
    assert result["files"]["code_2.py"] == "print(3)"


def test_parse_output_single_fenced_block_without_marker():
    assert srv._parse_output("```typescript\nconst a = 1;\n```", "code_agent") == {
        "code": "const a = 1;",
        "language": "typescript",
    }
    assert srv._parse_output("```python\nassert 1\n```", "test_agent") == {
        "tests": "assert 1",
        "language": "python",
    }
    # 未知类型且没有文件标记时走兜底 code 字段，不臆造 files
    assert srv._parse_output("```text\n说明\n```", "custom_agent") == {"code": "说明"}


def test_parse_output_plain_text_by_agent_type():
    assert srv._parse_output("裸代码", "code_agent") == {"code": "裸代码", "language": "python"}
    assert srv._parse_output("裸测试", "test_agent", "go") == {"tests": "裸测试", "language": "go"}
    assert srv._parse_output("裸审查", "review_agent") == {"review": "裸审查"}
    assert srv._parse_output("裸文档", "doc_agent") == {"documentation": "裸文档"}
    assert srv._parse_output("裸计划", "plan_agent") == {"plan": "裸计划"}
    assert srv._parse_output("未知", "unknown_agent") == {"code": "未知", "language": "python"}


# ─── 响应信封 ────────────────────────────────────────────────────────


def _envelope(**overrides) -> srv.IoAEnvelope:
    base = {
        "msg_id": "m-1",
        "session_id": "s-1",
        "sender_id": "orchestrator",
        "receiver_id": "code_agent",
        "performative": "REQUEST",
        "content": {"description": "写个接口"},
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    base.update(overrides)
    return srv.IoAEnvelope(**base)


def test_build_response_envelope_swaps_peers_and_links_reply():
    env = _envelope()
    reply = srv._build_response_envelope(env, "INFORM", {"result": {"code": "x"}})

    assert reply["sender_id"] == "code_agent"
    assert reply["receiver_id"] == "orchestrator"
    assert reply["in_reply_to"] == "m-1"
    assert reply["performative"] == "INFORM"
    assert reply["content"] == {"result": {"code": "x"}}
    assert reply["msg_id"] != env.msg_id, "响应必须是新消息，不能复用请求 id"
    assert reply["timestamp"].endswith("+00:00"), "时间戳必须是带时区的 UTC"


# ─── 令牌 ────────────────────────────────────────────────────────────


def test_agent_auth_headers_priority(monkeypatch):
    monkeypatch.setenv("AGENT_TOKEN", "shared")
    monkeypatch.setenv("AGENT_API_TOKEN", "api")

    assert srv.agent_auth_headers() == {"X-Agent-Token": "shared"}

    srv.set_self_token(" self ")
    assert srv.agent_auth_headers() == {"X-Agent-Token": "self"}

    srv.set_self_token("")
    monkeypatch.delenv("AGENT_TOKEN")
    assert srv.agent_auth_headers() == {"X-Agent-Token": "api"}

    monkeypatch.delenv("AGENT_API_TOKEN")
    # 未配置令牌时不能发空头：空头会被后端当成"提供了错误令牌"
    assert srv.agent_auth_headers() == {}


# ─── 群协商发言 ──────────────────────────────────────────────────────


def test_json_object_of_accepts_direct_fenced_and_embedded():
    assert srv._json_object_of('{"a": 1}') == {"a": 1}
    assert srv._json_object_of('```json\n{"a": 2}\n```') == {"a": 2}
    assert srv._json_object_of('我认为 {"a": 3} 可以') == {"a": 3}


def test_json_object_of_returns_none_for_non_object():
    assert srv._json_object_of("不输出 JSON") is None
    assert srv._json_object_of("[1, 2]") is None
    assert srv._json_object_of('```json\n{bad json}\n``` && {') is None


def test_capability_text_flattens_declared_capabilities():
    caps = [
        "code_generation",
        {"name": "test_generation"},
        {"type": "review"},
        {"skill": "doc"},
        {"unknown": "x"},
        {"name": 123},
    ]

    assert srv._capability_text(caps) == "code_generation、test_generation、review、doc"


def test_capability_text_handles_missing_declaration():
    assert srv._capability_text(None) == "未声明"
    assert srv._capability_text([]) == "未声明"
    assert srv._capability_text("not-a-list") == "未声明"


def test_build_group_messages_formats_identity_and_phase():
    payload = {
        "phase": "negotiate",
        "profile": {"type": "code_agent", "capabilities": ["code_generation"],
                    "load": 2, "success_rate": 0.875},
        "task": "写服务",
        "nodes": [{"node_id": "n1"}],
        "transcript": [{"text": "我认领"}],
        "draft": {"n1": "agent-a"},
    }

    messages, phase = srv._build_group_messages(payload, "CodeAgent-01")

    assert phase == "negotiate"
    system, user = messages
    assert system["role"] == "system"
    assert "你的身份：CodeAgent-01（类型 code_agent）" in system["content"]
    assert "你声明的能力：code_generation" in system["content"]
    assert "你当前在跑的任务数：2；历史成功率：88%" in system["content"]
    context = json.loads(user["content"].split("\n", 1)[1])
    # help 以外的阶段不下发 help 字段，避免模型误判阶段
    assert context == {
        "phase": "negotiate",
        "task": "写服务",
        "nodes": [{"node_id": "n1"}],
        "transcript": [{"text": "我认领"}],
        "draft": {"n1": "agent-a"},
    }


def test_build_group_messages_without_history_and_with_help():
    payload = {"phase": "help", "profile": {"success_rate": None}, "help": {"node_id": "n9"}}

    messages, phase = srv._build_group_messages(payload, "DocAgent-01")

    assert phase == "help"
    assert "历史成功率：暂无记录" in messages[0]["content"]
    assert "你当前在跑的任务数：0" in messages[0]["content"]
    context = json.loads(messages[1]["content"].split("\n", 1)[1])
    assert context["help"] == {"node_id": "n9"}
    assert context["nodes"] == []
    assert context["draft"] == {}


def test_build_group_messages_defaults_to_assess_phase():
    _, phase = srv._build_group_messages({}, "X")

    assert phase == "assess"


def test_parse_group_reply_normalizes_fields():
    raw = (
        '```json\n{"action": "join", "speak": "我来", '
        '"claims": [{"node_id": "n1", "confidence": 0.9}], "yields": ["n2"]}\n```'
    )

    assert srv._parse_group_reply(raw) == {
        "action": "join",
        "text": "我来",
        "claims": [{"node_id": "n1", "confidence": 0.9}],
        "yields": ["n2"],
        "error": "",
    }


def test_parse_group_reply_accepts_dict_claims_and_str_yields():
    reply = srv._parse_group_reply('{"action":"propose","claims":{"n1":0.5},"yields":"n3"}')

    assert reply["claims"] == {"n1": 0.5}
    assert reply["yields"] == "n3"


def test_parse_group_reply_marks_non_json_as_silent():
    reply = srv._parse_group_reply("我不太确定")

    assert reply["action"] == "silent"
    assert reply["error"] == "回复不是 JSON 对象"
    assert reply["claims"] == []


def test_parse_group_reply_drops_illegal_field_types():
    reply = srv._parse_group_reply('{"action":"chat","text":123,"claims":"n1","yields":5}')

    # 形状不合法的字段归零，语义裁决留给后端群服务器
    assert reply["text"] == "123"
    assert reply["claims"] == []
    assert reply["yields"] == []


def test_silent_reply_shape():
    assert srv._silent_reply("phase=assess Boom") == {
        "action": "silent",
        "text": "",
        "claims": [],
        "yields": [],
        "error": "phase=assess Boom",
    }
