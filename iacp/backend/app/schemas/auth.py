from pydantic import BaseModel, Field, field_validator


def _check_password_bytes(value: str) -> str:
    """登录/改密入口同样限制字节数：bcrypt 5.x 对 >72 字节直接抛 ValueError。

    Pydantic 的 max_length 按字符计，中文一个字 3 字节，100 字符可达 300 字节，
    因此必须在 validator 里按 UTF-8 字节校验，否则公开登录接口可被一条 curl 刷 500。
    """
    if len(value.encode("utf-8")) > 72:
        raise ValueError("密码过长（UTF-8 不得超过 72 字节）")
    return value


def _check_password_strength(value: str) -> str:
    """统一密码策略：至少 8 位、含字母与数字、UTF-8 不超过 72 字节。

    bcrypt 只使用前 72 字节，超长密码会被静默截断，必须在这里拒绝。
    """
    if len(value) < 8:
        raise ValueError("密码至少 8 位")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("密码过长（UTF-8 不得超过 72 字节）")
    if not any(ch.isalpha() for ch in value) or not any(ch.isdigit() for ch in value):
        raise ValueError("密码需同时包含字母和数字")
    return value


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8, max_length=72)
    nickname: str = Field(default="", max_length=100)
    # 可选：任务终态邮件通知的收件地址，注册后可再改
    email: str = Field(default="", max_length=200)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return _check_password_strength(value)


class PasswordChange(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=72)
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("current_password")
    @classmethod
    def validate_current_password_bytes(cls, value: str) -> str:
        return _check_password_bytes(value)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return _check_password_strength(value)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1, max_length=72)
    # 渐进式验证码：用户名失败达阈值后由服务端要求
    captcha_id: str = Field(default="", max_length=64)
    captcha_answer: str = Field(default="", max_length=16)
    # 已启用 TOTP 的账户在密码校验通过后需要第二步验证码
    mfa_code: str = Field(default="", max_length=8)
    # 验证器丢失时的备用因子，与 mfa_code 二选一
    recovery_code: str = Field(default="", max_length=16)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        return _check_password_bytes(value)


class RecoveryLoginRequest(BaseModel):
    """验证器丢失后的恢复登录：用户名 + 密码 + 一次性恢复码。"""
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1, max_length=72)
    recovery_code: str = Field(..., min_length=1, max_length=16)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        return _check_password_bytes(value)


class RefreshRequest(BaseModel):
    # 允许为空：浏览器前端改用 HttpOnly Cookie 携带 refresh token
    refresh_token: str = ""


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
