# -*- coding: utf-8 -*-
"""配对实验的统计工具（离线基准用，不依赖 scipy）。"""

from __future__ import annotations

import math


def mcnemar_exact(b: int, c: int) -> float:
    """McNemar 精确检验（双侧二项检验）。

    b: 基线失败、自愈通过（获益）的配对数
    c: 基线通过、自愈失败（受损）的配对数
    返回 p 值；b+c=0 时返回 1.0。
    """
    n = int(b) + int(c)
    if n <= 0:
        return 1.0
    k = min(int(b), int(c))
    tail = sum(math.comb(n, i) for i in range(k + 1))
    p = 2.0 * tail / (2 ** n)
    return min(1.0, p)


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson 95% 置信区间，避免小样本正态近似越界。"""
    if total <= 0:
        return (0.0, 1.0)
    p = successes / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))
