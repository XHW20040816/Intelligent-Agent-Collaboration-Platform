"""被吞掉异常的可见性：统一日志 + 进程内计数。

符合预期的失败（例如通知发送失败、心跳解析失败）仍然不阻断主链路，但必须
留下可检索的痕迹：日志带模块/动作/异常类型，计数器通过 `/ops/metrics` 暴露。
排查时不用再靠"考古"猜哪一层把异常吃掉了。
"""
from __future__ import annotations

from collections import Counter

from loguru import logger

_swallowed: Counter[str] = Counter()


def log_swallowed(
    component: str,
    action: str,
    exc: BaseException | None = None,
    *,
    level: str = "warning",
) -> None:
    """记录一次被刻意吞掉的异常，并累加计数器。

    component: 通常传 ``__name__``；
    action: 具体动作，如 ``parse_heartbeat_body``；
    level: 正常取消/清理路径用 ``debug``，真正异常用 ``warning``。
    """
    key = f"{component}:{action}"
    _swallowed[key] += 1
    message = "[Swallowed] {} -> {}: {!r}".format(component, action, exc)
    if level == "debug":
        logger.debug(message)
    elif level == "info":
        logger.info(message)
    else:
        logger.warning(message)


def swallowed_counts() -> dict[str, int]:
    """返回被吞异常计数（进程内，自最近一次启动起）。"""
    return dict(_swallowed)


def reset_swallowed_counts() -> None:
    _swallowed.clear()
