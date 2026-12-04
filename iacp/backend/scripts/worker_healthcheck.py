"""Worker 就绪探针：心跳文件过期即判定该副本不可用。

为什么不用 ``kill -0 1``：那只能证明 PID 1 还在，Worker 的事件循环被同步
调用阻塞、锁等待或死循环时进程依然"活着"，任务却不再推进，探针照样通过。
心跳由事件循环内的协程每 ``WORKER_HEARTBEAT_SECONDS`` 秒刷新一次，
心跳停止即说明事件循环调度已经不正常。

退出码：0 = 就绪；1 = 心跳缺失或过期（kubelet 会把副本摘出 Service）。
"""
from __future__ import annotations

import os
import sys
import time

DEFAULT_PATH = "/tmp/iacp-worker.health"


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
    print(f"心跳正常: {age:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
