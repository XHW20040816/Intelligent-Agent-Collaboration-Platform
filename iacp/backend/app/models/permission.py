from sqlalchemy import Boolean, Column, String, DateTime, Index
from app.models.base import Base, TimestampMixin


class PermissionPoint(Base, TimestampMixin):
    """权限点登记表：新增业务资源时先注册权限点，无需改代码重启。

    前端菜单与后端路径规则都引用这里的 key；内置角色默认持有的权限点
    由 ROLE_PERMISSIONS 常量兜底，运行期可通过角色管理接口调整。
    """
    __tablename__ = "permission_points"
    key = Column(String(80), unique=True, nullable=False, index=True)
    label = Column(String(120), nullable=False, default="")
    resource = Column(String(60), nullable=False, default="")


class PathRule(Base, TimestampMixin):
    """路径 → 权限映射规则：替代代码常量，可在管理界面增删改。

    method_scope: GET=只读方法(GET/HEAD/OPTIONS)；WRITE=写方法(POST/PUT/
    PATCH/DELETE)；ALL=全部。permission 为空串表示"登录即可"。
    前缀匹配取最长命中；规则表未命中时回退到内置常量规则。
    """
    __tablename__ = "path_rules"
    prefix = Column(String(160), nullable=False, index=True)
    method_scope = Column(String(10), nullable=False, default="ALL")
    permission = Column(String(80), nullable=False, default="")
    enabled = Column(Boolean, nullable=False, default=True)

    __table_args__ = (
        Index("ix_path_rules_prefix", "prefix"),
    )


class ProjectAcl(Base, TimestampMixin):
    """项目资源级授权：把单个项目授权给指定用户或角色。

    perm: read < write < manage；expires_at 非空且已过期则授权失效
    （临时授权语义）。owner_id 始终拥有全部权限，管理员不受限。
    """
    __tablename__ = "project_acls"
    project_id = Column(String, nullable=False, index=True)
    grantee_type = Column(String(10), nullable=False, default="user")  # user | role
    grantee_id = Column(String(80), nullable=False, default="")
    perm = Column(String(10), nullable=False, default="read")
    expires_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_acl_project_grantee", "project_id", "grantee_type", "grantee_id"),
    )
