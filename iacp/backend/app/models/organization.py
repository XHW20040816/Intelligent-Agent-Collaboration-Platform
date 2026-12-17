"""组织（租户）与组织级配额。

在 ``owner_id`` 个人隔离之外补一层"组织"：成员归属、组织级预算/存储/
成员数/在途任务上限，以及对应的管理面。没有这一层，"多租户"只剩每条
SQL 手写 owner 过滤——隔离靠自觉，配额无从谈起。

设计取舍：
- 一个用户同一时刻只属于一个组织（``users.org_id``），避免"多组织成员"
  带来的数据归属歧义；需要跨组织协作时用项目 ACL，而不是复制身份。
- 配额字段为 ``NULL`` 表示不限，``0`` 也表示不限：管理面未配置时绝不
  因为"默认 0"把所有人锁死。
- 组织删除不删成员与业务数据，只解绑（``ON DELETE SET NULL``）：误删组织
  不应连带丢掉用户和项目。
"""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


class Organization(Base, TimestampMixin):
    __tablename__ = "organizations"

    name = Column(String(100), unique=True, nullable=False)
    slug = Column(String(64), unique=True, nullable=False, index=True)
    # active / suspended：suspended 只拦新成员加入，不阻断已有任务与读取；
# 真正的停服应停用账号/组织配额，而不是让执行到一半的任务突然失败
    status = Column(
        String(20), nullable=False, default="active", server_default="active", index=True
    )
    owner_id = Column(String(64), nullable=True, index=True)
    note = Column(String(500), nullable=True, default="")

    quota = relationship(
        "OrganizationQuota",
        back_populates="organization",
        uselist=False,
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class OrganizationQuota(Base, TimestampMixin):
    __tablename__ = "organization_quotas"

    org_id = Column(
        String,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    # 组织成员当月模型调用金额上限（币种跟随 TenantBudget 的人民币口径）
    monthly_llm_limit = Column(Numeric(14, 6), nullable=True)
    # 组织成员项目产物 + 未完成分片会话的合计上限
    storage_bytes = Column(BigInteger, nullable=True)
    max_members = Column(Integer, nullable=True)
    # 组织内在途任务（pending/running/waiting）上限
    max_inflight_tasks = Column(Integer, nullable=True)
    enabled = Column(
        Boolean, nullable=False, default=True, server_default="true"
    )  # True=启用配额，False=整体关闭
    note = Column(String(500), nullable=True, default="")

    organization = relationship("Organization", back_populates="quota")
