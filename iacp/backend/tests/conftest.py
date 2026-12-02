"""全局测试夹具。

单元测试不触发真实 Docker 调用（探测守护进程、构建镜像）：把容器隔离
固定为 off。容器行为本身由 test_round32 里打桩的用例覆盖。
"""
from __future__ import annotations

import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def _no_docker_in_tests(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "off")
