"""Drain watchdog — stall detection and step soft-timeout."""

from __future__ import annotations

import time


def test_heartbeat_silence_recovers(tmp_path, monkeypatch):
    from m3.research import drain_watchdog as dw

    monkeypatch.setattr(dw, "_status_path", lambda: tmp_path / "drain_watchdog.json")
    released = {"n": 0}

    def _fake_release(_kind: str) -> None:
        released["n"] += 1

    monkeypatch.setattr(
        "m3.research.scheduler_locks.release_run_lock", _fake_release, raising=False
    )
    # beat imports touch_run_lock lazily — stub via scheduler_locks
    monkeypatch.setattr(
        "m3.research.scheduler_locks.touch_run_lock",
        lambda *a, **k: {"ok": True},
        raising=False,
    )

    dw.beat("test_phase", "detail")
    snap = dw.snapshot()
    assert snap["running"] is True
    assert snap["stalled"] is False

    # Force silence past threshold
    with dw._lock:
        dw._state["heartbeat_epoch"] = time.time() - (dw.STALL_SILENCE_SEC + 2)

    out = dw.check_and_recover()
    assert out["stalled"] is True
    assert out["recovered"] is True
    assert released["n"] == 1
    assert dw.snapshot()["running"] is False


def test_run_with_timeout_returns_skip_on_hang():
    from m3.research.drain_watchdog import run_with_timeout

    def _hang() -> dict:
        time.sleep(5)
        return {"ok": True}

    ok, out = run_with_timeout(_hang, timeout_sec=0.3, label="hang_test")
    assert ok is False
    assert isinstance(out, dict)
    assert out.get("skipped") == "watchdog_step_timeout"
