# -*- coding: utf-8 -*-
"""产物存储抽象：本地磁盘 / 阿里云 OSS。

设计原则：
- 后端主路径仍然是「NAS（或本地磁盘）上的项目目录」，读写走 POSIX，保证执行引擎
  的沙箱、压缩、diff 这些需要随机读写的能力不受影响；
- OSS 承担**归档与共享**：把项目目录打包上传、生成带签名的临时下载链接，
  这样公网演示或异地恢复时不必把整台 ECS 的盘暴露出来；
- 凭据只从环境变量读取；缺凭据时工厂直接抛错，不做「静默降级成 local」，
  避免存储配置错误被静默掩盖。

环境变量（与 deploy/aliyun/.env.production.example 对齐）：
    STORAGE_BACKEND=local|oss
    STORAGE_LOCAL_ROOT=<本地归档目录，默认 backend/../uploads/archive>
    OSS_ENDPOINT=https://oss-cn-beijing.aliyuncs.com
    OSS_BUCKET=iacp-artifacts
    OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET
    OSS_PREFIX=iacp/
"""
from __future__ import annotations

import json
import os
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from loguru import logger

from app.core.observability import log_swallowed


class StorageError(RuntimeError):
    """存储后端不可用或配置缺失。"""


@dataclass
class StoredObject:
    key: str
    size: int
    backend: str
    url: Optional[str] = None


