"""build_changes 字段级 diff 专项测试（mutmut runner 的测试集）。

覆盖两类实现：
- real：app/core/audit.py 的真实 build_changes（保证常规 CI 覆盖）；
- mutation-copy：scripts/mutation_target_audit.py 的逐字副本（mutmut
  paths_to_mutate 指向该副本文件，副本上的断言负责杀死变异体）。

覆盖点：无差异返回空 / None 入参、before-after 均记录、字段并集、
fields 过滤、fields=None 时按并集排序、值相等跳过、redact 掩码 *** 与
redacted=True、redact 空值掩码为空串、redact 无差异不记录、redact=None 不掩码。
"""
import importlib.util
from pathlib import Path

import pytest

from app.core.audit import build_changes as real_build_changes

TARGET_PATH = Path(__file__).resolve().parents[1] / "scripts" / "mutation_target_audit.py"


def _load_mutation_target():
    spec = importlib.util.spec_from_file_location("mutation_target_audit", TARGET_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_changes


@pytest.fixture(params=["real", "mutation-copy"], ids=["real", "mutation-copy"])
def build_changes(request):
    if request.param == "real":
        return real_build_changes
    return _load_mutation_target()


def test_none_inputs_return_empty(build_changes):
    assert build_changes(None, None) == {}
    assert build_changes(None, {"a": 1}) == {"a": {"before": None, "after": 1}}


def test_no_difference_returns_empty(build_changes):
    assert build_changes({"a": 1, "b": "x"}, {"a": 1, "b": "x"}) == {}


def test_records_before_and_after(build_changes):
    result = build_changes({"name": "old", "status": "draft"}, {"name": "new", "status": "draft"})
    assert result["name"] == {"before": "old", "after": "new"}
    assert "status" not in result


def test_union_of_keys_recorded(build_changes):
    """仅出现在单侧的字段也必须记录（并集语义，缺侧记 None）。"""
    result = build_changes({"only_before": 1}, {"only_after": 2})
    assert result["only_before"] == {"before": 1, "after": None}
    assert result["only_after"] == {"before": None, "after": 2}


def test_fields_none_uses_sorted_union(build_changes):
    """fields 未指定时按排序后的字段并集输出，顺序确定。"""
    result = build_changes({"b": 1, "a": 2}, {"c": 3})
    assert list(result.keys()) == ["a", "b", "c"]


def test_fields_filter(build_changes):
    result = build_changes({"a": 1, "b": 2, "c": 3}, {"a": 10, "b": 20, "c": 30}, fields=["a"])
    assert result == {"a": {"before": 1, "after": 10}}


def test_fields_empty_records_nothing(build_changes):
    assert build_changes({"a": 1}, {"a": 2}, fields=[]) == {}


def test_equal_values_skipped_even_in_fields(build_changes):
    """fields 显式列出也不记录相等字段（排在前面的相等字段不能挡住后面的差异）。"""
    result = build_changes({"a": 1, "b": 1}, {"a": 1, "b": 2}, fields=["a", "b"])
    assert result == {"b": {"before": 1, "after": 2}}


def test_redact_masks_values(build_changes):
    result = build_changes(
        {"password": "old-secret", "nickname": "a"},
        {"password": "new-secret", "nickname": "b"},
        redact={"password"},
    )
    assert result["password"] == {"before": "***", "after": "***", "redacted": True}
    assert result["nickname"] == {"before": "a", "after": "b"}


def test_redact_empty_value_masks_as_empty_string(build_changes):
    """空值侧掩码为空串而不是 ***，避免把“清空”误报成“改成未知值”。"""
    assert build_changes({"password": "x"}, {"password": ""}, redact={"password"}) == {
        "password": {"before": "***", "after": "", "redacted": True}
    }
    assert build_changes({"password": ""}, {"password": "y"}, redact={"password"}) == {
        "password": {"before": "", "after": "***", "redacted": True}
    }


def test_redact_without_change_not_listed(build_changes):
    assert build_changes({"password": "same"}, {"password": "same"}, redact={"password"}) == {}


def test_redact_on_missing_side(build_changes):
    result = build_changes({"secret": None}, {"secret": "v"}, redact={"secret"})
    assert result["secret"] == {"before": "", "after": "***", "redacted": True}


def test_redact_none_means_no_masking(build_changes):
    result = build_changes({"password": "a"}, {"password": "b"}, redact=None)
    assert result["password"] == {"before": "a", "after": "b"}
