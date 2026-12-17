"""覆盖率补充：Pro 扩展的确定性判定与 Neo4j 关闭分支。

不连接 Neo4j/AutoGen/CrewAI，只验证降级路径与纯函数判定，
这些分支在生产未启用扩展时同样会走到。
"""
from types import SimpleNamespace

import pytest

from app.config import settings
from app.pro import extensions


def test_verdict_helpers():
    assert extensions._is_negative_verdict("REJECTED: reasons")
    assert extensions._is_negative_verdict("不通过")
    assert extensions._is_positive_verdict("APPROVED")
    assert extensions._is_positive_verdict("结论：通过")


def test_review_accepted_cases():
    assert extensions._review_accepted("## 结论：APPROVED")
    assert not extensions._review_accepted("## 结论：NOT APPROVED")
    assert not extensions._review_accepted("需要修订")
    # 否定词在正文、结论句肯定：应以结论句为准
    assert extensions._review_accepted("暂不包含登录\n## 结论：APPROVED")
    # 没有结论句时用最后一行
    assert extensions._review_accepted("问题描述\n最终判定：通过")


def test_review_verdict_prefers_json_dimensions():
    assert extensions._review_verdict(
        '{"accepted": true, "dimensions": {"correctness": true}}',
        required_dimensions=["correctness"],
    )
    assert not extensions._review_verdict(
        '{"accepted": true, "dimensions": {"correctness": false}}',
        required_dimensions=["correctness"],
    )
    # 缺项不等于显式 false：当前实现只在维度被明确标 false 时否决
    assert extensions._review_verdict(
        '{"accepted": true, "dimensions": {"correctness": true}}',
        required_dimensions=["security"],
    )
    assert extensions._review_verdict("结论：通过")


def test_extract_json_block_and_slug():
    assert extensions._extract_json_block('说明\n{"a": 1}\n结束') == {"a": 1}
    assert extensions._extract_json_block("not json") is None
    assert extensions._extract_json_block("") is None
    assert extensions._extract_json_block("[1, 2]") is None
    assert extensions._slug("My Project: Demo!") == "my-project-demo"
    assert extensions._slug("项目") == "document"


def test_usage_and_transcript_from_autogen_messages():
    messages = [
        SimpleNamespace(models_usage=SimpleNamespace(prompt_tokens=3, completion_tokens=5)),
        SimpleNamespace(models_usage=None),
        SimpleNamespace(models_usage=SimpleNamespace(prompt_tokens=None, completion_tokens=2)),
    ]
    assert extensions._usage_from_autogen_messages(messages) == {
        "prompt_tokens": 3,
        "completion_tokens": 7,
    }

    transcript = extensions._transcript_from_autogen_messages(
        [SimpleNamespace(source="planner", content={"k": 1})]
    )
    assert transcript[0]["source"] == "planner"
    assert isinstance(transcript[0]["content"], str)


def test_availability_helpers_do_not_raise():
    assert isinstance(extensions.neo4j_available(), bool)
    assert isinstance(extensions.autogen_available(), bool)
    assert isinstance(extensions.crewai_available(), bool)


@pytest.mark.asyncio
async def test_neo4j_disabled_branches(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_enabled", False)

    assert (await extensions.sync_ontology_event({"concept_id": "c1"}))["status"] == "skipped"
    assert (await extensions.trace_concept("c1"))["enabled"] is False
    assert (await extensions.related_concepts("a", "b"))["paths"] == []
    assert (await extensions.project_concepts("p1"))["enabled"] is False
    assert (await extensions.sync_task_event({"task_id": "t1"}))["status"] == "skipped"
    assert (await extensions.task_graph("t1"))["enabled"] is False
    assert (await extensions.file_impact("f.py"))["enabled"] is False
    assert (await extensions.graph_context_for_concepts(["c1"]))["enabled"] is False
    assert (await extensions.rebuild_graph_projection())["enabled"] is False
