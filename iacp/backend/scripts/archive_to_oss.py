# -*- coding: utf-8 -*-
"""把项目产物归档到 OSS（或本地归档目录）。

用法（在 backend/ 目录下，用后端 venv 的 python）：
    python scripts/archive_to_oss.py --project <project_id>          # 单个项目
    python scripts/archive_to_oss.py --all                            # 全部项目
    python scripts/archive_to_oss.py --all --dry-run                  # 只打印将要上传的对象
    python scripts/archive_to_oss.py --project <id> --format zip      # 指定 tar.gz

依赖环境变量：STORAGE_BACKEND=oss + OSS_*（见 deploy/aliyun/.env.production.example）。
配合 cron / systemd timer 可做每日归档；归档后原目录仍在 NAS 上，不影响在线读写。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.paths import projects_root  # noqa: E402
from app.services.storage import StorageError, archive_directory, build_storage  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", help="项目 ID（uploads/projects 下的目录名）")
    ap.add_argument("--all", action="store_true", help="归档全部项目")
    ap.add_argument("--prefix", default="projects", help="OSS 对象前缀，默认 projects/")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = projects_root()
    print(f"产物根目录：{root}")
    if not root.exists():
        print("目录不存在，先跑过任务再归档")
        return 2

    targets = []
    if args.project:
        targets = [root / args.project]
    elif args.all:
        targets = [p for p in root.iterdir() if p.is_dir()]
    else:
        ap.print_help()
        return 2

    try:
        storage = build_storage()
    except StorageError as exc:
        print(f"存储后端不可用：{exc}")
        return 3

    failed = 0
    for t in targets:
        if not t.is_dir():
            print(f"跳过（不是目录）：{t.name}")
            continue
        if args.dry_run:
            print(f"[dry-run] 将归档 {t.name} -> {storage.backend}:{args.prefix}/{t.name}.tar.gz")
            continue
        try:
            obj = archive_directory(t, args.prefix, storage=storage)
            print(f"OK {obj.backend} {obj.key} {obj.size}B" + (f" {obj.url}" if obj.url else ""))
        except Exception as exc:
            failed += 1
            print(f"FAIL {t.name}: {type(exc).__name__}: {exc}")
    print(f"\n完成：成功 {len(targets) - failed}/{len(targets)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
