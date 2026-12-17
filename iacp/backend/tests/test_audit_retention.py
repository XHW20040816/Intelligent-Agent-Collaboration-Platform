"""审计日志：集中采集 sink、保留期自动清理与清理后的链完整性。"""
import json
from datetime import timedelta

import pytest

from app.config import settings
from app.core import audit
from app.core.audit import _append_sink, _sink_line
from app.core.time_utils import utcnow
from app.db import async_session
from app.models.audit_log import AuditLog
from app.services import audit_chain
from app.services.maintenance import run_audit_purge


def _row(action="TEST action", detail="{}"):
    row = AuditLog(
        actor_id="u1",
        actor_name="tester",
        actor_role="admin",
        action=action,
        target_type="test",
        target_id="t1",
        detail=detail,
        status_code=200,
        ip="127.0.0.1",
        request_id="req-1",
        prev_hash="p" * 64,
        hash="h" * 64,
    )
    row.id = "row-1"
    row.created_at = utcnow()
    return row


def test_sink_line_is_single_json_with_chain_fields():
    line = _sink_line(_row(detail='{"k": "v"}'))
    assert line.endswith("\n")
    payload = json.loads(line)
    assert payload["action"] == "TEST action"
    assert payload["prev_hash"] == "p" * 64 and payload["hash"] == "h" * 64
    assert payload["detail"] == '{"k": "v"}'


def test_append_sink_rotates_when_exceeding_limit(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("x" * 50, encoding="utf-8")
    _append_sink(str(path), "line-a\n", max_bytes=10)
    # 旧文件被轮转成 .1，新文件只含本条
    assert (tmp_path / "audit.jsonl.1").read_text(encoding="utf-8") == "x" * 50
    assert path.read_text(encoding="utf-8") == "line-a\n"


def test_append_sink_failure_is_swallowed(tmp_path):
    # 目录不存在且路径非法：采集是旁路，不能抛异常打断审计入库
    _append_sink(str(tmp_path / "missing" / "a" / "audit.jsonl"), "x\n", 0)
    # 目录会被自动创建，这里只断言不抛异常


@pytest.mark.asyncio
async def test_record_writes_sink_file(tmp_path, monkeypatch):
    sink = tmp_path / "audit-sink.jsonl"
    monkeypatch.setattr(settings, "audit_sink_path", str(sink))
    async with async_session() as db:
        await audit.record(
            db,
            actor_id="u1",
            actor_name="tester",
            actor_role="admin",
            action="SINK test",
            target_type="test",
            target_id="t1",
            detail={"k": "v"},
        )
    lines = sink.read_text(encoding="utf-8").strip().splitlines()
    assert lines, "sink 文件应至少有一行"
    payloads = [json.loads(line) for line in lines]
    assert any(p["action"] == "SINK test" and p["hash"] for p in payloads)


@pytest.mark.asyncio
async def test_run_audit_purge_truncates_and_keeps_chain_verifiable():
    async with async_session() as db:
        # 本用例断言"fresh 紧接 old"，前提是链尾就是 old；同一会话里前序
        # 用例写过的审计行会改变链尾，所以先清空日志与 purge 锚点，让本
        # 用例自带确定的初始状态（测试库才会跑，正式库有独立检查）。
        from sqlalchemy import delete

        from app.models.config import SystemConfig

        await db.execute(delete(AuditLog))
        await db.execute(delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY))
        await db.commit()

        old = await audit.record(
            db,
            actor_id="u1",
            actor_name="tester",
            actor_role="admin",
            action="OLD test",
            target_type="test",
            target_id="old",
            detail={"n": 1},
        )
        # 先按链序写入第二条（此时链尾是 old），再回拨 old 的时间：
        # 否则 seal 会按 created_at 找链尾，把新区块接到别的行后面。
        fresh = await audit.record(
            db,
            actor_id="u1",
            actor_name="tester",
            actor_role="admin",
            action="FRESH test",
            target_type="test",
            target_id="fresh",
            detail={"n": 2},
        )
        old_created_at = old.created_at
        old_created_at = old_created_at - timedelta(days=30)
        old.created_at = old_created_at
        await db.commit()
        fresh_id = fresh.id

    # 旧行必须落在哈希链上，才能验证"截断后锚点续接"
    assert fresh.prev_hash == old.hash

    result = await run_audit_purge(days=1, force=True)
    assert result.get("deleted", 0) >= 1

    async with async_session() as db:
        remaining = (await db.execute(__import__("sqlalchemy").select(AuditLog))).scalars().all()
        assert all(r.id != old.id for r in remaining)
        assert any(r.id == fresh_id for r in remaining)
        # 截断后锚点续接，链仍然可验证（否则保留期清理会自证"日志被篡改"）
        verdict = await audit_chain.verify(db)
        assert verdict["valid"] is True, verdict


@pytest.mark.asyncio
async def test_run_audit_purge_respects_disabled_switch():
    from app.services import maintenance

    maintenance._LAST_AUDIT_PURGE["monotonic"] = 0.0
    settings_backup = settings.audit_purge_enabled
    settings.audit_purge_enabled = False
    try:
        assert await run_audit_purge(days=1) == {}
    finally:
        settings.audit_purge_enabled = settings_backup
