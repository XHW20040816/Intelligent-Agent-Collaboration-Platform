from sqlalchemy import Column, String, Text

from app.models.base import Base, TimestampMixin


class Team(Base, TimestampMixin):
    """团队（部门）：知识条目 team 维度的归属主体。

    早期没有部门表，"团队可见"只能退化成"同角色全员可见"——角色一调整，
    条目可见范围跟着漂移，普通用户之间的部门边界也不成立。独立 team_id
    把共享范围交给组织结构，与权限角色解耦：角色决定能做什么，团队决定
    能看到谁的知识。
    """
    __tablename__ = "teams"

    name = Column(String(100), nullable=False, unique=True)
    description = Column(Text, default="")
