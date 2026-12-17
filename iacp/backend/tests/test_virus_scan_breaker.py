"""ClamAV 熔断、超时兜底与隔离区。"""
import json
import time

import pytest

from app.core import virus_scan as vs


class _DeadSocket:
    """连接能建立、但读不到任何数据：模拟"守护进程半死"。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sendall(self, _data):
        return None

    def recv(self, _n):
        return b""


class _OkSocket:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sendall(self, _data):
        return None

    def recv(self, _n):
        return b"stream: OK\0"


def test_breaker_opens_after_threshold_and_short_circuits(monkeypatch):
    calls = {"n": 0}

    def _connect(*_a, **_k):
        calls["n"] += 1
        return _DeadSocket()

    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("CLAMAV_FAIL_THRESHOLD", "3")
    monkeypatch.setenv("CLAMAV_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr("socket.create_connection", _connect)

    for _ in range(3):
        with pytest.raises(vs.ScannerUnavailable):
            vs._scan_sync(b"x")
    assert calls["n"] == 3
    assert vs.breaker_open() is True

    # 熔断窗口内：直接拒绝，不再尝试建连
    with pytest.raises(vs.ScannerUnavailable, match="熔断"):
        vs._scan_sync(b"x")
    assert calls["n"] == 3


def test_success_resets_failure_counter(monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("CLAMAV_FAIL_THRESHOLD", "3")

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _DeadSocket())
    with pytest.raises(vs.ScannerUnavailable):
        vs._scan_sync(b"x")
    with pytest.raises(vs.ScannerUnavailable):
        vs._scan_sync(b"x")

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _OkSocket())
    assert vs._scan_sync(b"x") == "clean"
    assert vs.breaker_open() is False

    # 计数已清零：再失败两次仍不熔断
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _DeadSocket())
    for _ in range(2):
        with pytest.raises(vs.ScannerUnavailable):
            vs._scan_sync(b"x")
    assert vs.breaker_open() is False


def test_breaker_recovers_after_cooldown(monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("CLAMAV_FAIL_THRESHOLD", "1")
    monkeypatch.setenv("CLAMAV_COOLDOWN_SECONDS", "1")
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _DeadSocket())
    with pytest.raises(vs.ScannerUnavailable):
        vs._scan_sync(b"x")
    assert vs.breaker_open() is True

    vs._STATE["open_until"] = time.monotonic() - 1
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _OkSocket())
    assert vs._scan_sync(b"x") == "clean"


def test_quarantine_file_moves_sample_and_writes_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAMAV_QUARANTINE_DIR", str(tmp_path / "q"))
    sample = tmp_path / "evil.zip"
    sample.write_bytes(b"EICAR")

    dest = vs.quarantine_file(sample, signature="Eicar-Test-Signature FOUND")
    assert sample.exists() is False
    assert dest.startswith(str(tmp_path / "q"))
    meta = json.loads(open(dest + ".json", encoding="utf-8").read())
    assert meta["signature"].startswith("Eicar")
    assert meta["original_path"].endswith("evil.zip")


@pytest.mark.asyncio
async def test_scan_file_quarantines_on_virus(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("CLAMAV_QUARANTINE_DIR", str(tmp_path / "q"))

    def _found(_path):
        raise vs.VirusFound("Win.Test.EICAR FOUND")

    monkeypatch.setattr(vs, "_scan_file_sync", _found)
    target = tmp_path / "payload.bin"
    target.write_bytes(b"x")

    with pytest.raises(vs.VirusFound):
        await vs.scan_file("payload.bin", target)
    # 样本不再留在业务目录
    assert target.exists() is False
    assert any(p.name.endswith("payload.bin") for p in (tmp_path / "q").iterdir())


@pytest.mark.asyncio
async def test_scan_file_unavailable_does_not_quarantine(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("CLAMAV_QUARANTINE_DIR", str(tmp_path / "q"))

    monkeypatch.setattr(
        vs, "_scan_file_sync", lambda _p: (_ for _ in ()).throw(vs.ScannerUnavailable("down"))
    )
    target = tmp_path / "keep.bin"
    target.write_text("keep", encoding="utf-8")
    with pytest.raises(vs.ScannerUnavailable):
        await vs.scan_file("keep.bin", target)
    assert target.exists() is True
