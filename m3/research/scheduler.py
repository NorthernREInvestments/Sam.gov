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
    # Option B isolation: when canonical Batch Pipeline Orchestrator is active,
    # supervise ONLY the Batch Orchestrator (never revive legacy drain or parallel lanes!).
    try:
        from m3.research.batch_comprehensive import (
            batch_orchestrator_enabled,
            batch_orchestrator_status,
            start_batch_orchestrator_loop,
            wake_batch_orchestrator,
        )

        if batch_orchestrator_enabled():
            start_batch_orchestrator_loop()
            orch_st = batch_orchestrator_status()
            stalled = bool(orch_st.get("stalled"))
            stall_reason = orch_st.get("stall_reason")
            consec_errs = int(orch_st.get("consecutive_error_cycles") or 0)
            with _WATCHDOG_LOCK:
                _WATCHDOG_STATE["last_batch_orch_check_at"] = _utc()
                _WATCHDOG_STATE["batch_orch_checks"] = int(_WATCHDOG_STATE.get("batch_orch_checks") or 0) + 1
                _WATCHDOG_STATE["batch_orch_stalled"] = stalled
                _WATCHDOG_STATE["batch_orch_stall_reason"] = stall_reason
                _WATCHDOG_STATE["batch_orch_consecutive_errors"] = consec_errs
                _WATCHDOG_STATE["batch_orch_last_progress_at"] = orch_st.get("last_progress_at")
            if stalled:
                print(
                    f"runtime_watchdog batch_orch_stalled reason={stall_reason} "
                    f"consec_errs={consec_errs} alive={orch_st.get('alive')}",
                    flush=True,
                )
                # Safe, rate-limited pool reset + wake on repeated DB error stalls
                now_mono = time.monotonic()
                last_rec = float(_WATCHDOG_STATE.get("_last_batch_orch_recovery_mono") or 0.0)
                if consec_errs >= 3 and (now_mono - last_rec) >= 120.0:
                    try:
                        from m3.db import get_engine

                        get_engine().dispose()
                        wake_batch_orchestrator()
                        with _WATCHDOG_LOCK:
                            _WATCHDOG_STATE["_last_batch_orch_recovery_mono"] = now_mono
                            _WATCHDOG_STATE["batch_orch_recoveries"] = (
                                int(_WATCHDOG_STATE.get("batch_orch_recoveries") or 0) + 1
                            )
                            _WATCHDOG_STATE["last_batch_orch_recovery_at"] = _utc()
                    except Exception as rec_exc:  # noqa: BLE001
                        with _WATCHDOG_LOCK:
                            _WATCHDOG_STATE["last_error"] = f"batch_orch_rec:{type(rec_exc).__name__}:{rec_exc}"[:200]
            return
    except Exception as exc:  # noqa: BLE001
        with _WATCHDOG_LOCK:
            _WATCHDOG_STATE["last_error"] = f"batch_orch:{type(exc).__name__}:{exc}"[:200]
        print(f"runtime_watchdog batch_orch_err={type(exc).__name__}:{exc}"[:180], flush=True)
        return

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
    batch_orch_on = bool(getattr(settings, "batch_orchestrator_enabled", False))
    summary: dict[str, Any] = {
        "booted_at": _utc(),
        "nextbid_started": False,
        "batch_orchestrator_started": False,
        "legacy_research_isolated": batch_orch_on,
        "free_source_scheduler_started": False,
        "sam_scheduler_started": False,
        "parallel_lanes_started": False,
        "standalone_auto_pipeline_started": False,
        "quality_audit_started": False,
        "unified_watchdog_started": False,
        "sheet_import_worker_started": False,
    }

    # 1. NextBid killswitch enforcement — zero threads when locked, disabled, or Option B cutover active.
    if batch_orch_on or settings.nextbid_emergency_stop or not settings.nextbid_enabled:
        engage_emergency_stop(reason="startup_emergency_stop_or_disabled")
        pause_scheduler(reason="startup_emergency_stop_or_disabled")
    elif emergency_stop_status().get("metered_calls_allowed"):
        summary["nextbid_started"] = bool(start_nextbid_scheduler())
    else:
        pause_scheduler(reason="killswitch_engaged")

    # 2. Start unified watchdog BEFORE lanes/orchestrator so inner helpers see it active
    # and do not spawn redundant legacy watchdog threads.
    try:
        summary["unified_watchdog_started"] = bool(start_unified_watchdog())
    except Exception as exc:  # noqa: BLE001
        print(f"startup unified_watchdog failed: {type(exc).__name__}:{exc}", flush=True)

    # 3. Option B Canonical Batch Pipeline Orchestrator (ISOLATES legacy research!)
    if batch_orch_on:
        try:
            from m3.research.batch_comprehensive import start_batch_orchestrator_loop

            summary["batch_orchestrator_started"] = bool(start_batch_orchestrator_loop())
        except Exception as exc:  # noqa: BLE001
            print(f"startup batch_orchestrator failed: {type(exc).__name__}:{exc}", flush=True)
    else:
        # Legacy Wave S1 mode (only when batch_orchestrator_enabled=False):
        summary["free_source_scheduler_started"] = bool(start_free_source_daily_scheduler())
        summary["sam_scheduler_started"] = bool(start_sam_daily_scheduler())
        summary["quality_audit_started"] = bool(start_production_quality_audit_scheduler())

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
        f"batch_orch={summary['batch_orchestrator_started']} "
        f"legacy_isolated={summary['legacy_research_isolated']} "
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
