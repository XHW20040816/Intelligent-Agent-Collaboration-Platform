"""生成"只含源码"的交付包：剔除依赖目录、运行产物与本地密钥。

用法：

    python iacp/scripts/make_delivery.py                 # 输出到上一级目录
    python iacp/scripts/make_delivery.py --out D:/x.zip
    python iacp/scripts/make_delivery.py --list          # 只统计，不压缩

背景：`最终版` 目录里混着 backend/venv（约 2.7 GB）、frontend/node_modules
（约 0.4 GB）、HuggingFace 缓存、三份 coverage、logs、uploads、chroma_db，
以及 backend/.env（JWT_SECRET_KEY / ENCRYPTION_KEY / AGENT_TOKEN /
BOOTSTRAP_ADMIN_TOKEN 的真实值）、.jwt_secret、.encryption_key、iacp.db
（用户表含密码哈希）。直接压缩既发不出去，也会把密钥一起交出去。

这些本地密钥仍在工作目录里供开发使用（`.gitignore` 已忽略它们，git 里只有
`.env.example`），因此规则必须由本脚本兜住：交付包不能把它们带出去。完整
清单与轮换步骤见 `docs/交付说明.md`。

脚本按"目录黑名单 + 文件名黑名单"取文件，压缩前再断言一次包内没有密钥类
文件名，避免规则漏改。它不删除本地文件，但**交付前请轮换这些密钥**（旧的
已经随目录拷贝过一次，就不能再当作秘密）。
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import zipfile
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 依赖目录 / 缓存 / 运行产物：整体跳过（os.walk 时直接剪枝）
EXCLUDED_DIRS = {
    ".git", ".github-worktrees",
    "venv", ".venv", "env",
    "node_modules", ".pnpm-store", ".yarn",
    ".cache", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".tox", ".coverage-html", "htmlcov",
    "coverage", "coverage-agents", "coverage-check",
    "dist", "build", "dist_delivery",
    ".tmp", ".screenshots", "k8s-evidence", "test-results", "playwright-report",
    "logs", "uploads", "chroma_db", "experiments",
    # 数据库备份含用户表与密码哈希，绝不能进交付包
    "backups",
    ".idea", ".vscode",
    # terraform 本地缓存：provider 可执行文件单个 300 MB+，`terraform init` 会重建
    ".terraform", "terraform.tfstate.d",
}

# 按相对路径精确跳过的目录：第三方技能包自带的演示素材（示例视频/图片 30 MB+），
# 名称不通用，用全路径避免误伤其它叫 demos 的目录
EXCLUDED_PATHS = {
    "iacp/backend/skills/pptxgenjs/demos",
}

# 文件名黑名单：本地密钥、数据库、运行产物、调试符号
EXCLUDED_FILES = (
    ".env", ".env.local", ".env.development", ".env.production",
    ".jwt_secret", ".encryption_key",
    "*.pem", "*.key", "*.p12", "*.jks", "*.keystore",
    "*.db", "*.db.bak*", "*.sqlite", "*.sqlite3", "*.rdb",
    "*.dump", "*.sql.gz",
    "*.log", "*.pyc", "*.pyo", "*.swp",
    "*.pdb",              # redis 调试符号，单个 5–9 MB，交付无用
    "redis.zip",
    ".coverage", ".coverage.*", "coverage.xml",
)

# 压缩前的二次断言：包内不允许出现这些文件名
SECRET_FILES = (
    ".env", ".env.local", ".jwt_secret", ".encryption_key",
    "*.pem", "*.key", "*.db", "*.rdb", "*.dump", "*.sql.gz",
)


def _excluded(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in EXCLUDED_FILES)


def iter_payload(root: Path):
    """按黑名单筛选待打包文件（相对路径）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in EXCLUDED_DIRS
            and (base / d).relative_to(root).as_posix() not in EXCLUDED_PATHS
        )
        for name in sorted(filenames):
            if _excluded(name):
                continue
            yield (base / name).relative_to(root)


def build(root: Path = REPO_ROOT, out: Path | None = None, dry_run: bool = False) -> Path | None:
    if not (root / "iacp" / "backend").is_dir():
        raise SystemExit(f"仓库根目录不正确：{root}")

    files = list(iter_payload(root))
    total = sum((root / rel).stat().st_size for rel in files)

    leaked = [str(rel) for rel in files if _excluded(rel.name)]
    if leaked:  # 理论上不可能：留作规则改动后的兜底
        raise SystemExit(f"过滤规则失效，包内仍有敏感文件：{leaked[:5]}")

    print(f"待打包文件：{len(files)} 个，原始体积 {total / 1024 / 1024:.1f} MB")
    if dry_run:
        return None

    if out is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        out = root.parent / f"IACP_delivery_{stamp}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in files:
            zf.write(root / rel, rel.as_posix())

    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        secret = [
            n for n in names if any(fnmatch.fnmatch(Path(n).name, p) for p in SECRET_FILES)
        ]
        if secret:
            out.unlink(missing_ok=True)
            raise SystemExit(f"压缩包内发现密钥类文件，已删除产物：{secret[:5]}")

    size = out.stat().st_size / 1024 / 1024
    print(f"已生成：{out}")
    print(f"压缩包：{len(names)} 个文件，{size:.1f} MB")
    print(
        "提醒：本机 .env / .jwt_secret / .encryption_key / *.db 未进入交付包，"
        "但它们已随目录被复制过，交付前应轮换 JWT_SECRET_KEY、ENCRYPTION_KEY、"
        "AGENT_TOKEN、BOOTSTRAP_ADMIN_TOKEN。"
    )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成只含源码的交付压缩包")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="仓库根目录")
    parser.add_argument("--out", type=Path, default=None, help="输出 zip 路径")
    parser.add_argument("--list", action="store_true", help="只统计，不生成压缩包")
    args = parser.parse_args(argv)
    build(root=args.root, out=args.out, dry_run=args.list)
    return 0


if __name__ == "__main__":
    sys.exit(main())
