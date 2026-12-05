"""Mandatory drain/step watchdog — detect silent stalls and recover.

Owner rule: if work that should move stalls ~10–15s with no heartbeat,
abort the stuck unit, release the drain lock, and let the next tick restart.
Long legitimate work (PDF download, OpenAI) must keep beating; silence = fault.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from m3.config import get_settings

# Soft stall threshold — silent (no heartbeat) for this long ⇒ recover.
STALL_SILENCE_SEC = 15.0
# Grace for lock steal so a beat and a check cannot race.
LOCK_STALE_SEC = 20.0
# Per-step soft timeouts (known-long ops get a longer leash but still beat).
STEP_TIMEOUT_FREE_SEC = 15.0
STEP_TIMEOUT_DOC_SEC = 45.0
STEP_TIMEOUT_OPENAI_SEC = 90.0

_T = TypeVar("_T")

_lock = threading.RLock()
_state: dict[str, Any] = {
    "heartbeat_epoch": 0.0,
    "heartbeat_at": None,
    "phase": "idle",
    "detail": "",
    "running": False,
    "stalls": 0,
    "last_stall": None,
    "last_recovery": None,
}
_watchdog_started = False
_watchdog_stop = threading.Event()
_on_stall_callbacks: list[Callable[[dict[str, Any]], None]] = []


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _status_path() -> Path:
    p = get_settings().data_root() / "nextbid_checkpoints" / "drain_watchdog.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _persist() -> None:
    path = _status_path()
    payload = {
        **_state,
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "stall_silence_sec": STALL_SILENCE_SEC,
        "lock_stale_sec": LOCK_STALE_SEC,
    }
    try:
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass


def beat(phase: str, detail: str = "") -> None:
    """Record forward progress. Must be called during any long-running work."""
    with _lock:
        _state["heartbeat_epoch"] = time.time()
        _state["heartbeat_at"] = _utc()
        _state["phase"] = str(phase or "")[:80]
        _state["detail"] = str(detail or "")[:160]
        _state["running"] = True
    _persist()
    # Keep the exclusive drain lock fresh so productive long cycles are not stolen.
    try:
        from m3.research.scheduler_locks import touch_run_lock

        touch_run_lock("auto_pipeline", phase=phase, detail=detail)
    except Exception:
        pass


def mark_idle() -> None:
    with _lock:
        _state["running"] = False
        _state["phase"] = "idle"
        _state["detail"] = ""
        _state["heartbeat_epoch"] = time.time()
        _state["heartbeat_at"] = _utc()
    _persist()
    try:
        from m3.research.scheduler_locks import touch_run_lock

        touch_run_lock("auto_pipeline", phase="idle", detail="")
    except Exception:
        pass


def snapshot() -> dict[str, Any]:
    with _lock:
        age = None
        epoch = float(_state.get("heartbeat_epoch") or 0)
        if epoch:
            age = round(time.time() - epoch, 2)
        return {
            **_state,
            "heartbeat_age_sec": age,
            "stalled": bool(
                _state.get("running") and age is not None and age > STALL_SILENCE_SEC
            ),
            "stall_silence_sec": STALL_SILENCE_SEC,
            "lock_stale_sec": LOCK_STALE_SEC,
        }


def register_stall_callback(fn: Callable[[dict[str, Any]], None]) -> None:
    _on_stall_callbacks.append(fn)


def _recover_stall(reason: str) -> dict[str, Any]:
    with _lock:
        _state["stalls"] = int(_state.get("stalls") or 0) + 1
        _state["last_stall"] = {
            "at": _utc(),
            "reason": reason,
            "phase": _state.get("phase"),
            "detail": _state.get("detail"),
            "heartbeat_age_sec": round(
                time.time() - float(_state.get("heartbeat_epoch") or time.time()), 2
            ),
        }
        _state["last_recovery"] = _utc()
        _state["running"] = False
        _state["phase"] = "recovered_stall"
        stall_info = dict(_state["last_stall"])
    _persist()
    try:
        from m3.research.scheduler_locks import release_run_lock

        release_run_lock("auto_pipeline")
    except Exception as exc:
        stall_info["release_error"] = f"{type(exc).__name__}:{exc}"[:120]
    print(
        f"drain_watchdog STALL recovered reason={reason} "
        f"phase={stall_info.get('phase')} age={stall_info.get('heartbeat_age_sec')}",
        flush=True,
    )
    for cb in list(_on_stall_callbacks):
        try:
            cb(stall_info)
        except Exception:
            pass
    return stall_info


def check_and_recover(*, force: bool = False) -> dict[str, Any]:
    """If the drain claims running but is silent too long, release and mark recovered."""
    snap = snapshot()
    if not snap.get("running") and not force:
        return {"ok": True, "stalled": False, **snap}
    age = snap.get("heartbeat_age_sec")
    if age is None:
        return {"ok": True, "stalled": False, **snap}
    if float(age) <= STALL_SILENCE_SEC and not force:
        return {"ok": True, "stalled": False, **snap}
    info = _recover_stall("heartbeat_silence" if not force else "forced")
    return {"ok": True, "stalled": True, "recovered": True, **info}


def run_with_timeout(
    fn: Callable[[], _T],
    *,
    timeout_sec: float,
    label: str,
) -> tuple[bool, _T | dict[str, Any]]:
    """Run ``fn`` with a soft timeout. On timeout return a skip dict (thread may linger)."""
    beat("step", label)
    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(fn)
    try:
        out = fut.result(timeout=max(1.0, float(timeout_sec)))
        beat("step_done", label)
        return True, out
    except FuturesTimeout:
        print(
            f"drain_watchdog step_timeout label={label} timeout_sec={timeout_sec}",
            flush=True,
        )
        with _lock:
            _state["stalls"] = int(_state.get("stalls") or 0) + 1
            _state["last_stall"] = {
                "at": _utc(),
                "reason": "step_timeout",
                "label": label,
                "timeout_sec": timeout_sec,
            }
        _persist()
        beat("step_timeout", label)
        return False, {
            "ok": False,
            "skipped": "watchdog_step_timeout",
            "label": label,
            "timeout_sec": timeout_sec,
            "advanced": False,
        }
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def start_watchdog_thread() -> bool:
    """Background poller — recovers silent drains even if the worker thread is wedged."""
    global _watchdog_started
    with _lock:
        if _watchdog_started:
            return False
        _watchdog_started = True
    _watchdog_stop.clear()

    def _loop() -> None:
        while not _watchdog_stop.is_set():
            try:
                check_and_recover()
            except Exception as exc:  # noqa: BLE001
                print(f"drain_watchdog loop_error={type(exc).__name__}:{exc}"[:160], flush=True)
            _watchdog_stop.wait(5.0)

    th = threading.Thread(target=_loop, name="m3-drain-watchdog", daemon=True)
    th.start()
    print(
        f"drain_watchdog started silence_sec={STALL_SILENCE_SEC} lock_stale_sec={LOCK_STALE_SEC}",
        flush=True,
    )
    return True


def stop_watchdog_thread() -> None:
    _watchdog_stop.set()
