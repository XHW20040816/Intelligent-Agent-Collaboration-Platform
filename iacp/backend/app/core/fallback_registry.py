"""LLM 兜底模板注册表：新增 Agent 类型不再需要改编排器源码。

优先级：
1. ``backend/config/fallback_prompts.json``（运维可编辑，按 agent_type 覆盖）；
2. 内置 AGENT_PROMPTS（code/test/review/doc/plan 五个历史类型）；
3. 通用模板：用 agent_type 名称与描述拼一个最小可执行提示词。

这样新增 ``security_agent`` 时只需在 JSON 里加一条模板，或直接依赖通用模板，
编排器代码零改动。
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

from loguru import logger

from app.core.observability import log_swallowed

REGISTRY_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "config", "fallback_prompts.json"
)

GENERIC_TEMPLATE = """你是一个 {agent_type} 智能体。
语言/框架约束：{language_constraint}
任务描述：{description}
用户意图：{task_context}
上下文：
{context}
请直接给出可执行结果，不要额外解释。"""


@lru_cache(maxsize=1)
def _file_templates() -> dict[str, str]:
    try:
        with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning(f"[FallbackRegistry] 读取 {REGISTRY_PATH} 失败: {exc}")
    return {}


def reload_templates() -> None:
    _file_templates.cache_clear()


def get_fallback_template(agent_type: str) -> str:
    agent_type = (agent_type or "code_agent").strip()
    overrides = _file_templates()
    if agent_type in overrides:
        return overrides[agent_type]
    try:
        from app.core.execution_engine import AGENT_PROMPTS

        if agent_type in AGENT_PROMPTS:
            return AGENT_PROMPTS[agent_type]
    except Exception as exc:  # pragma: no cover - 循环导入兜底
        log_swallowed(__name__, "get_fallback_template", exc, level="warning")
    return GENERIC_TEMPLATE.replace("{agent_type}", agent_type)


def registered_types() -> list[str]:
    types = set(_file_templates())
    try:
        from app.core.execution_engine import AGENT_PROMPTS

        types |= set(AGENT_PROMPTS)
    except Exception as exc:
        log_swallowed(__name__, "registered_types", exc, level="warning")
    return sorted(types)
