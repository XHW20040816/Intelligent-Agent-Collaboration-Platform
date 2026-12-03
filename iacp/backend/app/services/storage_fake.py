# -*- coding: utf-8 -*-
"""内存 Fake OSS 后端：本机验证 OSS 语义（签名 URL/回收站/生命周期）用。

与 OssStorage 实现同一 BaseStorage 接口，但数据留在进程内存里：
- 签发形如 ``https://fake-bucket.oss.local/<key>?Expires=...`` 的伪签名 URL；
- delete/restore/list_trash/purge_expired 语义与 OSS copy+delete 一致；
- 单元测试把 STORAGE_BACKEND=fake 后即可覆盖 OSS 分支逻辑，无需真实 bucket。
"""
from __future__ import annotations

import time

from app.services.storage import BaseStorage, StoredObject


class FakeOssStorage(BaseStorage):
    backend = "fake-oss"

    def __init__(self, bucket: str = "fake-bucket", prefix: str = ""):
        self.bucket_name = bucket
        self.prefix = (prefix or "").strip().strip("/")
        self.objects: dict[str, bytes] = {}
        self.trash: dict[str, dict] = {}  # trash_key -> {key, data, deleted_at, purge_at}

    def _key(self, key: str) -> str:
        key = key.replace("\\", "/").lstrip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def put_bytes(self, key: str, data: bytes) -> StoredObject:
        self.objects[self._key(key)] = data
        return StoredObject(key=self._key(key), size=len(data), backend=self.backend,
                            url=self.url_for(key))

    def put_file(self, key: str, src) -> StoredObject:
        from pathlib import Path

        data = Path(src).read_bytes()
        return self.put_bytes(key, data)

    def url_for(self, key: str, expires: int = 3600) -> str | None:
        return (f"https://{self.bucket_name}.oss.local/{self._key(key)}"
                f"?Expires={int(time.time()) + expires}&Signature=fake")

    def exists(self, key: str) -> bool:
        return self._key(key) in self.objects

    def health(self) -> dict:
        return {"backend": self.backend, "bucket": self.bucket_name, "ok": True,
                "detail": f"{len(self.objects)} objects (in-memory)"}

    # ── 回收站 ────────────────────────────────────────────────────────
    TRASH_PREFIX = "trash/"

    def delete(self, key: str, retention_days: int = 7) -> dict:
        full = self._key(key)
        if full not in self.objects:
            from app.services.storage import StorageError

            raise StorageError(f"对象不存在: {key}")
        trash_key = f"{self.prefix}/{self.TRASH_PREFIX}{key}" if self.prefix else f"{self.TRASH_PREFIX}{key}"
        self.trash[trash_key] = {
            "key": key, "data": self.objects.pop(full),
            "deleted_at": time.time(), "purge_at": time.time() + retention_days * 86400,
        }
        return {"key": key, "trash_key": trash_key, "purge_at": self.trash[trash_key]["purge_at"]}

    def restore(self, key: str) -> dict:
        trash_key = f"{self.prefix}/{self.TRASH_PREFIX}{key}" if self.prefix else f"{self.TRASH_PREFIX}{key}"
        item = self.trash.pop(trash_key, None)
        if item is None:
            from app.services.storage import StorageError

            raise StorageError(f"回收站中不存在: {key}")
        self.objects[self._key(key)] = item["data"]
        return {"key": key, "restored": True}

    def list_trash(self) -> list[dict]:
        return [
            {"key": v["key"], "trash_key": k, "size": len(v["data"]),
             "deleted_at": v["deleted_at"], "purge_at": v["purge_at"]}
            for k, v in self.trash.items()
        ]

    def purge_expired(self, retention_days: int = 7) -> dict:
        now = time.time()
        purged = [k for k, v in self.trash.items() if v["purge_at"] <= now]
        for k in purged:
            self.trash.pop(k)
        return {"purged": purged}

    def setup_lifecycle_rule(self, days: int = 7) -> dict:
        return {"ok": True, "rule": f"trash/{days}d", "detail": "fake provider"}
