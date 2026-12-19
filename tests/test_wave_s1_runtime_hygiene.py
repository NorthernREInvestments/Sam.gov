"""Wave S1 Runtime & Concurrency Hygiene unit tests.

Covers:
1. Canonical scheduler boot: NextBid emergency stop honored, no duplicate
   auto-pipeline-drain when parallel_lanes enabled, unified watchdog suppresses
   legacy duplicate watchdog threads.
2. parallel_lanes._funnel_loop no longer starts nextbid_scheduler or standalone
   auto_pipeline_scheduler.
3. Atomic key-scoped merge_raw_evidence_keys preserves concurrent sibling keys
   on DB refresh (including nested dual_pass keys).
4. Active-dual & work_claims guards in scrub_funnel_non_product_duals and
   bulk_repair_incorrect_idle (including skipped_not_product_or_out_of_scope).
5. advance_one stops immediately on eliminated/funnel_eliminated rows and
   clears stale last_error when a step succeeds cleanly.
6. _step_supplier marks external site errors without pricing as TECH_FAILURE
   (mark_complete=False) even when local catalog matches exist.
7. _title_non_product_blocker labels FAT as title_requirement_first_article_testing
   instead of title_requirement_service_shape.
8. apply_owner_wave_s1_record_cleanup dry-run & apply behavior.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from m3.research import auto_pipeline as ap
from m3.research import parallel_lanes as pl
from m3.research import scheduler as sched
from m3.research.raw_evidence import (
    apply_owner_wave_s1_record_cleanup,
    merge_raw_evidence_keys,
)


def test_funnel_loop_does_not_spawn_duplicate_schedulers():
    src = inspect.getsource(pl._funnel_loop)
    assert "start_nextbid_scheduler" not in src
    assert "start_auto_pipeline_scheduler" not in src


def test_start_active_schedulers_skips_duplicate_drain_and_locked_nextbid(monkeypatch):
    calls: list[str] = []

    fake_settings = SimpleNamespace(nextbid_emergency_stop=True, nextbid_enabled=False)
    monkeypatch.setattr(sched, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(
        "m3.research.nextbid_killswitch.engage_emergency_stop",
        lambda **kw: calls.append("engage_emergency_stop"),
    )
    monkeypatch.setattr(
        "m3.research.nextbid_schedule.pause_scheduler",
        lambda **kw: calls.append("pause_scheduler"),
    )
    monkeypatch.setattr(sched, "start_nextbid_scheduler", lambda: calls.append("nextbid") or True)
    monkeypatch.setattr(sched, "start_unified_watchdog", lambda: calls.append("unified_wd") or True)
    monkeypatch.setattr(
        sched, "start_free_source_daily_scheduler", lambda: calls.append("free") or True
    )
    monkeypatch.setattr(sched, "start_sam_daily_scheduler", lambda: calls.append("sam") or True)
    monkeypatch.setattr(
        sched,
        "start_production_quality_audit_scheduler",
        lambda: calls.append("audit") or True,
    )
    monkeypatch.setattr(
        sched,
        "start_auto_pipeline_scheduler",
        lambda: calls.append("standalone_drain") or True,
    )
    monkeypatch.setattr("m3.research.parallel_lanes.parallel_lanes_enabled", lambda: True)
    monkeypatch.setattr(
        "m3.research.parallel_lanes.start_parallel_lanes",
        lambda: calls.append("parallel_lanes") or True,
    )
    monkeypatch.setattr(
        "m3.research.sam_sheet.start_sheet_import_worker",
        lambda: calls.append("sheet") or True,
    )
    monkeypatch.setattr("m3.research.scheduler_locks.release_run_lock", lambda name: None)

    summary = sched.start_active_schedulers()
    assert summary["nextbid_started"] is False
    assert summary["parallel_lanes_started"] is True
    assert summary["standalone_auto_pipeline_started"] is False
    assert summary["unified_watchdog_started"] is True
    assert summary["sheet_import_worker_started"] is True
    assert "nextbid" not in calls
    assert "standalone_drain" not in calls


def test_legacy_watchdogs_yield_when_unified_watchdog_active(monkeypatch):
    from m3.research import drain_watchdog as dw

    monkeypatch.setattr(sched, "unified_watchdog_active", lambda: True)
    assert dw.start_watchdog_thread() is False
    assert pl.start_parallel_lanes_watchdog() is False


def test_merge_raw_evidence_keys_preserves_concurrent_sibling_and_nested_keys():
    opp = SimpleNamespace(
        raw_evidence={
            "dual_pass": {"segments_done": 5, "complete": False},
            "doc_capture": {"status": "ok"},
        }
    )

    class _FakeDB:
        def refresh(self, obj):
            # Simulate concurrent dual-pass worker advancing segment 6 while HTTP ran.
            obj.raw_evidence = {
                "dual_pass": {"segments_done": 6, "complete": False},
                "doc_capture": {"status": "ok"},
                "concurrent_flag": True,
            }

    merged = merge_raw_evidence_keys(
        _FakeDB(),
        opp,
        {"supplier_research": {"match_count": 3}},
        nested_merges={"dual_pass": {"commercial_prices": [{"unit_price": 42.0}]}},
        refresh=True,
    )
    assert merged["concurrent_flag"] is True
    assert merged["supplier_research"]["match_count"] == 3
    assert merged["dual_pass"]["segments_done"] == 6
    assert merged["dual_pass"]["commercial_prices"] == [{"unit_price": 42.0}]


def test_fat_labeled_accurately_not_service_shape():
    opp = SimpleNamespace(
        title="PANEL, INDICATING, LI",
        display_title="PANEL, INDICATING, LI",
        solicitation_number="SPRDL1-27-R-A100",
        raw_evidence={
            "dual_pass": {
                "line_items": [{"description": "Contractor First Article Testing (FAT report)"}]
            }
        },
    )
    assert ap.first_article_test_hit("Contractor First Article Testing") is True
    assert ap.service_shape_hit("Contractor First Article Testing") is False
    blocker = ap._title_non_product_blocker(opp)
    assert blocker == "title_requirement_first_article_testing"


def test_advance_one_stops_immediately_on_eliminated_row():
    opp = SimpleNamespace(
        id="opp-a100",
        solicitation_number="SPRDL1-27-R-A100",
        raw_evidence={
            "research_status": ap.RESEARCH_STATUS_ELIMINATED,
            "funnel_eliminated": True,
            "auto_pipeline": {"next_action": ap.ACTION_SUPPLIER, "outstanding": [ap.ACTION_SUPPLIER]},
        },
    )
    db = MagicMock()
    res = ap.advance_one(db, opp, allow_openai=False)
    assert res["ok"] is True
    assert res["advanced"] is False
    assert res["skipped"] == "eliminated_terminal"
    assert opp.raw_evidence["auto_pipeline"]["next_action"] == ap.ACTION_DONE


def test_scrub_funnel_non_product_duals_skips_active_dual_and_claimed(monkeypatch):
    opp_active = SimpleNamespace(
        id="opp-active-dual",
        solicitation_number="SOL-ACTIVE",
        title="Custodial Janitorial Services",
        display_title="Custodial Janitorial Services",
        raw_evidence={
            "funnel_member": {"active": True},
            "auto_pipeline": {"next_action": ap.ACTION_DUAL_PASS},
            "dual_pass": {"in_progress": True, "segments_processed": 3, "segments_total": 10},
        },
    )
    opp_claimed = SimpleNamespace(
        id="opp-claimed",
        solicitation_number="SOL-CLAIMED",
        title="Custodial Janitorial Services",
        display_title="Custodial Janitorial Services",
        raw_evidence={
            "funnel_member": {"active": True},
            "auto_pipeline": {"next_action": ap.ACTION_DUAL_PASS},
        },
    )

    class _Query:
        def filter(self, *a, **kw):
            return self

        def yield_per(self, n):
            return [opp_active, opp_claimed]

    class _DB:
        def query(self, model):
            return _Query()

        def add(self, obj):
            pass

        def commit(self):
            pass

    monkeypatch.setattr(ap, "claim_opportunity_work", lambda key, **kw: False)
    out = ap.scrub_funnel_non_product_duals(_DB(), limit=10, commit=False)
    assert out["released"] == 0
    assert out["skipped_active_dual"] == 1
    assert out["skipped_claimed"] == 1
    assert not opp_active.raw_evidence.get("funnel_eliminated")
    assert not opp_claimed.raw_evidence.get("funnel_eliminated")


def test_bulk_repair_skips_active_dual_on_skipped_not_product_branch(monkeypatch):
    opp = SimpleNamespace(
        id="opp-skip-branch",
        solicitation_number="SOL-SKIP",
        title="PANEL",
        display_title="PANEL",
        raw_evidence={
            "doc_capture": {"status": "skipped_not_product_or_out_of_scope"},
            "dual_pass": {"in_progress": True, "segments_processed": 4, "segments_total": 8},
            "auto_pipeline": {"next_action": ap.ACTION_DONE},
        },
    )

    class _Query:
        def filter(self, *a, **kw):
            return self

        def order_by(self, *a, **kw):
            return self

        def limit(self, *a, **kw):
            return self

        def all(self):
            return [opp]

    class _DB:
        def query(self, model):
            return _Query()

        def add(self, obj):
            pass

        def commit(self):
            pass

    monkeypatch.setattr(ap, "claim_opportunity_work", lambda key, **kw: True)
    monkeypatch.setattr(ap, "release_opportunity_work", lambda key: None)
    monkeypatch.setattr(ap, "_is_research_complete", lambda o: False)
    out = ap.bulk_repair_incorrect_idle(_DB(), limit=10)
    assert out["eliminated"] == 0
    assert out["skipped_active_dual"] == 1
    assert opp.raw_evidence.get("research_status") != ap.RESEARCH_STATUS_ELIMINATED


def test_step_supplier_external_error_is_tech_failure_even_with_local_matches(monkeypatch):
    opp = SimpleNamespace(
        id="opp-sup-err",
        title="VALVE, GLOBE",
        display_title="VALVE, GLOBE",
        solicitation_number="SOL-SUP-ERR",
        raw_evidence={"dual_pass": {"line_items": [{"mpn": "ABC-123", "description": "Valve"}]}},
    )
    monkeypatch.setattr(
        "m3.ops.matching.match_suppliers_for_opportunity",
        lambda db, o, limit=20: [{"org_id": "s1", "name": "Local Dist", "score": 0.9}],
    )
    monkeypatch.setattr(
        "m3.research.dual_discovery.attach_catalog_matches_to_item",
        lambda db, item: {"evidence": {"catalog_matches": {"matches": []}}},
    )
    monkeypatch.setattr(
        "m3.research.supplier_site_search.search_suppliers_for_lines",
        lambda *a, **kw: {"error": "TimeoutError:site_timeout", "hits": [], "attempted_count": 1},
    )
    monkeypatch.setattr(ap, "_release_db_txn_before_io", lambda db: None)

    class _EmptyQ:
        def filter(self, *a, **kw):
            return self

        def order_by(self, *a, **kw):
            return self

        def limit(self, n):
            return self

        def all(self):
            return []

        def scalar(self):
            return 0

        def count(self):
            return 0

    class _FakeDB:
        def query(self, *a, **kw):
            return _EmptyQ()

        def refresh(self, obj):
            pass

    from m3.research.research_outcome import TECH_FAILURE

    res = ap._step_supplier(_FakeDB(), opp)
    assert res["ok"] is False
    assert res["mark_complete"] is False
    assert res["research_outcome"] == TECH_FAILURE


def test_owner_wave_s1_cleanup_dry_run_and_apply():
    a100 = SimpleNamespace(
        id="id-a100",
        solicitation_number="SPRDL1-27-R-A100",
        raw_evidence={
            "research_status": "eliminated",
            "dual_pass": {"segments_done": 16, "segments_total": 17},
            "auto_pipeline": {"next_action": "supplier_research", "outstanding": ["supplier_research"]},
        },
    )
    completed_stale = SimpleNamespace(
        id="id-c1",
        solicitation_number="SOL-C1",
        raw_evidence={
            "research_status": "research_complete",
            "supplier_research": {"match_count": 3},
            "auto_pipeline": {
                "next_action": "idle",
                "last_error": "supplier_research:TimeoutError:QueuePool limit reached",
            },
        },
    )
    completed_other_err = SimpleNamespace(
        id="id-c2",
        solicitation_number="SOL-C2",
        raw_evidence={
            "research_status": "research_complete",
            "supplier_research": {"match_count": 2},
            "auto_pipeline": {"next_action": "idle", "last_error": "dual_pass:OtherError"},
        },
    )

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows
            self._mode = None

        def filter(self, expr):
            txt = str(expr)
            if "solicitation_number" in txt:
                self._mode = "a100"
            else:
                self._mode = "complete"
            return self

        def first(self):
            return a100 if self._mode == "a100" else None

        def all(self):
            return [completed_stale, completed_other_err]

    class _FakeDB:
        def __init__(self):
            self.committed = False

        def query(self, model):
            return _FakeQuery([])

        def add(self, obj):
            pass

        def commit(self):
            self.committed = True

    db_dry = _FakeDB()
    dry = apply_owner_wave_s1_record_cleanup(db_dry, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["a100_updated"] is True
    assert dry["stale_supplier_errors_matched"] == 1
    assert dry["stale_supplier_errors_sols"] == ["SOL-C1"]
    assert db_dry.committed is False
    # Dry-run leaves objects untouched
    assert "last_error" in completed_stale.raw_evidence["auto_pipeline"]

    db_apply = _FakeDB()
    applied = apply_owner_wave_s1_record_cleanup(db_apply, dry_run=False)
    assert applied["dry_run"] is False
    assert db_apply.committed is True
    # A100 preserves existing 16/17 research and documents exact reasons
    assert a100.raw_evidence["dual_pass"]["segments_done"] == 16
    assert a100.raw_evidence["auto_pipeline"]["next_action"] == "idle"
    assert a100.raw_evidence["owner_disqualification_ruling"]["owner_ruling"] == "disqualified"
    # Stale supplier_research error cleared on SOL-C1 only; unrelated error preserved
    assert "last_error" not in completed_stale.raw_evidence["auto_pipeline"]
    assert completed_other_err.raw_evidence["auto_pipeline"]["last_error"] == "dual_pass:OtherError"


def test_advance_one_clears_stale_last_error_on_subsequent_success(monkeypatch):
    opp = SimpleNamespace(
        id="opp-clear-err",
        solicitation_number="SOL-CLEAR-ERR",
        title="PUMP, CENTRIFUGAL",
        display_title="PUMP, CENTRIFUGAL",
        raw_evidence={
            "title_screen": {"allowed": True, "decision": "keep"},
            "auto_pipeline": {
                "next_action": ap.ACTION_SUPPLIER,
                "outstanding": [ap.ACTION_SUPPLIER],
                "completed": [],
                "last_error": "supplier_research:TimeoutError:QueuePool limit reached",
            },
        },
    )
    monkeypatch.setattr("m3.research.disposition.title_screen_allows_paid", lambda raw: True)
    monkeypatch.setattr(
        "m3.config.get_settings",
        lambda: SimpleNamespace(four_phase_research_enabled=False),
    )
    calls = {"n": 0}

    def _fake_decide(o):
        calls["n"] += 1
        return ap.ACTION_SUPPLIER if calls["n"] <= 2 else ap.ACTION_DONE

    monkeypatch.setattr(ap, "decide_next_action", _fake_decide)
    monkeypatch.setattr(
        ap,
        "_step_supplier",
        lambda db, o: {"ok": True, "action": ap.ACTION_SUPPLIER, "mark_complete": True},
    )

    db = MagicMock()
    res = ap.advance_one(db, opp, allow_openai=False)
    assert res["ok"] is True
    assert res["advanced"] is True
    assert "last_error" not in opp.raw_evidence["auto_pipeline"]

