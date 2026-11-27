from pydantic import BaseModel, Field


class UserStatusUpdate(BaseModel):
    status: str = Field(..., pattern="^(active|disabled)$")
