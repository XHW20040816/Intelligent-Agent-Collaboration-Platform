"""图形验证码。

用户名连续失败达到阈值后要求；验证码一次性、300 秒过期。
图像在服务端用 Pillow 生成（带干扰线与噪点），答案只存 Redis / 进程内兜底，
接口只返回 PNG 的 data URI，避免把答案下发到前端。
"""
from __future__ import annotations

import base64
import io
import random
import secrets
import time
import uuid

from loguru import logger

from app.core.redis_client import get_effective_worker_count, get_redis

TTL_SECONDS = 300
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_local: dict[str, tuple[str, float]] = {}
_LOCAL_MAX_ENTRIES = 1000


def _prune_local() -> None:
    """清理过期的进程内兜底验证码，并限制总量。

    /auth/captcha 是公开端点，Redis 不可用时每个请求都会往 _local 写一条；
    只靠 verify 时 pop 会缓慢吃内存。
    """
    now = time.time()
    expired = [key for key, (_, exp) in _local.items() if exp <= now]
    for key in expired:
        _local.pop(key, None)
    if len(_local) > _LOCAL_MAX_ENTRIES:
        oldest = sorted(_local, key=lambda key: _local[key][1])[: len(_local) - _LOCAL_MAX_ENTRIES]
        for key in oldest:
            _local.pop(key, None)


def _generate_code(length: int = 4) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def _render_image(code: str) -> str:
    from PIL import Image, ImageDraw, ImageFont

    width, height = 136, 44
    image = Image.new("RGB", (width, height), (248, 249, 251))
    draw = ImageDraw.Draw(image)
    for _ in range(7):
        x1, y1 = random.randint(0, width), random.randint(0, height)
        x2, y2 = random.randint(0, width), random.randint(0, height)
        draw.line((x1, y1, x2, y2), fill=(150, 160, 175), width=1)
    for _ in range(160):
        draw.point((random.randint(0, width), random.randint(0, height)), fill=(120, 130, 150))

    try:
        font = ImageFont.truetype("arial.ttf", 28)
    except OSError:
        font = ImageFont.load_default()

    for index, char in enumerate(code):
        glyph = Image.new("RGBA", (36, 40), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glyph)
        gd.text((4, 2), char, font=font, fill=(random.randint(20, 70), random.randint(30, 80), random.randint(90, 150)))
        glyph = glyph.rotate(random.randint(-18, 18), expand=True, resample=Image.BICUBIC)
        image.paste(glyph, (14 + index * 30, random.randint(1, 6)), glyph)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return f"data:image/png;base64,{encoded}"


async def create_captcha() -> dict:
    captcha_id = uuid.uuid4().hex
    code = _generate_code()
    key = f"captcha:{captcha_id}"
    try:
        r = await get_redis()
        await r.set(key, code.lower(), ex=TTL_SECONDS)
    except Exception:
        if get_effective_worker_count() > 1:
            logger.error("[Captcha] 多 worker 下 Redis 不可用，验证码无法跨进程校验")
        _prune_local()
        _local[captcha_id] = (code.lower(), time.time() + TTL_SECONDS)
    return {
        "captcha_id": captcha_id,
        "image": _render_image(code),
        "expires_in": TTL_SECONDS,
    }


async def verify_captcha(captcha_id: str, answer: str) -> bool:
    if not captcha_id or not answer:
        return False
    key = f"captcha:{captcha_id}"
    expected = ""
    try:
        r = await get_redis()
        expected = await r.get(key) or ""
        await r.delete(key)
    except Exception:
        stored = _local.pop(captcha_id, None)
        if stored and stored[1] > time.time():
            expected = stored[0]
    return bool(expected) and secrets.compare_digest(expected, answer.strip().lower())
