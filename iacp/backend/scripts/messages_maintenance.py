"""messages 表维护的运维入口。

背景：清理默认按 365 天保留，正常演示数据永远删不到东西——于是"清理 0 条"
既可能是配置正确、也可能根本没跑，日志里看不出来。

这个脚本给一个确定答案：

    python scripts/messages_maintenance.py              # 只报告，不删（默认）
    python scripts/messages_maintenance.py --apply      # 真删
    python scripts/messages_maintenance.py --days 30    # 临时按 30 天看效果（配合 --apply）
    python scripts/messages_maintenance.py --json       # 机器可读输出

报告里的 `eligible_by_age` 就是"按当前阈值能删多少条"。它是 0 说明数据都
还没到期，不是清理坏了。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
os.chdir(BACKEND_DIR)
sys.path.insert(0, str(BACKEND_DIR))


def _fmt_dt(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, str):
        return value
    return value.isoformat(sep=" ", timespec="seconds")


async def main(args: argparse.Namespace) -> int:
    from app.api.deps import async_session
    from app.services.maintenance import message_stats, purge_messages

    stats = await message_stats(
        session_factory=async_session,
        retention_days=args.days,
        max_per_session=args.max_per_session,
    )

    if args.json and not args.apply:
        print(json.dumps(stats, ensure_ascii=False, indent=2, default=_fmt_dt))
        return 0

    print("── messages 表盘点 ──────────────────────────────")
    print(f"  总条数        : {stats['total']}")
    print(f"  最老消息      : {_fmt_dt(stats['oldest'])}")
    print(f"  最新消息      : {_fmt_dt(stats['newest'])}")
    print(f"  保留阈值      : {stats['retention_days']} 天"
          f"（cutoff={_fmt_dt(stats['cutoff'])}）")
    print(f"  已过期可删    : {stats['eligible_by_age']} 条")
    print(f"  单会话上限    : {stats['max_per_session']} 条"
          f"（最大会话 {stats['largest_session']} 条，可删 {stats['eligible_by_cap']} 条）")

    if not args.apply:
        print("\n（只读模式，未删除任何数据；加 --apply 才会真正清理）")
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2, default=_fmt_dt))
        return 0

    result = await purge_messages(
        session_factory=async_session,
        retention_days=args.days,
        max_per_session=args.max_per_session,
        dry_run=False,
    )
    print("\n── 清理结果 ────────────────────────────────────")
    print(f"  过期删除      : {result['deleted_by_age']} 条")
    print(f"  超限删除      : {result['deleted_by_cap']} 条"
          f"（{result['sessions_trimmed']} 个会话）")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=_fmt_dt))
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="messages 表盘点与清理")
    parser.add_argument("--days", type=int, default=None,
                        help="覆盖 MESSAGE_RETENTION_DAYS（<=0 表示不按时间删）")
    parser.add_argument("--max-per-session", type=int, default=None,
                        help="覆盖 MESSAGE_MAX_PER_SESSION（<=0 表示不按会话封顶）")
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只读）")
    parser.add_argument("--json", action="store_true", help="同时输出 JSON")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(parse_args())))
