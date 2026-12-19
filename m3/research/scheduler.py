"""Canonical M3 research scheduler & unified watchdog coordinator (Wave S1).

Separates active SAM.gov / pipeline / audit scheduling from the emergency-locked
NextBid module, prevents duplicate drain threads when supervised parallel lanes
are active, and consolidates the two overlapping watchdogs (``drain_watchdog``
and ``parallel_lanes_watchdog``) into one ``m3-runtime-watchdog`` daemon.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from m3.config import get_settings
from m3.research.nextbid_schedule import (
    run_auto_pipeline_drain,
    start_auto_pipeline_scheduler,
    start_free_source_daily_scheduler,
    start_nextbid_scheduler,
    start_production_quality_audit_scheduler,
    start_sam_daily_scheduler,
)

__all__ = [
    "run_auto_pipeline_drain",
    "scheduler_runtime_summary",
    "start_active_schedulers",
    "start_auto_pipeline_scheduler",
    "start_free_source_daily_scheduler",
    "start_production_quality_audit_scheduler",
    "start_sam_daily_scheduler",
    "start_unified_watchdog",
    "stop_unified_watchdog",
    "unified_watchdog_active",
    "unified_watchdog_status",
]

_WATCHDOG_LOCK = threading.Lock()
_WATCHDOG_STOP = threading.Event()
_WATCHDOG_THREAD: threading.Thread | None = None
_WATCHDOG_STATE: dict[str, Any] = {
    "started": False,
    "started_at": None,
    "last_drain_check_at": None,
    "last_lanes_check_at": None,
    "drain_checks": 0,
    "lanes_checks": 0,
    "last_error": None,
}
_BOOT_SUMMARY: dict[str, Any] = {}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def unified_watchdog_active() -> bool:
    return bool(_WATCHDOG_THREAD is not None and _WATCHDOG_THREAD.is_alive())


def unified_watchdog_status() -> dict[str, Any]:
    with _WATCHDOG_LOCK:
        return {
            **_WATCHDOG_STATE,
            "alive": unified_watchdog_active(),
        }


def _watchdog_tick(
    *,
    tick_index: int,
    check_drain: bool = True,
    check_lanes: bool = True,
) -> None:
    if check_drain:
        try:
            from m3.research.drain_watchdog import check_and_recover

            check_and_recover()
            with _WATCHDOG_LOCK:
                _WATCHDOG_STATE["last_drain_check_at"] = _utc()
                _WATCHDOG_STATE["drain_checks"] = int(_WATCHDOG_STATE.get("drain_checks") or 0) + 1
        except Exception as exc:  # noqa: BLE001
            with _WATCHDOG_LOCK:
                _WATCHDOG_STATE["last_error"] = f"drain:{type(exc).__name__}:{exc}"[:200]
            print(f"runtime_watchdog drain_err={type(exc).__name__}:{exc}"[:180], flush=True)

    # Check parallel lanes every 2nd 30s tick (~60s, matching legacy cadence).
    if check_lanes and (tick_index % 2 == 0):
        try:
            from m3.research.parallel_lanes import ensure_parallel_lanes_alive

            ensure_parallel_lanes_alive()
            with _WATCHDOG_LOCK:
                _WATCHDOG_STATE["last_lanes_check_at"] = _utc()
                _WATCHDOG_STATE["lanes_checks"] = int(_WATCHDOG_STATE.get("lanes_checks") or 0) + 1
        except Exception as exc:  # noqa: BLE001
            with _WATCHDOG_LOCK:
                _WATCHDOG_STATE["last_error"] = f"lanes:{type(exc).__name__}:{exc}"[:200]
            print(f"runtime_watchdog lanes_err={type(exc).__name__}:{exc}"[:180], flush=True)


def start_unified_watchdog(*, poll_sec: int = 30) -> bool:
    """Start the single runtime watchdog covering drain recovery + parallel lanes."""
    global _WATCHDOG_THREAD
    with _WATCHDOG_LOCK:
        if _WATCHDOG_THREAD is not None and _WATCHDOG_THREAD.is_alive():
            return False
        _WATCHDOG_STOP.clear()
        interval = max(5, int(poll_sec))

        def _loop() -> None:
            tick = 0
            while not _WATCHDOG_STOP.is_set():
                _watchdog_tick(tick_index=tick)
                tick += 1
                _WATCHDOG_STOP.wait(interval)

        th = threading.Thread(target=_loop, name="m3-runtime-watchdog", daemon=True)
        th.start()
        _WATCHDOG_THREAD = th
        _WATCHDOG_STATE["started"] = True
        _WATCHDOG_STATE["started_at"] = _utc()
        print(f"runtime_watchdog started poll_sec={interval}", flush=True)
        return True


def stop_unified_watchdog() -> None:
    _WATCHDOG_STOP.set()


def start_active_schedulers() -> dict[str, Any]:
    """Canonical boot entrypoint called once during FastAPI startup.

    Enforces Wave S1 runtime hygiene:
    1. Respects NextBid emergency stop / disabled state (never spawns NextBid when locked).
    2. Starts supervised parallel lanes first when enabled; avoids spawning a
       redundant standalone ``auto-pipeline-drain`` thread when ``parallel_lanes``
       already owns the funnel drain loop.
    3. Starts one unified ``m3-runtime-watchdog`` instead of two overlapping watchdogs.
    4. Starts the SAM sheet import worker so owner uploads survive tab close.
    """
    global _BOOT_SUMMARY
    from m3.research.nextbid_killswitch import emergency_stop_status, engage_emergency_stop
    from m3.research.nextbid_schedule import pause_scheduler
    from m3.research.parallel_lanes import parallel_lanes_enabled, start_parallel_lanes
    from m3.research.sam_sheet import start_sheet_import_worker

    settings = get_settings()
    summary: dict[str, Any] = {
        "booted_at": _utc(),
        "nextbid_started": False,
        "free_source_scheduler_started": False,
        "sam_scheduler_started": False,
        "parallel_lanes_started": False,
        "standalone_auto_pipeline_started": False,
        "quality_audit_started": False,
        "unified_watchdog_started": False,
        "sheet_import_worker_started": False,
    }

    # 1. NextBid killswitch enforcement — zero threads when locked or disabled.
    if settings.nextbid_emergency_stop or not settings.nextbid_enabled:
        engage_emergency_stop(reason="startup_emergency_stop_or_disabled")
        pause_scheduler(reason="startup_emergency_stop_or_disabled")
    elif emergency_stop_status().get("metered_calls_allowed"):
        summary["nextbid_started"] = bool(start_nextbid_scheduler())
    else:
        pause_scheduler(reason="killswitch_engaged")

    # 2. Start unified watchdog BEFORE lanes/schedulers so inner helpers see it active
    # and do not spawn redundant legacy watchdog threads.
    try:
        summary["unified_watchdog_started"] = bool(start_unified_watchdog())
    except Exception as exc:  # noqa: BLE001
        print(f"startup unified_watchdog failed: {type(exc).__name__}:{exc}", flush=True)

    # 3. Active slot & audit schedulers (respecting schedule_policy enabled flags).
    summary["free_source_scheduler_started"] = bool(start_free_source_daily_scheduler())
    summary["sam_scheduler_started"] = bool(start_sam_daily_scheduler())
    summary["quality_audit_started"] = bool(start_production_quality_audit_scheduler())

    # 4. Supervised parallel lanes OR standalone auto-pipeline-drain (never both!).
    lanes_on = False
    try:
        lanes_on = bool(parallel_lanes_enabled())
        if lanes_on:
            summary["parallel_lanes_started"] = bool(start_parallel_lanes())
    except Exception as exc:  # noqa: BLE001
        print(f"startup parallel_lanes failed: {type(exc).__name__}:{exc}", flush=True)

    if not lanes_on:
        summary["standalone_auto_pipeline_started"] = bool(start_auto_pipeline_scheduler())
    else:
        # Clear any orphan auto_pipeline run-lock left by a prior crash/deploy so
        # parallel_lanes._funnel_loop starts draining cleanly immediately.
        try:
            from m3.research.scheduler_locks import release_run_lock

            release_run_lock("auto_pipeline")
        except Exception:
            pass

    # 5. Sheet import worker — finishes queued uploads even if browser closes.
    try:
        summary["sheet_import_worker_started"] = bool(start_sheet_import_worker())
    except Exception as exc:  # noqa: BLE001
        print(f"startup sheet_import_worker failed: {type(exc).__name__}:{exc}", flush=True)

    print(
        "startup active_schedulers "
        f"lanes={summary['parallel_lanes_started']} "
        f"standalone_drain={summary['standalone_auto_pipeline_started']} "
        f"sam={summary['sam_scheduler_started']} "
        f"free={summary['free_source_scheduler_started']} "
        f"audit={summary['quality_audit_started']} "
        f"watchdog={summary['unified_watchdog_started']} "
        f"sheet={summary['sheet_import_worker_started']} "
        f"nextbid={summary['nextbid_started']}",
        flush=True,
    )
    _BOOT_SUMMARY = summary
    return summary


def scheduler_runtime_summary() -> dict[str, Any]:
    return {
        "boot": dict(_BOOT_SUMMARY),
        "watchdog": unified_watchdog_status(),
    }
