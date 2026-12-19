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
# Keep tight: hung drains must not sit quiet. Long work must keep beating.
STALL_SILENCE_SEC = 15.0
# Grace for lock steal so a beat and a check cannot race.
LOCK_STALE_SEC = 20.0
# Per-step soft timeouts — modest bump over baseline so real HTTP can finish,
# but still short enough that a wedged step cannot monopolize the drain.
STEP_TIMEOUT_FREE_SEC = 20.0
STEP_TIMEOUT_COMMERCIAL_SEC = 60.0
STEP_TIMEOUT_DOC_SEC = 75.0
STEP_TIMEOUT_OPENAI_SEC = 120.0
# Dedicated extraction timeout — separate from free-lane (20s) and OpenAI (120s).
STEP_TIMEOUT_EXTRACT_SEC = 180.0
# How often the background poller looks for heartbeat silence.
WATCHDOG_POLL_SEC = 3.0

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
    "generation": 0,
}
_watchdog_started = False
_watchdog_stop = threading.Event()
_on_stall_callbacks: list[Callable[[dict[str, Any]], None]] = []
_tls = threading.local()
_active_generation = 0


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


def start_drain_cycle() -> int:
    """Begin a new drain generation and bind it to this thread.

    Any prior generation is invalidated so abandoned workers cannot keep
    spending SAM/OpenAI after a stall recovery or overlapping restart.
    """
    global _active_generation
    with _lock:
        _active_generation += 1
        gen = _active_generation
        _state["generation"] = gen
        _state["running"] = True
        _state["heartbeat_epoch"] = time.time()
        _state["heartbeat_at"] = _utc()
        _state["phase"] = "drain_start"
        _state["detail"] = f"generation={gen}"
    _tls.generation = gen
    _persist()
    return gen


def bind_drain_generation(generation: int | None) -> None:
    """Bind a worker thread to a drain generation (or clear with None)."""
    if generation is None:
        if hasattr(_tls, "generation"):
            delattr(_tls, "generation")
        return
    _tls.generation = int(generation)


def current_generation() -> int:
    with _lock:
        return int(_active_generation)


def invalidate_drain_generation(reason: str = "invalidate") -> int:
    """Bump generation so in-flight abandoned workers fail metered_work_allowed()."""
    global _active_generation
    with _lock:
        _active_generation += 1
        gen = _active_generation
        _state["generation"] = gen
        _state["phase"] = "generation_invalidated"
        _state["detail"] = str(reason)[:120]
    _persist()
    print(f"drain_watchdog generation_invalidated reason={reason} gen={gen}", flush=True)
    return gen


def metered_work_allowed() -> bool:
    """False when this thread is bound to a superseded drain generation."""
    bound = getattr(_tls, "generation", None)
    if bound is None:
        return True
    with _lock:
        return int(bound) == int(_active_generation)


def beat(phase: str, detail: str = "") -> None:
    """Record forward progress. Must be called during any long-running work."""
    if not metered_work_allowed():
        return
    with _lock:
        _state["heartbeat_epoch"] = time.time()
        _state["heartbeat_at"] = _utc()
        _state["phase"] = str(phase or "")[:80]
        _state["detail"] = str(detail or "")[:160]
        _state["running"] = True
        _state["generation"] = int(_active_generation)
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
    bind_drain_generation(None)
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
            "generation": int(_active_generation),
        }
        _state["last_recovery"] = _utc()
        _state["running"] = False
        _state["phase"] = "recovered_stall"
        stall_info = dict(_state["last_stall"])
    # Invalidate BEFORE releasing the lock so abandoned workers cannot spend
    # in the gap between unlock and the next drain start.
    new_gen = invalidate_drain_generation(f"stall:{reason}")
    stall_info["new_generation"] = new_gen
    _persist()
    try:
        from m3.research.scheduler_locks import release_run_lock

        release_run_lock("auto_pipeline")
    except Exception as exc:
        stall_info["release_error"] = f"{type(exc).__name__}:{exc}"[:120]
    print(
        f"drain_watchdog STALL recovered reason={reason} "
        f"phase={stall_info.get('phase')} age={stall_info.get('heartbeat_age_sec')} "
        f"new_gen={new_gen}",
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
    """Run ``fn`` with a soft timeout. On timeout return a skip dict (thread may linger).

    The worker thread is bound to the caller's drain generation. On timeout we
    bump generation so a lingering thread cannot continue metered SAM/OpenAI work.
    """
    parent_gen = getattr(_tls, "generation", None)
    beat("step", label)

    def _bound() -> _T:
        bind_drain_generation(parent_gen)
        try:
            return fn()
        finally:
            bind_drain_generation(None)

    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_bound)
    # Keep the drain heartbeat alive while waiting — long commercial HTTP
    # (USAspending / supplier sites) exceeds STALL_SILENCE without this.
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FuturesTimeout()
            try:
                out = fut.result(timeout=min(5.0, remaining))
                beat("step_done", label)
                return True, out
            except FuturesTimeout:
                if time.monotonic() >= deadline:
                    raise
                beat("step_wait", label)
    except FuturesTimeout:
        print(
            f"drain_watchdog step_timeout label={label} timeout_sec={timeout_sec}",
            flush=True,
        )
        # Do NOT invalidate the drain generation here — sibling workers in the
        # same cycle must keep spending. The timed-out thread may linger through
        # one in-flight HTTP call; SAM permanent-fail markers stop repeat burns.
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
    try:
        from m3.research.scheduler import unified_watchdog_active

        if unified_watchdog_active():
            return False
    except Exception:
        pass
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
            _watchdog_stop.wait(WATCHDOG_POLL_SEC)

    th = threading.Thread(target=_loop, name="m3-drain-watchdog", daemon=True)
    th.start()
    print(
        f"drain_watchdog started silence_sec={STALL_SILENCE_SEC} "
        f"lock_stale_sec={LOCK_STALE_SEC} poll_sec={WATCHDOG_POLL_SEC}",
        flush=True,
    )
    return True


def stop_watchdog_thread() -> None:
    _watchdog_stop.set()
