"""JWT 多密钥环：支持密钥轮换与平滑过渡。

设计：
- 签发只用 active key，并把 ``kid`` 写进 JWT header；
- 校验遍历整个密钥环（含已停用但仍在过渡期的旧密钥），
  因此轮换后旧 token 在过期前仍然有效；
- 密钥源可接 KMS（``JWT_KMS_PROVIDER=file|env``，见 app/core/kms.py），
  未配置时按原优先级读取：``JWT_KEY_RING``（JSON 数组）→
  ``JWT_KEYS_FILE``（默认 backend/.jwt_keys.json）→
  退回单密钥 ``JWT_SECRET_KEY``（保持原有部署零改动）；
- 轮换脚本 ``scripts/rotate_jwt_key.py`` 只改文件，不重启进程即可读到新环。

密钥环格式::

    [{"kid": "k1", "secret": "...", "active": false},
     {"kid": "k20261202", "secret": "...", "active": true}]
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone

import jwt
from loguru import logger

from app.config import settings
from app.core.kms import build_provider
from app.core.observability import log_swallowed

DEFAULT_KID = "legacy"
_cache: dict | None = None
_cache_token: tuple | None = None


def _kms_provider():
    """返回当前 KMS 提供商；未启用或构建失败时返回 None（走内置逻辑）。

    ``JWT_REQUIRE_KMS=true`` 时不吃异常：配置错误必须让进程起不来，
    否则"以为强制 KMS、实际回退明文单密钥"比不配更危险。
    """
    try:
        return build_provider()
    except Exception as exc:  # pragma: no cover - 配置异常时的兜底
        if settings.jwt_require_kms:
            raise
        logger.warning(f"[JWT] KMS provider 构建失败，回退内置密钥逻辑: {exc}")
        return None


def _keys_file() -> str:
    return settings.jwt_keys_file or os.path.join(
        os.path.dirname(__file__), "..", "..", ".jwt_keys.json"
    )


def _load_raw_ring() -> list[dict]:
    provider = _kms_provider()
    if provider is not None:
        try:
            entries = provider.load_ring()
        except NotImplementedError:
            return []
        except Exception as exc:
            logger.warning(f"[JWT] KMS {provider.name} 读取失败，回退单密钥: {exc}")
            return []
        return [k for k in entries if isinstance(k, dict)]
    raw = (settings.jwt_key_ring or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [k for k in data if isinstance(k, dict)]
        except json.JSONDecodeError as exc:
            logger.warning(f"[JWT] JWT_KEY_RING 不是合法 JSON，忽略: {exc}")
    path = _keys_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [k for k in data if isinstance(k, dict)]
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning(f"[JWT] 读取 {path} 失败，回退单密钥: {exc}")
    return []


def _normalize(entries: list[dict]) -> list[dict]:
    keys: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(entries):
        secret = str(item.get("secret") or "").strip()
        if not secret:
            continue
        kid = str(item.get("kid") or f"k{idx + 1}").strip()
        if kid in seen:
            continue
        seen.add(kid)
        keys.append({
            "kid": kid,
            "secret": secret,
            "active": bool(item.get("active", False)),
        })
    if not keys:
        keys = [{
            "kid": DEFAULT_KID,
            "secret": settings.jwt_secret_key,
            "active": True,
        }]
    # 必须恰好一个 active：没有就取最后一个，多个则取最后一个
    actives = [k for k in keys if k["active"]]
    if len(actives) != 1:
        for k in keys:
            k["active"] = False
        keys[-1]["active"] = True
        if len(actives) > 1:
            logger.warning("[JWT] 密钥环存在多个 active key，已改为最后一个生效")
    return keys


def key_ring() -> list[dict]:
    """返回当前密钥环；KMS 配置或文件变化（mtime/size）时自动重载。"""
    global _cache, _cache_token
    path = _keys_file()
    try:
        stat = os.stat(path)
        token = (
            path,
            stat.st_mtime_ns,
            stat.st_size,
            settings.jwt_key_ring,
            settings.jwt_secret_key,
            settings.jwt_kms_provider,
        )
    except OSError:
        token = (
            path,
            None,
            None,
            settings.jwt_key_ring,
            settings.jwt_secret_key,
            settings.jwt_kms_provider,
        )
    if _cache is not None and _cache_token == token:
        return _cache
    _cache = _normalize(_load_raw_ring())
    _cache_token = token
    return _cache


def signing_key() -> tuple[str, str]:
    for item in key_ring():
        if item["active"]:
            return item["kid"], item["secret"]
    item = key_ring()[-1]
    return item["kid"], item["secret"]


def verification_keys() -> list[tuple[str, str]]:
    """所有密钥都参与校验：旧 token 在过渡期内仍可用。"""
    return [(k["kid"], k["secret"]) for k in key_ring()]


def reset_cache() -> None:
    global _cache, _cache_token
    _cache = None
    _cache_token = None


def encode(payload: dict) -> str:
    kid, secret = signing_key()
    return jwt.encode(
        payload,
        secret,
        algorithm=settings.jwt_algorithm,
        headers={"kid": kid},
    )


def decode(token: str, verify_exp: bool = True) -> dict:
    """按 kid 优先、其余依次尝试；全部失败抛 InvalidTokenError。"""
    last_error: Exception | None = None
    keys = verification_keys()
    header_kid = ""
    try:
        header_kid = str(jwt.get_unverified_header(token).get("kid") or "")
    except Exception as exc:
        log_swallowed(__name__, "decode", exc, level="warning")
    if header_kid:
        keys.sort(key=lambda item: 0 if item[0] == header_kid else 1)
    for _kid, secret in keys:
        try:
            return jwt.decode(
                token,
                secret,
                algorithms=[settings.jwt_algorithm],
                options={"verify_exp": verify_exp},
            )
        except jwt.ExpiredSignatureError:
            raise
        except jwt.InvalidTokenError as exc:
            last_error = exc
    raise jwt.InvalidTokenError(str(last_error or "no verification key"))


def write_key_ring(entries: list[dict]) -> str:
    """持久化密钥环；配置了 KMS 时走 provider，否则写本地文件。

    返回存储位置描述（文件路径或 ``kms:<name>``）。只读后端（env）抛
    NotImplementedError，由调用方决定如何呈现。
    """
    provider = _kms_provider()
    if provider is not None:
        provider.store_ring(entries)
        reset_cache()
        return getattr(provider, "path", "") or f"kms:{provider.name}"
    path = _keys_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    reset_cache()
    return path


def new_key_entry(prefix: str = "k") -> dict:
    now = datetime.now(timezone.utc)
    return {
        "kid": f"{prefix}{now.strftime('%Y%m%d%H%M%S')}",
        "secret": secrets.token_urlsafe(48),
        "active": True,
        "created_at": now.isoformat(),
    }


def _age_days(entry: dict) -> float:
    raw = str(entry.get("created_at") or "").strip()
    if not raw:
        # 旧版本密钥环没有 created_at。返回 0 会让这类 key 永远不被轮换
        # （"刚创建"是错的假设）。视为足够老，触发一次轮换，换出的新 key
        # 带 created_at 后恢复正常判定。
        return 10**9
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds() / 86400
    except ValueError:
        return 0.0


def _acquire_rotate_lock(path: str, timeout: float = 3.0) -> bool:
    """跨进程轮换锁：O_EXCL 创建锁文件，避免多 worker 同时生成不同新密钥。"""
    import time

    lock_path = path + ".lock"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > 30:
                    os.unlink(lock_path)
                    continue
            except OSError:
                pass
            time.sleep(0.15)
    return False


def _release_rotate_lock(path: str) -> None:
    try:
        os.unlink(path + ".lock")
    except OSError:
        pass


def rotate_if_due(max_age_days: int | None = None, keep_days: int | None = None) -> dict | None:
    """文件密钥环的自动轮换：active key 到期后生成新 key 并把旧 key 降级。

    仅对可持久化后端生效；``JWT_KEY_RING`` 环境变量或 env KMS 后端无法在
    进程内持久化新 key，因此显式跳过并由调用方记录日志。轮换前先拿跨进程
    文件锁，多 worker 同时到点时只有一个进程写入，其余直接返回 None。
    """
    from app.config import settings

    provider = _kms_provider()
    if provider is not None and provider.name == "env":
        return None
    if (settings.jwt_key_ring or "").strip():
        return None
    max_age = settings.jwt_key_rotate_days if max_age_days is None else max_age_days
    keep = max_age * 2 if keep_days is None else keep_days
    entries = _load_raw_ring()
    if not entries:
        return None
    active = next((k for k in entries if k.get("active")), entries[-1])
    if _age_days(active) < max_age:
        return None

    key_path = _keys_file()
    if not _acquire_rotate_lock(key_path):
        return None
    try:
        # 拿到锁后重读：另一个 worker 可能已在等待期间完成轮换
        entries = _load_raw_ring()
        if not entries:
            return None
        active = next((k for k in entries if k.get("active")), entries[-1])
        if _age_days(active) < max_age:
            return None
        for item in entries:
            item["active"] = False
        new_key = new_key_entry()
        entries.append(new_key)
        kept = [k for k in entries if k is new_key or _age_days(k) <= keep]
        write_key_ring(kept)
    finally:
        _release_rotate_lock(key_path)
    logger.warning(f"[JWT] 自动轮换完成：{active.get('kid')} -> {new_key['kid']}")
    return {"old_kid": active.get("kid"), "new_kid": new_key["kid"]}
