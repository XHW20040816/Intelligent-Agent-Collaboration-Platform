"""设备信誉与分级挑战：按登录环境（IP/设备历史行为）决定认证强度。

三级挑战策略（由 decide_challenge 输出）：
- ``deny``   ：IP 已被封禁或风险分极低 → 直接拒绝；
- ``mfa``    ：高风险 → 必须通过 TOTP（未启用 MFA 的账户退化为验证码）；
- ``captcha``：中风险 → 必须通过算术验证码；
- ``none``   ：低风险且信誉良好 → 按既有阈值走渐进式验证码。

风险分 = 窗口内 IP/设备失败计数（Redis，复用 auth_service 的键）与
device_trust 表的长期信誉分加权合成。设备信誉：登录成功 +2（封顶 100），
登录失败 -10（下限 0），低信誉设备的挑战门槛更早触发。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.redis_client import RateLimitBackendUnavailable, rate_limit_count
from app.models.device_trust import DeviceTrust


def hash_device(device_id: str) -> str:
    """设备指纹脱敏：入库与展示只保留 sha256，不落原始指纹。"""
    return hashlib.sha256((device_id or "unknown").encode("utf-8")).hexdigest()


async def _trust(db: AsyncSession, device_hash: str) -> DeviceTrust:
    result = await db.execute(
        select(DeviceTrust).where(DeviceTrust.device_hash == device_hash)
    )
    row = result.scalars().first()
    if row is None:
        # 新设备默认完全可信（100），只被真实失败行为拉低
        row = DeviceTrust(device_hash=device_hash, trust_score=100.0)
        db.add(row)
        try:
            await db.flush()
        except Exception:
            await db.rollback()
            result = await db.execute(
                select(DeviceTrust).where(DeviceTrust.device_hash == device_hash)
            )
            row = result.scalars().first()
    return row


async def _lookup_trust(db: AsyncSession, device_hash: str) -> DeviceTrust | None:
    """只读查询设备信誉：查不到返回 None，**不建行**。

    设备指纹来自请求头 X-Device-Id（客户端可控）。若登录评估/成功登录都
    顺手 insert，任何持有正确口令的账号都能靠每次换一个设备号往 device_trust
    表里无限写行（存储放大）。未知设备按默认满信誉处理即可，只有真实失败
    才值得落一行记录。
    """
    result = await db.execute(
        select(DeviceTrust).where(DeviceTrust.device_hash == device_hash)
    )
    return result.scalars().first()


def _score_from_trust(trust_score: float) -> float:
    # 信誉 100 → 0 风险；信誉 0 → 50 风险
    return max(0.0, min(50.0, (100.0 - trust_score) / 2.0))


async def assess(
    db: AsyncSession,
    *,
    client_id: str,
    device_id: str,
) -> dict:
    """评估一次登录尝试的风险，返回 level/score/reasons。"""
    window = settings.login_risk_window_seconds
    ip_failures = 0
    device_failures = 0
    try:
        ip_failures = await rate_limit_count(
            f"login_ip:{client_id or 'unknown'}", window
        )
        if device_id:
            device_failures = await rate_limit_count(
                f"login_device:{device_id}", window
            )
    except RateLimitBackendUnavailable:
        # 计数不可用时按最高风险处理，与登录限流的 fail-closed 一致
        return {"level": "high", "score": 100.0, "reasons": ["risk backend unavailable"]}

    trust_score = 100.0
    if device_id and db is not None:
        row = await _lookup_trust(db, hash_device(device_id))
        if row is not None:
            trust_score = float(row.trust_score)

    score = ip_failures * 5.0 + device_failures * 5.0 + _score_from_trust(trust_score)
    reasons: list[str] = []
    if ip_failures:
        reasons.append(f"ip_failures={ip_failures}")
    if device_failures:
        reasons.append(f"device_failures={device_failures}")
    if trust_score < settings.device_risk_low_trust:
        reasons.append(f"low_trust={trust_score:.0f}")

    deny_score = settings.device_risk_deny_score
    level = "low"
    if score >= deny_score:
        level = "deny"
    elif score >= deny_score * 0.6:
        level = "high"
    elif score >= deny_score * 0.3:
        level = "medium"
    return {"level": level, "score": round(score, 1), "reasons": reasons}


def decide_challenge(risk: dict, mfa_enabled: bool) -> str:
    """把风险等级映射为挑战动作。deny > mfa > captcha > none。"""
    level = risk.get("level", "low")
    if level == "deny":
        return "deny"
    if level == "high":
        return "mfa" if mfa_enabled else "captcha"
    if level == "medium":
        return "captcha"
    return "none"


async def record_success(db: AsyncSession, device_id: str, ip: str = "") -> None:
    """登录成功：信誉 +2 封顶 100，刷新最后活跃信息。

    未知设备不建行：默认信誉本来就是 100，加分没有意义，而设备指纹是
    客户端可控值，建行等于给出一个无上限的写入通道。
    """
    if not device_id or db is None:
        return
    try:
        row = await _lookup_trust(db, hash_device(device_id))
        if row is None:
            return
        row.trust_score = min(100.0, float(row.trust_score) + 2.0)
        row.success_count = int(row.success_count) + 1
        row.last_ip = (ip or "")[:64]
        row.last_seen_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning(f"[DeviceRisk] 记录成功登录失败: {exc}")


async def record_failure(db: AsyncSession, device_id: str, ip: str = "") -> None:
    """登录失败：信誉 -10 下限 0。"""
    if not device_id or db is None:
        return
    try:
        row = await _trust(db, hash_device(device_id))
        row.trust_score = max(0.0, float(row.trust_score) - 10.0)
        row.failure_count = int(row.failure_count) + 1
        row.last_ip = (ip or "")[:64]
        row.last_seen_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning(f"[DeviceRisk] 记录失败登录失败: {exc}")
