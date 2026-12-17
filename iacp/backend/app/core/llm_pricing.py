"""模型调用计价：token 用量 → 金额。

这里只负责"算钱"，不做持久化（账本在 ``app/services/usage_meter``）。拆开的原因
是计价规则会随厂商调价/合同价变化，而账本一旦写入就不能因为改价被重算——计价是
纯函数，账本只存当时的快照金额。

单价单位：人民币 / 1K token。表内是**示例价**，部署时必须按实际合同价覆盖；
未收录的模型走保守默认价，避免"没配价 → 成本记 0 → 预算永不触发"。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

# 金额保留 6 位小数：单次调用常在 0.0001 量级，2 位小数会把成本抹成 0。
_QUANT = Decimal("0.000001")

# 未收录模型的兜底单价（偏保守，宁可高估预算消耗，也不让成本漏记）
DEFAULT_INPUT_PER_1K = Decimal("0.002")
DEFAULT_OUTPUT_PER_1K = Decimal("0.008")


@dataclass(frozen=True)
class TokenPrice:
    """1K 输入 / 1K 输出的单价。"""

    input_per_1k: Decimal
    output_per_1k: Decimal


# 示例价（人民币/1K token）：部署时按合同价改这张表即可，账本无需迁移。
PRICE_TABLE: dict[str, TokenPrice] = {
    "deepseek-chat": TokenPrice(Decimal("0.001"), Decimal("0.002")),
    "deepseek-reasoner": TokenPrice(Decimal("0.004"), Decimal("0.016")),
    "deepseek-v4-pro": TokenPrice(Decimal("0.004"), Decimal("0.016")),
    "qwen-flash": TokenPrice(Decimal("0.0003"), Decimal("0.0006")),
    "qwen-plus": TokenPrice(Decimal("0.0008"), Decimal("0.002")),
    "gpt-4o-mini": TokenPrice(Decimal("0.0011"), Decimal("0.0044")),
    "gpt-4o": TokenPrice(Decimal("0.018"), Decimal("0.072")),
    "mimo-v2.6-flash": TokenPrice(Decimal("0.001"), Decimal("0.002")),
}

# 前缀匹配按"更长的先匹配"，避免 "gpt-4o" 抢走 "gpt-4o-mini"。
_MATCH_ORDER = sorted(PRICE_TABLE, key=len, reverse=True)


def normalize_model(model: str) -> str:
    """统一小写并去掉厂商前缀（``openai/gpt-4o`` → ``gpt-4o``）。"""
    name = (model or "").strip().lower()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return name


def price_for(model: str) -> TokenPrice:
    """按模型名取单价：精确 → 前缀（兼容 ``-0324`` 之类的日期后缀）→ 默认。"""
    name = normalize_model(model)
    if name in PRICE_TABLE:
        return PRICE_TABLE[name]
    for known in _MATCH_ORDER:
        if name.startswith(known):
            return PRICE_TABLE[known]
    return TokenPrice(DEFAULT_INPUT_PER_1K, DEFAULT_OUTPUT_PER_1K)


def estimate_tokens(text: str, chars_per_token: int = 4) -> int:
    """厂商不回传 usage 时按字符估算：中文约 1.5–2 字符/token、英文约 4 字符/token。

    取 4 是为了在中文场景下**低估**（宁可少记一点成本，也不虚构账单）；真实口径
    以厂商回传的 usage 为准，估算值在账本里用 ``source=estimate`` 标注。
    """
    if not text:
        return 0
    per = max(1, int(chars_per_token))
    return max(1, math.ceil(len(text) / per))


def cost_of(model: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    """按 token 数算金额（人民币元，6 位小数）。"""
    price = price_for(model)
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    raw = (
        price.input_per_1k * Decimal(prompt) + price.output_per_1k * Decimal(completion)
    ) / Decimal(1000)
    return raw.quantize(_QUANT, rounding=ROUND_HALF_UP)
