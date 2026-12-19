"""Tests for Option B — Step 3: Preliminary AI Qualification & Progressive Prioritization.

Runs cleanly against either SQLite (default) or an isolated PostgreSQL database
when ``TEST_POSTGRES_URL`` is set in the environment.
"""

from __future__ import annotations

import csv
import hashlib
import os
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from m3.bootstrap import _ensure_columns
from m3.config import get_settings
from m3.models import (
    Base,
    Opportunity,
    PackageDocument,
    PreliminaryAssessment,
    ResearchSpendEvent,
    SolicitationPackage,
    UploadBatchItem,
)
from m3.policy.owner_rules import HOLD_KIND_OWNER_ACTION
from m3.research import sam_budget
from m3.research.batch_documents import run_batch_document_acquisition
from m3.research.batch_intake import STAGE_PRELIM_READY, STAGE_REJECTED_CONFIRMED, ingest_upload_batch
from m3.research.batch_preliminary import (
    TIER_HIGH_PRIORITY,
    TIER_HOLD_OWNER_ACTION,
    TIER_LOW_PRIORITY,
    TIER_MEDIUM_PRIORITY,
    TIER_NEEDS_M3_INVESTIGATION,
    TIER_REJECT_CONFIRMED_DISQUALIFIER,
    batch_preliminary_visibility,
    query_progressive_research_queue,
    run_batch_preliminary_qualification,
    validate_and_enforce_owner_rules,
)


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


def _make_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "m3_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("M3_DATA_ROOT", str(data_dir))
    get_settings.cache_clear()
    sam_budget._USED_CACHE.clear()

    pg_url = (os.getenv("TEST_POSTGRES_URL") or "").strip()
    if pg_url:
        eng = create_engine(pg_url, future=True)
        with eng.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(eng)
        _ensure_columns(eng)
    else:
        db_file = tmp_path / "step3_test.db"
        eng = create_engine(f"sqlite:///{db_file}", future=True)
        Base.metadata.create_all(eng)

    Session = sessionmaker(bind=eng, future=True)
    return eng, Session(), data_dir


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    headers = [
        "Notice ID",
        "Title",
        "Contract Opportunity Type",
        "Active/Inactive",
        "Current Response Date",
        "Set Aside",
        "NAICS",
        "PSC",
        "Department/Ind.Agency",
        "Sub-Tier",
        " Contracting Office",
        "Place of Performance - Country",
        "Place of Performance - State",
        "Package Attachment Count (Public)",
        "Description",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})
    return path


def _row(
    nid: str,
    *,
    title: str = "Commercial Pump Supply",
    deadline: str = "2026-12-30",
    set_aside: str = "Total Small Business Set-Aside (FAR 19.5)",
    att_count: str = "1",
    desc: str = "Firm fixed price delivery of commercial pumps.",
) -> dict[str, str]:
    return {
        "Notice ID": nid,
        "Title": title,
        "Contract Opportunity Type": "Solicitation",
        "Active/Inactive": "Active",
        "Current Response Date": deadline,
        "Set Aside": set_aside,
        "NAICS": "333914 - Measuring, Dispensing, and Other Pumping Equipment",
        "PSC": "4320 - POWER AND HAND PUMPS",
        "Department/Ind.Agency": "DEPT OF DEFENSE",
        "Sub-Tier": "DEPT OF THE ARMY",
        " Contracting Office": "W6QM MICC",
        "Place of Performance - Country": "USA",
        "Place of Performance - State": "CO",
        "Package Attachment Count (Public)": att_count,
        "Description": desc,
    }


