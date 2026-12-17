"""`extensions` 的 review 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable

from loguru import logger

from app.config import settings
from app.core.observability import log_swallowed

from . import prompts


def autogen_available() -> bool:
    try:
        import autogen_agentchat  # noqa: F401
    except Exception:
        return False
    return True


def _autogen_model_client(model_config):
    """把 IACP 的模型配置转成 AutoGen 模型客户端。

    支持两种 API 格式：
    - ``openai_chat``：OpenAIChatCompletionClient；
    - ``anthropic_messages``：AnthropicChatCompletionClient（AutoGen 0.4.9+）。

    非官方模型名（如 deepseek/glm/qwen/claude）必须显式提供 ``model_info``，
    否则 0.4.x 会直接报 "model_info is required"。
    """
    model_info = {
        "vision": False,
        "function_calling": True,
        "json_output": True,
        "family": "unknown",
    }
    fmt = getattr(model_config, "api_format", "openai_chat")
    fmt = str(getattr(fmt, "value", fmt) or "openai_chat")

    kwargs: dict[str, Any] = {
        "model": model_config.model,
        "api_key": model_config.api_key,
        "model_info": model_info,
    }
    if model_config.base_url:
        kwargs["base_url"] = model_config.base_url

    if fmt == "anthropic_messages":
        from autogen_ext.models.anthropic import AnthropicChatCompletionClient

        # Anthropic SDK 固定拼 /v1/messages；base_url 自带 /v1 会变成 /v1/v1/messages。
        # 与 llm_client 的兼容处理保持一致，这里去掉尾部 /v1。
        base = str(kwargs.get("base_url") or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        if base:
            kwargs["base_url"] = base
        else:
            kwargs.pop("base_url", None)
        return AnthropicChatCompletionClient(**kwargs)

    from autogen_ext.models.openai import OpenAIChatCompletionClient

    return OpenAIChatCompletionClient(**kwargs)


def _is_negative_verdict(segment: str) -> bool:
    upper = segment.upper()
    return any(k in upper for k in prompts._NEG_VERDICT_EN) or any(
        k in segment for k in prompts._NEG_VERDICT_ZH
    )


def _is_positive_verdict(segment: str) -> bool:
    return "APPROVED" in segment.upper() or "通过" in segment or "批准" in segment


def _review_accepted(review_text: str) -> bool:
    """审查结论判定：先看"结论/判定"行，再退到最后一行，最后才全文兜底。

    两次踩坑：
    1. 先判 "APPROVED" 再判否定词，导致 "NOT APPROVED" 被算通过；
    2. 否定词全文扫描，正文里的 "暂不包含/暂不做项" 会把
       "## 结论：APPROVED" 误判为拒绝。
    结论必须由结论句决定，正文只作为没有结论句时的兜底。
    """
    text = str(review_text or "")
    cleaned = (
        text.replace("无需修订", "")
        .replace("无需补充", "")
        .replace("暂不做", "")
        .replace("暂不包含", "")
    )
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    verdict_lines: list[str] = []
    for line in lines:
        upper = line.upper()
        if "结论" in line or "判定" in line or "CONCLUSION" in upper:
            verdict_lines.append(line)
            break
    if not verdict_lines and lines:
        verdict_lines.append(lines[-1])
    for segment in verdict_lines:
        if _is_negative_verdict(segment):
            return False
        if _is_positive_verdict(segment):
            return True
    if _is_negative_verdict(cleaned):
        return False
    return _is_positive_verdict(cleaned)


def _usage_from_autogen_messages(messages: list) -> dict:
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    for msg in messages:
        mu = getattr(msg, "models_usage", None)
        if mu is None:
            continue
        usage["prompt_tokens"] += int(getattr(mu, "prompt_tokens", 0) or 0)
        usage["completion_tokens"] += int(getattr(mu, "completion_tokens", 0) or 0)
    return usage


def _transcript_from_autogen_messages(messages: list) -> list[dict]:
    out = []
    for msg in messages:
        content = getattr(msg, "content", "")
        out.append(
            {
                "source": str(getattr(msg, "source", "")),
                "content": content if isinstance(content, str) else str(content),
            }
        )
    return out


def _review_verdict(content: str, required_dimensions: list[str] | None = None) -> bool:
    """审查者发言的通过判定：优先解析 JSON 维度表，退回文本判定。

    必须维度里任何一项被标 false 都算不通过，避免"口头 APPROVED、维度表缺项"
    的自相矛盾输出混过去。
    """
    data = _extract_json_block(content or "") or {}
    if "accepted" in data:
        dims = data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {}
        required = list(required_dimensions or [])
        if any(dims.get(d) is False for d in required):
            return False
        return bool(data.get("accepted"))
    return _review_accepted(content or "")


def _autogen_termination(rounds_limit: int, required_dimensions: list[str] | None = None):
    """群聊终止条件：审查者给出**肯定式**通过才结束。

    不能直接用 TextMentionTermination("APPROVED")：它只做子串匹配，
    审查者说 "NOT APPROVED / 暂不 APPROVED / REVISE" 时也会命中，
    群聊在第一轮就终止，并且与 _review_accepted 一起把否定结论算成通过。
    这里复用同一套判定逻辑，保证"终止"和"验收"口径一致。

    不限来源时，规划者正文里只要出现 APPROVED（模板化输出、模型复述要求都
    可能带上），群聊会在第一个发言后就结束：rounds=0、缺审查意见。
    """
    from autogen_agentchat.base import TerminationCondition
    from autogen_agentchat.conditions import MaxMessageTermination
    from autogen_agentchat.messages import StopMessage

    required = list(required_dimensions or [])

    class _ReviewerApprovedTermination(TerminationCondition):
        def __init__(self) -> None:
            self._terminated = False

        @property
        def terminated(self) -> bool:
            return self._terminated

        async def __call__(self, messages) -> StopMessage | None:
            for message in messages:
                if getattr(message, "source", "") != prompts._AUTOGEN_REVIEWER:
                    continue
                content = getattr(message, "content", "")
                if isinstance(content, str) and _review_verdict(content, required):
                    self._terminated = True
                    return StopMessage(
                        content="审查者确认通过",
                        source="_ReviewerApprovedTermination",
                    )
            return None

        async def reset(self) -> None:
            self._terminated = False

    return _ReviewerApprovedTermination() | MaxMessageTermination(
        max_messages=2 * rounds_limit + 2
    )


async def _plan_with_autogen(
    topic: str,
    context: str,
    model_config,
    rounds_limit: int,
    budget_chars: int,
    client_factory: Callable[..., object] | None = None,
    required_dimensions: list[str] | None = None,
) -> dict:
    """真实 AutoGen AgentChat：规划者/审查者 RoundRobin 群聊讨论。

    终止条件：审查者给出肯定式通过（复用 ``_review_verdict``）或达到最大
    轮次上限（MaxMessageTermination，规划者+审查者各一条记一轮）。
    ``client_factory`` 只为测试注入可回放的模型客户端，生产路径不传。
    规划者/审查者共用 ``PLAN_QUALITY_RUBRIC``，与统一审查者口径一致。
    """
    from autogen_agentchat.agents import AssistantAgent
    from autogen_agentchat.teams import RoundRobinGroupChat

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(prompts.DIMENSION_LABELS.get(d, d) for d in required)
    client = (client_factory or _autogen_model_client)(model_config)
    planner = AssistantAgent(
        prompts._AUTOGEN_PLANNER,
        model_client=client,
        system_message=(
            "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。\n"
            f"本题必须覆盖：{required_labels}。\n"
            f"{prompts.PLAN_QUALITY_RUBRIC}"
        ),
    )
    reviewer = AssistantAgent(
        prompts._AUTOGEN_REVIEWER,
        model_client=client,
        system_message=(
            "你是审查者。按质量维度审查方案，指出缺口并给出结论。\n"
            f"本题必须覆盖：{required_labels}。\n"
            f"{prompts.PLAN_QUALITY_RUBRIC}\n"
            '只输出 JSON：{"accepted": true/false, "dimensions": '
            '{"data_consistency": true/false, "idempotency": true/false, '
            '"failure_handling": true/false, "observability": true/false}, '
            '"diagnosis": "缺口描述", "repair_suggestions": ["修复建议"]}'
        ),
    )
    termination = _autogen_termination(rounds_limit, required)
    team = RoundRobinGroupChat([planner, reviewer], termination_condition=termination)
    try:
        result = await team.run(
            task=f"需求：{topic}\n背景：{context}\n请给出分阶段可执行方案。"
        )
    finally:
        try:
            await client.close()
        except Exception as exc:
            log_swallowed(__name__, "_plan_with_autogen", exc, level="warning")

    messages = list(getattr(result, "messages", []) or [])
    plan_text = ""
    reviewer_texts: list[str] = []
    for msg in messages:
        content = getattr(msg, "content", "")
        if not isinstance(content, str):
            continue
        src = getattr(msg, "source", "")
        if src == prompts._AUTOGEN_PLANNER:
            plan_text = content or plan_text
        elif src == prompts._AUTOGEN_REVIEWER:
            reviewer_texts.append(content)
    review_text = reviewer_texts[-1] if reviewer_texts else ""
    return {
        "plan": plan_text,
        "rounds": len(reviewer_texts),
        "accepted": _review_verdict(review_text, required),
        "backend": "autogen-agentchat",
        "model_calls": len(
            [m for m in messages if getattr(m, "source", "") in (prompts._AUTOGEN_PLANNER, prompts._AUTOGEN_REVIEWER)]
        ),
        "usage": _usage_from_autogen_messages(messages),
        "review_notes": review_text[:2000],
        # 原始模型输出完整保存（7.8 验收要求）
        "transcript": _transcript_from_autogen_messages(messages),
    }


async def plan_with_review(
    topic: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    max_rounds: int | None = None,
    budget_chars: int = 12000,
    model_config=None,
    required_dimensions: list[str] | None = None,
    role_router: Callable[[str], Callable[[list[dict]], object]] | None = None,
    skill_block: str = "",
) -> dict:
    """规划者/审查者有限轮讨论；只返回结构化方案，不写业务状态。

    后端选择：``pro_autogen_enabled`` 且依赖可用且提供模型配置时走真实
    AutoGen AgentChat 群聊；否则走内置确定性「规划—审查—修订」流程。
    真实后端异常时降级回内置流程，并在 ``degraded`` 中记录原因。

    ``required_dimensions`` 是本题必须覆盖的质量维度（来自评测集）；为空时
    只要求失败处理有具体机制，避免简单题被"四维齐全"的硬标准误杀。

    两个消融开关（默认空/None，行为与旧版完全一致）：
    - ``skill_block``：技能块，前置到规划者与审查者的 system prompt（与执行链
      ``_skills + "\n" + prompt`` 同序），用于"技能注入"消融；
    - ``role_router``：按角色（"任务规划者"/"审查者"）返回各自的调用函数，用于
      "模型混合"消融。给定时不走 AutoGen（AutoGen 内部只有一个模型客户端，
      混不进来），并在 ``backend`` 里如实标注。
    """
    rounds_limit = max(1, min(max_rounds or settings.pro_autogen_max_rounds, 5))
    context = (context or "")[:budget_chars]
    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(prompts.DIMENSION_LABELS.get(d, d) for d in required)

    degraded = ""
    if (
        role_router is None
        and not skill_block
        and settings.pro_autogen_enabled
        and autogen_available()
        and model_config is not None
    ):
        try:
            result = await _plan_with_autogen(
                topic,
                context,
                model_config,
                rounds_limit,
                budget_chars,
                required_dimensions=required_dimensions,
            )
        except Exception as exc:  # noqa: BLE001 - AutoGen 故障不阻断主链路
            logger.warning(f"[AutoGen] 群聊讨论失败，降级内置规划审查: {exc}")
            degraded = f"autogen degraded: {type(exc).__name__}: {exc}"[:300]
        else:
            result.update(
                {
                    "autogen_available": True,
                    "autogen_enabled": True,
                    "max_rounds": rounds_limit,
                    "degraded": "",
                }
            )
            return result

    async def ask(role: str, body: str) -> str:
        system = f"你是{role}。只输出结论，不执行工具，不修改任何系统状态。"
        if skill_block:
            # 与执行链一致：技能块在 system prompt 最前面（production 是
            # `_skills + "\n" + prompt`），保证消融只测"有没有技能"这一个变量
            system = f"{skill_block}\n{system}"
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": body[:budget_chars]},
        ]
        caller = role_router(role) if role_router is not None else call_model
        out = caller(messages)
        if asyncio.iscoroutine(out):
            out = await out
        return str(out or "")

    plan = await ask(
        "任务规划者",
        f"需求：{topic}\n背景：{context}\n"
        f"请给出分阶段可执行方案，并重点对以下维度给出可执行的具体机制：{required_labels}。\n"
        f"{prompts.PLAN_QUALITY_RUBRIC}",
    )
    rounds = 0
    accepted = False
    model_calls = 1
    for _ in range(rounds_limit):
        review = await ask(
            "审查者",
            f"需求：{topic}\n方案：{plan}\n"
            f"请严格按四个质量维度逐项审查，本题必须覆盖：{required_labels}；"
            "这些维度缺失或含糊都必须拒绝。\n"
            f"{prompts.PLAN_QUALITY_RUBRIC}\n"
            '只输出 JSON：{"accepted": true/false, "dimensions": '
            '{"data_consistency": true/false, "idempotency": true/false, '
            '"failure_handling": true/false, "observability": true/false}, '
            '"diagnosis": "缺口描述", "repair_suggestions": ["修复建议"]}',
        )
        rounds += 1
        model_calls += 1
        data = _extract_json_block(review) or {}
        if "accepted" in data:
            dims = data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {}
            # 必须维度里明确标了 false 就视为未通过，避免审查者口头 accepted=true
            # 但维度表仍缺项的自相矛盾输出；非必须维度不再强求
            if bool(data.get("accepted")) and not any(dims.get(d) is False for d in required):
                accepted = True
                break
            # 结构化意见精准回灌：诊断 + 修复建议，规划者只补缺口不整段重写
            feedback = str(data.get("diagnosis") or "").strip()
            missing = [prompts.DIMENSION_LABELS.get(d, d) for d in required if dims.get(d) is False]
            if missing:
                feedback = "未覆盖维度：" + "、".join(missing) + "\n" + feedback
            suggestions = [str(s) for s in (data.get("repair_suggestions") or [])][:10]
            if suggestions:
                feedback += "\n修复建议：\n" + "\n".join(f"- {s}" for s in suggestions)
            plan = await ask(
                "任务规划者",
                f"原方案：{plan}\n审查意见：{feedback}\n"
                "请只针对上述缺口修补，保留原方案有效部分，输出修订后的完整方案。",
            )
            model_calls += 1
            continue
        # 模型未按 JSON 输出时回退到文本判定
        if _review_accepted(review):
            accepted = True
            break
        plan = await ask(
            "任务规划者",
            f"原方案：{plan}\n审查意见：{review}\n请提交修订后的完整方案。",
        )
        model_calls += 1
    # 当前执行的是内置的「规划—审查—修订」确定性流程；autogen 仅作为
    # 可选依赖能力探测结果暴露，不能因为装了包就谎报实际使用了 AutoGen。
    backend = "builtin-debate"
    if role_router is not None:
        backend += "-mixed"
    if skill_block:
        backend += "-skill"
    return {
        "plan": plan,
        "rounds": rounds,
        "accepted": accepted,
        "backend": backend,
        "model_calls": model_calls,
        "autogen_available": autogen_available(),
        "autogen_enabled": bool(
            settings.pro_autogen_enabled and role_router is None and not skill_block
        ),
        "max_rounds": rounds_limit,
        "skill_block_chars": len(skill_block),
        "degraded": degraded,
    }


# ─── 6.3 修复回路：审查节点结构化诊断 ─────────────────────────────────


def _extract_json_block(text: str) -> dict | None:
    """宽松提取诊断 JSON；失败时返回 None 由调用方包装为纯文本诊断。"""
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def review_failure(
    agent_type: str,
    description: str,
    error_summary: str,
    files: dict | list | None,
    call_model: Callable[[list[dict]], object],
    model_config=None,
    budget_chars: int = 6000,
) -> dict:
    """编译/静态检查失败后的审查节点：生成结构化修复诊断。

    返回 {"diagnosis", "repair_suggestions", "needs_retry", "backend"}；
    只产出诊断文本，不写任何业务状态——修复动作由 Pro 图的修复回路执行。
    """
    if isinstance(files, dict):
        files_text = "\n".join(f"### {k}\n{str(v)[:budget_chars // 4]}" for k, v in list(files.items())[:5])
    else:
        files_text = json.dumps(files or [], ensure_ascii=False)[:budget_chars]
    instruction = (
        f"Agent 类型：{agent_type}\n"
        f"任务描述：{description}\n"
        f"验证失败摘要：\n{error_summary[:budget_chars]}\n"
        f"相关文件内容（截断）：\n{files_text[:budget_chars]}\n\n"
        '请输出 JSON 诊断：{"diagnosis": "失败根因", "repair_suggestions": ["修复建议"], "needs_retry": true}'
    )

    degraded = ""
    if settings.pro_autogen_enabled and autogen_available() and model_config is not None:
        try:
            from autogen_agentchat.agents import AssistantAgent
            from autogen_agentchat.conditions import MaxMessageTermination

            client = _autogen_model_client(model_config)
            reviewer = AssistantAgent(
                prompts._AUTOGEN_REVIEWER,
                model_client=client,
                system_message="你是审查者。只输出 JSON 诊断，不执行工具，不修改任何系统状态。",
            )
            from autogen_agentchat.teams import RoundRobinGroupChat

            team = RoundRobinGroupChat(
                [reviewer],
                termination_condition=MaxMessageTermination(max_messages=1),
            )
            try:
                result = await team.run(task=instruction)
            finally:
                try:
                    await client.close()
                except Exception as exc:
                    log_swallowed(__name__, "review_failure", exc, level="warning")
            messages = list(getattr(result, "messages", []) or [])
            raw = "\n".join(
                str(getattr(m, "content", ""))
                for m in messages
                if getattr(m, "source", "") == prompts._AUTOGEN_REVIEWER
            )
            data = _extract_json_block(raw) or {}
            return {
                "diagnosis": str(data.get("diagnosis") or raw[:2000]),
                "repair_suggestions": [str(s) for s in (data.get("repair_suggestions") or [])][:10],
                "needs_retry": bool(data.get("needs_retry", True)),
                "backend": "autogen-agentchat",
                "usage": _usage_from_autogen_messages(messages),
                "transcript": _transcript_from_autogen_messages(messages),
                "degraded": "",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[AutoGen] 结构化诊断失败，降级内置审查: {exc}")
            degraded = f"autogen degraded: {type(exc).__name__}: {exc}"[:300]

    out = call_model(
        [
            {"role": "system", "content": "你是审查者。只输出 JSON 诊断，不执行工具，不修改任何系统状态。"},
            {"role": "user", "content": instruction[:budget_chars * 2]},
        ]
    )
    if asyncio.iscoroutine(out):
        out = await out
    raw = str(out or "")
    data = _extract_json_block(raw) or {}
    return {
        "diagnosis": str(data.get("diagnosis") or raw[:2000]),
        "repair_suggestions": [str(s) for s in (data.get("repair_suggestions") or [])][:10],
        "needs_retry": bool(data.get("needs_retry", True)),
        "backend": "builtin-review",
        "model_calls": 1,
        "degraded": degraded,
    }
