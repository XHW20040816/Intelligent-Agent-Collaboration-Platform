"""组织（多租户）与组织级配额。

这一层解决的问题是"owner_id 之外没有租户"：

- **管理面**：组织 CRUD、成员归属、配额设置、用量汇总；
- **硬配额**：组织月度模型预算、存储上限、成员数、在途任务数；
- **可解释**：超额抛带 used/limit 的异常，接口翻译成 402/413/429，
  而不是悄悄放行或 500。

Redis 不参与组织预算：组织成员是动态集合，按人缓存累计值会漏算/重算。
直接 ``SUM(llm_usage_records.amount) WHERE owner_id IN (成员)``，量级是
"一个组织一个月的调用行数"，索引 (owner_id, created_at) 足够。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select, update

from app.core.time_utils import iso_utc
from app.models.billing import LLMUsageRecord
from app.models.organization import Organization, OrganizationQuota
from app.models.project import Project
from app.models.task import Task
from app.models.upload_session import UploadSession
from app.models.user import User
from app.services.usage_meter import BudgetExceeded, as_decimal, month_start

# 在途任务：创建后尚未结束的都算占用组织并发额度
INFLIGHT_STATUSES = ("pending", "running", "waiting")


class OrganizationError(Exception):
    """组织操作失败的基类；API 层按 ``status_code`` 翻译。"""

    status_code = 400


class OrganizationNotFound(OrganizationError):
    status_code = 404


class OrganizationConflict(OrganizationError):
    status_code = 409


class MemberQuotaExceeded(OrganizationError):
    status_code = 429


class TaskQuotaExceeded(OrganizationError):
    status_code = 429


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _gb(value: int) -> str:
    return f"{value / (1024 ** 3):.2f}GB"


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug[:48]


async def get_org(db, org_id: str) -> Organization:
    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalars().first()
    if org is None:
        raise OrganizationNotFound("组织不存在")
    return org


async def list_orgs(db) -> list[dict]:
    orgs = (await db.execute(select(Organization).order_by(Organization.created_at.asc()))).scalars().all()
    counts = dict(
        (
            await db.execute(
                select(User.org_id, func.count(User.id))
                .where(User.org_id.is_not(None))
                .group_by(User.org_id)
            )
        ).all()
    )
    return [
        _org_dict(org, member_count=int(counts.get(org.id, 0))) for org in orgs
    ]


def _quota_dict(quota: OrganizationQuota | None) -> dict:
    if quota is None:
        return {
            "enabled": False,
            "monthly_llm_limit": None,
            "storage_bytes": None,
            "max_members": None,
            "max_inflight_tasks": None,
            "note": "",
        }
    return {
        "enabled": bool(quota.enabled),
        "monthly_llm_limit": (
            float(quota.monthly_llm_limit)
            if quota.monthly_llm_limit is not None
            else None
        ),
        "storage_bytes": int(quota.storage_bytes) if quota.storage_bytes is not None else None,
        "max_members": int(quota.max_members) if quota.max_members is not None else None,
        "max_inflight_tasks": (
            int(quota.max_inflight_tasks)
            if quota.max_inflight_tasks is not None
            else None
        ),
        "note": quota.note or "",
    }


def _org_dict(org: Organization, *, member_count: int = 0) -> dict:
    return {
        "id": org.id,
        "name": org.name,
        "slug": org.slug,
        "status": org.status,
        "owner_id": org.owner_id,
        "note": org.note or "",
        "member_count": member_count,
        "quota": _quota_dict(org.quota),
        "created_at": iso_utc(org.created_at),
        "updated_at": iso_utc(org.updated_at),
    }


async def create_org(
    db,
    *,
    name: str,
    slug: str | None = None,
    owner_id: str | None = None,
    note: str = "",
    quota: dict | None = None,
) -> dict:
    name = (name or "").strip()
    if not name:
        raise OrganizationError("组织名称不能为空")
    exists = (
        await db.execute(select(Organization.id).where(Organization.name == name))
    ).first()
    if exists:
        raise OrganizationConflict("组织名称已存在")

    base = (slug or _slugify(name) or f"org-{uuid.uuid4().hex[:8]}").strip().lower()
    candidate = base
    for index in range(2, 50):
        taken = (
            await db.execute(select(Organization.id).where(Organization.slug == candidate))
        ).first()
        if not taken:
            break
        candidate = f"{base}-{index}"
    else:
        candidate = f"{base}-{uuid.uuid4().hex[:6]}"

    org = Organization(
        id=str(uuid.uuid4()),
        name=name,
        slug=candidate,
        status="active",
        owner_id=owner_id,
        note=note or "",
    )
    org.quota = OrganizationQuota(
        id=str(uuid.uuid4()),
        org_id=org.id,
        **(_quota_fields(quota or {})),
    )
    db.add(org)
    await db.commit()
    return _org_dict(org)


def _quota_fields(data: dict) -> dict:
    """只接受白名单字段；``None``/负数按"不限"处理，避免误配把人锁死。"""
    fields: dict = {}
    limit = data.get("monthly_llm_limit")
    fields["monthly_llm_limit"] = (
        Decimal(str(limit)) if limit is not None and float(limit) > 0 else None
    )
    storage = data.get("storage_bytes")
    fields["storage_bytes"] = int(storage) if storage is not None and int(storage) > 0 else None
    members = data.get("max_members")
    fields["max_members"] = int(members) if members is not None and int(members) > 0 else None
    inflight = data.get("max_inflight_tasks")
    fields["max_inflight_tasks"] = (
        int(inflight) if inflight is not None and int(inflight) > 0 else None
    )
    fields["enabled"] = bool(data.get("enabled", True))
    fields["note"] = str(data.get("note") or "")[:500]
    return fields


async def get_org_view(db, org_id: str) -> dict:
    org = await get_org(db, org_id)
    return _org_dict(org, member_count=await member_count(db, org_id))


async def list_members(db, org_id: str) -> list[dict]:
    await get_org(db, org_id)
    members = (
        (
            await db.execute(
                select(User).where(User.org_id == org_id).order_by(User.created_at.asc())
            )
        ).scalars().all()
    )
    return [
        {
            "id": m.id,
            "username": m.username,
            "role": m.role,
            "status": m.status,
            "created_at": iso_utc(m.created_at),
        }
        for m in members
    ]


async def update_org(db, org_id: str, data: dict) -> dict:
    org = await get_org(db, org_id)
    if "name" in data and data["name"]:
        name = str(data["name"]).strip()
        if name != org.name:
            taken = (
                await db.execute(
                    select(Organization.id).where(
                        Organization.name == name, Organization.id != org_id
                    )
                )
            ).first()
            if taken:
                raise OrganizationConflict("组织名称已存在")
            org.name = name[:100]
    if "status" in data:
        status = str(data["status"] or "").strip()
        if status not in ("active", "suspended"):
            raise OrganizationError("status 只能是 active / suspended")
        org.status = status
    if "note" in data:
        org.note = str(data["note"] or "")[:500]
    await db.commit()
    org = await get_org(db, org_id)
    count = await member_count(db, org_id)
    return _org_dict(org, member_count=count)


async def delete_org(db, org_id: str) -> dict:
    org = await get_org(db, org_id)
    detached = (
        await db.execute(
            update(User).where(User.org_id == org_id).values(org_id=None)
        )
    ).rowcount
    await db.delete(org)
    await db.commit()
    return {"deleted": org_id, "detached_members": int(detached or 0)}


async def set_quota(db, org_id: str, data: dict) -> dict:
    org = await get_org(db, org_id)
    quota = org.quota
    if quota is None:
        quota = OrganizationQuota(id=str(uuid.uuid4()), org_id=org_id)
        db.add(quota)
    for key, value in _quota_fields(data).items():
        setattr(quota, key, value)
    await db.commit()
    return _quota_dict(quota)


async def member_count(db, org_id: str) -> int:
    return int(
        (
            await db.execute(
                select(func.count(User.id)).where(User.org_id == org_id)
            )
        ).scalar_one()
    )


async def member_ids(db, org_id: str) -> list[str]:
    return list(
        (
            await db.execute(select(User.id).where(User.org_id == org_id))
        ).scalars().all()
    )


async def assign_member(db, org_id: str, user_id: str) -> dict:
    org = await get_org(db, org_id)
    if org.status != "active":
        raise OrganizationConflict("组织已停用，不能新增成员")
    user = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalars().first()
    if user is None:
        raise OrganizationNotFound("用户不存在")
    if user.org_id == org_id:
        return _member_dict(user, org_id)

    quota = org.quota
    limit = int(quota.max_members) if quota and quota.enabled and quota.max_members else 0
    if limit > 0:
        current = await member_count(db, org_id)
        if current + 1 > limit:
            raise MemberQuotaExceeded(
                f"组织成员配额已满（{current}/{limit}），请先移除成员或调整配额"
            )
    user.org_id = org_id
    await db.commit()
    await db.refresh(user)
    return _member_dict(user, org_id)


def _member_dict(user: User, org_id: str) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "status": user.status,
        "org_id": org_id,
    }


async def remove_member(db, org_id: str, user_id: str) -> dict:
    await get_org(db, org_id)
    user = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalars().first()
    if user is None or user.org_id != org_id:
        raise OrganizationNotFound("用户不在该组织")
    user.org_id = None
    await db.commit()
    return {"removed": user_id, "org_id": org_id}


async def usage(db, org_id: str) -> dict:
    """组织用量：成员、模型花费（当月）、存储、任务数。

    预算始终按自然月，不做"按窗口打折"的展示口径，避免管理面看到的
    数字与硬门禁实际拦截的口径不一致。
    """
    org = await get_org(db, org_id)
    ids = await member_ids(db, org_id)
    members = (
        (
            await db.execute(
                select(User).where(User.org_id == org_id).order_by(User.created_at.asc())
            )
        ).scalars().all()
        if ids
        else []
    )
    storage = 0
    llm_mtd = Decimal("0")
    llm_calls = 0
    tasks_total = 0
    tasks_inflight = 0
    if ids:
        storage = await _storage_used(db, ids)
        llm_mtd = as_decimal(
            (
                await db.execute(
                    select(func.coalesce(func.sum(LLMUsageRecord.amount), 0)).where(
                        LLMUsageRecord.owner_id.in_(ids),
                        LLMUsageRecord.created_at >= month_start(),
                    )
                )
            ).scalar()
        )
        llm_calls = int(
            (
                await db.execute(
                    select(func.count(LLMUsageRecord.id)).where(
                        LLMUsageRecord.owner_id.in_(ids),
                        LLMUsageRecord.created_at >= month_start(),
                    )
                )
            ).scalar_one()
        )
        tasks_total = int(
            (
                await db.execute(
                    select(func.count(Task.id)).where(Task.owner_id.in_(ids))
                )
            ).scalar_one()
        )
        tasks_inflight = int(
            (
                await db.execute(
                    select(func.count(Task.id)).where(
                        Task.owner_id.in_(ids), Task.status.in_(INFLIGHT_STATUSES)
                    )
                )
            ).scalar_one()
        )
    return {
        "org_id": org_id,
        "name": org.name,
        "status": org.status,
        "quota": _quota_dict(org.quota),
        "members": [{"id": m.id, "username": m.username, "role": m.role, "status": m.status} for m in members],
        "member_count": len(ids),
        "usage": {
            "llm_mtd": float(llm_mtd),
            "llm_calls": llm_calls,
            "storage_bytes": storage,
            "tasks_total": tasks_total,
            "tasks_inflight": tasks_inflight,
        },
    }


async def _storage_used(db, ids: list[str]) -> int:
    from app.config import settings

    chunk_slack = max(0, int(settings.upload_chunk_max_bytes or 0))
    project_total = int(
        (
            await db.execute(
                select(func.coalesce(func.sum(Project.total_size), 0)).where(
                    Project.owner_id.in_(ids)
                )
            )
        ).scalar_one()
    )
    pending = int(
        (
            await db.execute(
                select(
                    func.coalesce(func.sum(UploadSession.total_size + chunk_slack), 0)
                ).where(
                    UploadSession.owner_id.in_(ids),
                    UploadSession.status == "uploading",
                )
            )
        ).scalar_one()
    )
    return project_total + pending


async def _user_org(db, owner_id: str | None) -> tuple[str, OrganizationQuota] | None:
    if not owner_id:
        return None
    row = (
        await db.execute(select(User.org_id).where(User.id == owner_id))
    ).first()
    org_id = row[0] if row else None
    if not org_id:
        return None
    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalars().first()
    if org is None or org.status != "active" or org.quota is None:
        return None
    if not org.quota.enabled:
        return None
    return org.id, org.quota


async def check_llm_budget(db, owner_id: str | None) -> None:
    """调用前的组织预算门禁；超额抛 ``BudgetExceeded``（与个人预算同一出口）。"""
    resolved = await _user_org(db, owner_id)
    if resolved is None:
        return
    org_id, quota = resolved
    limit = as_decimal(quota.monthly_llm_limit) if quota.monthly_llm_limit else Decimal("0")
    if limit <= 0:
        return
    ids = await member_ids(db, org_id)
    if not ids:
        return
    used = as_decimal(
        (
            await db.execute(
                select(func.coalesce(func.sum(LLMUsageRecord.amount), 0)).where(
                    LLMUsageRecord.owner_id.in_(ids),
                    LLMUsageRecord.created_at >= month_start(),
                )
            )
        ).scalar()
    )
    if used >= limit:
        raise BudgetExceeded(f"org:{org_id}", limit, used)


async def assert_storage_capacity(db, owner_id: str, incoming_bytes: int) -> None:
    """组织存储上限；超额抛 ``StorageQuotaExceeded``（与个人配额同一出口）。"""
    resolved = await _user_org(db, owner_id)
    if resolved is None:
        return
    org_id, quota = resolved
    limit = int(quota.storage_bytes or 0)
    if limit <= 0:
        return
    ids = await member_ids(db, org_id)
    if not ids:
        return
    used = await _storage_used(db, ids)
    incoming = max(0, int(incoming_bytes or 0))
    if used + incoming > limit:
        from app.services.storage_quota import StorageQuotaExceeded

        raise StorageQuotaExceeded(used, limit, incoming)


async def assert_task_capacity(
    db, owner_id: str | None, *, exclude_task_id: str | None = None
) -> None:
    """组织在途任务上限；超额抛 ``TaskQuotaExceeded``。"""
    resolved = await _user_org(db, owner_id)
    if resolved is None:
        return
    org_id, quota = resolved
    limit = int(quota.max_inflight_tasks or 0)
    if limit <= 0:
        return
    ids = await member_ids(db, org_id)
    if not ids:
        return
    stmt = select(func.count(Task.id)).where(
        Task.owner_id.in_(ids), Task.status.in_(INFLIGHT_STATUSES)
    )
    if exclude_task_id:
        stmt = stmt.where(Task.id != exclude_task_id)
    used = int((await db.execute(stmt)).scalar_one())
    if used >= limit:
        raise TaskQuotaExceeded(
            f"组织在途任务配额已满（{used}/{limit}），请等待现有任务完成"
        )
