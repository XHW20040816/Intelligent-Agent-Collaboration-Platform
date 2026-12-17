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


def utcnow() -> datetime:
    """当前 UTC 时间，去掉 tzinfo（与库内 naive UTC 列口径一致）。

    全库唯一实现：audit / execution_engine / pro.* / services.* 各自抄一份
    ``_utcnow_naive`` 会让口径漂移，故收敛到本模块。写库时间一律用这里的返回值；
    需要 sec 精度或带偏移的对外输出走 ``iso_utc``。``datetime.utcnow()``
    在 3.12 已弃用，不要再用。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def canonical_ts(value: Optional[datetime]) -> str:
    """哈希链规范化的时间戳（内部用途，不做对外输出）。

    与历史链哈希逐字节兼容：库内 naive UTC 直接 isoformat()，aware 值先
    折算为 UTC 再去掉偏移。改用 iso_utc() 会改变摘要内容，导致既有链上
    的历史记录校验失败，因此这里必须保持 naive 口径。
    """
    if value is None:
        return ""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat()
