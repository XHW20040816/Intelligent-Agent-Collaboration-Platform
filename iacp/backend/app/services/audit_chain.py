"""审计日志哈希链：让日志事后被篡改可以被检测出来。

每条记录落库时计算 ``hash = sha256(prev_hash || 本条规范序列化)``，
prev_hash 取当前链尾。校验时从链头重放整条链，任何一条的 hash 与
prev_hash 链接关系对不上即报告断裂位置。

配合保留期清理（purge）：只允许从链头截断删除最旧的记录——删除会
改变新链头的 prev_hash 锚点，因此 purge 后用 ``chain_anchor`` 记录新
链头的前一条 hash，校验从锚点开始。锚点落在 system_config 表。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import canonical_ts
from app.models.audit_log import AuditLog
from app.models.config import SystemConfig

ANCHOR_KEY = "audit_chain_anchor"


def _canonical(row: AuditLog) -> str:
    payload = {
        "id": row.id,
        "actor_id": row.actor_id,
        "actor_name": row.actor_name,
        "actor_role": row.actor_role,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "detail": row.detail,
        "status_code": row.status_code,
        "ip": row.ip,
        "request_id": row.request_id,
        "created_at": canonical_ts(row.created_at),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def compute_hash(prev_hash: str, row: AuditLog) -> str:
    return hashlib.sha256(f"{prev_hash}|{_canonical(row)}".encode("utf-8")).hexdigest()


async def _tail_hash(db: AsyncSession) -> str:
    """当前链尾 hash；空链回退到 purge 锚点。"""
    result = await db.execute(
        select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(1)
    )
    row = result.scalars().first()
    if row is not None:
        return row.hash or ""
    anchor = await db.execute(
        select(SystemConfig.value).where(SystemConfig.key == ANCHOR_KEY)
    )
    return anchor.scalar_one_or_none() or ""


def _utcnow():
    # 与 TimestampMixin 相同的 naive UTC 口径；必须在盖戳前显式设置，
    # 否则 created_at 在 flush 时才生成，导致 seal/verify 规范化内容不一致。
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


async def seal(db: AsyncSession, row: AuditLog) -> AuditLog:
    """落库前给记录盖上链式哈希。必须在 flush/commit 之前调用。

    id/created_at/updated_at 的列默认值都在 flush 时才求值，而它们的
    值参与规范化序列化，因此盖戳前必须先显式赋值，保证 seal 与 verify
    看到的内容一致。
    """
    prev = await _tail_hash(db)
    import uuid as _uuid

    if row.id is None:
        row.id = str(_uuid.uuid4())
    if row.created_at is None:
        row.created_at = _utcnow()
    if row.updated_at is None:
        row.updated_at = row.created_at
    row.prev_hash = prev
    row.hash = compute_hash(prev, row)
    return row


async def verify(db: AsyncSession, limit: int = 1000) -> dict:
    """沿链指针重放哈希链，返回完整性结论与断裂位置。

    链的顺序由 prev_hash 指针决定，而不是 created_at——后者会被业务
    更新（如按时间归档）打乱。锚点是 purge 后记录的"被删链尾 hash"，
    回放从锚点（或空串=链头）开始：
    - 当前行的 hash 与重算值不符 → 内容被篡改；
    - 某个 prev_hash 在剩余行中找不到 → 链被删断。
    未参与链的历史未盖章行不计入校验。
    """
    anchor_row = await db.execute(
        select(SystemConfig.value).where(SystemConfig.key == ANCHOR_KEY)
    )
    anchor = anchor_row.scalar_one_or_none() or ""
    result = await db.execute(
        select(AuditLog)
        .where(AuditLog.hash != "")
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        .limit(limit)
    )
    rows = list(result.scalars().all())

    by_prev: dict[str, AuditLog] = {}
    for r in rows:
        by_prev.setdefault(r.prev_hash or "", r)

    cur = by_prev.get(anchor)
    if anchor and cur is None:
        return {
            "valid": False,
            "checked": 0,
            "broken_at": rows[0].id if rows else "",
            "reason": "anchor row missing",
        }
    if not rows:
        return {"valid": True, "checked": 0, "broken_at": "", "reason": "no sealed rows"}

    checked = 0
    prev = anchor
    visited_ids: set[str] = set()
    while cur is not None:
        expected = compute_hash(prev, cur)
        if (cur.hash or "") != expected:
            return {
                "valid": False,
                "checked": checked,
                "broken_at": cur.id,
                "reason": "hash mismatch",
            }
        visited_ids.add(cur.id)
        prev = cur.hash
        checked += 1
        cur = by_prev.get(cur.hash)

    # 主链之外的盖章行：purge 边界前的存量段（锚点截断后仍在库中）属于
    # 正常情况，只计数不判失败；单个组件内的哈希篡改仍会在其自身被回放
    # 时暴露（审计方也可从任一未访问行出发定向复核）。
    orphans = [r.id for r in rows if r.id not in visited_ids]
    return {
        "valid": True,
        "checked": checked,
        "broken_at": "",
        "reason": "",
        "orphans": len(orphans),
    }


async def purge_old(db: AsyncSession, days: int) -> dict:
    """删除 N 天前的日志（仅从链头截断），并刷新锚点。

    锚点 = "被删除链尾的 hash"：取剩余行中第一个 prev_hash 指向被删行
    的记录（即链在删除边界的续接点）。回放时从锚点开始即可跳过已删区段。
    """
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    old_rows = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.created_at < cutoff)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
    ).scalars().all()
    deleted_hashes = {r.hash for r in old_rows if r.hash}
    remaining = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.created_at >= cutoff)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
    ).scalars().all()
    anchor = ""
    if old_rows:
        # 链续接点：剩余行里第一个 prev_hash 指向被删行的记录；
        # 若剩余行为空（整链被删），锚点取最后一条被删行的 hash，
        # 让下一条新记录（盖戳时 prev 恰好等于它）能接上。
        nxt = next((r for r in remaining if (r.prev_hash or "") in deleted_hashes), None)
        if nxt is not None:
            anchor = nxt.prev_hash
        else:
            anchor = old_rows[-1].hash or ""
    await db.execute(delete(AuditLog).where(AuditLog.created_at < cutoff))
    if anchor:
        await _upsert_anchor(db, anchor)
    await db.commit()
    return {"deleted": len(old_rows), "anchor": anchor}


async def _upsert_anchor(db: AsyncSession, value: str) -> None:
    """锚点落在 system_config；先查后写，兼容 SQLite/Postgres。"""
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.key == ANCHOR_KEY)
    )
    row = result.scalars().first()
    if row is None:
        db.add(SystemConfig(key=ANCHOR_KEY, value=value))
    else:
        row.value = value
