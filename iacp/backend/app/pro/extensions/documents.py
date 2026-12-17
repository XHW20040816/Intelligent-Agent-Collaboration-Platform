"""`extensions` 的 documents 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

from loguru import logger

from app.config import settings

# ─── CrewAI（7.9：Pro Doc Agent 内部的多阶段文档流水线） ──────────────


def crewai_available() -> bool:
    try:
        import crewai  # noqa: F401
    except Exception:
        return False
    return True


def _slug(text: str) -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-").lower()
    return ascii_part[:40] or "document"


def _generate_document_with_crewai_sync(
    description: str,
    context: str,
    model_config,
    budget_chars: int,
) -> dict:
    """CrewAI Crew（sequential）四阶段流水线，同步执行，调用方包 to_thread。"""
    from crewai import Agent, Crew, Process, Task

    fmt = getattr(model_config, "api_format", "openai_chat")
    api_format = str(getattr(fmt, "value", fmt) or "openai_chat")
    prefix = "anthropic" if api_format == "anthropic_messages" else "openai"
    model_name = model_config.model
    if "/" not in model_name:
        model_name = f"{prefix}/{model_name}"
    llm_kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": model_config.api_key,
        "temperature": 0.2,
    }
    if model_config.base_url:
        llm_kwargs["base_url"] = model_config.base_url
    llm = _crewai_llm(llm_kwargs)

    architect = Agent(
        role="文档架构师",
        goal="根据需求与背景输出清晰的文档提纲",
        backstory="资深技术文档架构师，擅长把模糊需求整理成结构化提纲。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )
    author = Agent(
        role="技术文档作者",
        goal="按提纲输出完整、准确的 Markdown 正文",
        backstory="资深技术文档作者，输出严谨且结构完整。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )
    reviewer = Agent(
        role="文档审查者",
        goal="指出文档结构、准确性与完整性问题",
        backstory="严格的文档审查者，逐条列出问题并给出可执行修改意见。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )

    tasks = [
        Task(
            description=f"需求：{description}\n背景：{context}\n请输出文档提纲。",
            expected_output="Markdown 格式的文档提纲",
            agent=architect,
        ),
        Task(
            description="按给定提纲输出完整正文，覆盖提纲全部章节。",
            expected_output="完整 Markdown 正文",
            agent=author,
        ),
        Task(
            description="审查上一阶段的正文，指出结构、准确性与完整性问题。",
            expected_output="分条的审查意见",
            agent=reviewer,
        ),
        Task(
            description="按审查意见修订正文，输出最终 Markdown 文档。",
            expected_output="修订后的最终 Markdown 文档",
            agent=author,
        ),
    ]
    crew = Crew(
        agents=[architect, author, reviewer],
        tasks=tasks,
        process=Process.sequential,
        verbose=False,
    )
    result = crew.kickoff()

    # 阶段状态保存（7.9：Crew/Flow 保存文档阶段状态并支持失败重试）
    stage_outputs: list[str] = []
    for t in tasks:
        out = getattr(t, "output", None)
        stage_outputs.append(str(getattr(out, "raw", "") or ""))
    tu = getattr(result, "token_usage", None)
    usage = {
        "prompt_tokens": int(getattr(tu, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(tu, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(tu, "total_tokens", 0) or 0),
    }
    final = str(getattr(result, "raw", "") or "") or stage_outputs[-1]
    return {
        "final": final,
        "stage_outputs": stage_outputs,
        "usage": usage,
    }


def _crewai_llm(llm_kwargs: dict):
    from crewai import LLM

    try:
        return LLM(**llm_kwargs)
    except TypeError:
        llm_kwargs.pop("temperature", None)
        return LLM(**llm_kwargs)


async def generate_document(
    description: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    filename: str | None = None,
    budget_chars: int = 12000,
    model_config=None,
) -> dict:
    """提纲 → 正文 → 审查 → 修订，输出与 Doc Agent 的 files 契约一致。

    后端选择逻辑与 plan_with_review 相同：``pro_crewai_enabled`` 且依赖可用
    且提供模型配置时走真实 CrewAI Crew；否则走内置四阶段流水线；真实后端
    异常时降级并记录原因。``backend`` 字段只反映实际执行的后端。
    """
    context = (context or "")[:budget_chars]
    path = filename or f"docs/{_slug(description)}.md"

    degraded = ""
    if settings.pro_crewai_enabled and crewai_available() and model_config is not None:
        try:
            raw = await asyncio.to_thread(
                _generate_document_with_crewai_sync, description, context, model_config, budget_chars
            )
        except Exception as exc:  # noqa: BLE001 - CrewAI 故障不阻断主链路
            logger.warning(f"[CrewAI] 流水线执行失败，降级内置四阶段流水线: {exc}")
            degraded = f"crewai degraded: {type(exc).__name__}: {exc}"[:300]
        else:
            final = raw["final"] or raw["stage_outputs"][-1] if raw["stage_outputs"] else raw["final"]
            return {
                "files": {path: final},
                "language": "markdown",
                "pipeline": "crewai",
                "crewai_available": True,
                "crewai_enabled": True,
                "stages": ["outline", "draft", "review", "revise"],
                "stage_outputs": raw["stage_outputs"],
                "review_notes": (raw["stage_outputs"][2] if len(raw["stage_outputs"]) > 2 else "")[:2000],
                "model_calls": 4,
                "usage": raw["usage"],
                "degraded": "",
            }

    async def ask(role: str, body: str) -> str:
        out = call_model(
            [
                {"role": "system", "content": f"你是{role}。只输出 Markdown 内容。"},
                {"role": "user", "content": body[:budget_chars]},
            ]
        )
        if asyncio.iscoroutine(out):
            out = await out
        return str(out or "")

    outline = await ask("文档架构师", f"需求：{description}\n背景：{context}\n请输出文档提纲。")
    draft = await ask("技术文档作者", f"需求：{description}\n提纲：{outline}\n请输出完整正文。")
    review = await ask("文档审查者", f"正文：{draft[:budget_chars]}\n请指出结构、准确性与完整性问题。")
    final = await ask(
        "技术文档作者",
        f"正文：{draft[:budget_chars]}\n审查意见：{review}\n请输出修订后的最终 Markdown 文档。",
    )
    # 与 AutoGen 同理：实际执行的是内置四阶段流水线，CrewAI 仅暴露能力探测。
    return {
        "files": {path: final or draft},
        "language": "markdown",
        "pipeline": "builtin-flow",
        "crewai_available": crewai_available(),
        "crewai_enabled": bool(settings.pro_crewai_enabled),
        "stages": ["outline", "draft", "review", "revise"],
        "stage_outputs": [outline, draft, review, final or draft],
        "review_notes": review[:2000],
        "model_calls": 4,
        "degraded": degraded,
    }