def test_step3_rule_guardrails_missing_info_never_rejects():
    ctx_missing_docs = {
        "metadata": {
            "notice_id": "SOLMISS1",
            "title": "Industrial Valves",
            "calendar_days_remaining": 10,
            "public_attachment_count_csv": 2,
            "extracted_docs_count": 0,
            "failed_or_unextracted_docs_count": 0,
            "step2_hold_kind": "needs_m3_investigation",
            "step2_hold_reason": None,
        }
    }
    # AI proposes REJECT without a valid confirmed disqualifier -> MUST become NEEDS_M3_INVESTIGATION!
    out = validate_and_enforce_owner_rules(
        {
            "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
            "confirmed_disqualifier": None,
            "supporting_evidence": [{"source": "metadata", "fact": "Unknown value and missing docs", "rule_ref": "rule_9"}],
            "unresolved_questions": ["Missing attachments"],
            "next_research_action": "none_rejected",
        },
        ctx_missing_docs,
    )
    assert out["classification"] == TIER_NEEDS_M3_INVESTIGATION
    assert out["next_research_action"] == "acquire_or_ocr_attachments"
    assert out["hard_gross_margin_enforced"] is False
    assert out["profit_floor_reference_usd"] == 3000.0

    # AI proposes HIGH_PRIORITY when public attachments haven't been extracted -> downgraded to NEEDS_M3_INVESTIGATION!
    out_hi = validate_and_enforce_owner_rules(
        {
            "classification": TIER_HIGH_PRIORITY,
            "commercial_promise_score": 90,
            "supporting_evidence": [{"source": "metadata", "fact": "Looks promising", "rule_ref": "scope"}],
            "unresolved_questions": [],
            "next_research_action": "deep_research_dual_pass",
        },
        ctx_missing_docs,
    )
    assert out_hi["classification"] == TIER_NEEDS_M3_INVESTIGATION
    assert out_hi["next_research_action"] == "acquire_or_ocr_attachments"

    # Verified Origin inspection WITH grounded evidence -> REJECT_CONFIRMED_DISQUALIFIER allowed!
    ctx_with_docs = {
        "metadata": {
            "notice_id": "SOLORIG1",
            "title": "Military Gear",
            "calendar_days_remaining": 12,
            "public_attachment_count_csv": 1,
            "extracted_docs_count": 1,
            "failed_or_unextracted_docs_count": 0,
            "step2_hold_kind": "none",
        }
    }
    out_rej = validate_and_enforce_owner_rules(
        {
            "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
            "confirmed_disqualifier": "verified_mandatory_origin_inspection",
            "supporting_evidence": [
                {"source": "attachment:SF1449.pdf", "fact": "Section E mandates Government Source Inspection at Origin.", "rule_ref": "rule_3"}
            ],
            "unresolved_questions": [],
            "next_research_action": "none_rejected",
        },
        ctx_with_docs,
    )
    assert out_rej["classification"] == TIER_REJECT_CONFIRMED_DISQUALIFIER
    assert out_rej["next_research_action"] == "none_rejected"

    # AI falsely rejects a Total Small Business Set-Aside (M3 IS a Small Business!) -> blocked!
    ctx_sb = {
        "metadata": {
            "notice_id": "SOLSB1",
            "title": "Workstation Benches",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
            "calendar_days_remaining": 10,
            "public_attachment_count_csv": 1,
            "extracted_docs_count": 1,
            "failed_or_unextracted_docs_count": 0,
            "step2_hold_kind": "none",
        }
    }
    out_sb = validate_and_enforce_owner_rules(
        {
            "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
            "confirmed_disqualifier": "confirmed_unheld_restricted_set_aside_only",
            "supporting_evidence": [
                {"source": "metadata", "fact": "Total Small Business Set-Aside (FAR 19.5)", "rule_ref": "rule_1"}
            ],
            "unresolved_questions": [],
            "next_research_action": "none_rejected",
        },
        ctx_sb,
    )
    assert out_sb["classification"] == TIER_NEEDS_M3_INVESTIGATION
    assert out_sb["confirmed_disqualifier"] is None

    # Unspecified CSV set-aside where attachment explicitly confirms SDVOSB-only -> REJECT allowed!
    ctx_sdvosb_att = {
        "metadata": {
            "notice_id": "SOLSDV1",
            "title": "Walk-In Coolers",
            "set_aside": "",
            "calendar_days_remaining": 10,
            "public_attachment_count_csv": 1,
            "extracted_docs_count": 1,
            "failed_or_unextracted_docs_count": 0,
            "step2_hold_kind": "none",
        }
    }
    out_sdv = validate_and_enforce_owner_rules(
        {
            "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
            "confirmed_disqualifier": "confirmed_unheld_restricted_set_aside_only",
            "supporting_evidence": [
                {"source": "attachment:RFQ.pdf", "fact": "100% SDVOSB set-aside under VAAR 852.219-73.", "rule_ref": "rule_1"}
            ],
            "unresolved_questions": [],
            "next_research_action": "none_rejected",
        },
        ctx_sdvosb_att,
    )
    assert out_sdv["classification"] == TIER_REJECT_CONFIRMED_DISQUALIFIER
    assert out_sdv["confirmed_disqualifier"] == "confirmed_unheld_restricted_set_aside_only"


