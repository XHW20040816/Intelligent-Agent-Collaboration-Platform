"""Worker 就绪探针：心跳过期、或订阅全部未连上，都判定该副本不可用。

为什么不用 ``kill -0 1``：那只能证明 PID 1 还在。两种真实故障它都看不见：

1. 事件循环被同步调用阻塞、锁等待或死循环时，进程依然"活着"，任务却不再推进。
   心跳由事件循环内的协程每 ``WORKER_HEARTBEAT_SECONDS`` 秒刷新一次，
   心跳停止即说明调度已经不正常。
2. 事件循环正常，但消费者从未入组（Kafka / Redis 比 Worker 晚就绪，
   ``consumer.start()`` 失败过一次）。此时进程、日志、心跳全都正常，
   只是永远不消费。心跳第二行 ``consumers=alive/total`` 用来识别它：
   ``total > 0`` 而 ``alive == 0`` 判不就绪。

退出码：0 = 就绪；1 = 心跳缺失/过期，或订阅全部断开。
"""
from __future__ import annotations

import os
import sys
import time

# 与 app/workers/common.py 同一约定：容器内固定路径，可用 WORKER_HEALTH_FILE 覆盖
DEFAULT_PATH = "/tmp/iacp-worker.health"  # nosec B108


def read_consumers(content: str) -> tuple[int, int] | None:
    """解析心跳文件里的 ``consumers=alive/total``；没有这一行返回 None。"""
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("consumers="):
            continue
        alive, _, total = line[len("consumers=") :].partition("/")
        try:
            return int(alive), int(total)
        except ValueError:
            return None
    return None


def main() -> int:
    path = os.environ.get("WORKER_HEALTH_FILE", DEFAULT_PATH)
    try:
        stale_after = float(os.environ.get("WORKER_HEARTBEAT_STALE_SECONDS", "60"))
    except ValueError:
        stale_after = 60.0

    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        print(f"心跳文件不存在: {path}")
        return 1
    if age > stale_after:
        print(f"心跳过期: {age:.1f}s > {stale_after:.1f}s（事件循环可能被阻塞）")
        return 1

    try:
        with open(path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    consumers = read_consumers(content)
    if consumers is not None:
        alive, total = consumers
        if total > 0 and alive == 0:
            print(f"订阅全部未连接: {alive}/{total}（事件总线不可达，副本不会消费）")
            return 1
        print(f"心跳正常: {age:.1f}s，订阅 {alive}/{total} 已连接")
        return 0

    print(f"心跳正常: {age:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
