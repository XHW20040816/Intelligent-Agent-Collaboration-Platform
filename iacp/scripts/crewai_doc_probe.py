"""在 Agent 容器内验证 CrewAI 文档流水线（代理模式）。

跑在 ``iacp-agents`` Pod 里，直接用 Agent 自己的代码路径：
``agents.shared.agent_server._maybe_crewai_document``。

判据不是"import crewai 成功"，而是：

1. ``crewai`` 真的装在这个镜像里（否则入口第一行就返回 None）；
2. 给一个**真实任务令牌**时，四阶段流水线跑出文档；
3. 给一个**坏令牌**时失败并回退 —— 说明产出来自"经后端代理调用模型"，
   而不是容器里某份残留的厂商凭据（本镜像不注入任何厂商 key）。

用法（令牌由后端签发后塞进环境变量）::

    python - < crewai_doc_probe.py            # 需要 PROBE_TOKEN / PROBE_MODEL

输出 JSON 到 stdout，便于直接落成证据文件。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

DESCRIPTION = "为 IACP 的文档生成能力写一份接口说明"
TASK_CONTEXT = "平台：FastAPI + CrewAI；目标：说明 /api/v1/pro/documents/generate 的输入输出"
CONTEXT = "上游依赖：模型调用经后端代理转发，Agent 不持有厂商密钥"


def _envelope(token: str, model: str) -> SimpleNamespace:
    return SimpleNamespace(
        content={
            "runtime_profile": "pro",
            "pro_crewai_enabled": True,
            "model_proxy": {"token": token, "model": model},
            "description": DESCRIPTION,
            "task_context": TASK_CONTEXT,
            "context": CONTEXT,
        }
    )


async def main() -> int:
    sys.path.insert(0, "/workspace")
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        import crewai

        version = getattr(crewai, "__version__", "?")
        check("crewai_installed", True, f"crewai=={version}")
    except Exception as exc:  # noqa: BLE001
        check("crewai_installed", False, f"{type(exc).__name__}: {exc}")
        print(json.dumps({"ok": False, "checks": checks}, ensure_ascii=False, indent=2))
        return 1

    from agents.shared import agent_server as srv

    token = os.environ.get("PROBE_TOKEN", "").strip()
    model = os.environ.get("PROBE_MODEL", "").strip()
    if not token or not model:
        check("probe_inputs", False, "缺少 PROBE_TOKEN / PROBE_MODEL")
        print(json.dumps({"ok": False, "checks": checks}, ensure_ascii=False, indent=2))
        return 2
    check("probe_inputs", True, f"model={model} token={token[:12]}…")

    # Agent 容器里不该有任何厂商密钥：这条不成立的话，下面"产出成功"就无法
    # 归因到代理链路。
    leaked = [
        name
        for name in os.environ
        if name.endswith("_API_KEY") and os.environ.get(name)
    ]
    check("no_vendor_key_in_agent", not leaked, f"厂商密钥环境变量: {leaked or '无'}")

    llm_kwargs = srv._crewai_llm_kwargs(None, {"token": token, "model": model})
    base_url = (llm_kwargs or {}).get("base_url", "")
    check(
        "llm_points_at_backend_proxy",
        base_url.endswith("/llm/v1"),
        f"base_url={base_url or '未构造'}",
    )

    started = time.time()
    raw = await srv._maybe_crewai_document(_envelope(token, model), "doc_agent")
    elapsed = round(time.time() - started, 1)
    check(
        "crewai_pipeline_produced_doc",
        bool(raw and len(raw.strip()) > 20),
        f"{len(raw or '')} 字符，{elapsed}s，首行={(raw or '').strip().splitlines()[:1]}",
    )

    # 反向对照：同一个入口、坏令牌 → 必须失败回退。若坏令牌也能产出，
    # 说明文档不是经代理来的（本地有凭据或 mock 兜底），上面的结论就不成立。
    bad = await srv._maybe_crewai_document(
        _envelope("invalid-token", model), "doc_agent"
    )
    check("bad_token_falls_back", bad is None, f"坏令牌返回: {str(bad)[:40] or None}")

    ok = all(item["ok"] for item in checks)
    print(
        json.dumps(
            {
                "ok": ok,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "container": os.environ.get("HOSTNAME", "?"),
                "checks": checks,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