class BaseStorage:
    backend = "base"

    def put_bytes(self, key: str, data: bytes) -> StoredObject:  # pragma: no cover - 抽象
        raise NotImplementedError

    def put_file(self, key: str, src: Path | str) -> StoredObject:  # pragma: no cover
        raise NotImplementedError

    def url_for(self, key: str, expires: int = 3600) -> Optional[str]:
        return None

    def exists(self, key: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def health(self) -> dict:  # pragma: no cover
        raise NotImplementedError

    def delete(self, key: str, retention_days: int = 7) -> dict:  # pragma: no cover
        """软删除：对象移入 trash/ 前缀，保留 retention_days 天。"""
        raise NotImplementedError

    def restore(self, key: str) -> dict:  # pragma: no cover
        """从回收站恢复对象。"""
        raise NotImplementedError

    def list_trash(self) -> list[dict]:  # pragma: no cover
        raise NotImplementedError

    def purge_expired(self, retention_days: int = 7) -> dict:  # pragma: no cover
        """物理删除超过保留期的回收站对象（生命周期策略兜底）。"""
        raise NotImplementedError

    def setup_lifecycle_rule(self, days: int = 7) -> dict:  # pragma: no cover - 抽象
        """配置 trash/ 前缀的桶级生命周期规则；无桶后端必须显式覆盖。"""
        raise NotImplementedError


class LocalStorage(BaseStorage):
    """本地/挂载盘存储：归档目录写在 NAS 或 ECS 数据盘上。"""

    backend = "local"

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        key = key.replace("\\", "/").lstrip("/")
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise StorageError(f"key 越界: {key}")
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def put_bytes(self, key: str, data: bytes) -> StoredObject:
        p = self._path(key)
        p.write_bytes(data)
        return StoredObject(key=key, size=len(data), backend=self.backend, url=self.url_for(key))

    def put_file(self, key: str, src: Path | str) -> StoredObject:
        src = Path(src)
        p = self._path(key)
        p.write_bytes(src.read_bytes())
        return StoredObject(key=key, size=p.stat().st_size, backend=self.backend, url=self.url_for(key))

    def url_for(self, key: str, expires: int = 3600) -> Optional[str]:
        # 本地后端不签发 URL：由后端已有的 /projects 下载接口托管
        return None

    def exists(self, key: str) -> bool:
        try:
            return self._path(key).exists()
        except StorageError:
            return False

    def health(self) -> dict:
        ok = True
        detail = "writable"
        try:
            probe = self.root / ".health_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except Exception as exc:  # 只读挂载、NAS 掉线都会落到这里
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        return {"backend": self.backend, "writable": ok, "detail": detail}

    # ── 回收站（本地实现：trash/ 子目录 + manifest 侧车文件） ──────────
    TRASH_PREFIX = "trash/"

    def _trash_manifest(self, key: str) -> Path:
        return self._path(f"{self.TRASH_PREFIX}{key}.manifest.json")

    def delete(self, key: str, retention_days: int = 7) -> dict:
        src = self._path(key)
        if not src.exists():
            raise StorageError(f"对象不存在: {key}")
        trash_path = self._path(f"{self.TRASH_PREFIX}{key}")
        trash_path.parent.mkdir(parents=True, exist_ok=True)
        src.replace(trash_path)
        purge_at = time.time() + retention_days * 86400
        self._trash_manifest(key).write_text(
            json.dumps({"key": key, "deleted_at": time.time(), "purge_at": purge_at},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        return {"key": key, "trash_key": f"{self.TRASH_PREFIX}{key}", "purge_at": purge_at}

    def restore(self, key: str) -> dict:
        trash_path = self._path(f"{self.TRASH_PREFIX}{key}")
        if not trash_path.exists():
            raise StorageError(f"回收站中不存在: {key}")
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        trash_path.replace(target)
        self._trash_manifest(key).unlink(missing_ok=True)
        return {"key": key, "restored": True}

    def list_trash(self) -> list[dict]:
        items = []
        trash_root = self._path(self.TRASH_PREFIX)
        if not trash_root.exists():
            return items
        for manifest in trash_root.rglob("*.manifest.json"):
            try:
                items.append(json.loads(manifest.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                continue
        return sorted(items, key=lambda x: x.get("deleted_at", 0), reverse=True)

    def purge_expired(self, retention_days: int = 7) -> dict:
        now = time.time()
        deleted = []
        for item in self.list_trash():
            if item.get("purge_at", 0) <= now:
                trash_path = self._path(f"{self.TRASH_PREFIX}{item['key']}")
                trash_path.unlink(missing_ok=True)
                self._trash_manifest(item["key"]).unlink(missing_ok=True)
                deleted.append(item["key"])
        return {"purged": deleted}

    def setup_lifecycle_rule(self, days: int = 7) -> dict:
        """本地盘没有桶级生命周期：如实返回 ok=False，过期清理由 purge_expired 按 purge_at 兜底。"""
        return {
            "ok": False,
            "supported": False,
            "rule": f"trash/{days}d",
            "detail": "local 存储后端没有桶级生命周期规则，回收站过期清理由 purge_expired 兜底",
        }


class OssStorage(BaseStorage):
    """阿里云 OSS 归档后端（oss2 SDK，延迟导入避免影响本地启动）。"""

    backend = "oss"

    def __init__(self, endpoint: str, bucket: str, access_key_id: str,
                 access_key_secret: str, prefix: str = ""):
        missing = [n for n, v in (
            ("OSS_ENDPOINT", endpoint), ("OSS_BUCKET", bucket),
            ("OSS_ACCESS_KEY_ID", access_key_id), ("OSS_ACCESS_KEY_SECRET", access_key_secret),
        ) if not (v or "").strip()]
        if missing:
            raise StorageError("OSS 配置缺失: " + ", ".join(missing))
        self.endpoint = endpoint.strip()
        self.bucket_name = bucket.strip()
        self.ak = access_key_id.strip()
        self.sk = access_key_secret.strip()
        self.prefix = (prefix or "").strip().strip("/")
        self._bucket_obj = None

    def _bucket(self):
        if self._bucket_obj is None:
            try:
                import oss2  # noqa: F401  延迟导入
            except ImportError as exc:
                raise StorageError("未安装 oss2：pip install oss2（或 requirements 追加）") from exc
            auth = oss2.Auth(self.ak, self.sk)
            self._bucket_obj = oss2.Bucket(auth, self.endpoint, self.bucket_name)
        return self._bucket_obj

    def _key(self, key: str) -> str:
        key = key.replace("\\", "/").lstrip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def put_bytes(self, key: str, data: bytes) -> StoredObject:
        full = self._key(key)
        self._bucket().put_object(full, data)
        return StoredObject(key=full, size=len(data), backend=self.backend, url=self.url_for(key))

    def put_file(self, key: str, src: Path | str) -> StoredObject:
        src = Path(src)
        full = self._key(key)
        self._bucket().put_object_from_file(full, str(src))
        return StoredObject(key=full, size=src.stat().st_size, backend=self.backend, url=self.url_for(key))

    def url_for(self, key: str, expires: int = 3600) -> Optional[str]:
        full = self._key(key)
        try:
            return self._bucket().sign_url("GET", full, expires, slash_safe=True)
        except Exception as exc:  # 签名失败不阻断上传，如实返回 None
            logger.warning(f"[Storage] OSS 签名失败 key={full}: {exc}")
            return None

    def exists(self, key: str) -> bool:
        try:
            return bool(self._bucket().object_exists(self._key(key)))
        except Exception as exc:
            logger.warning(f"[Storage] OSS 探测失败 {key}: {exc}")
            return False

    def health(self) -> dict:
        try:
            info = self._bucket().get_bucket_info()
            region = getattr(info, "location", "") or ""
            return {"backend": self.backend, "bucket": self.bucket_name,
                    "endpoint": self.endpoint, "region": region, "ok": True, "detail": "reachable"}
        except Exception as exc:
            return {"backend": self.backend, "bucket": self.bucket_name,
                    "endpoint": self.endpoint, "ok": False,
                    "detail": f"{type(exc).__name__}: {exc}"}

    # ── 回收站（OSS 实现：copy 到 trash/ 前缀 + 生命周期规则代码就绪） ──
    TRASH_PREFIX = "trash/"

    def delete(self, key: str, retention_days: int = 7) -> dict:
        full = self._key(key)
        trash_full = f"{self.prefix}/{self.TRASH_PREFIX}{key}" if self.prefix else f"{self.TRASH_PREFIX}{key}"
        bucket = self._bucket()
        bucket.copy_object(self.bucket_name, full, trash_full)
        bucket.delete_object(full)
        purge_at = time.time() + retention_days * 86400
        return {"key": key, "trash_key": trash_full, "purge_at": purge_at}

    def restore(self, key: str) -> dict:
        trash_full = f"{self.prefix}/{self.TRASH_PREFIX}{key}" if self.prefix else f"{self.TRASH_PREFIX}{key}"
        full = self._key(key)
        bucket = self._bucket()
        bucket.copy_object(self.bucket_name, trash_full, full)
        bucket.delete_object(trash_full)
        return {"key": key, "restored": True}

    def list_trash(self) -> list[dict]:
        bucket = self._bucket()
        prefix = f"{self.prefix}/{self.TRASH_PREFIX}" if self.prefix else self.TRASH_PREFIX
        items = []
        for obj in bucket.list_objects(prefix=prefix).object_list:
            if obj.key.endswith(".manifest.json"):
                continue
            items.append({"key": obj.key[len(prefix):], "trash_key": obj.key,
                          "size": obj.size, "deleted_at": None, "purge_at": None})
        return items

    def purge_expired(self, retention_days: int = 7) -> dict:
        # 生产联调项：依赖 OSS 生命周期规则自动过期 trash/ 前缀对象；
        # 代码侧按 manifest 的 purge_at 删除（与本地实现对齐）。
        bucket = self._bucket()
        purged = []
        for item in self.list_trash():
            if item.get("purge_at") and item["purge_at"] <= time.time():
                bucket.delete_object(item["trash_key"])
                purged.append(item["key"])
        return {"purged": purged}

    def setup_lifecycle_rule(self, days: int = 7) -> dict:
        """为 trash/ 前缀配置 OSS 生命周期规则（生产联调项：需真实 bucket 验证）。"""
        try:
            import oss2

            rule = oss2.models.LifecycleRule(f"trash-expiry-{days}", days,
                                             prefix=f"{self.prefix}/{self.TRASH_PREFIX}".strip("/") + "/")
            self._bucket().put_bucket_lifecycle([rule])
            return {"ok": True, "rule": f"trash/{days}d"}
        except Exception as exc:
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _local_root_default() -> Path:
    from app.core.paths import uploads_root

    return uploads_root() / "archive"


def build_storage() -> BaseStorage:
    """按配置构建存储后端；每次调用都读环境，便于测试与热切换。"""
    from app.config import settings

    backend = (settings.storage_backend or "local").strip().lower()
    if backend in ("", "local", "disk", "nas"):
        root = (settings.storage_local_root or "").strip()
        return LocalStorage(root or _local_root_default())
    if backend in ("fake", "fake-oss"):
        # 本机测试用内存后端：语义与 OSS 分支一致，不产生任何外部请求
        from app.services.storage_fake import FakeOssStorage

        return FakeOssStorage(
            bucket=settings.oss_bucket or "fake-bucket",
            prefix=settings.oss_prefix,
        )
    if backend in ("oss", "aliyun_oss"):
        return OssStorage(
            endpoint=settings.oss_endpoint,
            bucket=settings.oss_bucket,
            access_key_id=settings.oss_access_key_id,
            access_key_secret=settings.oss_access_key_secret,
            prefix=settings.oss_prefix,
        )
    raise StorageError(f"未知 STORAGE_BACKEND: {backend}（可选 local / oss）")


_storage: Optional[BaseStorage] = None


def get_storage() -> BaseStorage:
    global _storage
    if _storage is None:
        _storage = build_storage()
    return _storage


def reset_storage() -> None:
    """测试与运行时切换用：下一次 get_storage() 重新构建。"""
    global _storage
    _storage = None


def storage_health() -> dict:
    """健康检查用；任何异常都收敛成结构化结果，不抛给 /health。"""
    try:
        return get_storage().health()
    except Exception as exc:
        return {"backend": (os.environ.get("STORAGE_BACKEND") or "unknown"),
                "ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def archive_directory(src_dir: Path | str, key_prefix: str, storage: BaseStorage | None = None,
                      name: str | None = None) -> StoredObject:
    """把目录打成 tar.gz 后上传，返回对象信息（OSS 会附带签名 URL）。"""
    src = Path(src_dir)
    if not src.is_dir():
        raise StorageError(f"目录不存在: {src}")
    # 临时目录名必须唯一：用秒级时间戳做名字时，同一秒内的两个归档请求会
    # 复用同一个目录，后一个把前一个的 tar.gz 覆盖/删掉，表现为"归档随机丢失"。
    work = Path(tempfile.mkdtemp(prefix="iacp-archive-"))
    try:
        archive_path = work / (name or f"{src.name}.tar.gz")
        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(str(src), arcname=src.name)
        st = storage or get_storage()
        prefix = key_prefix.strip("/")
        key = f"{prefix}/{archive_path.name}" if prefix else archive_path.name
        obj = st.put_file(key, archive_path)
        logger.info(f"[Storage] 已归档 {src} -> {obj.backend}:{obj.key} ({obj.size} bytes)")
        return obj
    finally:
        try:
            for f in work.glob("*"):
                f.unlink(missing_ok=True)
            work.rmdir()
        except Exception as exc:  # pragma: no cover - 临时目录清理失败
            log_swallowed(
                __name__, "archive_directory", exc, level="warning"
            )  # pragma: no cover
