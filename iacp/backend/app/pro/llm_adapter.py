"""Pro LangChain 模型适配层（实施方案 7.2）。

职责：Pro 执行面与 Pro 知识链路的模型调用统一经过 LangChain；
Flash 继续使用原版 OpenAI SDK 封装，不受影响。

诚实降级（与 pro/extensions/ 同一纪律）：
- ``langchain_available()`` 只在 ``settings.pro_langchain_enabled`` 且
  ``langchain-openai`` 实际可导入时为 True；打开开关却缺依赖时启动期
  ``runtime_requirements.assert_runtime_ready()`` 直接拒绝，不会静默换实现；
- ``api_format != "openai_chat"``（如 anthropic_messages）或调用期 LangChain
  抛出异常时回落原版封装，``backend`` 字段如实标注
  ``builtin-openai-sdk`` / ``builtin-anthropic-sdk``，绝不因为配置打开
  就宣称走了 LangChain。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from loguru import logger

from app.config import settings


@dataclass
class ProModelCall:
    """一次 Pro 模型调用的结果：文本 + 实际使用的调用后端（诚实标签）。"""

    text: str
    backend: str


_langchain_openai_cls = None
_langchain_checked = False


def langchain_available() -> bool:
    """检测 LangChain 模型运行时是否真实可用（缓存导入结果）。"""
    global _langchain_openai_cls, _langchain_checked
    if not settings.pro_langchain_enabled:
        return False
    if not _langchain_checked:
        _langchain_checked = True
        try:
            from langchain_openai import ChatOpenAI  # noqa: F401

            _langchain_openai_cls = ChatOpenAI
        except Exception:
            _langchain_openai_cls = None
    return _langchain_openai_cls is not None


def _resolve_max_tokens() -> int:
    return int(os.environ.get("LLM_MAX_TOKENS", "8192"))


def temperature_rejected(error: Exception) -> bool:
    """判断失败是否由"服务端不接受 temperature 参数"引起。

    部分厂商的推理模型（如 kimi-k3 系列）对 ``temperature`` 返回 400
    ``Parameter 'temperature'=0.2 is not supported``。识别出来后省略该参数重试，
    而不是把一个可用模型记成调用失败。
    """
    text = str(error).lower()
    return "temperature" in text and (
        "not supported" in text or "unsupported" in text or "invalid" in text
    )


async def pro_chat_completion(config, messages: list[dict], temperature: float = 0.2) -> ProModelCall:
    """Pro 侧统一模型调用入口。

    OpenAI 兼容配置且 LangChain 可用 → ``ChatOpenAI.ainvoke``；
    其余情况（Anthropic 格式、依赖缺失、构造失败）回落原版封装，
    并在 ``backend`` 中如实标注实际路径。模型拒绝 ``temperature`` 时以
    默认采样参数重试一次，避免把参数兼容问题记成模型不可用。
    """
    if config.api_format == "openai_chat" and langchain_available():
        try:
            return await _chat_langchain_openai(config, messages, temperature)
        except Exception as exc:  # noqa: BLE001 - LangChain 故障回落原版
            if temperature is not None and temperature_rejected(exc):
                logger.info(f"[ProLLM] {config.model} 不接受 temperature，改用服务端默认采样")
                return await _chat_langchain_openai(config, messages, None)
            logger.warning(f"[ProLLM] LangChain 调用失败，回落原版封装: {type(exc).__name__}: {exc}")

    # 回落：原版封装（chat_completion_with_config 内部按 api_format 分发）
    from app.core.llm_client import chat_completion_with_config

    try:
        text = await chat_completion_with_config(config, messages, temperature=temperature)
    except Exception as exc:  # noqa: BLE001 - 仅在参数不兼容时换参重试
        if temperature is None or not temperature_rejected(exc):
            raise
        logger.info(f"[ProLLM] {config.model} 不接受 temperature，改用服务端默认采样")
        text = await chat_completion_with_config(config, messages, temperature=None)
    backend = (
        "builtin-anthropic-sdk"
        if getattr(config, "api_format", "") == "anthropic_messages"
        else "builtin-openai-sdk"
    )
    return ProModelCall(text=text, backend=backend)


async def _chat_langchain_openai(
    config, messages: list[dict], temperature: float | None
) -> ProModelCall:
    """通过 LangChain ChatOpenAI 调用 OpenAI 兼容接口。

    ``temperature=None`` 表示不向服务端提交采样温度：部分厂商的推理模型
    （如 kimi-k3 系列）对 ``temperature`` 直接返回 400，省略即用服务端默认值。
    """
    chat_cls = _langchain_openai_cls
    if chat_cls is None:  # 理论不可达，防御 import 缓存竞态
        raise RuntimeError("langchain_openai unavailable")

    base_url = (getattr(config, "base_url", "") or "").strip() or None
    kwargs: dict = {
        "model": config.model,
        "api_key": config.api_key,
        "base_url": base_url,
        "max_tokens": _resolve_max_tokens(),
        "timeout": float(os.environ.get("LLM_TIMEOUT_SECONDS", "120")),
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    chat = chat_cls(**kwargs)
    lc_messages = [
        _to_langchain_message(msg) for msg in messages
    ]
    response = await chat.ainvoke(lc_messages)
    content = (getattr(response, "content", "") or "").strip()
    if isinstance(content, list):
        # langchain-core 对多块内容返回 list[ContentBlock]
        content = "".join(  # pragma: no cover - langchain 多块内容拼接
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        ).strip()
    if not content:
        raise RuntimeError(f"LLM 返回空内容（model={config.model}, backend=langchain）")
    return ProModelCall(text=content, backend="langchain-chatopenai")


def _to_langchain_message(msg: dict):
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    role = msg.get("role", "user")
    content = msg.get("content", "")
    if role == "system":
        return SystemMessage(content=content)
    if role == "assistant":
        return AIMessage(content=content)
    return HumanMessage(content=content)
