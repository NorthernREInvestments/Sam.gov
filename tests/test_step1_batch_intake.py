"""Step 1 unit & integration tests — Batch Schema, Intake, Deduplication,
Conservative Screening, Historical Isolation, and Owner Rule Rulings.
"""

from __future__ import annotations

import csv
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from m3.models import (
    Base,
    Opportunity,
    PackageDocument,
    SolicitationPackage,
    UploadBatch,
    UploadBatchItem,
)
from m3.policy import owner_rules as rules
from m3.research import batch_intake as bi


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    # Create only tables needed by Step 1 (all models on Base compile cleanly on SQLite).
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    sess = Session()
    try:
        yield sess
    finally:
        sess.close()
        engine.dispose()


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    headers = [
        " Contracting Office",  # intentional leading space matching real SAM.gov export
        "Procurement AAC Code",
        "Sub Tier Code",
        "Sub Tier Name",
        "Notice ID",
        "Contract Opportunity Type",
        "Opportunity Title",
        "Description",
        "Current Response Date",
        "Current Set Aside",
        "Initiative",
        "NAICS",
        "PSC",
        "Place of Performance - Country",
        "Place of Performance - Zip",
        "Place of Performance - City",
        "Place of Performance - State",
        "Interested Vendor List (IVL) Enabled",
        "Package Attachment Count (Public)",
        "POC Name",
        "POC Email",
        "Unique Entity ID",
        "Legal Business Name",
        "Last Published Date",
        "Inactive Date",
        "Last Updated Date",
        "Status",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers)
        w.writeheader()
        for r in rows:
            full = {h: "" for h in headers}
            for k, v in r.items():
                if k == "Contracting Office":
                    full[" Contracting Office"] = v
                elif k in full:
                    full[k] = v
            w.writerow(full)
    return path


def test_owner_rules_codified_faithfully():
    assert rules.UNRESTRICTED_FEDERAL_ACCEPTABLE is True
    assert rules.SMALL_BUSINESS_SET_ASIDE_PREFERENCE is True
    assert rules.MIN_CALENDAR_DAYS_BEFORE_CLOSE == 4
    assert rules.BID_READY_PRETAX_PROFIT_MIN_USD == Decimal("3000")
    assert rules.HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED is False
    assert rules.TRACK_A_FINANCED_HARD_FLOOR_USD is None
    assert rules.TRACK_B_CREDIT_HARD_FLOOR_USD is None
    assert rules.MAX_OWNER_CASH_BEFORE_GOV_PAYMENT_USD == Decimal("0")

    sb = rules.classify_set_aside("Total Small Business Set-Aside (FAR 19.5)")
    assert sb["acceptable"] is True and sb["preferred"] is True

    unr = rules.classify_set_aside("Unrestricted")
    assert unr["acceptable"] is True and unr["preferred"] is False

    hub = rules.classify_set_aside("HUBZone Set-Aside", held_programs={"small_business"})
    assert hub["category"] == "restricted_program_unheld"
    assert hub["requires_verification"] is True


def test_dibbs_batch_adapters_remain_deferred():
    with pytest.raises(bi.DeferredSourceError):
        bi.get_batch_adapter("dibbs_txt")
    with pytest.raises(bi.DeferredSourceError):
        bi.get_batch_adapter("dibbs_archive")


