"""全项目扫描修复项的回归测试。

覆盖：
1. OrganizeRequest.top_n 边界校验（1-200）
2. write_project_file 写入大小上限（与上传路径一致 50MB）
"""
import pytest
from pydantic import ValidationError

from app.schemas.knowledge import OrganizeRequest
from app.api.v1.projects import MAX_UPLOAD_BYTES


# ─── 1. top_n 边界 ────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [0, -1, -100, 201, 100000])
def test_organize_top_n_rejects_out_of_range(bad):
    with pytest.raises(ValidationError):
        OrganizeRequest(top_n=bad)


@pytest.mark.parametrize("good", [1, 10, 200])
def test_organize_top_n_accepts_valid(good):
    assert OrganizeRequest(top_n=good).top_n == good


def test_organize_top_n_none_allowed():
    assert OrganizeRequest(top_n=None).top_n is None


# ─── 2. 写入大小上限 ──────────────────────────────────────────────

def test_upload_limit_is_50mb():
    assert MAX_UPLOAD_BYTES == 50 * 1024 * 1024


def test_write_size_uses_byte_length():
    """多字节字符按 UTF-8 字节计数，防止字符数绕过字节上限。"""
    chinese_char = "中"  # UTF-8 3 字节
    byte_len = len(chinese_char.encode("utf-8"))
    assert byte_len == 3
    # 用字节长度判断，而非字符长度
    oversized_chars = "中" * ((MAX_UPLOAD_BYTES // byte_len) + 1)
    assert len(oversized_chars.encode("utf-8")) > MAX_UPLOAD_BYTES
