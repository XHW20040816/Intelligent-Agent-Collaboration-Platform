"""Agent 归属隔离：授标、协商、自愈候选不能跨租户。

Agent 是用户私有资源（owner_id），全局 Agent 用 owner_id=NULL 表示。
只修 API 列表不够——执行链路四处查询也必须带同样的作用域。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete

from app.core.agent_scope import agent_visible_to
from app.db import async_session
from app.models.agent import Agent
from app.services.agent_service import list_online_agents

APP = Path(__file__).resolve().parents[1] / "app"


def _agent(agent_id: str, name: str, owner_id: str | None) -> Agent:
    return Agent(
        id=agent_id,
        name=name,
        type="code_agent",
        endpoint="http://127.0.0.1:1",
        status="online",
        owner_id=owner_id,
        last_heartbeat=datetime.now(timezone.utc).replace(tzinfo=None),
    )


def test_agent_visible_to_allows_owner_and_global_only():
    class Row:
        def __init__(self, owner_id):
            self.owner_id = owner_id

    assert agent_visible_to(Row("u-a"), "u-a") is True
    assert agent_visible_to(Row(None), "u-a") is True
    assert agent_visible_to(Row("u-b"), "u-a") is False
    assert agent_visible_to(Row(None), "") is True
    assert agent_visible_to(Row("u-b"), "") is False
    assert agent_visible_to(None, "u-a") is False


@pytest.mark.asyncio
async def test_list_online_agents_filters_other_tenants(seed_users):
    admin, normal = seed_users
    suffix = uuid.uuid4().hex[:8]
    ids = {
        "admin": f"agent-admin-{suffix}",
        "normal": f"agent-normal-{suffix}",
        "global": f"agent-global-{suffix}",
    }
    try:
        async with async_session() as db:
            db.add_all([
                _agent(ids["admin"], "admin-agent", admin.id),
                _agent(ids["normal"], "normal-agent", normal.id),
                _agent(ids["global"], "global-agent", None),
            ])
            await db.commit()

        async with async_session() as db:
            visible = await list_online_agents(db, owner_id=admin.id)
        visible_ids = {item["id"] for item in visible}
        assert ids["admin"] in visible_ids
        assert ids["global"] in visible_ids
        assert ids["normal"] not in visible_ids

        async with async_session() as db:
            visible = await list_online_agents(db, owner_id=normal.id)
        visible_ids = {item["id"] for item in visible}
        assert ids["normal"] in visible_ids
        assert ids["global"] in visible_ids
        assert ids["admin"] not in visible_ids
    finally:
        async with async_session() as db:
            await db.execute(delete(Agent).where(Agent.id.in_(ids.values())))
            await db.commit()


def test_assignment_paths_use_owner_scope():
    """锁住四条执行链路：授标、群协商、群求助、自愈故障转移。"""
    checks = {
        "services/task_service.py": "agent_owner_scope",
        "core/group_negotiation": "agent_owner_scope",
        "services/agent_service.py": "agent_owner_scope",
        "core/execution_engine": "agent_visible_to",
    }
    for rel, needle in checks.items():
        path = APP / rel
        if path.is_dir():  # 拆成包后逐个文件扫，别让某个子模块悄悄漏掉归属过滤
            sources = [p.read_text(encoding="utf-8") for p in sorted(path.rglob("*.py"))]
        else:
            sources = [path.read_text(encoding="utf-8")]
        assert any(needle in s for s in sources), f"{rel} 缺少 Agent 归属过滤/二次校验"