def test_conservative_screening_enforces_4_day_rule_and_no_unsupported_rejects(tmp_path: Path, db):
    csv_path = _write_csv(
        tmp_path / "screen_test.csv",
        [
            # Exactly 4 calendar days from 2026-12-18 -> Dec 22 -> ACTIONABLE (SB preferred -> Band 1)
            {
                "Contracting Office": "DLA LAND AND MARITIME",
                "Notice ID": "SOL-4DAY-SB",
                "Contract Opportunity Type": "Combined Synopsis/Solicitation",
                "Opportunity Title": "VALVE, GLOBE, BRONZE",
                "Current Response Date": "Dec 22, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "NAICS": "Industrial Valve Manufacturing",
                "PSC": "VALVES",
                "Place of Performance - Country": "USA",
                "Package Attachment Count (Public)": "3",
                "Status": "active",
            },
            # Unrestricted federal solicitation -> ACCEPTABLE (Owner Rule 1), lower score than SB
            {
                "Contracting Office": "US ARMY",
                "Notice ID": "SOL-UNRESTRICTED",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "PIPE FITTINGS ASSORTMENT",
                "Current Response Date": "Dec 25, 2026",
                "Current Set Aside": "Unrestricted",
                "NAICS": "Fabricated Pipe and Pipe Fitting Manufacturing",
                "PSC": "PIPE, TUBING, HOSE, AND FITTINGS",
                "Place of Performance - Country": "USA",
                "Package Attachment Count (Public)": "2",
                "Status": "active",
            },
            # Service NAICS+PSC + non-US POP + clause mentions -> NEVER hard-rejected in Stage 1!
            {
                "Contracting Office": "NAVFAC",
                "Notice ID": "SOL-SIGNALS-ONLY",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "Custodial Janitorial Renovation Services",
                "Description": "Mentions FAR 52.209-3 first article, origin inspection, DD 2345, PIEE, IDIQ, dealer license.",
                "Current Response Date": "Dec 28, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "NAICS": "Commercial and Institutional Building Construction",
                "PSC": "MAINTENANCE OF HOSPITALS AND INFIRMARIES",
                "Place of Performance - Country": "JPN",
                "Package Attachment Count (Public)": "1",
                "Status": "active",
            },
            # 3 calendar days from 2026-12-18 -> Dec 21 -> EXCLUDED (<4 cal days)
            {
                "Notice ID": "SOL-3DAY-CLOSE",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "BOLT, MACHINE",
                "Current Response Date": "Dec 21, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Status": "active",
            },
            # Presolicitation -> EXCLUDED (non-solicitation notice type)
            {
                "Notice ID": "SOL-PRESOL",
                "Contract Opportunity Type": "Presolicitation",
                "Opportunity Title": "FUTURE VALVE BUY",
                "Current Response Date": "Jan 15, 2027",
                "Status": "active",
            },
            # Duplicate of SOL-4DAY-SB -> collapsed cleanly
            {
                "Notice ID": "SOL-4DAY-SB",
                "Contract Opportunity Type": "Combined Synopsis/Solicitation",
                "Opportunity Title": "VALVE, GLOBE, BRONZE",
                "Current Response Date": "Dec 22, 2026",
                "Package Attachment Count (Public)": "1",
                "Status": "active",
            },
            # Missing key -> audited, not silently swallowed
            {
                "Notice ID": "",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "ROW WITHOUT NOTICE ID",
                "Current Response Date": "Dec 28, 2026",
                "Status": "active",
            },
            # Award Notice -> kept as award_intel
            {
                "Notice ID": "AWD-001",
                "Contract Opportunity Type": "Award Notice",
                "Opportunity Title": "AWARDED VALVES",
                "Status": "active",
            },
        ],
    )

    res = bi.ingest_upload_batch(
        db,
        csv_path,
        reference_date=date(2026, 12, 18),
        is_shadow=False,
        persist_new_opportunities=True,
    )
    assert res["ok"] is True
    c = res["counts"]
    assert c["total_rows_in_file"] == 8
    assert c["unique_solicitations"] == 5
    assert c["duplicates_collapsed_in_file"] == 1
    assert c["missing_key_rows"] == 1
    assert c["award_intel_rows"] == 1
    assert c["actionable_total"] == 3

    items = {i.notice_id: i for i in db.query(UploadBatchItem).all()}
    # 4-day SB preferred > Unrestricted > Service/JPN/Clause-mention (still actionable, Band 3)
    assert items["SOL-4DAY-SB"].stage1_result == "actionable"
    assert items["SOL-4DAY-SB"].buyer_name == "DLA LAND AND MARITIME"
    assert items["SOL-4DAY-SB"].duplicate_rows_collapsed == 1
    assert items["SOL-UNRESTRICTED"].stage1_result == "actionable"
    assert items["SOL-4DAY-SB"].priority_score > items["SOL-UNRESTRICTED"].priority_score

    sig_item = items["SOL-SIGNALS-ONLY"]
    assert sig_item.stage1_result == "actionable"  # NEVER rejected on NAICS/PSC/title/country/clauses
    assert sig_item.priority_band == 3
    assert sig_item.pop_country == "JPN"
    assert len(sig_item.priority_signals_json["clause_mentions"]) == 6

    # Objective exclusions only
    assert items["SOL-3DAY-CLOSE"].stage1_result == "excluded"
    assert items["SOL-3DAY-CLOSE"].stage1_reason == "closes_within_4_calendar_days"
    assert items["SOL-PRESOL"].stage1_result == "excluded"
    assert items["SOL-PRESOL"].stage1_reason == "non_actionable_notice_type:Presolicitation"


