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


@pytest.fixture(autouse=True)
def _reset_submit_quota():
    """清空真实 Redis 中的提交配额，避免重复跑全量时累计到 20 次上限。"""
    try:
        import redis

        client = redis.Redis.from_url(settings.redis_url, decode_responses=True, protocol=2)
        keys = list(client.scan_iter("ratelimit:sw:submit:*")) + list(client.scan_iter("submit:*"))
        if keys:
            client.delete(*keys)
        client.close()
    except Exception:
        # Redis 不可用时业务侧已有内存兜底，测试不因清理失败中断。
        pass
    yield
