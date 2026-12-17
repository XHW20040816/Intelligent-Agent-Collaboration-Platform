"""`backend/.env.example` 与 Settings 的一致性。

历史上新增配置项只写在 `app/config.py`，示例文件不更新，新部署者根本不知道
有这个开关（例如 EVENT_SIGNING_KEY、AUTOSCALER_ENABLED）。现在示例文件由
`scripts/sync_env_example.py` 生成兜底块，这里守住两条不变量：
覆盖完整、重复同步不产生噪声 diff。
"""
from __future__ import annotations

from pathlib import Path

from app.config import Settings
from scripts import sync_env_example

BACKEND_DIR = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = BACKEND_DIR / ".env.example"


def test_env_example_covers_every_setting() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    documented = sync_env_example.documented_names(text)
    missing = sorted({name.upper() for name in Settings.model_fields} - documented)
    assert not missing, (
        "以下配置项没出现在 backend/.env.example 里（新部署者无从发现）："
        f"{missing[:8]}；执行 cd iacp/backend && python scripts/sync_env_example.py"
    )


def test_sync_is_idempotent(tmp_path: Path) -> None:
    target = tmp_path / ".env.example"
    target.write_text(ENV_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")

    first = sync_env_example.sync(target)
    target.write_text(first, encoding="utf-8")
    second = sync_env_example.sync(target)

    assert first == second, "重复同步必须得到相同文本，否则每次提交都会带出噪声 diff"


def test_generated_block_has_no_duplicates_and_usable_literals(tmp_path: Path) -> None:
    source = ENV_EXAMPLE.read_text(encoding="utf-8")
    block = sync_env_example.generated_block(source)

    head = source.split(sync_env_example.MARKER)[0]
    overlap = sync_env_example.documented_names(block) & sync_env_example.documented_names(head)
    assert not overlap, f"兜底块与人工分节重复列出：{sorted(overlap)[:8]}"
    # 布尔值要渲染成 true/false（能直接抄进 .env），不能是 Python 的 True/False
    assert "=True" not in block
    assert "=False" not in block