def test_historical_isolation_evidence_reuse_amendments_and_duplicate_upload(tmp_path: Path, db):
    # Pre-existing unrelated historical opportunity + pre-existing researched opportunity
    hist_unrelated = Opportunity(
        external_key="sam_notice:OLDLEGACY999",
        solicitation_number="OLD-LEGACY-999",
        title="LEGACY UNRELATED BACKLOG ITEM",
        buyer_name="OLD AGENCY",
        source_key="sam_gov",
        status="saved",
        raw_evidence={"dual_pass": {"complete": False}},
    )
    existing_researched = Opportunity(
        external_key="sam_notice:REUSE100",
        solicitation_number="REUSE-100",
        title="PUMP, HYDRAULIC",
        buyer_name="US NAVY",
        source_key="sam_gov",
        deadline_at=datetime(2026, 12, 26, 23, 59, 59, tzinfo=timezone.utc),
        set_aside="Total Small Business Set-Aside (FAR 19.5)",
        status="saved",
        readiness_stage="product_verified",
        raw_evidence={
            "dual_pass": {"complete": True, "segments_total": 4},
            "supplier_research": {"match_count": 3},
            "package_retrieval": {"ok": True, "downloaded_count": 2},
        },
    )
    db.add_all([hist_unrelated, existing_researched])
    db.flush()
    pkg = SolicitationPackage(
        identity_key="pkg-reuse-100",
        opportunity_id=existing_researched.id,
        solicitation_number="REUSE-100",
        title="PUMP, HYDRAULIC",
    )
    db.add(pkg)
    db.flush()
    db.add(
        PackageDocument(
            package_id=pkg.id,
            source_url="https://sam.gov/api/prod/opps/v3/opportunities/resources/files/rfp/download",
            source_url_hash="urlhash123",
            original_filename="rfp.pdf",
            download_status="downloaded",
            content_hash="abc123",
        )
    )
    db.commit()

    # Batch 1: contains REUSE-100 (unchanged) + BRAND-NEW-1
    b1_path = _write_csv(
        tmp_path / "batch1.csv",
        [
            {
                "Notice ID": "REUSE-100",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "PUMP, HYDRAULIC",
                "Current Response Date": "Dec 26, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "NAICS": "Pump Manufacturing",
                "Package Attachment Count (Public)": "2",
                "Status": "active",
            },
            {
                "Notice ID": "BRAND-NEW-1",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "HOSE ASSEMBLY",
                "Current Response Date": "Dec 27, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "NAICS": "Rubber and Plastics Hoses and Belting Manufacturing",
                "Package Attachment Count (Public)": "1",
                "Status": "active",
            },
        ],
    )
    r1 = bi.ingest_upload_batch(db, b1_path, reference_date=date(2026, 12, 18))
    assert r1["duplicate_file_skipped"] is False

    # Re-uploading identical file is a clean no-op
    r1_dup = bi.ingest_upload_batch(db, b1_path, reference_date=date(2026, 12, 18))
    assert r1_dup["duplicate_file_skipped"] is True

    # Historical isolation: query_active_batch_items NEVER returns OLD-LEGACY-999
    active_items = bi.query_active_batch_items(db, limit=50)
    active_ids = {i.notice_id for i in active_items}
    assert active_ids == {"REUSE-100", "BRAND-NEW-1"}
    assert "OLD-LEGACY-999" not in active_ids
    # Historical row untouched in DB
    assert db.query(Opportunity).filter_by(solicitation_number="OLD-LEGACY-999").first() is not None

    # Evidence reuse & non-reset: REUSE-100 keeps dual_pass intact and advances directly to stage4_deep_research
    reuse_item = next(i for i in active_items if i.notice_id == "REUSE-100")
    assert reuse_item.import_disposition == "unchanged_reused"
    assert reuse_item.opportunity_id == existing_researched.id
    assert reuse_item.existing_evidence_json["dual_pass_complete"] is True
    assert reuse_item.existing_evidence_json["doc_count"] == 2
    assert reuse_item.stage == bi.STAGE_DEEP_RESEARCH
    db.refresh(existing_researched)
    assert existing_researched.raw_evidence["dual_pass"]["complete"] is True

    # Batch 2: REUSE-100 amended (new deadline + new attachment count) -> detected without wiping existing docs
    b2_path = _write_csv(
        tmp_path / "batch2.csv",
        [
            {
                "Notice ID": "REUSE-100",
                "Contract Opportunity Type": "Solicitation",
                "Opportunity Title": "PUMP, HYDRAULIC",
                "Current Response Date": "Dec 30, 2026",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "NAICS": "Pump Manufacturing",
                "Package Attachment Count (Public)": "3",
                "Status": "active",
            },
        ],
    )
    r2 = bi.ingest_upload_batch(db, b2_path, reference_date=date(2026, 12, 18))
    b2_item = (
        db.query(UploadBatchItem)
        .filter_by(batch_id=uuid.UUID(r2["batch_id"]), notice_id="REUSE-100")
        .first()
    )
    assert b2_item is not None
    assert b2_item.import_disposition == "amended"
    assert "deadline_at" in b2_item.amendment_changes_json
    assert "public_attachment_count" in b2_item.amendment_changes_json
    assert b2_item.stage == bi.STAGE_DOCS_PENDING
    assert b2_item.existing_evidence_json["dual_pass_complete"] is True


def test_full_dec17_csv_replay_vs_live_when_present(db):
    dec17 = Path(r"C:\Users\M_gra\OneDrive\Desktop\12-17-26.csv")
    if not dec17.is_file():
        pytest.skip("Owner Dec 17 CSV not present on this machine")

    replay = bi.ingest_upload_batch(
        db,
        dec17,
        reference_date=date(2026, 12, 17),
        is_shadow=True,
        persist_new_opportunities=False,
    )
    live = bi.ingest_upload_batch(
        db,
        dec17,
        reference_date=date(2026, 12, 18),
        is_shadow=True,
        persist_new_opportunities=False,
    )
    assert replay["counts"]["total_rows_in_file"] == 2084
    assert live["counts"]["total_rows_in_file"] == 2084
    assert replay["counts"]["unique_solicitations"] == 2013
    assert live["counts"]["unique_solicitations"] == 2013
    # Shadow batches must create zero Opportunity rows and stay invisible to active queue
    assert db.query(Opportunity).count() == 0
    assert bi.query_active_batch_items(db, limit=50) == []
    # Live (Dec 18) has strictly fewer or equal actionable rows than Dec 17 replay due to 4-day window
    assert live["counts"]["actionable_total"] <= replay["counts"]["actionable_total"]
