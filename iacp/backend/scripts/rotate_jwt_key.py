"""JWT 密钥轮换：新增 active key，旧 key 保留用于过渡校验。

用法::

    python scripts/rotate_jwt_key.py            # 轮换
    python scripts/rotate_jwt_key.py --list     # 查看当前密钥环（不输出 secret）

轮换后无需重启：jwt_keys 按文件 mtime 自动重载。旧 token 在 access/refresh
过期前仍可通过校验；确认旧 key 不再需要后，手工从文件删除即可。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import jwt_keys  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true", help="只打印 kid 与 active 状态")
    args = parser.parse_args()

    ring = jwt_keys.key_ring()
    if args.list:
        for item in ring:
            print(f"{item['kid']}\tactive={item['active']}")
        print(f"file: {jwt_keys._keys_file()}")
        return 0

    new_key = jwt_keys.new_key_entry()
    for item in ring:
        item["active"] = False
    ring.append(new_key)
    path = jwt_keys.write_key_ring(ring)
    print(f"[rotate] 新 active key: {new_key['kid']}")
    print(f"[rotate] 已写入 {path}；旧 key 仍参与校验，确认过渡结束后可手工删除")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