def test_step3_all_six_tiers_progressive_queue_and_history_preserved(tmp_path, monkeypatch):
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        # Pre-seed an opportunity with completed historical + supplier + dual_pass evidence (must reuse at $0!).
        opp_dp = Opportunity(
            external_key="sam_notice:SOLDONE01",
            solicitation_number="SOLDONE01",
            title="Already Dual-Pass Verified Filters",
            display_title="Already Dual-Pass Verified Filters",
            buyer_name="US Navy",
            source_key="sam_gov",
            official_url="https://sam.gov/opp/11111111111111111111111111111111/view",
            status="saved",
            raw_evidence={
                "dual_pass": {"complete": True, "verdict": "PROCEED"},
                "historical_research": {"at": "2026-12-10T00:00:00Z", "awards": [{"unit_price": 85.0}]},
                "supplier_research": {"at": "2026-12-11T00:00:00Z", "match_count": 4},
            },
        )
        db.add(opp_dp)
        db.commit()

        csv_path = _write_csv(
            tmp_path / "six_tiers.csv",
            [
                _row("SOLHIGH01", title="Commercial Centrifugal Pumps QTY 40", deadline="2026-12-26", att_count="1"),
                _row("SOLMED02", title="Industrial Hose Couplings", deadline="2026-12-27", att_count="1"),
                _row("SOLLOW03", title="Small Office Supplies Pack", deadline="2026-12-28", att_count="1"),
                _row("SOLINV04", title="Unclear Equipment Package", deadline="2026-12-29", att_count="1"),
                _row("SOLPIEE05", title="Navy Valve PIEE Only", deadline="2026-12-30", att_count="1"),
                _row("SOLREJ06", title="Janitorial Custodial Services", deadline="2026-12-31", att_count="1"),
                _row("SOLDONE01", title="Already Dual-Pass Verified Filters", deadline="2027-01-02", att_count="0"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        hex_map = {
            "SOLHIGH01": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "SOLMED02": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "SOLLOW03": "cccccccccccccccccccccccccccccccc",
            "SOLINV04": "dddddddddddddddddddddddddddddddd",
            "SOLPIEE05": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            "SOLREJ06": "ffffffffffffffffffffffffffffffff",
        }

        def fake_pub(needed):
            return {"ok": True, "mapped": {k: v for k, v in hex_map.items() if k in needed}, "matched": len(needed)}

        def fake_list(hx):
            if hx == hex_map["SOLPIEE05"]:
                return {
                    "ok": True,
                    "status_code": 200,
                    "resources": [
                        {
                            "resourceId": "r_piee",
                            "type": "link",
                            "uri": "https://piee.eb.mil/sol/xhtml/unauth/search/oppMgmtLink.xhtml",
                            "description": "PIEE Solicitation Module Link",
                        }
                    ],
                }
            return {
                "ok": True,
                "status_code": 200,
                "resources": [{"resourceId": f"r_{hx[:6]}", "name": f"SF1449_{hx[:6]}.txt", "accessLevel": "public"}],
            }

        def fake_dl(*, notice_id, resource_id, filename="", attachment_meta=None):
            p = data_dir / f"{notice_id}_{resource_id}.txt"
            p.write_bytes(f"SF1449 {notice_id} FIRM FIXED PRICE DELIVERY DESTINATION DENVER CO.".encode("utf-8"))
            return {"ok": True, "status_code": 200, "path": str(p), "reused": False}

        # Run Step 2 first so public docs are downloaded & extracted and SOLPIEE05 is flagged hold_owner_action.
        run_batch_document_acquisition(
            db,
            batch_id,
            max_items=20,
            allow_ocr=False,
            stream_public_extract_fn=fake_pub,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
            commit=True,
        )

        ai_calls: list[str] = []

        def fake_ai(*, system_prompt, user_prompt, model, max_output_tokens=500):
            import json as _json

            payload = _json.loads(user_prompt)
            nid = payload["metadata"]["notice_id"]
            ai_calls.append(nid)
            mapping = {
                "SOLHIGH01": {
                    "classification": TIER_HIGH_PRIORITY,
                    "confidence": 0.91,
                    "commercial_promise_score": 92,
                    "supporting_evidence": [{"source": "attachment:SF1449", "fact": "40 commercial pumps, FOB destination.", "rule_ref": "rule_7"}],
                    "unresolved_questions": ["Verify supplier quote and lead time"],
                    "next_research_action": "deep_research_dual_pass",
                    "rationale": "Strong commercial product fit with firm quantity.",
                },
                "SOLMED02": {
                    "classification": TIER_MEDIUM_PRIORITY,
                    "confidence": 0.78,
                    "commercial_promise_score": 68,
                    "supporting_evidence": [{"source": "attachment:SF1449", "fact": "Commercial hose couplings.", "rule_ref": "scope"}],
                    "unresolved_questions": ["Confirm brand equivalence"],
                    "next_research_action": "verify_firm_quantity_and_pricing",
                    "rationale": "Plausible commercial supply opportunity.",
                },
                "SOLLOW03": {
                    "classification": TIER_LOW_PRIORITY,
                    "confidence": 0.72,
                    "commercial_promise_score": 25,
                    "supporting_evidence": [{"source": "metadata", "fact": "Small low-dollar office supply pack.", "rule_ref": "rule_8"}],
                    "unresolved_questions": ["Confirm total contract value"],
                    "next_research_action": "defer_after_high_priority",
                    "rationale": "Low expected profit relative to $3,000 target.",
                },
                "SOLINV04": {
                    "classification": TIER_NEEDS_M3_INVESTIGATION,
                    "confidence": 0.65,
                    "commercial_promise_score": 50,
                    "supporting_evidence": [{"source": "metadata", "fact": "Firm vs IDIQ quantity unclear.", "rule_ref": "rule_7"}],
                    "unresolved_questions": ["Confirm guaranteed minimum quantity"],
                    "next_research_action": "verify_firm_quantity_and_pricing",
                    "rationale": "Missing firm quantity requires investigation.",
                },
                "SOLREJ06": {
                    "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
                    "confirmed_disqualifier": "confirmed_pure_service_or_construction_not_product",
                    "confidence": 0.96,
                    "commercial_promise_score": 0,
                    "supporting_evidence": [{"source": "metadata", "fact": "Pure janitorial custodial labor service.", "rule_ref": "scope"}],
                    "unresolved_questions": [],
                    "next_research_action": "none_rejected",
                    "rationale": "Confirmed pure service solicitation, not commercial product resale.",
                },
            }
            return {"ok": True, "data": mapping[nid], "input_tokens": 1200, "output_tokens": 220, "response_id": f"resp_{nid}"}

        res = run_batch_preliminary_qualification(
            db,
            batch_id,
            max_items=20,
            as_of_date=date(2026, 12, 18),
            ai_call_fn=fake_ai,
            commit=True,
        )
        assert res["ok"] is True
        # SOLPIEE05 handled deterministically at $0; SOLDONE01 reused prior dual_pass at $0!
        assert "SOLPIEE05" not in ai_calls
        assert "SOLDONE01" not in ai_calls
        assert res["assessed_ai"] == 5
        assert res["deterministic_owner_holds"] == 1
        assert res["run_cost_usd"] > 0

        vis = res["visibility"]
        cls = vis["classifications"]
        assert cls[TIER_HIGH_PRIORITY] == 1
        assert cls[TIER_MEDIUM_PRIORITY] == 1
        assert cls[TIER_LOW_PRIORITY] == 1
        assert cls[TIER_NEEDS_M3_INVESTIGATION] == 1
        assert cls[TIER_HOLD_OWNER_ACTION] == 1
        assert cls[TIER_REJECT_CONFIRMED_DISQUALIFIER] == 1

        # Progressive queue strictly orders HIGH -> MEDIUM -> INVESTIGATE -> LOW (and excludes HOLD & REJECT!).
        q = query_progressive_research_queue(db, batch_id, limit=20)
        q_nids = [r["notice_id"] for r in q]
        assert q_nids == ["SOLHIGH01", "SOLMED02", "SOLINV04", "SOLLOW03"]

        # Historical research on SOLDONE01 preserved untouched!
        db.refresh(opp_dp)
        assert opp_dp.raw_evidence["historical_research"]["awards"][0]["unit_price"] == 85.0
        assert opp_dp.raw_evidence["supplier_research"]["match_count"] == 4
        assert opp_dp.raw_evidence["dual_pass"]["complete"] is True

        # Overlapping Batch 2 with identical SOLHIGH01 -> 0 duplicate paid AI calls!
        csv_b2 = _write_csv(tmp_path / "overlap_b2.csv", [_row("SOLHIGH01", title="Commercial Centrifugal Pumps QTY 40", deadline="2026-12-26", att_count="1")])
        intake_b2 = ingest_upload_batch(db, csv_b2, reference_date=date(2026, 12, 18), commit=True)
        b2_id = uuid.UUID(intake_b2["batch_id"])
        # Force item back to stage2_docs_ready to test Step 3 fingerprint cache directly.
        b2_item = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == b2_id).first()
        b2_item.stage = "stage2_docs_ready"
        db.commit()

        before_calls = len(ai_calls)
        res_b2 = run_batch_preliminary_qualification(
            db, b2_id, as_of_date=date(2026, 12, 18), ai_call_fn=fake_ai, commit=True
        )
        assert len(ai_calls) == before_calls  # ZERO duplicate paid AI calls!
        assert res_b2["reused_cached"] == 1
        assert res_b2["run_cost_usd"] == 0.0
    finally:
        db.close()
        eng.dispose()


def test_step3_daily_and_monthly_budget_caps_and_cross_day_resumption(tmp_path, monkeypatch):
    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        csv_path = _write_csv(
            tmp_path / "resume.csv",
            [
                _row("SOLRES01", deadline="2026-12-25", att_count="0"),
                _row("SOLRES02", deadline="2026-12-26", att_count="0"),
                _row("SOLRES03", deadline="2026-12-27", att_count="0"),
                _row("SOLRES04", deadline="2026-12-28", att_count="0"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        # Seed $1.4993 already spent on Day 1 (2026-12-18) so only 1 item fits under $1.50 preferred!
        db.add(
            ResearchSpendEvent(
                spend_date=date(2026, 12, 18),
                objective="prior_day1_work",
                model="gpt-4o-mini",
                status="committed",
                estimated_cost_usd=1.4993,
            )
        )
        db.commit()

        called_ids: list[str] = []

        def fake_ai(*, system_prompt, user_prompt, model, max_output_tokens=500):
            import json as _json

            nid = _json.loads(user_prompt)["metadata"]["notice_id"]
            called_ids.append(nid)
            return {
                "ok": True,
                "data": {
                    "classification": TIER_MEDIUM_PRIORITY,
                    "confidence": 0.8,
                    "commercial_promise_score": 65,
                    "supporting_evidence": [{"source": "metadata", "fact": "Commercial pump supply.", "rule_ref": "scope"}],
                    "unresolved_questions": ["Verify supplier pricing"],
                    "next_research_action": "verify_firm_quantity_and_pricing",
                    "rationale": "Commercial product supply.",
                },
                "input_tokens": 1000,
                "output_tokens": 200,
                "response_id": f"r_{nid}",
            }

        # Day 1 run: hits $1.50 preferred ceiling cleanly and pauses with remaining items!
        r_day1 = run_batch_preliminary_qualification(
            db,
            batch_id,
            max_items=10,
            as_of_date=date(2026, 12, 18),
            respect_preferred_cap=True,
            ai_call_fn=fake_ai,
            commit=True,
        )
        assert r_day1["stopped_reason"] == "daily_preferred_ceiling_reached"
        assert r_day1["assessed_ai"] == 1
        assert r_day1["visibility"]["unassessed_remaining"] == 3

        # Re-running on Day 1 stays stopped with 0 duplicate calls!
        r_day1_again = run_batch_preliminary_qualification(
            db, batch_id, max_items=10, as_of_date=date(2026, 12, 18), ai_call_fn=fake_ai, commit=True
        )
        assert r_day1_again["stopped_reason"] == "daily_preferred_ceiling_reached"
        assert r_day1_again["assessed_ai"] == 0

        # Resume on Day 2 (2026-12-19): completes ONLY the 3 remaining items (ZERO duplicate calls on SOLRES01)!
        r_day2 = run_batch_preliminary_qualification(
            db, batch_id, max_items=10, as_of_date=date(2026, 12, 19), ai_call_fn=fake_ai, commit=True
        )
        assert r_day2["stopped_reason"] is None
        assert r_day2["assessed_ai"] == 3
        assert r_day2["visibility"]["assessed_total"] == 4
        assert r_day2["visibility"]["unassessed_remaining"] == 0
        assert len(called_ids) == 4
        assert len(set(called_ids)) == 4  # Every item paid ONCE across day boundary!

        # Verify $60 monthly ceiling hard stop even on a fresh day!
        csv_m = _write_csv(tmp_path / "monthly.csv", [_row("SOLMO99", deadline="2026-12-30", att_count="0")])
        intake_m = ingest_upload_batch(db, csv_m, reference_date=date(2026, 12, 20), commit=True)
        m_batch_id = uuid.UUID(intake_m["batch_id"])
        db.add(
            ResearchSpendEvent(
                spend_date=date(2026, 12, 10),
                objective="month_fill",
                model="gpt-4o-mini",
                status="committed",
                estimated_cost_usd=59.9999,
            )
        )
        db.commit()
        r_mo = run_batch_preliminary_qualification(
            db, m_batch_id, as_of_date=date(2026, 12, 20), ai_call_fn=fake_ai, commit=True
        )
        assert r_mo["stopped_reason"] == "monthly_ceiling_reached"
        assert r_mo["assessed_ai"] == 0
    finally:
        db.close()
        eng.dispose()
