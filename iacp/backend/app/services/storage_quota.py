"""按用户的存储配额（项目产物 + 进行中的分片会话）。

项目产物与分片临时文件都落在共享卷（`iacp-uploads`）上。没有上限时，
任何有写权限的账号都能循环写入把卷写满，表现为**所有租户**的落盘与数据库
写入一起失败。这里不做磁盘遍历，而是用已有的记账字段估算：

- `projects.total_size`：上传首次建项目、在线写文件、执行引擎落盘三处都会更新；
- `upload_sessions.total_size`：分片会话 init 时声明的总量；未完成前按
  "声明量 + 单片上限"计（末片可以不满，但最多能顶到单片上限）。

配额按 **项目 owner** 计算（被 ACL 授权的协作者写入也记在 owner 名下），
`USER_STORAGE_QUOTA_BYTES=0` 表示不限制。
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.project import Project
from app.models.upload_session import UploadSession


def _gb(value: int) -> str:
    return f"{value / (1024 ** 3):.2f}GB"


class StorageQuotaExceeded(Exception):
    """超出用户存储配额；调用方应转成 413 或让任务以明确原因失败。"""

    def __init__(self, used: int, limit: int, incoming: int):
        self.used = used
        self.limit = limit
        self.incoming = incoming
        super().__init__(
            f"存储配额不足：已用 {_gb(used)} / 上限 {_gb(limit)}，"
            f"本次还需 {_gb(incoming)}。请删除不再需要的项目后重试"
        )


def quota_limit() -> int:
    """配额字节数；<=0 表示关闭。

    `projects.total_size` 是 32 位整型列，配额上限必须收敛到 2147483647，
    否则用户"正好写满"配额时，落库会抛 NumericValueOutOfRange。
    """
    value = int(getattr(settings, "user_storage_quota_bytes", 0) or 0)
    if value <= 0:
        return 0
    return min(value, 2**31 - 1)


async def used_bytes(db: AsyncSession, owner_id: str) -> int:
    """已用字节数 = 已完成项目总和 + 进行中分片会话的占用上限。

    分片会话按"声明总量 + 单片上限"计：末片允许不满但也可能顶到单片上限，
    非末片必须刚好等于 chunk_size，因此实际占盘最多是
    `(总片数-1)*chunk_size + chunk_max ≈ total_size + chunk_max`。
    只按 total_size 计会让"声明 1 字节、只传末片 8MB"的会话少算一个量级。
    """
    project_total = await db.execute(
        select(func.coalesce(func.sum(Project.total_size), 0)).where(
            Project.owner_id == owner_id
        )
    )
    chunk_slack = max(0, int(settings.upload_chunk_max_bytes or 0))
    pending_total = await db.execute(
        select(
            func.coalesce(func.sum(UploadSession.total_size + chunk_slack), 0)
        ).where(
            UploadSession.owner_id == owner_id,
            UploadSession.status == "uploading",
        )
    )
    return int(project_total.scalar_one() or 0) + int(pending_total.scalar_one() or 0)


async def assert_within_quota(
    db: AsyncSession, owner_id: str, incoming_bytes: int
) -> None:
    """写入前校验配额；超限抛 StorageQuotaExceeded。

    Args:
        owner_id: 资源归属者（项目 owner），不是当前操作者。
        incoming_bytes: 本次预计新增的字节数；覆盖写时传净增量（可为 0）。
    """
    limit = quota_limit()
    if limit > 0 and owner_id:
        used = await used_bytes(db, owner_id)
        incoming = max(0, int(incoming_bytes or 0))
        if used + incoming > limit:
            raise StorageQuotaExceeded(used, limit, incoming)

    # 个人配额之后再看组织配额：组织是成员共享的硬上限，
    # 只查个人会让"组织存储配额"永远拦不住任何一次上传。
    from app.services import organization_service

    await organization_service.assert_storage_capacity(db, owner_id, incoming_bytes)
