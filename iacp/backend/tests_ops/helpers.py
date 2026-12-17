"""测试辅助（不被 pytest 收集）。

智能体与运维脚本的真实边界是 HTTP / subprocess / SMTP；这里把它们换成
可检查的假实现，让用例既覆盖分支又不产生外网调用。
"""
from __future__ import annotations

import httpx


def patch_async_client(monkeypatch, module, handler):
    """把 ``module.httpx.AsyncClient`` 换成带 MockTransport 的真客户端工厂。

    module.httpx 就是 httpx 模块本身，patch 后在用例范围内全局生效，
    monkeypatch 退出时自动还原。
    """
    real = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)
    return real


def patch_sync_client(monkeypatch, module, handler):
    """同 ``patch_async_client``，用于同步 httpx.Client。"""
    real = httpx.Client

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "Client", factory)
    return real


class FakeContext:
    """可当 ``async with`` / ``with`` 用的最小上下文（返回自身）。"""

    def __init__(self, entered=None):
        self.value = entered

    def __enter__(self):
        return self if self.value is None else self.value

    def __exit__(self, *exc):
        return False

    async def __aenter__(self):
        return self if self.value is None else self.value

    async def __aexit__(self, *exc):
        return False
