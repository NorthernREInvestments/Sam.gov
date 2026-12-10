"""Automatic research scheduling (NextBid + free-source + SAM.gov slots).

Owner schedule (local SCHEDULER_TIMEZONE, default America/Denver, DST-aware):
- Free portals: 08:00 and 15:00 — state/local board + change-watch + OpenAI within budget
- SAM.gov federal: 05:00, 12:00, 17:00 — discovery + OpenAI triage; PDFs only after OpenAI authorizes
- Auto funnel drain: every ~45s / 600s wall — advances UI-ready keeps; SAM/OpenAI pace spend
- Production quality audit: hourly — re-extract stuck .bin/OOXML docs + scrub stale missing-field UI
- Paid (NextBid): 08:00 — budgeted API calls only (locked unless owner unlocks)

Deterministic screening runs before OpenAI. Daily budget exhaustion queues remaining
analysis for resume. Weekend acquisition remains disabled.
SCHEDULER_ENABLED=false keeps daemons from starting.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research.nextbid_killswitch import emergency_stop_status
from m3.research.schedule_policy import (
    due_free_slots,
    due_sam_slots,
    free_refresh_slots,
    free_scheduler_enabled,
    local_now,
    paid_due,
    paid_refresh_slot,
    sam_refresh_slots,
    sam_scheduler_enabled,
    schedule_summary,
    schedule_timezone,
    slot_key,
)
from m3.research.scheduler_locks import (
    claim_slot,
    load_claimed_slots,
    mark_slot_finished,
    release_run_lock,
    try_acquire_run_lock,
)

_scheduler_lock = threading.Lock()
_scheduler_started = False
_last_run_at: float | None = None
_last_result: dict[str, Any] | None = None
_last_paid_run_day: str | None = None
_stop_event = threading.Event()

_free_scheduler_lock = threading.Lock()
_free_scheduler_started = False
_free_stop_event = threading.Event()
_free_ran_slots: set[str] = set()
_free_last_result: dict[str, Any] | None = None

_sam_scheduler_lock = threading.Lock()
_sam_scheduler_started = False
_sam_stop_event = threading.Event()
_sam_ran_slots: set[str] = set()
_sam_last_result: dict[str, Any] | None = None

_auto_pipe_scheduler_lock = threading.Lock()
_auto_pipe_scheduler_started = False
_auto_pipe_stop_event = threading.Event()
_auto_pipe_last_result: dict[str, Any] | None = None
# Throughput mode: only SAM/OpenAI spend should pace us. Wall/interval are
# housekeeping so a stuck drain can recycle — not artificial work throttles.
_AUTO_PIPE_INTERVAL_SEC = int(os.getenv("M3_DRAIN_INTERVAL_SEC") or "45")
_AUTO_PIPE_WALL_CLOCK_SEC = int(os.getenv("M3_DRAIN_WALL_SEC") or "600")


def _status_path() -> Path:
    p = get_settings().data_root() / "nextbid_checkpoints" / "scheduler_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def scheduler_status() -> dict[str, Any]:
    path = _status_path()
    base: dict[str, Any] = {
        "started": _scheduler_started,
        "last_run_at": None,
        "last_ok": None,
        "paused": _stop_event.is_set(),
        "killswitch": emergency_stop_status(),
        "schedule": schedule_summary(),
        "mode": "paid_daily_at_local_hour",
    }
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            base.update(file_st)
            base["killswitch"] = emergency_stop_status()
            base["paused"] = _stop_event.is_set() or not emergency_stop_status().get(
                "metered_calls_allowed"
            )
            base["schedule"] = schedule_summary()
        except Exception:
            pass
    return base


def _write_status(payload: dict[str, Any]) -> None:
    _status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def pause_scheduler(*, reason: str = "owner_emergency_stop") -> dict[str, Any]:
    """Stop future scheduled runs immediately (in-process + durable flag)."""
    _stop_event.set()
    payload = {
        "started": _scheduler_started,
        "paused": True,
        "pause_reason": reason,
        "paused_at": datetime.now(timezone.utc).isoformat(),
        "metered_acquisition_forbidden": True,
        "resume_requires_owner_authorization": True,
        "killswitch": emergency_stop_status(),
        "schedule": schedule_summary(),
    }
    _write_status(payload)
    return payload


def run_scheduled_acquisition(*, force: bool = False) -> dict[str, Any]:
    """Run a budgeted NextBid acquisition once per local day at the paid slot (default 08:00)."""
    global _last_run_at, _last_result, _last_paid_run_day
    settings = get_settings()
    kill = emergency_stop_status()
    if _stop_event.is_set() or not kill.get("metered_calls_allowed"):
        return {
            "ok": False,
            "skipped": "emergency_stop",
            "killswitch": kill,
            "resume_requires_owner_authorization": True,
        }
    if not settings.nextbid_enabled:
        return {"ok": False, "skipped": "nextbid_disabled"}
    if not (settings.nextbid_api_key or "").strip():
        return {"ok": False, "skipped": "missing_api_key", "requires_secure_configuration": True}

    now_local = local_now()
    due_info = paid_due(now_local=now_local, last_run_day=_last_paid_run_day)
    if not force:
        if not due_info["due"]:
            return {
                "ok": True,
                "skipped": "already_ran_today" if due_info["already_ran_today"] else "not_due_yet",
                "schedule": due_info,
                "runs_at": f"{due_info['hour']:02d}:{due_info['minute']:02d} {schedule_timezone()}",
            }

    claim = claim_slot("nextbid", due_info["slot"], meta={"force": force})
    if not claim.get("claimed") and not force:
        return {
            "ok": True,
            "skipped": "slot_already_claimed",
            "slot": due_info["slot"],
            "claim": claim,
        }

    daily_cap = max(1, int(settings.nextbid_daily_call_limit))
    job_cap = max(1, int(settings.nextbid_job_call_limit))
    max_calls = min(daily_cap, job_cap)
    # Owner free-first (SAM-style): keep NextBid search/detail tiny.
    # Free boards + SAM + original gov URLs do the heavy lifting; NextBid fills gaps.
    max_discovery = min(5, int(settings.nextbid_budget_discovery), max(1, max_calls // 10))
    max_detail = min(10, int(settings.nextbid_budget_detail), max(0, max_calls - max_discovery))

    from m3.research.nextbid_acquire import run_nextbid_acquisition

    result = run_nextbid_acquisition(
        max_discovery_calls=max_discovery,
        max_detail=max_detail,
        detail_workers=min(2, int(settings.nextbid_max_concurrency or 4)),
        checkpoint_name="nextbid_acquire_v1",
        max_doc_candidates=0,  # never burn paid NextBid doc credits on the daily slot
    )
    _last_run_at = time.time()
    _last_paid_run_day = due_info["day"]
    _last_result = {
        "ok": result.get("ok"),
        "finished_at": result.get("finished_at"),
        "fits": (result.get("qualification") or {}).get("strict_m3_procurement_fits"),
        "discovered": (result.get("discovery") or {}).get("discovered"),
        "usage_after": result.get("usage_after"),
        "call_budget": {
            "daily_cap": daily_cap,
            "job_cap": job_cap,
            "max_discovery": max_discovery,
            "max_detail": max_detail,
        },
        "slot": due_info["slot"],
    }
    mark_slot_finished("nextbid", due_info["slot"], result=_last_result)
    _write_status(
        {
            "started": True,
            "paused": False,
            "last_run_at": datetime.now(timezone.utc).isoformat(),
            "last_ok": bool(result.get("ok")),
            "last_result": _last_result,
            "last_paid_run_day_local": _last_paid_run_day,
            "mode": "paid_daily_at_local_hour",
            "schedule": schedule_summary(),
        }
    )
    return result


def start_nextbid_scheduler() -> bool:
    """Start daemon thread. Will NOT start under emergency stop / disabled flag."""
    global _scheduler_started
    settings = get_settings()
    with _scheduler_lock:
        kill = emergency_stop_status()
        if not kill.get("metered_calls_allowed"):
            pause_scheduler(reason="blocked_at_startup_emergency_stop")
            return False
        if _scheduler_started:
            return False
        if not settings.nextbid_enabled:
            pause_scheduler(reason="nextbid_disabled")
            return False
        if not (settings.nextbid_api_key or "").strip():
            _write_status(
                {
                    "started": False,
                    "paused": True,
                    "error": "NEXTBID_API_KEY missing — secure configuration required",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "schedule": schedule_summary(),
                }
            )
            return False

        _stop_event.clear()

        def _loop() -> None:
            time.sleep(15)
            while not _stop_event.is_set():
                if not emergency_stop_status().get("metered_calls_allowed"):
                    pause_scheduler(reason="killswitch_engaged_mid_loop")
                    break
                try:
                    run_scheduled_acquisition(force=False)
                except Exception as exc:
                    _write_status(
                        {
                            "started": True,
                            "paused": _stop_event.is_set(),
                            "last_error": type(exc).__name__,
                            "at": datetime.now(timezone.utc).isoformat(),
                            "schedule": schedule_summary(),
                        }
                    )
                for _ in range(60):
                    if _stop_event.is_set() or not emergency_stop_status().get("metered_calls_allowed"):
                        break
                    time.sleep(1)

        th = threading.Thread(target=_loop, name="nextbid-scheduler", daemon=True)
        th.start()
        _scheduler_started = True
        hour, minute = paid_refresh_slot()
        _write_status(
            {
                "started": True,
                "paused": False,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "mode": "paid_daily_at_local_hour",
                "runs_at_local": f"{hour:02d}:{minute:02d}",
                "timezone": schedule_timezone(),
                "daily_call_limit": settings.nextbid_daily_call_limit,
                "job_call_limit": settings.nextbid_job_call_limit,
                "key_configured": True,
                "schedule": schedule_summary(),
            }
        )
        return True


def _free_status_path() -> Path:
    p = get_settings().data_root() / "free_source_keep" / "daily_scheduler_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _sam_status_path() -> Path:
    # Reuse existing sam_keep tree — do not create a new top-level folder.
    p = get_settings().data_root() / "sam_keep" / "scheduler_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _hydrate_free_ran_slots(day: str) -> None:
    global _free_ran_slots
    durable = load_claimed_slots("free", day_prefix=day)
    path = _free_status_path()
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            for s in file_st.get("ran_slots_today") or []:
                if str(s).startswith(day):
                    durable.add(str(s))
        except Exception:
            pass
    _free_ran_slots = {k for k in (_free_ran_slots | durable) if k.startswith(day)}


def _hydrate_sam_ran_slots(day: str) -> None:
    global _sam_ran_slots
    durable = load_claimed_slots("sam", day_prefix=day)
    path = _sam_status_path()
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            for s in file_st.get("ran_slots_today") or []:
                if str(s).startswith(day):
                    durable.add(str(s))
        except Exception:
            pass
    _sam_ran_slots = {k for k in (_sam_ran_slots | durable) if k.startswith(day)}


def free_source_scheduler_status() -> dict[str, Any]:
    base: dict[str, Any] = {
        "started": _free_scheduler_started,
        "paused": _free_stop_event.is_set(),
        "ran_slots_today": sorted(_free_ran_slots),
        "last_result": _free_last_result,
        "config": {
            "enabled": free_scheduler_enabled(),
            **schedule_summary(),
        },
        "note": (
            "Free portals: weekdays 08:00 + 15:00 America/Denver; "
            "no NextBid credits; no bundled SAM; OpenAI enabled within budget "
            "(deterministic screen first)"
        ),
    }
    path = _free_status_path()
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            base.update(file_st)
            base["config"] = {
                "enabled": free_scheduler_enabled(),
                **schedule_summary(),
            }
        except Exception:
            pass
    return base


def sam_scheduler_status() -> dict[str, Any]:
    base: dict[str, Any] = {
        "started": _sam_scheduler_started,
        "paused": _sam_stop_event.is_set(),
        "ran_slots_today": sorted(_sam_ran_slots),
        "last_result": _sam_last_result,
        "config": {
            "enabled": sam_scheduler_enabled(),
            **schedule_summary(),
        },
        "note": (
            "SAM.gov: weekdays 05:00 / 12:00 / 17:00 America/Denver; "
            "≤15 search calls/slot; OpenAI decides before PDF spend; "
            "ambiguous titles pass to OpenAI (not title-only kills)"
        ),
    }
    path = _sam_status_path()
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            base.update(file_st)
            base["config"] = {
                "enabled": sam_scheduler_enabled(),
                **schedule_summary(),
            }
        except Exception:
            pass
    return base


def pause_free_source_scheduler(*, reason: str = "owner_pause") -> dict[str, Any]:
    _free_stop_event.set()
    payload = {
        "started": _free_scheduler_started,
        "paused": True,
        "pause_reason": reason,
        "paused_at": datetime.now(timezone.utc).isoformat(),
        "config": {"enabled": free_scheduler_enabled(), **schedule_summary()},
    }
    _free_status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return payload


def pause_sam_scheduler(*, reason: str = "owner_pause") -> dict[str, Any]:
    _sam_stop_event.set()
    payload = {
        "started": _sam_scheduler_started,
        "paused": True,
        "pause_reason": reason,
        "paused_at": datetime.now(timezone.utc).isoformat(),
        "config": {"enabled": sam_scheduler_enabled(), **schedule_summary()},
    }
    _sam_status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return payload


def _run_change_watch_pass() -> dict[str, Any]:
    """Fingerprint stored packages + listing-metadata flags. No full package re-download."""
    try:
        from m3.db import SessionLocal
        from m3.models import Opportunity, SolicitationPackage
        from m3.research.change_watch import (
            flag_opportunity_listing_change,
            scan_package_for_changes,
        )

        db = SessionLocal()
        try:
            pkgs = (
                db.query(SolicitationPackage)
                .order_by(SolicitationPackage.updated_at.desc())
                .limit(300)
                .all()
            )
            cw = [scan_package_for_changes(db, p, live_docs=None) for p in pkgs]
            listing_flags = 0
            opps = (
                db.query(Opportunity)
                .filter(Opportunity.status.in_(["saved", "pursuing", "researching", "open", "active"]))
                .order_by(Opportunity.updated_at.desc())
                .limit(400)
                .all()
            )
            for opp in opps:
                listing = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
                # Reconstruct a minimal listing view from stored fields
                listing_view = {
                    "posted_at": opp.posted_at.isoformat() if opp.posted_at else listing.get("posted_at"),
                    "modified_at": listing.get("modified_at") or listing.get("modifiedDate"),
                    "amendment_number": listing.get("amendment_number"),
                    "listing_status": opp.status,
                    "deadline_at": opp.deadline_at.isoformat() if opp.deadline_at else None,
                    "title": opp.title,
                    "document_urls": listing.get("document_urls") or [],
                    "amendment_urls": listing.get("amendment_urls") or listing.get("amendment_references") or [],
                }
                res = flag_opportunity_listing_change(db, opp, listing_view)
                if res.get("changed"):
                    listing_flags += 1
            db.commit()
            return {
                "scanned_packages": len(cw),
                "package_changes_detected": sum(1 for r in cw if r.get("changed")),
                "listing_metadata_changes": listing_flags,
            }
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}


def run_scheduled_free_sources_daily(*, force: bool = False) -> dict[str, Any]:
    """Pull every wired free portal for each due weekday slot (08:00 and 15:00 by default).

    No bundled SAM.gov. OpenAI analysis runs after deterministic screening within
    research budget ceilings; public docs may still be fetched.
    """
    global _free_last_result, _free_ran_slots
    from m3.research.free_source_step_pipeline import archive_past_deadline_actives
    from m3.research.schedule_policy import is_acquisition_weekday

    now_local = local_now()
    day = now_local.date().isoformat()
    _hydrate_free_ran_slots(day)

    past_hide = archive_past_deadline_actives()

    if not force and not is_acquisition_weekday(now_local):
        return {
            "ok": True,
            "skipped": "weekend",
            "day": day,
            "past_deadline_hide": past_hide,
            "ran_slots_today": sorted(_free_ran_slots),
            "schedule": schedule_summary(),
        }

    if force:
        slots = due_free_slots(now_local=now_local, already_ran=set())
        if not slots:
            h, m = free_refresh_slots()[0]
            slots = [{"slot": slot_key(day, h, m), "hour": h, "minute": m, "day": day}]
    else:
        slots = due_free_slots(now_local=now_local, already_ran=_free_ran_slots)
        if not slots:
            return {
                "ok": True,
                "skipped": "no_free_slot_due",
                "day": day,
                "past_deadline_hide": past_hide,
                "ran_slots_today": sorted(_free_ran_slots),
                "schedule": schedule_summary(),
            }

    run_lock = try_acquire_run_lock("free")
    if not run_lock.get("acquired"):
        return {
            "ok": True,
            "skipped": "overlap_lock",
            "day": day,
            "run_lock": run_lock,
            "ran_slots_today": sorted(_free_ran_slots),
        }

    from m3.research.free_source_step_pipeline import run_all_free_sources_daily

    slot_results: list[dict[str, Any]] = []
    try:
        for slot in slots:
            claim = claim_slot("free", slot["slot"], meta={"force": force})
            if not claim.get("claimed") and not force:
                slot_results.append(
                    {
                        "slot": slot["slot"],
                        "ok": True,
                        "skipped": "slot_already_claimed",
                        "claim": claim,
                    }
                )
                _free_ran_slots.add(slot["slot"])
                continue

            result = run_all_free_sources_daily(
                read_docs=True,
                allow_openai=True,
            )
            # DLA only when owner activates live_acquisition (unchanged gate)
            try:
                from m3.research.dla_discovery import run_dla_public_discovery
                from m3.research.dla_public import live_acquisition_allowed as dla_live

                if dla_live():
                    result["dla_public"] = run_dla_public_discovery(
                        days_back=5, read_docs=True
                    )
                else:
                    result["dla_public"] = {"ok": False, "skipped": "dla_not_activated"}
            except Exception as exc:  # noqa: BLE001
                result["dla_public"] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}

            change_watch = _run_change_watch_pass()
            auto_pipe = _run_post_acquisition_auto_pipeline(
                rounds=3, limit=80, max_steps_per_opp=4, allow_openai=True
            )
            _free_ran_slots.add(slot["slot"])
            slot_payload = {
                "slot": slot["slot"],
                "ok": True,
                "kept_total": result.get("kept_total"),
                "trashed_total": result.get("trashed_total"),
                "sources": [r.get("source") for r in (result.get("results") or [])],
                "finished_at": result.get("finished_at"),
                "report": result.get("report"),
                "change_watch": change_watch,
                "auto_pipeline": auto_pipe,
                "allow_openai": True,
                "sam_bundled": False,
            }
            mark_slot_finished("free", slot["slot"], result=slot_payload)
            slot_results.append(slot_payload)
    finally:
        release_run_lock("free")

    _free_last_result = {
        "ok": True,
        "day": day,
        "slots_run": [s["slot"] for s in slot_results],
        "slot_results": slot_results,
        "past_deadline_hide": past_hide,
        "allow_openai": True,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    payload = {
        "started": _free_scheduler_started,
        "paused": _free_stop_event.is_set(),
        "ran_slots_today": sorted(_free_ran_slots),
        "last_ok": True,
        "last_result": _free_last_result,
        "config": {"enabled": free_scheduler_enabled(), **schedule_summary()},
        "at": datetime.now(timezone.utc).isoformat(),
    }
    _free_status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "forced": force, **_free_last_result}


def run_scheduled_sam_discovery(*, force: bool = False) -> dict[str, Any]:
    """Separate SAM.gov federal discovery for due weekday slots (05:00 / 12:00 / 17:00).

    Broad paged sweep (no NAICS gate, no per-slot call cap) bounded only by the
    daily SAM search budget. OpenAI body triage first; PDFs only for notices
    OpenAI authorizes (read_docs=True with existing AI document gate + PDF budget).
    """
    global _sam_last_result, _sam_ran_slots
    from m3.research.schedule_policy import is_acquisition_weekday

    settings = get_settings()
    now_local = local_now()
    day = now_local.date().isoformat()
    _hydrate_sam_ran_slots(day)

    if not force and not is_acquisition_weekday(now_local):
        return {
            "ok": True,
            "skipped": "weekend",
            "day": day,
            "ran_slots_today": sorted(_sam_ran_slots),
            "schedule": schedule_summary(),
        }

    if force:
        slots = due_sam_slots(now_local=now_local, already_ran=set())
        if not slots:
            h, m = sam_refresh_slots()[0]
            slots = [{"slot": slot_key(day, h, m), "hour": h, "minute": m, "day": day}]
    else:
        slots = due_sam_slots(now_local=now_local, already_ran=_sam_ran_slots)
        if not slots:
            return {
                "ok": True,
                "skipped": "no_sam_slot_due",
                "day": day,
                "ran_slots_today": sorted(_sam_ran_slots),
                "schedule": schedule_summary(),
            }

    run_lock = try_acquire_run_lock("sam")
    if not run_lock.get("acquired"):
        return {
            "ok": True,
            "skipped": "overlap_lock",
            "day": day,
            "run_lock": run_lock,
            "ran_slots_today": sorted(_sam_ran_slots),
        }

    # No per-slot call cap: the daily SAM search budget is the only ceiling.
    slot_results: list[dict[str, Any]] = []
    try:
        from m3.db import SessionLocal
        from m3.research.sam_budget import sam_live_authorized
        from m3.research.sam_discovery import run_federal_sam_discovery

        for slot in slots:
            claim = claim_slot(
                "sam", slot["slot"], meta={"force": force, "call_cap": "sam_daily_search_budget"}
            )
            if not claim.get("claimed") and not force:
                slot_results.append(
                    {
                        "slot": slot["slot"],
                        "ok": True,
                        "skipped": "slot_already_claimed",
                        "claim": claim,
                    }
                )
                _sam_ran_slots.add(slot["slot"])
                continue

            if not sam_live_authorized():
                result = {"ok": False, "skipped": "sam_not_authorized"}
            else:
                sdb = SessionLocal()
                try:
                    # Broad paged discovery: metadata + body triage. Full package
                    # retrieval is advanced later by auto_pipeline for
                    # commercially promising rows.
                    result = run_federal_sam_discovery(
                        sdb,
                        max_calls=None,
                        limit_per_call=1000,
                        read_docs=False,
                        allow_openai=True,
                        broad_sweep=True,
                    )
                finally:
                    sdb.close()

            change_watch = _run_change_watch_pass()
            auto_pipe = _run_post_acquisition_auto_pipeline(
                rounds=3, limit=80, max_steps_per_opp=4, allow_openai=True
            )
            _sam_ran_slots.add(slot["slot"])
            slot_payload = {
                "slot": slot["slot"],
                "ok": bool(result.get("ok")),
                "result": {
                    "ok": result.get("ok"),
                    "skipped": result.get("skipped"),
                    "calls_used": result.get("calls_used"),
                    "notices_seen": result.get("notices_seen"),
                    "total_records": (result.get("rotation") or {}).get("total_records"),
                    "kept_count": result.get("kept_count"),
                    "trashed_count": result.get("trashed_count"),
                    "rotation": result.get("rotation"),
                    "budget": result.get("budget"),
                    "allow_openai": result.get("allow_openai"),
                    "read_docs": result.get("read_docs"),
                },
                "change_watch": change_watch,
                "auto_pipeline": auto_pipe,
                "call_cap": "sam_daily_search_budget",
                "finished_at": datetime.now(timezone.utc).isoformat(),
            }
            mark_slot_finished("sam", slot["slot"], result=slot_payload)
            slot_results.append(slot_payload)
    finally:
        release_run_lock("sam")

    _sam_last_result = {
        "ok": True,
        "day": day,
        "slots_run": [s["slot"] for s in slot_results],
        "slot_results": slot_results,
        "allow_openai": True,
        "read_docs": False,
        "call_cap": "sam_daily_search_budget",
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    payload = {
        "started": _sam_scheduler_started,
        "paused": _sam_stop_event.is_set(),
        "ran_slots_today": sorted(_sam_ran_slots),
        "last_ok": True,
        "last_result": _sam_last_result,
        "config": {"enabled": sam_scheduler_enabled(), **schedule_summary()},
        "at": datetime.now(timezone.utc).isoformat(),
    }
    _sam_status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "forced": force, **_sam_last_result}


def _auto_pipe_status_path() -> Path:
    p = get_settings().data_root() / "auto_pipeline" / "scheduler_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _run_post_acquisition_auto_pipeline(
    *,
    rounds: int = 3,
    limit: int = 80,
    max_steps_per_opp: int = 4,
    allow_openai: bool = True,
    focus_limit: int | None = None,
) -> dict[str, Any]:
    """Drain the commercial funnel after a discovery slot so new keeps hit the UI.

    Speed layout: SAM docs + portal links + OpenAI dual-pass run **concurrently**
    (own DB sessions). Free commercial fills remaining wall. Daily/job ceilings
    still bound OpenAI spend. Internal wall/interval are recycle guards only.
    """
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    from m3.db import SessionLocal as _SL
    from m3.research.auto_pipeline import (
        bulk_reopen_empty_dual_pass_for_docs,
        run_auto_pipeline_pass,
    )
    from m3.research.parallel_lanes import openai_process_enabled

    if openai_process_enabled():
        allow_openai = False

    def _revive_drain_session(db):
        """Close/reopen when parallel lanes leave the main session unusable.

        A plain rollback is not enough after idle-in-txn kills or pool
        invalidation — the next query still raises PendingRollbackError and
        aborts the whole drain (worth-path + free-general never run).
        """
        try:
            db.rollback()
        except Exception:
            pass
        try:
            from sqlalchemy import text as _text

            db.execute(_text("SELECT 1"))
            return db
        except Exception:
            try:
                db.close()
            except Exception:
                pass
            return _SL()

    round_results: list[dict[str, Any]] = []
    bulk: dict[str, Any] = {}
    parallel_docs: dict[str, Any] = {}
    parallel_portal: dict[str, Any] = {}
    parallel_free: dict[str, Any] = {}
    openai_lane: dict[str, Any] = {}
    phase_timings: dict[str, float] = {}
    stop_at = _time.monotonic() + float(_AUTO_PIPE_WALL_CLOCK_SEC)
    # OpenAI runs alongside docs for the full wall — no end-of-cycle reserve.
    openai_reserve_sec = 0.0
    min_free_general_sec = 20.0
    free_stop_at = stop_at
    try:
        from m3.research.drain_watchdog import beat as _watchdog_beat

        adb = _SL()
        try:
            _watchdog_beat("bulk_reopen")
            t_bulk = _time.monotonic()
            try:
                bulk = bulk_reopen_empty_dual_pass_for_docs(adb, limit=400)
            except Exception as _bulk_exc:  # noqa: BLE001
                phase_timings["bulk_reopen_error"] = f"{type(_bulk_exc).__name__}"[:60]
                adb = _revive_drain_session(adb)
            phase_timings["bulk_reopen_sec"] = round(_time.monotonic() - t_bulk, 2)
            from m3.research.auto_pipeline import (
                bulk_repair_stale_next_action_docs_first,
                bulk_reopen_false_research_completions,
                doc_capture_worker_count,
                reopen_fake_dual_pass_completions,
                run_free_resource_classify_batch,
                run_parallel_doc_capture_batch,
                run_parallel_free_research_batch,
                scrub_boolean_quantities,
                scrub_funnel_non_product_duals,
            )
            # Single-cohort gravity: release idle/parked members, admit into free
            # slots only — do not open a fresh 144 while the active set is full.
            try:
                from m3.research.funnel_cohort import sync_funnel_cohort

                cohort = sync_funnel_cohort(adb, commit=True)
                phase_timings["funnel_capacity"] = int(cohort.get("capacity") or 0)
                phase_timings["funnel_active"] = int(cohort.get("active") or 0)
                phase_timings["funnel_free"] = int(cohort.get("free_slots") or 0)
                phase_timings["funnel_admitted"] = int(cohort.get("admitted") or 0)
                phase_timings["funnel_released"] = int(cohort.get("released") or 0)
                phase_timings["funnel_reopened"] = int(cohort.get("reopened") or 0)
                print(
                    "funnel_cohort "
                    f"cap={phase_timings['funnel_capacity']} "
                    f"active={phase_timings['funnel_active']} "
                    f"free={phase_timings['funnel_free']} "
                    f"admitted={phase_timings['funnel_admitted']} "
                    f"released={phase_timings['funnel_released']} "
                    f"reopened={phase_timings['funnel_reopened']}",
                    flush=True,
                )
            except Exception as _fc_exc:  # noqa: BLE001
                phase_timings["funnel_cohort_error"] = f"{type(_fc_exc).__name__}"[:60]
            # Efficiency: clear fake dual completes + bool qty before OpenAI lane.
            try:
                fake_dual = reopen_fake_dual_pass_completions(adb, limit=400, commit=True)
                phase_timings["fake_dual_reopened"] = int(fake_dual.get("reopened") or 0)
            except Exception as _fd_exc:  # noqa: BLE001
                phase_timings["fake_dual_error"] = f"{type(_fd_exc).__name__}"[:60]
            try:
                bool_qty = scrub_boolean_quantities(adb, limit=200, commit=True)
                phase_timings["bool_qty_cleared"] = int(bool_qty.get("cleared") or 0)
            except Exception as _bq_exc:  # noqa: BLE001
                phase_timings["bool_qty_error"] = f"{type(_bq_exc).__name__}"[:60]
            try:
                non_prod = scrub_funnel_non_product_duals(adb, limit=200, commit=True)
                phase_timings["funnel_non_product_released"] = int(
                    non_prod.get("released") or 0
                )
            except Exception as _np_exc:  # noqa: BLE001
                phase_timings["funnel_non_product_error"] = f"{type(_np_exc).__name__}"[:60]
            # Daily OpenAI reset: clear sticky dual-pass pauses so $10k+ product
            # packages with local PDFs can finish instead of sitting queued forever.
            try:
                from m3.research.auto_pipeline import resume_openai_budget_paused_dual_pass

                oai_resume = resume_openai_budget_paused_dual_pass(
                    adb, limit=40, min_remaining_usd=0.05, commit=True
                )
                phase_timings["openai_budget_resumed"] = int(oai_resume.get("resumed") or 0)
                phase_timings["openai_budget_remaining_usd"] = oai_resume.get("remaining_usd")
            except Exception as _or_exc:  # noqa: BLE001
                phase_timings["openai_budget_resume_error"] = f"{type(_or_exc).__name__}"[:60]

            # Keep reopen/repair short so the download + commercial windows are not eaten.
            t_repair = _time.monotonic()
            try:
                stale_repair = bulk_repair_stale_next_action_docs_first(adb, limit=500)
                phase_timings["stale_next_repaired"] = int(stale_repair.get("repaired") or 0)
            except Exception as _sr_exc:  # noqa: BLE001
                phase_timings["stale_next_error"] = f"{type(_sr_exc).__name__}"[:60]
                adb = _revive_drain_session(adb)
            phase_timings["stale_next_repair_sec"] = round(_time.monotonic() - t_repair, 2)
            try:
                false_reopen = bulk_reopen_false_research_completions(adb, limit=300)
                phase_timings["false_research_reopened"] = int(false_reopen.get("reopened") or 0)
                phase_timings["competitive_reclassified"] = int(
                    false_reopen.get("competitive_reclassified") or 0
                )
            except Exception as _fr_exc:  # noqa: BLE001
                phase_timings["false_research_error"] = f"{type(_fr_exc).__name__}"[:60]
                adb = _revive_drain_session(adb)
            # Never hold this session idle-in-transaction across the long parallel
            # phase: Postgres kills it at 90s and the next use aborted the cycle.
            adb = _revive_drain_session(adb)
            try:
                adb.commit()
            except Exception:
                adb = _revive_drain_session(adb)
            base_focus = int(focus_limit) if focus_limit is not None else 80
            openai_focus = max(24, base_focus)

            def _openai_lane_worker() -> dict[str, Any]:
                """Own DB session — OpenAI dual-pass while docs/portal also run."""
                from m3.research.drain_watchdog import (
                    bind_drain_generation,
                    current_generation,
                )

                odb = _SL()
                t0 = _time.monotonic()
                bind_drain_generation(current_generation())
                try:
                    print(
                        f"auto_pipeline_drain openai_lane start focus={openai_focus} "
                        f"remain={max(0.0, stop_at - _time.monotonic()):.0f}s",
                        flush=True,
                    )
                    _watchdog_beat("openai_lane", f"focus={openai_focus}")
                    # Multiple short passes so newly-doc'd rows can enter dual_pass
                    # mid-cycle while downloads continue on the other lanes.
                    # Prefer ~3 min slices so a 34-page dual (~60s) can finish;
                    # 90s was timing out mid-package with $0 spend.
                    passes: list[dict[str, Any]] = []
                    while _time.monotonic() < stop_at - 3:
                        rem = stop_at - _time.monotonic()
                        if rem < 8:
                            break
                        passes.append(
                            run_auto_pipeline_pass(
                                odb,
                                limit=max(limit, 80),
                                max_steps_per_opp=3,
                                allow_openai=True,
                                focus_limit=openai_focus,
                                worth_path_only=False,
                                stop_at_monotonic=min(
                                    stop_at, _time.monotonic() + min(180.0, rem)
                                ),
                            )
                        )
                        try:
                            odb.expire_all()
                        except Exception:
                            pass
                    advanced = sum(int(p.get("advanced_steps") or 0) for p in passes)
                    print(
                        f"auto_pipeline_drain openai_lane done passes={len(passes)} "
                        f"advanced={advanced}",
                        flush=True,
                    )
                    return {
                        "ok": True,
                        "allow_openai": True,
                        "passes": len(passes),
                        "advanced_steps": advanced,
                        "elapsed_sec": round(_time.monotonic() - t0, 2),
                        "round_results": passes,
                        "timed_out": any(bool(p.get("timed_out")) for p in passes),
                    }
                except Exception as oai_exc:  # noqa: BLE001
                    return {
                        "ok": False,
                        "allow_openai": True,
                        "advanced_steps": 0,
                        "error": f"{type(oai_exc).__name__}:{oai_exc}"[:200],
                        "elapsed_sec": round(_time.monotonic() - t0, 2),
                    }
                finally:
                    try:
                        bind_drain_generation(None)
                    except Exception:
                        pass
                    odb.close()

            # Three lanes at once: SAM files + portal links + OpenAI dual-pass.
            # Doc admit width = funnel capacity (≈144), not workers×8 churn.
            doc_workers_n = int(doc_capture_worker_count())
            try:
                from m3.research.funnel_cohort import funnel_capacity as _funnel_cap

                doc_limit = int(_funnel_cap())
            except Exception:
                doc_limit = max(120, doc_workers_n * 6)
            portal_limit = max(40, min(doc_limit, doc_workers_n * 4))
            doc_workers = None  # env M3_DOC_CAPTURE_WORKERS
            portal_workers = max(16, min(48, doc_workers_n // 2 or 16))
            try:
                from m3.research.sam_download_policy import (
                    validation_blocks_unrestricted_queue,
                    validation_snapshot,
                )

                if validation_blocks_unrestricted_queue():
                    doc_limit = 6
                    doc_workers = 2
                    portal_limit = 20
                    portal_workers = 8
                    print(
                        "sam_pdf_validation_hold "
                        f"{validation_snapshot()} limiting docs "
                        f"limit={doc_limit} workers={doc_workers}",
                        flush=True,
                    )
            except Exception:
                pass

            # Free classify never-tried → link_only vs has_pending_files (no PDF).
            if _time.monotonic() < free_stop_at - 5:
                _watchdog_beat("free_classify")
                t_cls = _time.monotonic()
                try:
                    classify = run_free_resource_classify_batch(
                        limit=max(60, min(120, portal_limit)),
                        max_workers=max(8, min(16, portal_workers)),
                        stop_at_monotonic=free_stop_at,
                    )
                    phase_timings["free_classify_sec"] = round(
                        _time.monotonic() - t_cls, 2
                    )
                    phase_timings["free_classify_files"] = int(classify.get("files") or 0)
                    phase_timings["free_classify_links"] = int(classify.get("links") or 0)
                    phase_timings["free_classify_fail"] = int(classify.get("fail") or 0)
                except Exception as _cls_exc:  # noqa: BLE001
                    phase_timings["free_classify_error"] = (
                        f"{type(_cls_exc).__name__}:{_cls_exc}"[:120]
                    )

            # NEW PDF only when spend allowed; portal/links always move.
            pdf_lane_ok = True
            try:
                from m3.research import sam_budget as _sb_pdf

                if (not _sb_pdf.pdf_soft_cap_ignored()) and _sb_pdf.remaining_today(
                    _sb_pdf.KIND_PDF, ceiling=_sb_pdf.pdf_daily_budget()
                ) <= 0:
                    pdf_lane_ok = False
            except Exception:
                pdf_lane_ok = True
            phase_timings["sam_files_lane"] = "run" if pdf_lane_ok else "parked_pdf_budget"

            _watchdog_beat("parallel_docs_and_openai")
            t_docs = _time.monotonic()
            lane_n = 1  # portal always
            if pdf_lane_ok:
                lane_n += 1
            if allow_openai:
                lane_n += 1
            with ThreadPoolExecutor(max_workers=max(1, lane_n)) as _lane_pool:
                fut_sam = (
                    _lane_pool.submit(
                        run_parallel_doc_capture_batch,
                        limit=doc_limit,
                        max_workers=doc_workers,
                        max_steps_per_opp=2,
                        stop_at_monotonic=free_stop_at,
                        lane="sam_files",
                    )
                    if pdf_lane_ok
                    else None
                )
                fut_portal = _lane_pool.submit(
                    run_parallel_doc_capture_batch,
                    limit=portal_limit,
                    max_workers=portal_workers,
                    max_steps_per_opp=2,
                    stop_at_monotonic=free_stop_at,
                    lane="portal_links",
                )
                fut_openai = (
                    _lane_pool.submit(_openai_lane_worker) if allow_openai else None
                )
                def _lane_result(fut, lane_name: str) -> dict[str, Any]:
                    try:
                        return fut.result()
                    except Exception as _lane_exc:  # noqa: BLE001
                        phase_timings[f"{lane_name}_error"] = (
                            f"{type(_lane_exc).__name__}:{_lane_exc}"[:120]
                        )
                        return {"ok": False, "lane": lane_name, "advanced_steps": 0}

                parallel_docs = (
                    _lane_result(fut_sam, "sam_files")
                    if fut_sam is not None
                    else {
                        "ok": True,
                        "lane": "sam_files",
                        "skipped": "pdf_budget",
                        "candidates": 0,
                        "advanced_steps": 0,
                        "files_downloaded": 0,
                    }
                )
                parallel_portal = _lane_result(fut_portal, "portal_links")
                # Docs finished — keep free commercial going while OpenAI may still run.
                if _time.monotonic() < free_stop_at - 5:
                    _watchdog_beat("parallel_free")
                    t_free_p = _time.monotonic()
                    free_limit = max(80, int(doc_capture_worker_count()) * 4)
                    try:
                        parallel_free = run_parallel_free_research_batch(
                            limit=free_limit,
                            max_workers=None,
                            max_steps_per_opp=4,
                            stop_at_monotonic=free_stop_at,
                        )
                    except Exception as _pf_exc:  # noqa: BLE001
                        phase_timings["parallel_free_error"] = (
                            f"{type(_pf_exc).__name__}:{_pf_exc}"[:120]
                        )
                        parallel_free = {"ok": False, "advanced_steps": 0}
                    phase_timings["parallel_free_sec"] = round(
                        _time.monotonic() - t_free_p, 2
                    )
                    phase_timings["parallel_free_advanced"] = int(
                        parallel_free.get("advanced_steps") or 0
                    )
                    _watchdog_beat(
                        "parallel_free_done",
                        f"adv={phase_timings['parallel_free_advanced']}",
                    )
                    adb = _revive_drain_session(adb)
                # Already-paid NextBid → funnel (zero metered) — never waits on API cap.
                if _time.monotonic() < free_stop_at - 3:
                    try:
                        from m3.research.nextbid_offline_promote import (
                            promote_paid_nextbid_into_free_funnel,
                        )

                        _watchdog_beat("paid_store_promote")
                        t_pay = _time.monotonic()
                        paid_promo = promote_paid_nextbid_into_free_funnel(
                            adb,
                            package_limit=80,
                            paid_detail_limit=40,
                            dry_run=False,
                        )
                        phase_timings["paid_store_promote_sec"] = round(
                            _time.monotonic() - t_pay, 2
                        )
                        _pkg = paid_promo.get("packages") or {}
                        _det = paid_promo.get("paid_details") or {}
                        phase_timings["paid_store_promoted"] = int(
                            _pkg.get("promoted") or _pkg.get("created") or 0
                        ) + int(_det.get("created") or 0) + int(
                            _det.get("enqueued") or 0
                        )
                        adb = _revive_drain_session(adb)
                    except Exception as _pay_exc:  # noqa: BLE001
                        phase_timings["paid_store_error"] = (
                            f"{type(_pay_exc).__name__}:{_pay_exc}"[:120]
                        )
                        adb = _revive_drain_session(adb)
                # Worth path + free general on main session (no OpenAI — lane owns AI).
                if _time.monotonic() < free_stop_at - 5:
                    adb = _revive_drain_session(adb)
                    _watchdog_beat("worth_path")
                    t_worth = _time.monotonic()
                    try:
                        round_results.append(
                            run_auto_pipeline_pass(
                                adb,
                                limit=max(limit, 300),
                                max_steps_per_opp=min(8, max(4, int(max_steps_per_opp))),
                                allow_openai=False,
                                focus_limit=max(200, base_focus * 4),
                                worth_path_only=True,
                                stop_at_monotonic=free_stop_at,
                            )
                        )
                    except Exception as _worth_exc:  # noqa: BLE001
                        phase_timings["worth_path_error"] = (
                            f"{type(_worth_exc).__name__}:{_worth_exc}"[:120]
                        )
                        adb = _revive_drain_session(adb)
                    else:
                        phase_timings["worth_path_sec"] = round(
                            _time.monotonic() - t_worth, 2
                        )
                        _watchdog_beat(
                            "worth_path_done",
                            f"adv={(round_results[-1] or {}).get('advanced_steps')}",
                        )
                free_left = free_stop_at - _time.monotonic()
                if free_left >= min_free_general_sec:
                    adb = _revive_drain_session(adb)
                    t_free = _time.monotonic()
                    try:
                        round_results.append(
                            run_auto_pipeline_pass(
                                adb,
                                limit=max(limit, 250),
                                max_steps_per_opp=min(6, max(3, int(max_steps_per_opp))),
                                allow_openai=False,
                                focus_limit=max(150, base_focus * 3),
                                worth_path_only=False,
                                stop_at_monotonic=free_stop_at,
                            )
                        )
                        phase_timings["free_general_sec"] = round(
                            _time.monotonic() - t_free, 2
                        )
                    except Exception as _free_exc:  # noqa: BLE001
                        phase_timings["free_general_error"] = (
                            f"{type(_free_exc).__name__}:{_free_exc}"[:120]
                        )
                        adb = _revive_drain_session(adb)

                if fut_openai is not None:
                    openai_lane = _lane_result(fut_openai, "openai")
                    for p in openai_lane.get("round_results") or []:
                        if isinstance(p, dict):
                            round_results.append(p)
                    if openai_lane.get("error"):
                        phase_timings["openai_error"] = str(openai_lane.get("error"))[:80]
                    phase_timings["openai_sec"] = float(openai_lane.get("elapsed_sec") or 0)
                    phase_timings["openai_lane_advanced"] = int(
                        openai_lane.get("advanced_steps") or 0
                    )
                    phase_timings["openai_lane_passes"] = int(openai_lane.get("passes") or 0)

            phase_timings["parallel_docs_sec"] = round(_time.monotonic() - t_docs, 2)
            phase_timings["parallel_docs_files"] = int(
                parallel_docs.get("files_downloaded") or 0
            )
            phase_timings["parallel_docs_portal_or_empty"] = int(
                (parallel_docs.get("portal_or_empty_terminals") or 0)
                + (parallel_portal.get("portal_or_empty_terminals") or 0)
                + (parallel_portal.get("advanced_steps") or 0)
            )
            phase_timings["parallel_portal_advanced"] = int(
                parallel_portal.get("advanced_steps") or 0
            )
            _watchdog_beat(
                "parallel_docs_done",
                f"files={phase_timings['parallel_docs_files']} "
                f"portal_adv={phase_timings['parallel_portal_advanced']} "
                f"openai_adv={phase_timings.get('openai_lane_advanced')}",
            )
            adb = _revive_drain_session(adb)
        finally:
            try:
                adb.rollback()
            except Exception:
                pass
            try:
                adb.close()
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "bulk_reopen": bulk,
            "parallel_docs": parallel_docs,
            "parallel_free": parallel_free,
            "openai_lane": openai_lane,
            "phase_timings": phase_timings,
            "rounds": round_results,
        }
    openai_rounds = [r for r in round_results if r.get("allow_openai")]
    return {
        "ok": True,
        "rounds": len(round_results),
        "bulk_reopen": bulk,
        "parallel_docs": {
            "candidates": parallel_docs.get("candidates"),
            "advanced_steps": parallel_docs.get("advanced_steps"),
            "files_downloaded": parallel_docs.get("files_downloaded"),
            "portal_or_empty_terminals": parallel_docs.get("portal_or_empty_terminals"),
            "elapsed_sec": parallel_docs.get("elapsed_sec"),
        },
        "parallel_portal": {
            "candidates": parallel_portal.get("candidates"),
            "advanced_steps": parallel_portal.get("advanced_steps"),
            "elapsed_sec": parallel_portal.get("elapsed_sec"),
        },
        "parallel_free": {
            "candidates": parallel_free.get("candidates"),
            "advanced_steps": parallel_free.get("advanced_steps"),
            "elapsed_sec": parallel_free.get("elapsed_sec"),
        },
        "openai_lane": {
            "ok": openai_lane.get("ok"),
            "passes": openai_lane.get("passes"),
            "advanced_steps": openai_lane.get("advanced_steps"),
            "elapsed_sec": openai_lane.get("elapsed_sec"),
            "error": openai_lane.get("error"),
        },
        "phase_timings": phase_timings,
        "wall_clock_sec": _AUTO_PIPE_WALL_CLOCK_SEC,
        "openai_reserve_sec": openai_reserve_sec,
        "openai_concurrent": True,
        "openai_round_ran": bool(openai_rounds) or bool(openai_lane.get("passes")),
        "advanced_steps_total": sum(int(r.get("advanced_steps") or 0) for r in round_results)
        + int(parallel_docs.get("advanced_steps") or 0)
        + int(parallel_portal.get("advanced_steps") or 0)
        + int(parallel_free.get("advanced_steps") or 0),
        # openai advanced already counted via round_results appends
        "any_timed_out": any(bool(r.get("timed_out")) for r in round_results)
        or bool(openai_lane.get("timed_out")),
        "round_results": [
            {
                "advanced_steps": r.get("advanced_steps"),
                "detail_count": r.get("detail_count"),
                "focused": r.get("focused"),
                "allow_openai": r.get("allow_openai"),
                "worth_path_only": r.get("worth_path_only"),
                "timed_out": r.get("timed_out"),
                "skipped": r.get("skipped"),
            }
            for r in round_results
        ],
    }


def auto_pipeline_scheduler_status() -> dict[str, Any]:
    base: dict[str, Any] = {
        "started": _auto_pipe_scheduler_started,
        "paused": _auto_pipe_stop_event.is_set(),
        "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
        "last_result": _auto_pipe_last_result,
        "config": {
            "enabled": free_scheduler_enabled() or sam_scheduler_enabled(),
            **schedule_summary(),
        },
    }
    path = _auto_pipe_status_path()
    if path.exists():
        try:
            file_st = json.loads(path.read_text(encoding="utf-8"))
            base.update(file_st)
            base["started"] = _auto_pipe_scheduler_started
            base["paused"] = _auto_pipe_stop_event.is_set()
        except Exception:
            pass
    return base


def run_auto_pipeline_drain(*, force: bool = False) -> dict[str, Any]:
    """Funnel drain: advance enqueued UI-ready opportunities between discovery slots.

    Runs every interval, 7 days by default (owner rule: deadlines don't pause).
    Mon–Fri only if M3_FUNNEL_DRAIN_ALL_DAYS=0 or acquisition weekdays-only mode.
    Daily budgets remain hard caps, so all-days draining never raises
    total spend — it only spends the same capped budget sooner.
    """
    global _auto_pipe_last_result
    from m3.research.schedule_policy import funnel_drain_all_days, is_acquisition_weekday

    now_local = local_now()
    if not force and not funnel_drain_all_days() and not is_acquisition_weekday(now_local):
        return {"ok": True, "skipped": "weekend", "at": datetime.now(timezone.utc).isoformat()}
    if not force and not (free_scheduler_enabled() or sam_scheduler_enabled()):
        return {"ok": True, "skipped": "schedulers_disabled"}

    # Prefer free steps always; OpenAI only when budget allows (gated inside advance_one).
    # Owner (2026-12-03): depth over dabbling — one contract should be able
    # to run its free steps end-to-end in a single visit (up to 12 steps)
    # until it hits a genuinely gated step, instead of 4 steps per cycle.
    started_at = datetime.now(timezone.utc).isoformat()
    # Heartbeat so /healthz shows the cycle is alive even if a long free pass
    # has not finished yet (otherwise "finished_at: null" looks like a stall).
    _auto_pipe_last_result = {
        "ok": None,
        "running": True,
        "forced": force,
        "started_at": started_at,
        "finished_at": None,
    }
    _auto_pipe_status_path().write_text(
        json.dumps(
            {
                "started": _auto_pipe_scheduler_started,
                "paused": _auto_pipe_stop_event.is_set(),
                "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
                "last_ok": None,
                "last_result": _auto_pipe_last_result,
                "at": started_at,
                "config": {
                    "enabled": free_scheduler_enabled() or sam_scheduler_enabled(),
                    **schedule_summary(),
                },
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"auto_pipeline_drain starting forced={force} at={started_at}", flush=True)
    # Daily OpenAI $1@17:00 Denver window; then enforce expiry → $0 / paid off.
    try:
        from m3.research.budget import (
            enforce_temporary_daily_budget_window,
            maybe_authorize_daily_openai_five_pm,
            spending_snapshot,
        )
        from m3.db import SessionLocal as _BudgetSession

        _bdb = _BudgetSession()
        try:
            oai_win = maybe_authorize_daily_openai_five_pm(_bdb)
            print(
                f"auto_pipeline_drain openai_window action={oai_win.get('action')}",
                flush=True,
            )
            enforce_temporary_daily_budget_window(_bdb)
        finally:
            _bdb.close()
    except Exception as exc:
        print(f"auto_pipeline_drain budget_window_enforce_error={type(exc).__name__}", flush=True)
    # Exclusive drain lock (data_root volume) so overlapping free/SAM post-acq
    # drains and the 90s daemon cannot double-advance the same rows.
    from m3.research.scheduler_locks import release_run_lock, try_acquire_run_lock

    # Heartbeat-based stale steal (~20s silence) — not the full 210s wall.
    # Productive long drains keep the lock via drain_watchdog.beat → touch_run_lock.
    from m3.research.drain_watchdog import (
        LOCK_STALE_SEC,
        beat as _watchdog_beat,
        check_and_recover,
        mark_idle as _watchdog_idle,
        start_drain_cycle,
        start_watchdog_thread,
    )

    start_watchdog_thread()
    # If a prior cycle is silent, recover before treating the lock as busy.
    recovered = check_and_recover()
    run_lock = try_acquire_run_lock("auto_pipeline", stale_seconds=float(LOCK_STALE_SEC))
    if not run_lock.get("acquired") and not force:
        # One more recovery attempt in case heartbeat went stale mid-check.
        recovered = check_and_recover()
        run_lock = try_acquire_run_lock("auto_pipeline", stale_seconds=float(LOCK_STALE_SEC))
    if not run_lock.get("acquired") and not force:
        print(
            f"auto_pipeline_drain skipped=drain_already_running lock={run_lock.get('path')} "
            f"recovered_stall={bool(recovered.get('stalled'))}",
            flush=True,
        )
        skipped = {
            "ok": True,
            "skipped": "drain_already_running",
            "advanced_steps_total": 0,
            "lock": run_lock,
            "watchdog": recovered,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "running": False,
        }
        _auto_pipe_last_result = skipped
        _auto_pipe_status_path().write_text(
            json.dumps(
                {
                    "started": _auto_pipe_scheduler_started,
                    "paused": _auto_pipe_stop_event.is_set(),
                    "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
                    "last_ok": True,
                    "last_result": skipped,
                    "at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        return skipped
    # New drain generation — abandoned workers from a prior stall cannot keep
    # spending SAM/OpenAI once they are bound to a superseded generation.
    drain_gen = start_drain_cycle()
    _watchdog_beat("drain_start", f"forced={force} generation={drain_gen}")
    try:
        allow_oai = True
        try:
            from m3.research.budget import spending_snapshot as _spend_snap
            from m3.db import SessionLocal as _SnapSession

            _sdb = _SnapSession()
            try:
                _snap = _spend_snap(_sdb)
                allow_oai = bool(_snap.get("paid_research_enabled")) and float(
                    _snap.get("today_remaining_usd") or 0
                ) >= 0.05
            finally:
                _sdb.close()
        except Exception:
            allow_oai = False
        result = _run_post_acquisition_auto_pipeline(
            rounds=3,
            limit=300,
            max_steps_per_opp=8,
            allow_openai=allow_oai,
            focus_limit=80,
        )
        if isinstance(result, dict):
            result["drain_generation"] = drain_gen
            result["allow_openai"] = allow_oai
    finally:
        _watchdog_idle()
        release_run_lock("auto_pipeline")
    print(
        f"auto_pipeline_drain ok={result.get('ok')} advanced={result.get('advanced_steps_total')} "
        f"rounds={result.get('rounds')} timed_out={result.get('any_timed_out')} "
        f"docs_files={(result.get('parallel_docs') or {}).get('files_downloaded')} "
        f"free_adv={(result.get('parallel_free') or {}).get('advanced_steps')} "
        f"err={result.get('error')} forced={force}",
        flush=True,
    )
    _auto_pipe_last_result = {
        **result,
        "running": False,
        "forced": force,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "lock_stale_replaced": bool(run_lock.get("stale_replaced")),
    }
    payload = {
        "started": _auto_pipe_scheduler_started,
        "paused": _auto_pipe_stop_event.is_set(),
        "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
        "last_ok": bool(result.get("ok")),
        "last_result": _auto_pipe_last_result,
        "at": datetime.now(timezone.utc).isoformat(),
        "config": {
            "enabled": free_scheduler_enabled() or sam_scheduler_enabled(),
            **schedule_summary(),
        },
    }
    _auto_pipe_status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return {"ok": True, **_auto_pipe_last_result}


def start_auto_pipeline_scheduler() -> bool:
    """Start weekday funnel-drain daemon so new keeps reach Manual next steps / Worth reviewing."""
    global _auto_pipe_scheduler_started
    with _auto_pipe_scheduler_lock:
        if _auto_pipe_scheduler_started:
            return False
        if not (free_scheduler_enabled() or sam_scheduler_enabled()):
            _auto_pipe_status_path().write_text(
                json.dumps(
                    {
                        "started": False,
                        "paused": True,
                        "reason": "schedulers_disabled",
                        "at": datetime.now(timezone.utc).isoformat(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            return False
        _auto_pipe_stop_event.clear()
        # Deploy/crash can leave sched_runlock_auto_pipeline.json held forever
        # until stale. Clear it on daemon start so Saturday throughput resumes.
        try:
            from m3.research.scheduler_locks import release_run_lock

            release_run_lock("auto_pipeline")
            print("auto_pipeline_scheduler cleared orphan run-lock on start", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(
                f"auto_pipeline_scheduler lock_clear_error={type(exc).__name__}",
                flush=True,
            )

        def _loop() -> None:
            time.sleep(45)
            while not _auto_pipe_stop_event.is_set():
                try:
                    run_auto_pipeline_drain(force=False)
                except Exception as exc:  # noqa: BLE001
                    _auto_pipe_status_path().write_text(
                        json.dumps(
                            {
                                "started": True,
                                "paused": _auto_pipe_stop_event.is_set(),
                                "last_error": f"{type(exc).__name__}:{exc}"[:240],
                                "at": datetime.now(timezone.utc).isoformat(),
                                "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                # When a cycle timed out with backlog remaining, cut idle sleep
                # so productive time is not dominated by the fixed 90s pause.
                idle_sec = _AUTO_PIPE_INTERVAL_SEC
                try:
                    last = _auto_pipe_last_result or {}
                    if last.get("any_timed_out") or int(last.get("advanced_steps_total") or 0) > 0:
                        idle_sec = min(idle_sec, 45)
                except Exception:
                    idle_sec = _AUTO_PIPE_INTERVAL_SEC
                for _ in range(int(idle_sec)):
                    if _auto_pipe_stop_event.is_set():
                        break
                    time.sleep(1)

        try:
            from m3.research.drain_watchdog import start_watchdog_thread

            start_watchdog_thread()
        except Exception as exc:  # noqa: BLE001
            print(f"auto_pipeline_scheduler watchdog_start_error={type(exc).__name__}", flush=True)
        th = threading.Thread(target=_loop, name="auto-pipeline-drain", daemon=True)
        th.start()
        _auto_pipe_scheduler_started = True
        _auto_pipe_status_path().write_text(
            json.dumps(
                {
                    "started": True,
                    "paused": False,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "interval_sec": _AUTO_PIPE_INTERVAL_SEC,
                    "mode": "weekday_funnel_drain",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return True


def start_free_source_daily_scheduler() -> bool:
    """Start free-portal daemon for 08:00 + 15:00 local slots (independent of NextBid lock)."""
    global _free_scheduler_started
    with _free_scheduler_lock:
        if _free_scheduler_started:
            return False
        if not free_scheduler_enabled():
            pause_free_source_scheduler(reason="FREE_SCHEDULER_disabled")
            return False
        _free_stop_event.clear()
        day = local_now().date().isoformat()
        _hydrate_free_ran_slots(day)

        def _loop() -> None:
            time.sleep(20)
            while not _free_stop_event.is_set():
                try:
                    run_scheduled_free_sources_daily(force=False)
                except Exception as exc:  # noqa: BLE001
                    _free_status_path().write_text(
                        json.dumps(
                            {
                                "started": True,
                                "paused": _free_stop_event.is_set(),
                                "last_error": f"{type(exc).__name__}:{exc}"[:240],
                                "at": datetime.now(timezone.utc).isoformat(),
                                "config": {
                                    "enabled": free_scheduler_enabled(),
                                    **schedule_summary(),
                                },
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                for _ in range(60):
                    if _free_stop_event.is_set():
                        break
                    time.sleep(1)

        th = threading.Thread(target=_loop, name="free-source-slot-scheduler", daemon=True)
        th.start()
        _free_scheduler_started = True
        _free_status_path().write_text(
            json.dumps(
                {
                    "started": True,
                    "paused": False,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "config": {"enabled": free_scheduler_enabled(), **schedule_summary()},
                    "mode": "free_twice_daily_slots",
                    "ran_slots_today": sorted(_free_ran_slots),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return True


def start_sam_daily_scheduler() -> bool:
    """Start SAM.gov daemon for 05:00 / 12:00 / 17:00 local slots."""
    global _sam_scheduler_started
    with _sam_scheduler_lock:
        if _sam_scheduler_started:
            return False
        if not sam_scheduler_enabled():
            pause_sam_scheduler(reason="SAM_SCHEDULER_disabled")
            return False
        _sam_stop_event.clear()
        day = local_now().date().isoformat()
        _hydrate_sam_ran_slots(day)

        def _loop() -> None:
            time.sleep(25)
            while not _sam_stop_event.is_set():
                try:
                    run_scheduled_sam_discovery(force=False)
                except Exception as exc:  # noqa: BLE001
                    _sam_status_path().write_text(
                        json.dumps(
                            {
                                "started": True,
                                "paused": _sam_stop_event.is_set(),
                                "last_error": f"{type(exc).__name__}:{exc}"[:240],
                                "at": datetime.now(timezone.utc).isoformat(),
                                "config": {
                                    "enabled": sam_scheduler_enabled(),
                                    **schedule_summary(),
                                },
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                for _ in range(60):
                    if _sam_stop_event.is_set():
                        break
                    time.sleep(1)

        th = threading.Thread(target=_loop, name="sam-slot-scheduler", daemon=True)
        th.start()
        _sam_scheduler_started = True
        _sam_status_path().write_text(
            json.dumps(
                {
                    "started": True,
                    "paused": False,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "config": {"enabled": sam_scheduler_enabled(), **schedule_summary()},
                    "mode": "sam_thrice_daily_slots",
                    "ran_slots_today": sorted(_sam_ran_slots),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return True


# --- Hourly production quality audit (free catch+fix; no metered spend) ---
_quality_audit_lock = threading.Lock()
_quality_audit_started = False
_quality_audit_stop_event = threading.Event()
_QUALITY_AUDIT_INTERVAL_SEC = 3600


def production_quality_audit_scheduler_status() -> dict[str, Any]:
    from m3.research.production_quality_audit import audit_status

    base = {
        "started": _quality_audit_started,
        "paused": _quality_audit_stop_event.is_set(),
        "interval_sec": _QUALITY_AUDIT_INTERVAL_SEC,
    }
    stored = audit_status()
    base["last_ok"] = stored.get("last_ok")
    base["last_result"] = stored.get("last_result")
    base["at"] = stored.get("at")
    return base


def run_production_quality_audit_pass(*, force: bool = False) -> dict[str, Any]:
    """Hourly free repair: re-extract .bin OOXML, scrub stale missing-field reasons."""
    if not force and not (free_scheduler_enabled() or sam_scheduler_enabled()):
        return {"ok": True, "skipped": "schedulers_disabled"}
    from m3.research.production_quality_audit import run_production_quality_audit
    from m3.research.scheduler_locks import release_run_lock, try_acquire_run_lock

    lock = try_acquire_run_lock("production_quality_audit", stale_seconds=45 * 60)
    if not lock.get("acquired") and not force:
        return {"ok": True, "skipped": "audit_already_running", "lock": lock}
    try:
        result = run_production_quality_audit(max_packages=50, max_opps=100)
        print(
            "production_quality_audit "
            f"ok={result.get('ok')} fixed={result.get('fixed_anything')} "
            f"docs={((result.get('extract_repair') or {}).get('docs_recovered'))} "
            f"fields={((result.get('field_scrub') or {}).get('opps_repaired'))}",
            flush=True,
        )
        return result
    finally:
        release_run_lock("production_quality_audit")


def start_production_quality_audit_scheduler() -> bool:
    """Start hourly catch-and-fix daemon (unsupported extracts + stale field UI)."""
    global _quality_audit_started
    with _quality_audit_lock:
        if _quality_audit_started:
            return False
        if not (free_scheduler_enabled() or sam_scheduler_enabled()):
            return False
        _quality_audit_stop_event.clear()

        def _loop() -> None:
            # First pass shortly after boot so deploy residuals get cleaned.
            time.sleep(120)
            while not _quality_audit_stop_event.is_set():
                try:
                    run_production_quality_audit_pass(force=False)
                except Exception as exc:  # noqa: BLE001
                    from m3.research.production_quality_audit import write_audit_status

                    write_audit_status(
                        {
                            "at": datetime.now(timezone.utc).isoformat(),
                            "last_ok": False,
                            "last_error": f"{type(exc).__name__}:{exc}"[:240],
                        }
                    )
                for _ in range(_QUALITY_AUDIT_INTERVAL_SEC):
                    if _quality_audit_stop_event.is_set():
                        break
                    time.sleep(1)

        th = threading.Thread(target=_loop, name="production-quality-audit", daemon=True)
        th.start()
        _quality_audit_started = True
        from m3.research.production_quality_audit import write_audit_status

        write_audit_status(
            {
                "started": True,
                "paused": False,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "interval_sec": _QUALITY_AUDIT_INTERVAL_SEC,
                "mode": "hourly_catch_and_fix",
            }
        )
        print("production_quality_audit_scheduler started interval_sec=3600", flush=True)
        return True
