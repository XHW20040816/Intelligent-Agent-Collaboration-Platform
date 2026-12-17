"""向量栈是可选依赖：缺失时核心链路必须仍可导入、按降级处理。

背景：``execution_engine → knowledge_base → rag`` 曾在 rag.py 顶层
``import chromadb`` / ``from sentence_transformers import SentenceTransformer``，
后果是整个 API/Worker 进程启动即加载 torch，而且未装向量栈的环境连
``import app`` 都失败——轻量单测无法收集。这几条用例把"可选"钉死在测试里，
防止以后有人把导入挪回文件头。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.core import rag

BACKEND_DIR = Path(__file__).resolve().parents[1]


def test_vector_stack_probe_does_not_import_heavy_module():
    """探测函数只做 find_spec，不触发模块加载（探测前后 sys.modules 不变）。"""
    if not rag.vector_stack_available():
        pytest.skip("本环境未安装向量栈，探测结果无从对比")
    before = set(sys.modules)
    assert rag.vector_stack_missing() == []
    assert rag.vector_stack_available() is True
    # 只允许探测本身带来的新模块（不含 chromadb / sentence_transformers）
    added = set(sys.modules) - before
    assert not [m for m in added if m.split(".")[0] in ("chromadb", "sentence_transformers")]


def test_vector_stack_missing_reports_absent_module(monkeypatch):
    real_find_spec = rag.importlib.util.find_spec

    def fake_find_spec(name, package=None):
        if name == "chromadb":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(rag.importlib.util, "find_spec", fake_find_spec)
    assert rag.vector_stack_missing() == ["chromadb"]
    assert rag.vector_stack_available() is False


def test_vector_stack_missing_tolerates_broken_parent_package(monkeypatch):
    """父包损坏 / 同名模块冲突时 find_spec 会抛异常，视同缺失。"""

    def broken_find_spec(name, package=None):
        raise ImportError("父包损坏")

    monkeypatch.setattr(rag.importlib.util, "find_spec", broken_find_spec)
    assert rag.vector_stack_missing() == ["chromadb", "sentence_transformers"]


def test_get_model_degrades_when_embedding_backend_missing(monkeypatch):
    def explode():
        raise ImportError("No module named 'sentence_transformers'")

    monkeypatch.setattr(rag, "get_embedding_model", explode)
    with pytest.raises(rag.RagUnavailable) as excinfo:
        rag._get_model()
    assert "sentence_transformers" in str(excinfo.value)
    assert "降级" in str(excinfo.value)


def test_get_collection_degrades_when_chromadb_missing(monkeypatch):
    """chromadb 在导入期被屏蔽时，取集合应抛 RagUnavailable 而不是裸 ImportError。"""
    saved = {
        name: module
        for name, module in list(sys.modules.items())
        if name == "chromadb" or name.startswith("chromadb.")
    }
    for name in saved:
        sys.modules.pop(name, None)

    class _Blocker:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "chromadb" or fullname.startswith("chromadb."):
                raise ImportError("blocked by test")
            return None

    monkeypatch.setattr(sys, "meta_path", [_Blocker(), *sys.meta_path])
    # 延迟绑定缓存清空，否则会沿用已注入的替身
    monkeypatch.setattr(rag, "chromadb", None)
    monkeypatch.setattr(rag, "Settings", None)
    monkeypatch.setattr(rag, "_client", None)
    monkeypatch.setattr(rag, "_collection", None)
    monkeypatch.setattr(rag, "_cached_generation", None)
    try:
        with pytest.raises(rag.RagUnavailable) as excinfo:
            rag._get_collection(verify_generation=False)
        assert "chromadb" in str(excinfo.value)
    finally:
        sys.modules.update(saved)


@pytest.mark.parametrize("blocked", ["chromadb", "sentence_transformers"])
def test_core_import_chain_survives_without_vector_stack(blocked):
    """子进程里屏蔽向量栈后，执行引擎仍必须导入成功（P1 的回归护栏）。

    用子进程而不是 in-process 打桩：只有全新的解释器才能证明"文件头没有
    顶层导入"，in-process 时模块已在 sys.modules 里，屏蔽是假阴性。
    """
    script = f"""
import sys

BLOCKED = {blocked!r}

class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == BLOCKED or fullname.startswith(BLOCKED + "."):
            raise ImportError("blocked: " + fullname)
        return None

sys.meta_path.insert(0, _Blocker())
import app.core.execution_engine  # noqa: F401
import app.core.knowledge_base  # noqa: F401
from app.core import rag
assert rag.vector_stack_available() is False, "屏蔽后仍报告可用"
print("IMPORT_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"导入失败：\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "IMPORT_OK" in proc.stdout
