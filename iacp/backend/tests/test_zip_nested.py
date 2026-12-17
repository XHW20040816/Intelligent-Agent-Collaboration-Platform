"""ZIP 内容级检测：嵌套归档递归深度与可执行魔数。"""
import io
import zipfile

import pytest
from fastapi import HTTPException

from app.services.zip_inspect import inspect_zip_safety


def _make_zip(entries: dict, path) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def test_plain_zip_passes(tmp_path):
    target = tmp_path / "plain.zip"
    _make_zip({"src/main.py": "print('hi')", "README.md": "hello"}, target)
    findings = inspect_zip_safety(target)
    assert findings["max_depth"] == 0
    assert not findings["executables"]


def test_nested_zip_within_depth_passes(tmp_path):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("inner.txt", "ok")
    target = tmp_path / "nested.zip"
    _make_zip({"inner.zip": inner.getvalue()}, target)
    findings = inspect_zip_safety(target, max_depth=2)
    assert findings["max_depth"] == 1


def test_nested_zip_too_deep_rejected(tmp_path):
    # 四层嵌套（outer→l1→l2→l3）：超过 max_depth=2
    level3 = io.BytesIO()
    with zipfile.ZipFile(level3, "w") as zf:
        zf.writestr("deep.txt", "bomb")
    level2 = io.BytesIO()
    with zipfile.ZipFile(level2, "w") as zf:
        zf.writestr("l2.zip", level3.getvalue())
    level1 = io.BytesIO()
    with zipfile.ZipFile(level1, "w") as zf:
        zf.writestr("l1.zip", level2.getvalue())
    target = tmp_path / "outer.zip"
    _make_zip({"l1.zip": level1.getvalue()}, target)
    with pytest.raises(HTTPException) as exc:
        inspect_zip_safety(target, max_depth=2)
    assert "嵌套层级超过上限" in exc.value.detail


def test_executable_magic_rejected(tmp_path):
    target = tmp_path / "exe.zip"
    _make_zip({"innocent.txt": b"MZfake-pe-payload"}, target)
    with pytest.raises(HTTPException) as exc:
        inspect_zip_safety(target)
    assert "可执行内容" in exc.value.detail


def test_executable_in_nested_zip_rejected(tmp_path):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("run.txt", b"\x7fELF-payload")
    target = tmp_path / "nested-exe.zip"
    _make_zip({"wrap.zip": inner.getvalue()}, target)
    with pytest.raises(HTTPException) as exc:
        inspect_zip_safety(target, max_depth=3)
    assert "可执行内容" in exc.value.detail
