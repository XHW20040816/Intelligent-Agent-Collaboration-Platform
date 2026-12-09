"""第十六轮：自愈/降级链路的两个"越救越死"的 bug。

问题 1（致命）：`AGENT_PROMPTS["code_agent"]` 里带了一段 JSON 示例
`{ "name": "my-project" }`，而 `_llm_fallback` 用 `str.format()` 渲染模板。
format 会把 `{ "name": "my-project" }` 当占位符名，抛
`KeyError: ' "name"'`。于是：

- 无 code_agent 在线时（演示最常见的情况），任何一个代码节点走到 LLM 兜底
  立刻炸掉；
- 降级链 `full_cycle → code_agent → LLM` 的最后一级永远不可用；
- 异常被自愈编排器吞掉，子任务只剩一句"自愈失败"，看不出根因。

问题 2：`AdaptiveParams.simplify_prompt` 把 prompt 截到 500 / 200 字符。
code_agent 的 prompt 有 519 字符，且任务描述在末尾 —— 第 2 次重试时模型拿到的
只剩开场白，根本不知道要做什么。"自愈重试"因此比首次更差。

修复：用 `render_prompt` 只替换已知占位符；`simplify_prompt` 只追加指令不截断。
"""
import inspect
import sys

import pytest

sys.path.insert(0, ".")


# ─── render_prompt ──────────────────────────────────────────────────


def test_code_agent_prompt_renders_without_keyerror():
    """回归守卫：带 JSON 示例的模板必须能渲染（以前这里 KeyError）。"""
    from app.core.execution_engine import AGENT_PROMPTS, build_agent_prompt

    assert '{ "name": "my-project" }' in AGENT_PROMPTS["code_agent"]
    prompt = build_agent_prompt(
        "code_agent", "实现登录接口", "做一个账号系统", language="python"
    )
    assert "实现登录接口" in prompt
    assert "做一个账号系统" in prompt
    # JSON 示例原样保留（不是被当成占位符吃掉）
    assert '{ "name": "my-project" }' in prompt


def test_all_agent_types_render():
    from app.core.execution_engine import AGENT_PROMPTS, build_agent_prompt

    for atype in AGENT_PROMPTS:
        prompt = build_agent_prompt(atype, "任务X", "上下文Y", language="python")
        assert isinstance(prompt, str) and "任务X" in prompt
        # 不允许残留未替换的语言约束占位符
        assert "language_constraint" not in prompt


def test_render_prompt_keeps_unknown_braces():
    from app.core.execution_engine import render_prompt

    out = render_prompt('示例 { "a": 1 } 与 {unknown} 和 {description}', description="D")
    assert out == '示例 { "a": 1 } 与 {unknown} 和 D'


def test_render_prompt_does_not_rescan_substituted_values():
    """描述里自带花括号时不能被二次替换（format 的经典坑）。"""
    from app.core.execution_engine import render_prompt

    out = render_prompt("{description}", description="用 {task_context} 占位")
    assert out == "用 {task_context} 占位"


def test_llm_fallback_uses_render_prompt():
    """静态守卫：兜底路径不能再退回 str.format。"""
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._execute_subtask)
    assert "build_agent_prompt(" in src
    assert "prompt_template.format(" not in src


# ─── simplify_prompt ────────────────────────────────────────────────


def test_retry_prompt_keeps_task_description():
    """第 2 次重试时任务描述必须还在 —— 否则模型只能瞎写。"""
    from app.core.execution_engine import build_agent_prompt
    from app.core.self_healing import AdaptiveParams

    base = build_agent_prompt(
        "code_agent", "实现登录接口并用 pytest 覆盖", "账号系统", language="python"
    )
    for attempt in (1, 2, 3):
        retried = AdaptiveParams.simplify_prompt(base, attempt)
        assert "实现登录接口并用 pytest 覆盖" in retried
        assert "账号系统" in retried
        # 模板骨架（文件标记格式）不能被截断掉
        assert "### file:" in retried


# ─── 失败原因不再被吞掉 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_healing_failure_message_carries_root_cause(monkeypatch):
    from app.core import self_healing as sh

    async def _no_agents(db, owner_id=""):
        return []

    async def _agent_never_called(*args, **kwargs):
        raise AssertionError("没有候选 Agent，不应该走到这里")

    async def _bad_llm(atype, attempt):
        raise KeyError("模板渲染失败")

    monkeypatch.setattr(
        "app.services.agent_service.list_online_agents", _no_agents
    )

    with pytest.raises(RuntimeError) as ei:
        await sh.self_healing_execute(
            primary_agent_id=None,
            agent_type="code_agent",
            db=None,
            execute_with_agent=_agent_never_called,
            execute_llm_fallback=_bad_llm,
            task_id="",
        )

    msg = str(ei.value)
    assert "自愈失败" in msg
    # 根因必须出现在消息里，而不是只有一句"自愈失败"
    assert "KeyError" in msg and "模板渲染失败" in msg


# ─── LLM 返回「围栏里的 JSON」不能被当成代码 ────────────────────────


def test_fenced_json_is_parsed_as_files():
    """模型把 JSON 包在 ```json 围栏里时，不能整段当代码写进 .py。"""
    from app.core.execution_engine import _parse_output

    raw = '```json\n{"files": {"app/main.py": "print(1)"}, "language": "python"}\n```'
    out = _parse_output(raw, "code_agent")
    assert out.get("files") == {"app/main.py": "print(1)"}
    assert "code" not in out


def test_fenced_json_with_chatter_around_it():
    from app.core.execution_engine import _parse_output

    raw = (
        '好的，以下是代码：\n```json\n{"files": {"main.py": "print(1)"}}\n```\n'
        "如果需要其它功能请告诉我。"
    )
    out = _parse_output(raw, "code_agent")
    assert out.get("files") == {"main.py": "print(1)"}


def test_plain_json_code_field():
    from app.core.execution_engine import _parse_output

    out = _parse_output('{"code": "print(1)", "language": "python"}', "code_agent")
    assert out["code"] == "print(1)"


def test_file_marker_response_is_not_hijacked_by_json_block():
    """真实代码响应里常有 ```json 的 package.json 块，不能被当成整个信封。"""
    from app.core.execution_engine import _parse_output

    raw = (
        "### file: main.py\n```python\nprint(1)\n```\n\n"
        '### file: package.json\n```json\n{ "name": "demo" }\n```\n'
    )
    out = _parse_output(raw, "code_agent")
    files = out.get("files", {})
    assert {"main.py", "package.json"} <= set(files)
    assert files["main.py"].strip() == "print(1)"


def test_agent_server_has_same_parser_fix():
    """静态守卫：Agent 侧那份 _parse_output 副本也要同步修复。"""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2]
        / "agents" / "shared" / "agent_server.py"
    ).read_text(encoding="utf-8")
    assert "def _json_output(" in src
    assert 'raw.startswith("{") and raw.endswith("}")' not in src
