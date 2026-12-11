"""把 backend/.env.example 与 app.config.Settings 对齐。

`.env.example` 前半部分是人工维护的分节说明（数据库、安全、CORS、LLM 等），
后半部分由本脚本生成：列出所有"有默认值、通常不用改"的配置项。这样新增配置
时不会出现"代码里有、示例里查不到"的盲区，也不会因为手写默认值而与
`config.py` 漂移——默认值直接取自 Settings。

用法：
    cd iacp/backend && python scripts/sync_env_example.py
生成后再跑一次 tests_ops，`test_env_example_covers_every_setting` 会校验覆盖。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402

MARKER = "# ── 其余配置项（由 scripts/sync_env_example.py 自动生成，勿手改） ──"
ENV_PATH = Path(__file__).resolve().parents[1] / ".env.example"

# 形如 `KEY=value` 或 `# KEY=value`，用于判断某个配置项是否已经人工写在上半部分
_DOCUMENTED = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=", re.M)


def _format_default(value: object) -> str:
    """把默认值渲染成可直接抄进 .env 的字面量；无法表达的类型留空。"""
    if isinstance(value, SecretStr) or value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    # 列表 / 字典 / 自定义对象：留空，注释里保留类型提示由人工按需填写
    return ""


def documented_names(text: str) -> set[str]:
    return set(_DOCUMENTED.findall(text))


def generated_block(head: str) -> str:
    """生成兜底配置块；上半部分已写过的配置项不重复列出。"""
    known = documented_names(head)
    lines = [MARKER]
    for name in sorted(Settings.model_fields):
        env_name = name.upper()
        if env_name in known:
            continue
        default = Settings.model_fields[name].get_default(call_default_factory=True)
        lines.append(f"# {env_name}={_format_default(default)}")
    return "\n".join(lines) + "\n"


def sync(path: Path = ENV_PATH) -> str:
    text = path.read_text(encoding="utf-8")
    head = text.split(MARKER)[0].rstrip() + "\n\n"
    return head + generated_block(head)


def main() -> int:
    content = sync()
    ENV_PATH.write_text(content, encoding="utf-8", newline="\n")
    total = len(Settings.model_fields)
    print(f"已同步 {ENV_PATH}：共 {total} 个配置项（人工分节 + 自动兜底）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
