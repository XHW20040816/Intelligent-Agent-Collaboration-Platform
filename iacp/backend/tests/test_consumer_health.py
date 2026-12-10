"""消费者状态与 Worker 就绪探针：把「Pod 就绪」和「真的在消费」分开。

背景：Kafka / Redis 比 Worker 晚就绪时，``consumer.start()`` 失败一次就会让
消费协程结束。进程仍在、心跳照写、readiness 通过 —— 副本看起来健康，队列
却一条都不消费。这类故障只有真灌消息才看得见，所以探针必须能自己发现它。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core import consumer_health
from app.workers import common

PROBE = Path(__file__).resolve().parents[1] / "scripts" / "worker_healthcheck.py"


def _run_probe(path: Path, stale_after: str = "60") -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "WORKER_HEALTH_FILE": str(path),
        "WORKER_HEARTBEAT_STALE_SECONDS": stale_after,
    }
    return subprocess.run(
        [sys.executable, str(PROBE)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


@pytest.fixture(autouse=True)
def _clean_registry():
    """整个注册表隔离，而不是只清 topic-a/b。

    注册表是进程内全局状态，Worker 相关用例会往里面 mark 自己的主题名。
    只清固定的两个主题时，快照断言 (1, 2) 会随测试执行顺序变化 —— 串行跑
    过、换个顺序或与别的进程并发就挂。这里保存/清空/还原全量状态。
    """
    saved = dict(consumer_health._registry)
    consumer_health._registry.clear()
    yield
    consumer_health._registry.clear()
    consumer_health._registry.update(saved)


def test_snapshot_counts_only_connected_subscriptions():
    consumer_health.mark("topic-a", True)
    consumer_health.mark("topic-b", False)
    assert consumer_health.snapshot() == (1, 2)

    consumer_health.reset("topic-b")
    assert consumer_health.snapshot() == (1, 1)


def test_heartbeat_file_carries_subscription_state(tmp_path, monkeypatch):
    path = tmp_path / "worker.health"
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    consumer_health.mark("topic-a", False)
    consumer_health.mark("topic-b", False)
    common.touch_heartbeat()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[1].strip() == "consumers=0/2"

    consumer_health.mark("topic-a", True)
    common.touch_heartbeat()
    assert path.read_text(encoding="utf-8").splitlines()[1].strip() == "consumers=1/2"


def test_probe_fails_when_no_subscription_connected(tmp_path, monkeypatch):
    """这条是本次故障的直接回归：心跳新鲜但订阅全断，必须判不就绪。"""
    path = tmp_path / "worker.health"
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))
    consumer_health.mark("topic-a", False)
    consumer_health.mark("topic-b", False)
    common.touch_heartbeat()

    proc = _run_probe(path)
    assert proc.returncode == 1, proc.stdout
    assert "订阅全部未连接" in proc.stdout


def test_probe_passes_when_subscriptions_connected(tmp_path, monkeypatch):
    path = tmp_path / "worker.health"
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))
    consumer_health.mark("topic-a", True)
    consumer_health.mark("topic-b", True)
    common.touch_heartbeat()

    proc = _run_probe(path)
    assert proc.returncode == 0, proc.stdout
    assert "订阅 2/2 已连接" in proc.stdout


def test_probe_still_accepts_legacy_heartbeat_without_subscription_line(tmp_path):
    """旧格式只有时间戳；升级过程中不能把老副本判死。"""
    path = tmp_path / "worker.health"
    path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
    proc = _run_probe(path)
    assert proc.returncode == 0, proc.stdout


def test_probe_fails_on_stale_heartbeat(tmp_path):
    path = tmp_path / "worker.health"
    path.write_text(f"{time.time():.3f}\nconsumers=2/2\n", encoding="utf-8")
    # 探针判的是文件 mtime：写入内容里的时间戳不参与判断，必须真的把
    # mtime 拨回 300s 前，才等价于"心跳协程停止刷新"。
    stale = time.time() - 300
    os.utime(path, (stale, stale))

    proc = _run_probe(path)
    assert proc.returncode == 1
    assert "心跳过期" in proc.stdout
