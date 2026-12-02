"""时间统一序列化工具。

数据库中的时间列统一按 naive UTC 存储（见 models/base.py），但对外输出时
如果直接 ``datetime.isoformat()``，得到的是不带时区偏移的字符串：

    2026-12-01T05:10:01.281753

按 ECMAScript 规范，这种「不带偏移量的 date-time」会被 ``new Date()`` 当作
**本地时间**解析。部署在 UTC+8 时，前端所有时间都会比真实时间早 8 小时
（13:10 创建的任务显示成 05:10），而且排序、时长计算、WebSocket 事件时间
都会跟着错。

因此所有对外接口必须使用 ``iso_utc()``，输出带 ``+00:00`` 偏移的字符串，
由浏览器自行换算成本地时间展示。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def iso_utc(value: Optional[datetime]) -> Optional[str]:
    """把库里的 naive UTC（或任何 aware 时间）序列化为带偏移量的 ISO 8601。"""
    if value is None:
        return None
    if value.tzinfo is None:
        # 全库约定：naive 即 UTC
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()
