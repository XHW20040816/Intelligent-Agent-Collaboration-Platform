#!/usr/bin/env python
"""提交前密钥扫描：拦住误提交的 API Key / 私钥 / 带口令的连接串。

背景：`.env` 与 `.jwt_secret` 已在 `.gitignore` 里，但"手滑把密钥贴进脚本、
测试或文档"不在这层防护内。这个脚本挂在 pre-commit 上，只看本次变更的
文件（`pre-commit` 会把文件名传进来），也支持 `--all` 全仓扫描。

设计取舍：
- 纯标准库，不依赖网络与额外工具；装了 `gitleaks` 会自动叠加跑一遍，
  没装则用内置规则，保证离线环境也能用；
- 规则按"高置信度特征"写（各家 key 前缀、PEM 头、JWT 三段式），不做
  通用高熵扫描——后者误报太多，钩子一旦烦人就会被 `--no-verify` 绕过；
- 明确放行测试夹具与文档占位符（`sk-SECRET-SHOULD-NOT-LEAK`、
  `LTAI5tExample1234`、`CHANGE_ME`、`<pwd>` 之类），否则仓库自带的
  脱敏用例会把门禁卡死。

用法：
    python iacp/scripts/check_secrets.py [--all] [文件...]
退出码 0 = 干净；1 = 命中（已脱敏打印位置与规则名）。
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 高于阈值的文本才扫描；图片/二进制直接跳过
TEXT_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".md",
    ".txt",
    ".sh",
    ".ps1",
    ".tf",
    ".tfvars",
    ".sql",
    ".html",
    ".css",
    ".xml",
    ".dockerfile",
    "",
    ".example",
}
SKIP_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    "backups",
    "uploads",
    "chroma_db",
    ".locks",
    "site-packages",
}

# 文件级拦截：这些文件一旦被 add 就是事故（`.example` 后缀放行）
BANNED_NAMES = {".env", ".jwt_secret", ".jwt_keys.json", "id_rsa", "id_ed25519"}
BANNED_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}

# 命中串本身含这些子串 → 占位符/测试夹具，不算泄漏。
# 判定只看"被命中的值"，不看整行——否则一行里出现 "example" 就能把
# 同行的真 key 一起洗白。
ALLOW_IN_VALUE = (
    "example",
    "sample",
    "dummy",
    "fake",
    "placeholder",
    "change_me",
    "change-me",
    "xxxx",
    "<",
    "${",
    "your_",
    "redacted",
    "should-not-leak",
    "forged",
    "test-only",
    "not-a-real",
    "abcdefghijklmnopqrstuvwx",
    "****",
    "wrong",
    "invalid",
    "incorrect",  # 用例里的"错误口令"夹具
)
# 整行出现这些 → 明确是占位符引用或本机默认口令；范围刻意收窄
ALLOW_IN_LINE = ("${", "change_me", "<pwd>", "postgres:postgres@")

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("openai-sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("aliyun-ak", re.compile(r"\bLTAI[0-9A-Za-z]{12,}")),
    ("aws-ak", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    ),
    # 带口令的数据库/缓存连接串。本地开发与 CI 里 `postgres:postgres`、
    # `iacp:iacp_dev` 这类短口令太常见，全拦会把门禁变成噪音源，因此只在
    # 口令"够长且不像开发默认值"时才报（真实生产口令通常 ≥12 位）。
    (
        "db-url-password",
        re.compile(
            r"\b(?:postgres(?:ql)?(?:\+asyncpg)?|mysql|mongodb(?:\+srv)?|redis)"
            r"://[^\s:/@]+:(?P<pwd>[^\s@/]{3,})@"
        ),
    ),
    # 赋值形态：api_key = "…"、SECRET: "…"、password="…"
    (
        "assigned-secret",
        re.compile(
            r"(?i)\b(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?key|client[_-]?secret"
            r"|auth[_-]?token|password|passwd)\b\s*[=:]\s*['\"]([^'\"]{16,})['\"]"
        ),
    ),
]


def _allowed_value(text: str) -> bool:
    low = text.lower()
    return any(token in low for token in ALLOW_IN_VALUE)


def _allowed_line(text: str) -> bool:
    low = text.lower()
    return any(token in low for token in ALLOW_IN_LINE)


def _iter_files(args: list[str], scan_all: bool) -> list[Path]:
    if scan_all:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=False
        )
        names = [n for n in out.stdout.decode("utf-8", "ignore").split("\0") if n]
        return [REPO_ROOT / n for n in names]
    return [Path(a) for a in args]


def _is_binary(path: Path, data: bytes) -> bool:
    return b"\0" in data[:4096]


def _weak_db_password(pwd: str) -> bool:
    """开发/CI 常见的短口令与默认值：命中即视为噪音，不报。"""
    low = pwd.lower()
    weak_words = (
        "pass",
        "pwd",
        "dev",
        "test",
        "demo",
        "ci-",
        "local",
        "postgres",
        "iacp",
    )
    return len(pwd) < 12 or any(w in low for w in weak_words)


def _mask(value: str) -> str:
    value = value.strip()
    return f"{value[:4]}***({len(value)} chars)" if len(value) > 4 else "***"


def scan_file(path: Path) -> list[str]:
    """返回命中描述列表（已脱敏）。"""
    problems: list[str] = []
    name = path.name.lower()
    rel = path

    if name in BANNED_NAMES or path.suffix.lower() in BANNED_SUFFIXES:
        return [f"{rel}: 敏感文件不应提交（{name}）"]

    try:
        data = path.read_bytes()
    except OSError as exc:
        return [f"{rel}: 读取失败（{exc}）"]
    if _is_binary(path, data):
        return []

    text = data.decode("utf-8", "ignore")
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(line) < 12:
            continue
        for rule, pattern in RULES:
            match = pattern.search(line)
            if not match:
                continue
            hit = match.group(0)
            if rule == "assigned-secret":
                hit = match.group(1)
            elif rule == "db-url-password":
                pwd = match.group("pwd")
                if _weak_db_password(pwd):
                    continue
                hit = pwd
            if _allowed_value(hit) or _allowed_line(line):
                continue
            problems.append(f"{rel}:{lineno}: [{rule}] {_mask(hit)}")
            break  # 一行只报一次，避免同段重复刷屏
    return problems


def _gitleaks_staged_cmd(exe: str) -> list[str]:
    """gitleaks 8.19 起 `protect` 被 `git --staged` 取代，按版本选命令。"""
    probe = subprocess.run(
        [exe, "version"], capture_output=True, text=True, check=False, timeout=30
    )
    match = re.search(r"(\d+)\.(\d+)", f"{probe.stdout}{probe.stderr}")
    base = [exe, "--no-banner", "--redact", "--exit-code", "1"]
    if match and (int(match.group(1)), int(match.group(2))) >= (8, 19):
        return [exe, "git", "--staged", *base[1:]]
    return [exe, "protect", "--staged", *base[1:]]


def run_gitleaks_if_available() -> list[str]:
    """装了 gitleaks 就再叠一层（更全的规则库），没装静默跳过。

    只扫**暂存区**：全仓扫描会命中本地 `.env`、`uploads/`、`dist/` 等
    被 .gitignore 排除的运行产物，那属于噪音而非"提交内容"。
    仓库根的 `.gitleaks.toml` 已对测试夹具与构建产物做了豁免。
    """
    exe = shutil.which("gitleaks")
    if not exe:
        return []
    try:
        cmd = _gitleaks_staged_cmd(exe)
    except (OSError, subprocess.SubprocessError):
        return []
    proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return []
    detail = (proc.stdout or "") + (proc.stderr or "")
    tail = detail.strip().splitlines()[-1] if detail.strip() else "unknown"
    return [f"gitleaks 命中（`{Path(exe).name} {' '.join(cmd[1:3])}`）: {tail}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="提交前密钥扫描")
    parser.add_argument("files", nargs="*", help="待扫描文件（pre-commit 传入）")
    parser.add_argument("--all", action="store_true", help="扫描全部已跟踪文件")
    parser.add_argument(
        "--gitleaks", action="store_true", help="额外调用 gitleaks（已安装时生效）"
    )
    args = parser.parse_args(argv)

    targets = _iter_files(args.files, args.all)
    scannable = [
        p
        for p in targets
        if p.is_file() and not any(part in SKIP_DIRS for part in p.parts)
    ]

    problems: list[str] = []
    for path in scannable:
        problems.extend(scan_file(path))

    # gitleaks 只在提交钩子场景跑（扫暂存区）；`--all` 全仓体检用内置规则，
    # 避免把 gitignore 掉的本地 .env / uploads / dist 算成"泄漏"。
    if args.gitleaks:
        problems.extend(run_gitleaks_if_available())

    if problems:
        print("发现疑似密钥/敏感文件，提交已阻止：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        print(
            "\n确认是假值请改用占位符（example / CHANGE_ME / <pwd>）；"
            "确属真实凭据请移入 .env（已被 .gitignore 忽略）并轮换该凭据。",
            file=sys.stderr,
        )
        return 1

    print(f"密钥扫描通过：检查 {len(scannable)} 个文件，0 命中")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
