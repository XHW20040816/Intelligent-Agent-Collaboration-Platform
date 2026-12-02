from pydantic import BaseModel, Field


class UserStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(active|disabled)$")


class NotificationEmailUpdate(BaseModel):
    """任务终态邮件通知地址；空字符串表示关闭邮件通知。"""

    email: str = Field(default="", max_length=200)


class UserRoleUpdate(BaseModel):
    role: str = Field(..., pattern="^(user|biz_admin|ops_admin)$")
