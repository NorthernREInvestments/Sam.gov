"""In-app supervised parallel lanes (classify / funnel / NextBid / FedSift / PDF).

Why this exists
---------------
A detached ``/data/ops_overnight`` subprocess started via SSH died ~40 minutes
in with no ``OVERNIGHT_STOP`` / FATAL (external SIGKILL — Railway recycle or
memory reclaim). Orphans outside uvicorn do not come back.

This module runs **inside the app process**, started from ``app.py`` boot:
- one supervisor thread
- lane workers; any dead lane is restarted
- durable heartbeat under ``/data/ops_overnight/status.json``
- PDF burns when ledger remaining > 0 (or soft-cap ignore after midnight burn)

Owner cadence: free classify + portal always; funnel drain always; NextBid
metered until daily cap then offline promote; FedSift read-only discovery;
PDF when credits available.
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

DENVER = ZoneInfo("America/Denver")
LOG_DIR = Path(os.getenv("M3_OPS_OVERNIGHT_DIR") or "/data/ops_overnight")
LOG = LOG_DIR / "parallel_lanes.log"
STATUS = LOG_DIR / "status.json"
HEARTBEAT_STALE_SEC = 180.0

_lock = threading.Lock()
_started = False
_stop = threading.Event()
_supervisor: threading.Thread | None = None


def _ensure_dir() -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def _log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(f"parallel_lanes {msg}", flush=True)
    try:
        _ensure_dir()
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _write_status(payload: dict[str, Any]) -> None:
    _ensure_dir()
    payload = {**payload, "updated_at": datetime.now(timezone.utc).isoformat()}
    try:
        STATUS.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass


def parallel_lanes_enabled() -> bool:
    # Option B isolation: legacy parallel lanes must NEVER compete with the canonical
    # Batch Pipeline Orchestrator when it is active!
    try:
        from m3.research.batch_comprehensive import batch_orchestrator_enabled

        if batch_orchestrator_enabled():
            return False
    except Exception:
        pass
    # Durable pause on volume — survives SSH stop that only hits a one-off process.
    try:
        if (LOG_DIR / "PAUSE").exists():
            return False
    except Exception:
        pass
    raw = (os.getenv("M3_PARALLEL_LANES_ENABLED") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _apply_pdf_soft_cap(on: bool) -> None:
    os.environ["SAM_PDF_IGNORE_SOFT_CAP"] = "1" if on else "0"


def _pdf_credits_available() -> bool:
    """Unkeyed attachment operational credits — not GSA keyed API quota."""
    from m3.research import sam_budget as sb
    from m3.research import sam_http_telemetry as telem

    # Honor real unkeyed 429 backoff before claiming credits available.
    if telem.backoff_remaining_seconds(telem.TRAFFIC_UNKEYED) > 0:
        return False
    ceil = sb.unkeyed_attachment_daily_budget()
    return bool(sb.can_spend(sb.KIND_PDF, 1, ceiling=ceil))


def _until_utc() -> datetime | None:
    """Optional end time; None = run indefinitely (app lifetime)."""
    raw = (os.getenv("M3_PARALLEL_LANES_UNTIL_UTC") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def _lane_wrapper(name: str, stop: threading.Event, fn: Callable[[], None]) -> None:
    while not stop.is_set():
        try:
            _log(f"lane_start name={name}")
            fn()
            if stop.is_set():
                break
            _log(f"lane_returned name={name} — restarting in 5s")
        except Exception:
            _log(f"lane_crash name={name} {traceback.format_exc()[:1500]}")
        time.sleep(5)


def _classify_loop(stop: threading.Event) -> None:
    from m3.research.auto_pipeline import (
        accounting_doc_capture_snapshot,
        retag_classified_limbo_batch,
        run_free_resource_classify_batch,
        run_parallel_doc_capture_batch,
    )
    from m3.research.disposition import run_title_wheelhouse_screen_batch

    n = 0
    while not stop.is_set():
        n += 1
        try:
            # Title/sheet wheelhouse screen first — no attachments required.
            ts = run_title_wheelhouse_screen_batch(limit=300)
            if n == 1 or n % 5 == 0 or int(ts.get("archived") or 0) > 0:
                _log(
                    f"title_screen#{n} screened={ts.get('screened')} "
                    f"archived={ts.get('archived')} retained={ts.get('retained')} "
                    f"pending={ts.get('pending')} held={ts.get('held')} "
                    f"ok={ts.get('ok')}"
                )
            # Stamp attachment counts / descriptions from the on-volume CSV so
            # zero-file seats clear without SAM API (sol-style Notice ID fix).
            if n == 1 or n % 4 == 0:
                from m3.research.sam_sheet import backfill_sheet_fields_from_inbox

                bf = backfill_sheet_fields_from_inbox(limit=500)
                if int(bf.get("updated") or 0) or n == 1:
                    _log(
                        f"sheet_backfill#{n} updated={bf.get('updated')} "
                        f"empty={bf.get('stamped_empty')} file={bf.get('file')} "
                        f"ok={bf.get('ok')}"
                    )
            # Free public SAM daily extract → sol#→hex map (0 search credits).
            # Run early and periodically so PDF work is not blocked on the 100 search pool.
            if n == 1 or n % 60 == 0:
                from m3.research.notice_resolve import run_public_extract_hex_resolve_batch

                hx = run_public_extract_hex_resolve_batch(limit=2500)
                _log(
                    f"hex_public#{n} needed={hx.get('needed')} matched={hx.get('matched')} "
                    f"stamped={hx.get('stamped')} scanned={hx.get('rows_scanned')} "
                    f"api={hx.get('api_credits')} ok={hx.get('ok')} err={hx.get('error')}"
                )
            # Every cycle: locally re-tag classified limbo so nothing sits unaccounted.
            if n == 1 or n % 3 == 0:
                rt = retag_classified_limbo_batch(limit=800)
                _log(
                    f"retag#{n} empty={rt.get('empty')} files={rt.get('files')} "
                    f"links={rt.get('links')} cand={rt.get('candidates')}"
                )
            # Keep worker depth modest — 20+ concurrent sessions held open across
            # SAM HTTP starved the web pool and hung login (2026-12-08).
            # When unkeyed attachment operational cap is hit, lean into free portal HTML.
            pdf_parked = False
            try:
                from m3.research import sam_budget as _sb

                pdf_parked = bool(_sb.unkeyed_operational_cap_reached())
            except Exception:
                pdf_parked = False
            c = run_free_resource_classify_batch(
                limit=200 if pdf_parked else 140,
                max_workers=14 if pdf_parked else 12,
            )
            p = run_parallel_doc_capture_batch(
                limit=140 if pdf_parked else 80,
                max_workers=16 if pdf_parked else 12,
                max_steps_per_opp=2,
                lane="portal_links",
            )
            if n % 5 == 0:
                snap = accounting_doc_capture_snapshot()
                _log(
                    f"classify#{n} files={c.get('files')} links={c.get('links')} "
                    f"empty={c.get('empty')} fail={c.get('fail')} "
                    f"portal_adv={p.get('advanced_steps')} "
                    f"never={snap.get('never_classified')} limbo={snap.get('classified_limbo')} "
                    f"rc_files={snap.get('resource_files')} rc_links={snap.get('resource_links')} "
                    f"rc_empty={snap.get('resource_empty')}"
                )
            else:
                _log(
                    f"classify#{n} files={c.get('files')} links={c.get('links')} "
                    f"empty={c.get('empty')} portal_adv={p.get('advanced_steps')}"
                )
        except Exception as exc:
            _log(f"classify_err {type(exc).__name__}:{exc}"[:240])
            time.sleep(8)
        time.sleep(0.3)


def _repair_loop(stop: threading.Event) -> None:
    """Self-heal what used to need an operator SSH session: blob paths and Worth stamps."""
    from m3.research.auto_pipeline import (
        apply_worth_for_ready_batch,
        heal_package_blob_paths_batch,
    )

    n = 0
    while not stop.is_set():
        n += 1
        try:
            h = heal_package_blob_paths_batch(limit=400)
            w = apply_worth_for_ready_batch(limit=150)
            _log(
                f"repair#{n} blobs_scanned={h.get('scanned')} healed={h.get('healed')} "
                f"restored={h.get('restored_missing')} worth_cand={w.get('candidates')} "
                f"worth_promoted={w.get('promoted')} err={h.get('error') or w.get('error')}"
            )
        except Exception as exc:
            _log(f"repair_err {type(exc).__name__}:{exc}"[:240])
        stop.wait(180)


def _openai_proc_loop(stop: threading.Event) -> None:
    """Run OpenAI work (dual, profiles, web price) in a child process.

    A slow parse or SDK call in a thread holds the GIL for every lane; in its
    own process it cannot starve PDF/funnel/web. Budget caps are DB-enforced.
    """
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    while not stop.is_set():
        proc = subprocess.Popen(
            [sys.executable, "-m", "m3.research.parallel_lanes", "openai"],
            cwd=str(root),
        )
        _log(f"openai_proc_start pid={proc.pid}")
        while not stop.is_set() and proc.poll() is None:
            stop.wait(10)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()
            return
        _log(f"openai_proc_exit code={proc.returncode} — restarting in 15s")
        stop.wait(15)


def openai_process_main() -> None:
    from m3.db import SessionLocal
    from m3.research.auto_pipeline import (
        run_auto_pipeline_pass,
        run_historical_validation_batch,
        run_package_extraction_batch,
        run_web_list_price_batch,
    )
    from m3.research.budget import spending_snapshot

    parent = os.getppid()
    last_web = 0.0
    n = 0
    _log(f"openai_proc_main pid={os.getpid()} parent={parent}")
    while os.getppid() == parent and parallel_lanes_enabled():
        n += 1
        advanced = 0
        allowed = False
        # Separated document extraction stage (own timeout, persistent content-hash
        # cache) — warms extracted pages BEFORE paid OpenAI analysis and avoids
        # overlapping free-lane sweeps against the main funnel process.
        ext_adv = 0
        try:
            r_ext = run_package_extraction_batch(
                limit=8,
                max_workers=3,
                stop_at_monotonic=time.monotonic() + 90.0,
            )
            ext_adv = int(r_ext.get("extracted") or 0)
            if ext_adv or int(r_ext.get("candidates") or 0) > 0:
                _log(
                    f"doc_extract#{n} cand={r_ext.get('candidates')} "
                    f"extracted={ext_adv} clean={r_ext.get('clean')} "
                    f"skipped={r_ext.get('skipped')} err={r_ext.get('errors')} "
                    f"sec={r_ext.get('elapsed_sec')}"
                )
        except Exception as ext_exc:
            _log(f"doc_extract_err {type(ext_exc).__name__}:{ext_exc}"[:240])

        db = SessionLocal()
        try:
            snap = spending_snapshot(db)
            remain = float(snap.get("today_remaining_usd") or 0)
            allowed = bool(snap.get("paid_research_enabled")) and remain >= 0.05
            oai_adv = 0
            if allowed:
                r_oai = run_auto_pipeline_pass(
                    db,
                    limit=150,
                    max_steps_per_opp=6,
                    allow_openai=True,
                    focus_limit=150,
                    worth_path_only=False,
                    stop_at_monotonic=time.monotonic() + 300.0,
                )
                oai_adv = int(r_oai.get("advanced_steps") or 0)
                advanced += oai_adv
            advanced += ext_adv
            _log(
                f"openai#{n} allowed={allowed} ext_adv={ext_adv} "
                f"oai_adv={oai_adv} remain_usd={remain}"
            )
        except Exception as exc:
            _log(f"openai_err {type(exc).__name__}:{exc}"[:240])
        finally:
            db.close()
        # Paid hist/web only after free work this cycle, and only with budget.
        if allowed and time.monotonic() - last_web >= 120:
            last_web = time.monotonic()
            try:
                h = run_historical_validation_batch(limit=6)
                _log(
                    f"openai_hist_review reviewed={h.get('reviewed')} rejected={h.get('rejected')} "
                    f"qty={h.get('qty_normalized')} skip={h.get('skipped') or h.get('stopped') or h.get('error')}"
                )
            except Exception as exc:
                _log(f"openai_hist_err {type(exc).__name__}:{exc}"[:240])
            try:
                p = run_web_list_price_batch(limit=8)
                _log(
                    f"openai_web_price looked={p.get('looked_up')} priced={p.get('priced')} "
                    f"promoted={p.get('promoted')} skip={p.get('skipped') or p.get('stopped')}"
                )
            except Exception as exc:
                _log(f"openai_web_err {type(exc).__name__}:{exc}"[:240])
        time.sleep(2 if advanced else 12)
    _log("openai_proc_main exit")


def _funnel_loop(stop: threading.Event) -> None:
    from m3.research.scheduler import run_auto_pipeline_drain

    # Wave S1: Do NOT start nextbid_scheduler or standalone auto-pipeline-drain
    # from inside _funnel_loop. Startup boot owns scheduler gating (including
    # NextBid emergency stop), and this loop already owns run_auto_pipeline_drain.
    n = 0
    fail_streak = 0
    while not stop.is_set():
        n += 1
        try:
            # Soft-ignore only while under the unkeyed safety valve — never
            # leave ignore on after operational stop; never treat as GSA 1000.
            try:
                from m3.research import sam_budget as _sb

                _used = int(_sb.used_today(_sb.KIND_PDF) or 0)
                _ceil = int(_sb.unkeyed_attachment_daily_budget() or 0)
                _hard = int(_sb.unkeyed_soft_ignore_ceiling() or 0)
                _apply_pdf_soft_cap(_ceil > 0 and _ceil <= _used < _hard)
            except Exception:
                _apply_pdf_soft_cap(False)
            r = run_auto_pipeline_drain(force=True)
            if isinstance(r, dict) and r.get("skipped") == "drain_already_running":
                stop.wait(30)
                continue
            pt = (r or {}).get("phase_timings") or {} if isinstance(r, dict) else {}
            ok = bool(r.get("ok")) if isinstance(r, dict) else False
            _log(
                f"funnel#{n} ok={ok} "
                f"adv={r.get('advanced_steps_total') if isinstance(r, dict) else None} "
                f"sam_lane={pt.get('sam_files_lane')} soft={os.getenv('SAM_PDF_IGNORE_SOFT_CAP')} "
                f"err={(r.get('error') if isinstance(r, dict) else None)}"
            )
            fail_streak = 0 if ok else fail_streak + 1
        except Exception as exc:
            _log(f"funnel_err {type(exc).__name__}:{exc}"[:300])
            fail_streak += 1
            time.sleep(8)
        if fail_streak >= 2:
            _log(f"FUNNEL_FAILING streak={fail_streak} — resetting DB pool")
            _reset_db_pool()
            fail_streak = 0
        time.sleep(2)


def _reset_db_pool() -> None:
    try:
        from m3.db import get_engine

        get_engine().dispose()
    except Exception as exc:
        _log(f"db_pool_reset_err {type(exc).__name__}:{exc}"[:200])


# Re-promoting paid NextBid bodies every 20s rescanned the whole paid store and
# rewrote the same rows other lanes were working.
OFFLINE_PROMOTE_EVERY_SEC = 600.0
FEDSIFT_EVERY_SEC = 90.0
# Avoid "due next N days" phrasing — FedSift treats it as near-term deadline bias.
FEDSIFT_QUERIES = (
    "product procurement commodities",
    "equipment supplies solicitation",
    "industrial supplies equipment",
    "medical supplies equipment",
    "furniture appliances equipment",
    "safety equipment PPE supplies",
    "tools hardware electrical supplies",
    "generator pump trailer equipment",
)


def _nextbid_loop(stop: threading.Event) -> None:
    from m3.db import SessionLocal
    from m3.research.nextbid_killswitch import clear_emergency_stop, emergency_stop_status
    from m3.research.nextbid_controller import (
        acquisition_locked,
        controller_status,
        reset_metered_error_streak,
        write_owner_authorization,
    )
    from m3.research.nextbid_acquire import run_nextbid_acquisition
    from m3.research.nextbid_owner_filters import (
        owner_discovery_sources,
        owner_product_search_params,
    )
    from m3.research.nextbid_response_store import lookup_cached_response
    from m3.research.nextbid_client import load_checkpoint, save_checkpoint
    from m3.research.nextbid_offline_promote import promote_paid_nextbid_into_free_funnel

    auth_day_file = LOG_DIR / "nextbid_auth_day.txt"

    def _authorize_today() -> None:
        """Owner standing order: NextBid runs every day up to 200 calls.

        Authorize (and clear an error trip) once per Denver day — a restart
        mid-day must not undo a trip or re-arm a fresh allowance.
        """
        today = datetime.now(DENVER).date().isoformat()
        try:
            if auth_day_file.read_text(encoding="utf-8").strip() == today:
                return
        except OSError:
            pass
        try:
            clear_emergency_stop(owner_authorized=True)
            reset_metered_error_streak()
            write_owner_authorization(
                authorized=True,
                note=f"owner_daily_200:{today}",
                max_additional_calls=200,
            )
            _ensure_dir()
            auth_day_file.write_text(today, encoding="utf-8")
            _log(f"nextbid_daily_authorized day={today}")
        except Exception as exc:
            _log(f"nextbid_auth_err {type(exc).__name__}:{exc}"[:200])

    _authorize_today()

    start = 1
    try:
        sources_fp = owner_discovery_sources()
        ck = load_checkpoint("nextbid_acquire_parallel_burn")
        st = dict(ck.get("state") or {})
        if str(st.get("owner_sources_fp") or "") != sources_fp:
            start = 1
            _log(f"nextbid_sources_reset fp={sources_fp}")
        else:
            for p in range(1, 500):
                params = owner_product_search_params(page=p, page_size=25, sort="posted")
                if not lookup_cached_response("GET", "/opportunities", params):
                    start = p
                    break
            else:
                start = 500
        # Posted-sort fingerprint change must restart pagination (old deadline cursor
        # burned short-lead pages).
        sort_fp = f"{sources_fp}|sort=posted"
        if str(st.get("owner_sort_fp") or "") != sort_fp:
            start = 1
            st["owner_sort_fp"] = sort_fp
            _log(f"nextbid_sort_reset fp={sort_fp}")
        st["owner_deadline_next_page"] = start
        st["completed_queries"] = []
        st["owner_sources_fp"] = sources_fp
        save_checkpoint(st, "nextbid_acquire_parallel_burn")
        _log(f"nextbid_seed_page={start} sources={sources_fp} sort=posted")
    except Exception as exc:
        _log(f"nextbid_seed_err {type(exc).__name__}:{exc}"[:200])

    def day_used() -> tuple[int, int]:
        bs = (controller_status().get("budget_state") or {})
        return int(bs.get("day_used") or 0), int(bs.get("effective_available") or 0)

    stalls = 0
    n = 0
    metered_done = False
    last_promote = -OFFLINE_PROMOTE_EVERY_SEC
    while not stop.is_set():
        n += 1
        try:
            _authorize_today()
            if emergency_stop_status().get("engaged") or acquisition_locked():
                metered_done = True
            used, avail = day_used()
            # Denver day rollover resets day_used — allow NEW again.
            if used < 200 and avail >= 2:
                metered_done = False
            if used >= 200:
                metered_done = True
            if not metered_done:
                rem = max(0, min(50, 200 - used, avail if avail > 0 else 50))
                if rem < 2:
                    metered_done = True
                    _log(f"nextbid_no_effective_budget used={used} avail={avail}")
                else:
                    max_disc = min(10, max(1, rem // 4))
                    max_det = min(40, max(0, rem - max_disc))
                    r = run_nextbid_acquisition(
                        max_discovery_calls=max_disc,
                        max_detail=max_det,
                        detail_workers=3,
                        checkpoint_name="nextbid_acquire_parallel_burn",
                        max_doc_candidates=0,
                    )
                    used2, _ = day_used()
                    disc = r.get("discovery") or {}
                    _log(
                        f"nextbid#{n} day {used}->{used2} "
                        f"disc_calls={disc.get('discovery_calls')} "
                        f"next_page={disc.get('owner_deadline_next_page')} "
                        f"uncached={(r.get('detail_pool') or {}).get('uncached_detail')}"
                    )
                    if used2 <= used:
                        stalls += 1
                        ck2 = load_checkpoint("nextbid_acquire_parallel_burn")
                        st2 = dict(ck2.get("state") or {})
                        cur = int(st2.get("owner_deadline_next_page") or start)
                        st2["owner_deadline_next_page"] = cur + max(5, max_disc)
                        st2["completed_queries"] = []
                        save_checkpoint(st2, "nextbid_acquire_parallel_burn")
                        if stalls >= 5:
                            metered_done = True
                            _log("nextbid_too_many_stalls — offline only")
                    else:
                        stalls = 0
                    continue

            if time.monotonic() - last_promote >= OFFLINE_PROMOTE_EVERY_SEC:
                last_promote = time.monotonic()
                db = SessionLocal()
                try:
                    off = promote_paid_nextbid_into_free_funnel(
                        db, package_limit=120, paid_detail_limit=80
                    )
                finally:
                    db.close()
                _log(f"nextbid_offline#{n} ok={off.get('ok') if isinstance(off, dict) else None}")
            time.sleep(20)
        except Exception as exc:
            _log(f"nextbid_err {type(exc).__name__}:{exc}"[:300])
            if "b2b" in str(exc).lower() or "quota" in str(exc).lower():
                metered_done = True
            time.sleep(10)


def _fedsift_loop(stop: threading.Event) -> None:
    """Read-only FedSift discover → admit into canonical federal pipeline."""
    from m3.db import SessionLocal
    from m3.models import User
    from m3.research.fedsift_client import (
        admit_discovered_notices,
        discover_federal_matches,
        fedsift_enabled,
        fedsift_status,
    )

    q_i = 0
    n = 0
    while not stop.is_set():
        n += 1
        try:
            if not fedsift_enabled():
                if n % 20 == 1:
                    st = fedsift_status()
                    _log(
                        f"fedsift_parked enabled={st.get('enabled')} "
                        f"flag={st.get('config_flag')} token={st.get('token_configured')}"
                    )
                time.sleep(30)
                continue
            query = FEDSIFT_QUERIES[q_i % len(FEDSIFT_QUERIES)]
            q_i += 1
            disc = discover_federal_matches(query=query, limit=25, allow_network=True)
            items = list(disc.get("items") or []) if isinstance(disc, dict) else []
            if not disc.get("ok"):
                _log(
                    f"fedsift#{n} discover_fail q={query!r} "
                    f"err={disc.get('error') or disc.get('skipped')}"[:220]
                )
                time.sleep(FEDSIFT_EVERY_SEC)
                continue
            db = SessionLocal()
            try:
                owner = (
                    db.query(User)
                    .filter(User.is_primary_owner.is_(True), User.is_active.is_(True))
                    .order_by(User.created_at.asc())
                    .first()
                )
                if owner is None:
                    owner = (
                        db.query(User)
                        .filter(User.is_active.is_(True))
                        .order_by(User.created_at.asc())
                        .first()
                    )
                if owner is None:
                    _log(f"fedsift#{n} no_owner")
                    time.sleep(FEDSIFT_EVERY_SEC)
                    continue
                adm = admit_discovered_notices(db, items, owner=owner, enqueue=True)
            finally:
                db.close()
            day_used = ((disc.get("status") or {}).get("rate_limits") or {}).get("day_used")
            _log(
                f"fedsift#{n} q={query!r} found={len(items)} "
                f"created={adm.get('created')} merged={adm.get('merged')} "
                f"rejected={adm.get('rejected')} day_used~={day_used}"
            )
            time.sleep(FEDSIFT_EVERY_SEC)
        except Exception as exc:
            _log(f"fedsift_err {type(exc).__name__}:{exc}"[:300])
            time.sleep(20)


def _pdf_loop(stop: threading.Event) -> None:
    from m3.research import sam_budget as sb
    from m3.research.auto_pipeline import run_parallel_doc_capture_batch

    stagnant = 0
    last_used = int(sb.used_today(sb.KIND_PDF) or 0)
    last_rise = time.monotonic()
    n = 0
    while not stop.is_set():
        if not _pdf_credits_available():
            _apply_pdf_soft_cap(False)
            if n % 10 == 0:
                _log(
                    f"pdf_parked used={sb.used_today(sb.KIND_PDF)} "
                    f"remain={sb.remaining_today(sb.KIND_PDF, ceiling=sb.pdf_daily_budget())}"
                )
            time.sleep(30)
            n += 1
            continue
        n += 1
        try:
            used = int(sb.used_today(sb.KIND_PDF) or 0)
            if sb.unkeyed_operational_cap_reached() and not sb.pdf_soft_cap_ignored():
                _apply_pdf_soft_cap(False)
                _log(
                    f"unkeyed_cap_stop used={used} "
                    f"ceil={sb.unkeyed_attachment_daily_budget()}"
                )
                time.sleep(60)
                continue
            if used >= int(sb.unkeyed_soft_ignore_ceiling() or 0):
                _apply_pdf_soft_cap(False)
                _log(f"unkeyed_safety_valve_stop used={used}")
                time.sleep(60)
                continue
            # Soft-ignore past configured ceiling until safety valve; keep workers modest.
            _apply_pdf_soft_cap(used >= int(sb.unkeyed_attachment_daily_budget() or 0))
            remain = max(0, int(sb.unkeyed_attachment_daily_budget() or 0) - used)
            batch_lim = 80 if remain >= 50 else 40
            batch_workers = 10 if remain >= 50 else 6
            r = run_parallel_doc_capture_batch(
                limit=batch_lim,
                max_workers=batch_workers,
                max_steps_per_opp=2,
                lane="sam_files",
            )
            used2 = int(sb.used_today(sb.KIND_PDF) or 0)
            files = int(r.get("files_downloaded") or 0)
            _log(
                f"pdf#{n} used {used}->{used2} cand={r.get('candidates')} "
                f"adv={r.get('advanced_steps')} files={files} skips={r.get('skips')}"
            )
            if int(r.get("candidates") or 0) == 0:
                stagnant += 1
            elif used2 <= last_used and files == 0:
                stagnant += 1
            else:
                stagnant = 0
            if used2 > last_used or files:
                last_rise = time.monotonic()
            elif time.monotonic() - last_rise > 1800:
                if int(r.get("candidates") or 0) > 0:
                    _log(
                        f"PDF_STALL no_credit_use_30m used={used2} cand={r.get('candidates')} "
                        f"skips={r.get('skips')}"
                    )
                else:
                    _log(
                        f"PDF_IDLE no_candidates_30m used={used2} skips={r.get('skips')}"
                    )
                last_rise = time.monotonic()
            last_used = used2
            if stagnant >= 8:
                _log("pdf_stagnant_pause_120s")
                stagnant = 0
                time.sleep(120)
        except Exception as exc:
            _log(f"pdf_err {type(exc).__name__}:{exc}"[:300])
            if "429" in str(exc):
                _log("pdf_429_pause_300s")
                time.sleep(300)
            else:
                time.sleep(10)
        time.sleep(2)


STAGE_STUCK_HOURS = 6.0


def stage_age_snapshot() -> dict[str, Any]:
    """Per next_action: open-row count and how long the oldest has sat untouched."""
    from sqlalchemy import text

    from m3.db import SessionLocal

    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "select raw_evidence->'auto_pipeline'->>'next_action' a, count(*) n, "
                "extract(epoch from now() - min((raw_evidence->'auto_pipeline'->>'updated_at')::timestamptz)) / 3600 h "
                "from opportunities where status in ('saved','pursuing','researching') "
                "and deadline_at > now() group by 1"
            )
        ).fetchall()
    finally:
        db.close()
    stages = {
        str(a or "none"): {"count": int(n), "oldest_untouched_hours": round(float(h or 0), 1)}
        for a, n, h in rows
    }
    stuck = sorted(
        a for a, s in stages.items()
        if a not in {"done", "idle", "none", "blocked_human"} and s["oldest_untouched_hours"] > STAGE_STUCK_HOURS
    )
    return {"at": datetime.now(timezone.utc).isoformat(), "stages": stages, "stuck": stuck}


def _supervisor_main() -> None:
    stop = _stop
    until = _until_utc()
    _log(
        f"SUPERVISOR_START pid={os.getpid()} until={until.isoformat() if until else 'app_lifetime'} "
        f"denver={datetime.now(timezone.utc).astimezone(DENVER).isoformat()}"
    )

    lane_defs: list[tuple[str, Callable[[], None]]] = [
        ("classify", lambda: _classify_loop(stop)),
        ("funnel", lambda: _funnel_loop(stop)),
        ("nextbid", lambda: _nextbid_loop(stop)),
        ("fedsift", lambda: _fedsift_loop(stop)),
        ("pdf", lambda: _pdf_loop(stop)),
        ("repair", lambda: _repair_loop(stop)),
        ("openai_proc", lambda: _openai_proc_loop(stop)),
    ]
    threads: dict[str, threading.Thread] = {}

    def _spawn(name: str, fn: Callable[[], None]) -> None:
        t = threading.Thread(
            target=_lane_wrapper,
            args=(name, stop, fn),
            name=f"parallel-{name}",
            daemon=True,
        )
        threads[name] = t
        t.start()

    for name, fn in lane_defs:
        _spawn(name, fn)

    last_progress: dict[str, Any] = {
        "never_classified": None,
        "classified_limbo": None,
        "pdf_used": None,
        "idle_ticks": 0,
    }
    stage_age: dict[str, Any] | None = None
    tick = 0
    while not stop.is_set():
        tick += 1
        if tick % 10 == 1:
            try:
                stage_age = stage_age_snapshot()
                if stage_age.get("stuck"):
                    _log(f"STAGE_STUCK >{STAGE_STUCK_HOURS}h stages={stage_age['stuck']}")
            except Exception as sa_exc:
                _log(f"stage_age_err {type(sa_exc).__name__}:{sa_exc}"[:200])
        try:
            if until and datetime.now(timezone.utc) >= until:
                _log("SUPERVISOR_UNTIL_REACHED")
                break
            alive = [n for n, t in threads.items() if t.is_alive()]
            # Respawn any dead lane (wrapper should keep them alive; belt-and-suspenders).
            for name, fn in lane_defs:
                t = threads.get(name)
                if t is None or not t.is_alive():
                    _log(f"lane_respawn name={name}")
                    _spawn(name, fn)
            try:
                pdf_ok = _pdf_credits_available()
            except Exception:
                pdf_ok = None
            accounting = None
            try:
                from m3.research.auto_pipeline import accounting_doc_capture_snapshot
                from m3.research import sam_budget as sb

                accounting = accounting_doc_capture_snapshot()
                pdf_used = int(sb.used_today(sb.KIND_PDF) or 0)
                never = int((accounting or {}).get("never_classified") or 0)
                limbo = int((accounting or {}).get("classified_limbo") or 0)
                moved = False
                if last_progress["never_classified"] is not None and never < int(
                    last_progress["never_classified"]
                ):
                    moved = True
                if last_progress["classified_limbo"] is not None and limbo < int(
                    last_progress["classified_limbo"]
                ):
                    moved = True
                if last_progress["pdf_used"] is not None and pdf_used > int(
                    last_progress["pdf_used"]
                ):
                    moved = True
                # Work remains but nothing moved → count idle; force lane respawn.
                work_left = never > 0 or limbo > 0 or bool(pdf_ok)
                if work_left and not moved and last_progress["never_classified"] is not None:
                    last_progress["idle_ticks"] = int(last_progress["idle_ticks"] or 0) + 1
                else:
                    last_progress["idle_ticks"] = 0
                last_progress["never_classified"] = never
                last_progress["classified_limbo"] = limbo
                last_progress["pdf_used"] = pdf_used
                # ~3 minutes idle with backlog: retag limbo + respawn only *dead* lanes.
                # Do not double-spawn live threads (that forks competing classify loops).
                if int(last_progress["idle_ticks"] or 0) >= 6:
                    _log(
                        f"IDLE_RECOVER never={never} limbo={limbo} pdf_ok={pdf_ok} "
                        f"ticks={last_progress['idle_ticks']}"
                    )
                    try:
                        from m3.research.auto_pipeline import retag_classified_limbo_batch

                        rt = retag_classified_limbo_batch(limit=1000)
                        _log(f"IDLE_RECOVER_retag {rt}")
                    except Exception as rt_exc:
                        _log(f"IDLE_RECOVER_retag_err {type(rt_exc).__name__}")
                    for name, fn in lane_defs:
                        t = threads.get(name)
                        if t is None or not t.is_alive():
                            _log(f"idle_respawn_dead name={name}")
                            _spawn(name, fn)
                    last_progress["idle_ticks"] = 0
            except Exception as acc_exc:
                _log(f"accounting_tick_err {type(acc_exc).__name__}:{acc_exc}"[:200])
            _write_status(
                {
                    "running": True,
                    "kind": "in_app_parallel_lanes",
                    "until": until.isoformat() if until else None,
                    "pid": os.getpid(),
                    "alive": alive,
                    "soft": os.getenv("SAM_PDF_IGNORE_SOFT_CAP"),
                    "pdf_credits": pdf_ok,
                    "accounting": accounting,
                    "idle_ticks": last_progress.get("idle_ticks"),
                    "stage_age": stage_age,
                }
            )
        except Exception:
            _log(f"supervisor_tick_err {traceback.format_exc()[:800]}")
        time.sleep(30)

    stop.set()
    _log("SUPERVISOR_STOP")
    _write_status({"running": False, "kind": "in_app_parallel_lanes", "pid": os.getpid()})


def _claim_supervisor_lock() -> bool:
    """Single active supervisor per volume — refuse if another live PID holds it."""
    _ensure_dir()
    lock_path = LOG_DIR / "supervisor.lock"
    my_pid = os.getpid()
    try:
        if lock_path.exists():
            raw = (lock_path.read_text(encoding="utf-8") or "").strip()
            if raw.isdigit():
                other = int(raw)
                if other != my_pid:
                    try:
                        os.kill(other, 0)
                        # Other process alive — only steal if heartbeat is stale.
                        if STATUS.exists():
                            import json as _json

                            st = _json.loads(STATUS.read_text(encoding="utf-8"))
                            updated = str(st.get("updated_at") or "")
                            if updated:
                                ts = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                                age = (datetime.now(timezone.utc) - ts).total_seconds()
                                if age < HEARTBEAT_STALE_SEC and int(st.get("pid") or 0) == other:
                                    _log(f"start_skipped lock_held pid={other} age={age:.0f}s")
                                    return False
                    except OSError:
                        pass  # other dead — claim
        lock_path.write_text(str(my_pid), encoding="utf-8")
        return True
    except Exception as exc:
        _log(f"lock_err {type(exc).__name__}:{exc}"[:160])
        return True  # fail open so boot still tries


def start_parallel_lanes(*, force: bool = False) -> bool:
    """Idempotent: start supervised parallel lanes inside this process."""
    global _started, _supervisor
    if not force and not parallel_lanes_enabled():
        _log("start_skipped disabled")
        return False
    with _lock:
        if _started and _supervisor and _supervisor.is_alive():
            return False
        if not force and not _claim_supervisor_lock():
            return False
        if force:
            _claim_supervisor_lock()
        _stop.clear()
        _supervisor = threading.Thread(
            target=_supervisor_main, name="parallel-lanes-supervisor", daemon=True
        )
        _supervisor.start()
        _started = True
        return True


def stop_parallel_lanes() -> None:
    _stop.set()


def parallel_lanes_status() -> dict[str, Any]:
    out: dict[str, Any] = {
        "enabled": parallel_lanes_enabled(),
        "started": _started,
        "supervisor_alive": bool(_supervisor and _supervisor.is_alive()),
    }
    try:
        if STATUS.exists():
            out["status_file"] = json.loads(STATUS.read_text(encoding="utf-8"))
    except Exception:
        pass
    return out


def heartbeat_age_sec() -> float | None:
    try:
        if not STATUS.exists():
            return None
        st = json.loads(STATUS.read_text(encoding="utf-8"))
        updated = str(st.get("updated_at") or "")
        if not updated:
            return None
        ts = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except Exception:
        return None


def ensure_parallel_lanes_alive() -> dict[str, Any]:
    """Watchdog: if heartbeat is stale or supervisor dead, force-restart.

    Safe to call from app boot and a recurring watchdog thread. Never sits idle
    while work remains — owner hard rule 2026-12-08.
    """
    if not parallel_lanes_enabled():
        _log("ensure_alive skipped disabled")
        return {"action": "disabled", "age_sec": heartbeat_age_sec(), "supervisor_alive": False}
    age = heartbeat_age_sec()
    st = parallel_lanes_status()
    alive = bool(st.get("supervisor_alive"))
    stale = age is None or age > HEARTBEAT_STALE_SEC
    action = "ok"
    if (not alive) or stale:
        # Steal lock if prior holder is gone / heartbeat stale.
        started = start_parallel_lanes(force=True)
        action = "force_started" if started else "start_attempted"
        _log(f"ensure_alive action={action} age={age} was_alive={alive}")
    return {"action": action, "age_sec": age, "supervisor_alive": alive, "status": st}


_watchdog_started = False


def start_parallel_lanes_watchdog() -> bool:
    """Outer watchdog thread: every 60s ensure lanes are alive (survives supervisor death)."""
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

    def _loop() -> None:
        while True:
            try:
                ensure_parallel_lanes_alive()
            except Exception:
                _log(f"watchdog_err {traceback.format_exc()[:500]}")
            time.sleep(60)

    threading.Thread(target=_loop, name="parallel-lanes-watchdog", daemon=True).start()
    _log("watchdog_started")
    return True


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["openai"]:
        openai_process_main()
