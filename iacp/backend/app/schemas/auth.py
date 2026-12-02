from pydantic import BaseModel, Field


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=6, max_length=100)
    nickname: str = Field(default="", max_length=100)
    # 可选：任务终态邮件通知的收件地址，注册后可再改
    email: str = Field(default="", max_length=200)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)
    # 渐进式验证码：用户名失败达阈值后由服务端要求
    captcha_id: str = Field(default="", max_length=64)
    captcha_answer: str = Field(default="", max_length=16)
    # 已启用 TOTP 的账户在密码校验通过后需要第二步验证码
    mfa_code: str = Field(default="", max_length=8)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: str
    username: str | None
    nickname: str
    email: str
    role: str
    status: str
    permissions: list[str] = []

    model_config = {"from_attributes": True}
