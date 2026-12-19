"""Tests for Option B — Step 2: Attachment Acquisition & Phase 2 Extraction.

Runs cleanly against either SQLite (default) or an isolated PostgreSQL database
when ``TEST_POSTGRES_URL`` is set in the environment.
"""

from __future__ import annotations

import hashlib
import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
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


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"
from m3.models import (
    Base,
    Opportunity,
    PackageDocument,
    ResearchSpendEvent,
    SolicitationPackage,
    UploadBatch,
    UploadBatchItem,
)
from m3.policy.owner_rules import (
    HOLD_KIND_NEEDS_M3_INVESTIGATION,
    HOLD_KIND_NONE,
    HOLD_KIND_OWNER_ACTION,
    MAX_DOC_ACQUISITION_RETRIES,
    SAM_KEYED_DAILY_LIMIT,
)
from m3.research import documents as doc_extract
from m3.research import sam_budget
from m3.research.batch_documents import (
    acquire_documents_for_batch_item,
    batch_document_visibility,
    classify_resource_access,
    detect_amendment_provenance,
    run_batch_document_acquisition,
    select_next_batch_items_for_docs,
)
from m3.research.batch_intake import (
    STAGE_DOCS_PENDING,
    STAGE_DOCS_READY,
    ingest_upload_batch,
)


def _make_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated DB session (PostgreSQL if TEST_POSTGRES_URL is set, else SQLite)."""
    data_dir = tmp_path / "m3_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("M3_DATA_ROOT", str(data_dir))
    # Prove 100/day ceiling is strictly enforced even if env asks for 500/day.
    monkeypatch.setenv("SAM_DAILY_API_BUDGET", "500")
    monkeypatch.setenv("SAM_API_CALL_LIMIT", "500")
    monkeypatch.setenv("SAM_DAILY_CALL_BUDGET", "500")
    get_settings.cache_clear()
    sam_budget._USED_CACHE.clear()

    pg_url = (os.getenv("TEST_POSTGRES_URL") or "").strip()
    if pg_url:
        eng = create_engine(pg_url, future=True)
        # Wipe schema cleanly in the isolated test PG database between tests.
        with eng.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(eng)
        _ensure_columns(eng)
    else:
        db_file = tmp_path / "step2_test.db"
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
    import csv

    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})
    return path


def _sample_row(
    notice_id: str,
    *,
    title: str = "Industrial Valve Supply",
    deadline: str = "2026-12-30",
    set_aside: str = "Total Small Business Set-Aside (FAR 19.5)",
    att_count: str = "2",
    description: str = "Firm fixed price delivery of 500 valves.",
) -> dict[str, str]:
    return {
        "Notice ID": notice_id,
        "Title": title,
        "Contract Opportunity Type": "Solicitation",
        "Active/Inactive": "Active",
        "Current Response Date": deadline,
        "Set Aside": set_aside,
        "NAICS": "332911 - Industrial Valve Manufacturing",
        "PSC": "4820 - VALVES, NONPOWERED",
        "Department/Ind.Agency": "DEPT OF DEFENSE",
        "Sub-Tier": "DEPT OF THE ARMY",
        " Contracting Office": "W6QM MICC",
        "Place of Performance - Country": "USA",
        "Place of Performance - State": "CO",
        "Package Attachment Count (Public)": att_count,
        "Description": description,
    }


def test_provenance_and_access_classification():
    p_base = detect_amendment_provenance(filename="SF1449_Solicitation.pdf")
    assert p_base["is_amendment"] is False
    assert p_base["document_type"] == "solicitation"

    p_amend = detect_amendment_provenance(filename="W912-Amendment-0001.pdf")
    assert p_amend["is_amendment"] is True
    assert p_amend["version_label"] == "Amend 0001"
    assert p_amend["document_type"] == "amendment"

    p_mod = detect_amendment_provenance(filename="Mod_P0002_Specs.pdf")
    assert p_mod["is_amendment"] is True
    assert p_mod["version_label"] == "Mod P0002"

    c_jcp = classify_resource_access({"name": "Drawing_TDP_DD2345_Export_Controlled.pdf"})
    assert c_jcp["accessible"] is False
    assert c_jcp["genuine_restriction"] is True
    assert c_jcp["hold_kind"] == HOLD_KIND_OWNER_ACTION
    assert c_jcp["retryable"] is False

    c_piee = classify_resource_access({"name": "Submit via piee.eb.mil portal"})
    assert c_piee["genuine_restriction"] is True
    assert c_piee["hold_kind"] == HOLD_KIND_OWNER_ACTION

    c_403 = classify_resource_access({"name": "Public.pdf"}, status_code=403)
    assert c_403["genuine_restriction"] is True
    assert c_403["hold_kind"] == HOLD_KIND_OWNER_ACTION
    assert c_403["retryable"] is False

    c_503 = classify_resource_access({"name": "Public.pdf"}, status_code=503)
    assert c_503["genuine_restriction"] is False
    assert c_503["hold_kind"] == HOLD_KIND_NEEDS_M3_INVESTIGATION
    assert c_503["retryable"] is True


def test_step2_free_hex_resolve_download_cache_reuse_and_history_preserved(tmp_path, monkeypatch):
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        # Seed pre-existing Opportunity with valuable historical + supplier + dual_pass evidence
        # AND an existing valid downloaded document on disk.
        existing_file = data_dir / "existing_sf1449.txt"
        existing_bytes = b"SOLICITATION SF1449 FIRM QUANTITY 250 EACH DELIVERY TO DENVER CO."
        existing_file.write_bytes(existing_bytes)
        existing_sha = hashlib.sha256(existing_bytes).hexdigest()

        opp_hist = Opportunity(
            external_key="sam_notice:SOLHIST001",
            solicitation_number="SOLHIST001",
            title="Historical Valve Contract",
            display_title="Historical Valve Contract",
            buyer_name="US Army",
            source_key="sam_gov",
            official_url="https://sam.gov/opp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/view",
            status="saved",
            raw_evidence={
                "historical_research": {"at": "2026-12-10T00:00:00Z", "awards": [{"unit_price": 42.50}]},
                "supplier_research": {"at": "2026-12-11T00:00:00Z", "match_count": 3},
                "worth_reviewing_commercial": True,
            },
        )
        db.add(opp_hist)
        db.flush()

        pkg_hist = SolicitationPackage(
            identity_key="sam:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            opportunity_id=opp_hist.id,
            external_key="sam_notice:SOLHIST001",
            solicitation_number="SOLHIST001",
            title="Historical Valve Contract",
            package_status="COMPLETE",
        )
        db.add(pkg_hist)
        db.flush()
        db.add(
            PackageDocument(
                package_id=pkg_hist.id,
                source_url="https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r_hist/download",
                source_url_hash=hashlib.sha256(
                    b"https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r_hist/download"
                ).hexdigest(),
                original_filename="SF1449_Existing.txt",
                download_status="downloaded",
                extraction_status="pending",
                file_format="txt",
                file_size=len(existing_bytes),
                content_hash=existing_sha,
                storage_path=str(existing_file),
            )
        )
        db.commit()

        # Ingest batch containing:
        # 1) SOLHIST001 (existing doc on disk, already has hex, historical evidence must be preserved!)
        # 2) SOLNEW002 (resolved via FREE public daily extract, has base doc + Amendment 0001)
        # 3) SOLKEY003 (not in public daily extract -> resolved via keyed fallback, respecting 100/day cap)
        csv_path = _write_csv(
            tmp_path / "batch1.csv",
            [
                _sample_row("SOLHIST001", title="Historical Valve Contract", att_count="1"),
                _sample_row("SOLNEW002", title="New Pump Supply", deadline="2026-12-26", att_count="2"),
                _sample_row("SOLKEY003", title="Keyed Fallback Item", deadline="2026-12-29", att_count="1"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        # Track calls to prove free-first & zero duplicate downloads/extractions.
        list_calls: list[str] = []
        dl_calls: list[tuple[str, str]] = []
        extract_calls: list[str] = []

        def fake_public_extract(needed: set[str]) -> dict:
            mapped = {}
            if "SOLNEW002" in needed:
                mapped["SOLNEW002"] = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            return {"ok": True, "mapped": mapped, "matched": len(mapped), "rows_scanned": 50000, "api_credits": 0}

        def fake_keyed(sol: str) -> dict:
            if sol == "SOLKEY003":
                return {"found": True, "hex_notice_id": "cccccccccccccccccccccccccccccccc", "source": "keyed_mock"}
            return {"found": False, "hex_notice_id": None}

        def fake_list(hx: str) -> dict:
            list_calls.append(hx)
            if hx == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":
                return {
                    "ok": True,
                    "status_code": 200,
                    "resources": [
                        {"resourceId": "res_base", "name": "SF1449_Pump_Solicitation.txt", "accessLevel": "public"},
                        {"resourceId": "res_amend1", "name": "Amendment_0001_QA.txt", "accessLevel": "public"},
                    ],
                }
            if hx == "cccccccccccccccccccccccccccccccc":
                return {
                    "ok": True,
                    "status_code": 200,
                    "resources": [
                        # Identical bytes to existing_sf1449.txt to prove cross-opportunity Phase 2 cache reuse!
                        {"resourceId": "res_dup_bytes", "name": "Duplicate_Boilerplate.txt", "accessLevel": "public"},
                    ],
                }
            return {"ok": True, "status_code": 200, "resources": []}

        def fake_download(*, notice_id: str, resource_id: str, filename: str = "", attachment_meta=None) -> dict:
            dl_calls.append((notice_id, resource_id))
            p = data_dir / f"dl_{notice_id}_{resource_id}_{filename}"
            if resource_id == "res_base":
                p.write_bytes(b"SF1449 BASE PUMP SOLICITATION QTY 100 EA FIRM FIXED PRICE.")
            elif resource_id == "res_amend1":
                p.write_bytes(b"AMENDMENT 0001 ANSWERS TO VENDOR QUESTIONS EXTENDS DELIVERY.")
            elif resource_id == "res_dup_bytes":
                p.write_bytes(existing_bytes)
            return {"ok": True, "status_code": 200, "path": str(p), "reused": False}

        orig_extract = doc_extract.extract_document_pages_cached

        def counting_extract(data: bytes, **kwargs):
            extract_calls.append(hashlib.sha256(data).hexdigest())
            return orig_extract(data, **kwargs)

        res = run_batch_document_acquisition(
            db,
            batch_id,
            max_items=20,
            use_public_daily_extract=True,
            allow_keyed_fallback=True,
            max_keyed_calls=5,
            allow_ocr=False,
            stream_public_extract_fn=fake_public_extract,
            keyed_resolve_fn=fake_keyed,
            list_resources_fn=fake_list,
            download_resource_fn=fake_download,
            extract_pages_fn=counting_extract,
            commit=True,
        )
        assert res["ok"] is True
        assert res["resolution"]["resolved_from_public_extract"] == 1
        assert res["resolution"]["resolved_from_keyed"] == 1
        assert res["resolution"]["keyed_calls_spent"] == 1

        # Existing doc on SOLHIST001 was reused with ZERO remote list/download calls!
        assert "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" not in list_calls
        assert len(dl_calls) == 3  # res_base, res_amend1, res_dup_bytes

        # Duplicate boilerplate bytes on SOLKEY003 hit Phase 2 disk cache from SOLHIST001!
        # Only 3 distinct SHA-256 blobs were ever extracted (not 4!).
        assert len(extract_calls) == 3

        # Verify historical evidence on SOLHIST001 was 100% preserved untouched!
        db.refresh(opp_hist)
        assert opp_hist.raw_evidence["historical_research"]["awards"][0]["unit_price"] == 42.50
        assert opp_hist.raw_evidence["supplier_research"]["match_count"] == 3
        assert opp_hist.raw_evidence["worth_reviewing_commercial"] is True
        assert opp_hist.raw_evidence["package_retrieval"]["extracted_count"] == 1

        # Verify amendment provenance on SOLNEW002.
        amend_doc = (
            db.query(PackageDocument)
            .filter(PackageDocument.original_filename == "Amendment_0001_QA.txt")
            .first()
        )
        assert amend_doc is not None
        assert amend_doc.is_amendment is True
        assert amend_doc.version_label == "Amend 0001"
        assert amend_doc.content_hash is not None
        assert amend_doc.retrieved_at is not None

        # Verify all 7 visibility metrics!
        vis = res["visibility"]
        assert vis["attachments_identified"] >= 4
        assert vis["attachments_downloaded"] == 3
        assert vis["existing_documents_reused"] >= 1
        assert vis["documents_extracted"] == 4
        assert vis["documents_extracted_breakdown"]["extraction_cache_reused"] >= 1
        assert vis["documents_inaccessible"] == 0
        assert vis["actual_api_usage"]["sam_free_public_extract_resolved"] == 1
        assert vis["actual_api_usage"]["sam_keyed_calls_batch"] == 1
        assert vis["actual_api_usage"]["sam_keyed_daily_limit"] == SAM_KEYED_DAILY_LIMIT
        assert vis["actual_api_usage"]["openai_spend_batch_usd"] == 0.0
        assert vis["actual_api_usage"]["openai_preferred_daily_usd"] == 1.50
        assert vis["actual_api_usage"]["openai_absolute_daily_usd"] == 2.00
        assert vis["actual_api_usage"]["openai_monthly_ceiling_usd"] == 60.00

        # Verify SpendEvent logged with batch_id.
        ev_count = db.query(ResearchSpendEvent).filter(ResearchSpendEvent.batch_id == batch_id).count()
        assert ev_count == 1
    finally:
        db.close()
        eng.dispose()


def test_step2_access_restriction_hold_vs_bounded_retries_and_100_keyed_cap(tmp_path, monkeypatch):
    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        csv_path = _write_csv(
            tmp_path / "holds_and_retries.csv",
            [
                _sample_row("SOLJCP001", title="Controlled TDP Valve", deadline="2026-12-26", att_count="1"),
                _sample_row("SOL503002", title="Transient Outage Item", deadline="2026-12-27", att_count="1"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        def fake_pub(needed: set[str]) -> dict:
            return {
                "ok": True,
                "mapped": {
                    "SOLJCP001": "11111111111111111111111111111111",
                    "SOL503002": "22222222222222222222222222222222",
                },
                "matched": 2,
                "rows_scanned": 100,
                "api_credits": 0,
            }

        list_attempts: dict[str, int] = {}

        def fake_list(hx: str) -> dict:
            list_attempts[hx] = list_attempts.get(hx, 0) + 1
            if hx == "11111111111111111111111111111111":
                return {
                    "ok": True,
                    "status_code": 200,
                    "resources": [
                        {
                            "resourceId": "r_jcp",
                            "name": "Drawing_Package_JCP_DD2345.pdf",
                            "accessLevel": "controlled",
                        }
                    ],
                }
            return {"ok": False, "status_code": 503, "resources": [], "error": "service_unavailable"}

        t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        # Attempt 1
        run_batch_document_acquisition(
            db, batch_id, now=t0, stream_public_extract_fn=fake_pub, list_resources_fn=fake_list, commit=True
        )
        jcp_item = db.query(UploadBatchItem).filter(UploadBatchItem.notice_id == "SOLJCP001").first()
        retry_item = db.query(UploadBatchItem).filter(UploadBatchItem.notice_id == "SOL503002").first()
        assert jcp_item.hold_kind == HOLD_KIND_OWNER_ACTION
        assert retry_item.hold_kind == HOLD_KIND_NEEDS_M3_INVESTIGATION

        # Within backoff window (t0 + 1 min) -> neither item is eligible!
        assert select_next_batch_items_for_docs(db, batch_id, now=t0 + timedelta(minutes=1)) == []

        # Attempts 2 and 3 after backoff windows -> ONLY SOL503002 retries; SOLJCP001 is NEVER retried!
        for step in (1, 2):
            run_batch_document_acquisition(
                db,
                batch_id,
                now=t0 + timedelta(hours=step * 2),
                stream_public_extract_fn=fake_pub,
                list_resources_fn=fake_list,
                commit=True,
            )

        assert list_attempts["11111111111111111111111111111111"] == 1  # Zero auto-retries on owner hold!
        assert list_attempts["22222222222222222222222222222222"] == MAX_DOC_ACQUISITION_RETRIES

        # Attempt 4 -> retries exhausted, no longer selected!
        assert select_next_batch_items_for_docs(db, batch_id, now=t0 + timedelta(hours=10)) == []

        vis = batch_document_visibility(db, batch_id)
        assert vis["documents_inaccessible"] == 1
        assert vis["documents_inaccessible_breakdown"]["access_restricted_owner_action"] == 1
        assert vis["opportunities_requiring_investigation"] == 2
        assert vis["opportunities_requiring_investigation_breakdown"]["hold_owner_action"] == 1
        assert vis["opportunities_requiring_investigation_breakdown"]["needs_m3_investigation"] == 1
        assert vis["opportunities_requiring_investigation_breakdown"]["retries_exhausted"] == 1

        # Verify hard 100/day keyed SAM ceiling enforcement even if caller asks for more.
        sam_budget.record_spend(sam_budget.KIND_SEARCH, 98, meta={"op": "seed_98"})
        csv_cap = _write_csv(
            tmp_path / "cap_test.csv",
            [_sample_row(f"SOLCAP{i:03d}", att_count="1") for i in range(10)],
        )
        cap_intake = ingest_upload_batch(db, csv_cap, reference_date=date(2026, 12, 18), commit=True)
        cap_batch_id = uuid.UUID(cap_intake["batch_id"])
        keyed_hits = 0

        def fake_keyed_counter(sol: str) -> dict:
            nonlocal keyed_hits
            keyed_hits += 1
            return {"found": False, "hex_notice_id": None}

        cap_res = run_batch_document_acquisition(
            db,
            cap_batch_id,
            max_items=10,
            use_public_daily_extract=False,
            allow_keyed_fallback=True,
            max_keyed_calls=10,
            keyed_resolve_fn=fake_keyed_counter,
            commit=True,
        )
        assert keyed_hits == 2  # Stopped strictly at 100/day (98 + 2 = 100)!
        assert cap_res["resolution"]["keyed_calls_spent"] == 2
        assert cap_res["resolution"]["keyed_cap_blocked"] == 8
        assert cap_res["resolution"]["sam_keyed_remaining_today"] == 0
    finally:
        db.close()
        eng.dispose()


def test_step2_overlapping_batches_prevent_duplicate_processing_but_amendments_fetch_new_docs(tmp_path, monkeypatch):
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        # Batch A ingests & finishes Step 2 for SOLOVER01.
        csv_a = _write_csv(
            tmp_path / "batch_a.csv",
            [_sample_row("SOLOVER01", title="Pump Assembly", deadline="2026-12-28", att_count="1")],
        )
        intake_a = ingest_upload_batch(db, csv_a, reference_date=date(2026, 12, 18), commit=True)
        batch_a_id = uuid.UUID(intake_a["batch_id"])

        dl_log: list[str] = []

        def pub_a(needed):
            return {"ok": True, "mapped": {"SOLOVER01": "dddddddddddddddddddddddddddddddd"}, "matched": 1}

        def list_a(hx):
            return {
                "ok": True,
                "status_code": 200,
                "resources": [{"resourceId": "r_base", "name": "Base_RFQ.txt", "accessLevel": "public"}],
            }

        def dl_fn(*, notice_id: str, resource_id: str, filename="", attachment_meta=None):
            dl_log.append(resource_id)
            p = data_dir / f"{notice_id}_{resource_id}.txt"
            p.write_bytes(f"CONTENT FOR {resource_id} FIRM QTY 100 EA".encode("utf-8"))
            return {"ok": True, "status_code": 200, "path": str(p), "reused": False}

        run_batch_document_acquisition(
            db,
            batch_a_id,
            allow_ocr=False,
            stream_public_extract_fn=pub_a,
            list_resources_fn=list_a,
            download_resource_fn=dl_fn,
            commit=True,
        )
        assert dl_log == ["r_base"]

        # Batch B overlaps with IDENTICAL unchanged SOLOVER01 + a new row SOLOTHER02.
        csv_b = _write_csv(
            tmp_path / "batch_b.csv",
            [
                _sample_row("SOLOVER01", title="Pump Assembly", deadline="2026-12-28", att_count="1"),
                _sample_row("SOLOTHER02", title="Gasket Kit", deadline="2026-12-29", att_count="1"),
            ],
        )
        intake_b = ingest_upload_batch(db, csv_b, reference_date=date(2026, 12, 18), commit=True)
        batch_b_id = uuid.UUID(intake_b["batch_id"])
        assert intake_b["counts"]["overlapping_unchanged_reused"] == 1

        b_over = (
            db.query(UploadBatchItem)
            .filter(UploadBatchItem.batch_id == batch_b_id, UploadBatchItem.notice_id == "SOLOVER01")
            .first()
        )
        assert b_over.stage == STAGE_DOCS_READY

        # Even if acquire_documents_for_batch_item is explicitly invoked on an unchanged
        # overlapping item, cross-batch guard short-circuits with ZERO remote calls!
        b_over.stage = STAGE_DOCS_PENDING
        db.commit()
        guard_res = acquire_documents_for_batch_item(
            db, b_over, list_resources_fn=list_a, download_resource_fn=dl_fn
        )
        assert guard_res["skipped_overlapping_batch"] is True
        assert b_over.stage == STAGE_DOCS_READY
        assert dl_log == ["r_base"]  # Still only downloaded once!

        # Batch C has an AMENDMENT to SOLOVER01 (deadline extended + att_count 1 -> 2).
        csv_c = _write_csv(
            tmp_path / "batch_c.csv",
            [_sample_row("SOLOVER01", title="Pump Assembly", deadline="2027-01-05", att_count="2")],
        )
        intake_c = ingest_upload_batch(db, csv_c, reference_date=date(2026, 12, 18), commit=True)
        batch_c_id = uuid.UUID(intake_c["batch_id"])
        c_item = (
            db.query(UploadBatchItem)
            .filter(UploadBatchItem.batch_id == batch_c_id, UploadBatchItem.notice_id == "SOLOVER01")
            .first()
        )
        assert c_item.import_disposition == "amended"
        assert c_item.stage == STAGE_DOCS_PENDING

        def list_c(hx):
            return {
                "ok": True,
                "status_code": 200,
                "resources": [
                    {"resourceId": "r_base", "name": "Base_RFQ.txt", "accessLevel": "public"},
                    {"resourceId": "r_amend02", "name": "Amendment_0002_Extended.txt", "accessLevel": "public"},
                ],
            }

        res_c = run_batch_document_acquisition(
            db,
            batch_c_id,
            allow_ocr=False,
            stream_public_extract_fn=pub_a,
            list_resources_fn=list_c,
            download_resource_fn=dl_fn,
            commit=True,
        )
        # Base RFQ was REUSED (not re-downloaded); ONLY r_amend02 was downloaded!
        assert dl_log == ["r_base", "r_amend02"]
        assert res_c["visibility"]["existing_documents_reused"] >= 1
        assert res_c["visibility"]["attachments_downloaded"] == 1
        assert res_c["visibility"]["attachments_identified_breakdown"]["amendment_documents_tracked"] == 1
    finally:
        db.close()
        eng.dispose()


def test_step2_priority_ordering_and_web_sheet_integration(tmp_path, monkeypatch):
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        # Band 3 (unrestricted, no attachments), Band 2 (unrestricted + attachments), Band 1 (SB + attachments)
        csv_path = _write_csv(
            tmp_path / "prio.csv",
            [
                _sample_row("SOLB3", set_aside="None", att_count="0", deadline="2027-01-10"),
                _sample_row("SOLB2", set_aside="None", att_count="3", deadline="2026-12-28"),
                _sample_row("SOLB1_LATE", set_aside="Total Small Business Set-Aside (FAR 19.5)", att_count="2", deadline="2027-01-04"),
                _sample_row("SOLB1_SOON", set_aside="Total Small Business Set-Aside (FAR 19.5)", att_count="2", deadline="2026-12-24"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        ordered = select_next_batch_items_for_docs(db, batch_id, limit=10)
        ordered_ids = [it.notice_id for it in ordered]
        assert ordered_ids[0] == "SOLB1_SOON"  # Band 1, nearest valid deadline
        assert ordered_ids[1] == "SOLB1_LATE"  # Band 1
        assert ordered_ids[2] == "SOLB2"       # Band 2
        assert ordered_ids[3] == "SOLB3"       # Band 3

        # Verify web CSV upload worker integration (sam_sheet.run_batch_sheet_import_file)
        # runs cleanly into UploadBatch without spawning any new scheduler or calling legacy auto_pipeline.
        from m3 import db as m3_db
        from m3.research import sam_sheet

        Session = sessionmaker(bind=eng, future=True)
        monkeypatch.setattr(m3_db, "SessionLocal", Session)
        csv_web = _write_csv(
            tmp_path / "web_upload.csv",
            [_sample_row("SOLWEB001", title="Web Uploaded Pump", deadline="2026-12-30", att_count="2")],
        )
        web_res = sam_sheet.run_batch_sheet_import_file(
            csv_web,
            "web_upload.csv",
            auto_acquire_docs=False,
        )
        assert web_res["ok"] is True
        assert web_res["batch_id"]
        assert web_res["shortlisted"] == 1
        vis = web_res["visibility"]
        for key in (
            "attachments_identified",
            "attachments_downloaded",
            "existing_documents_reused",
            "documents_extracted",
            "documents_inaccessible",
            "opportunities_requiring_investigation",
            "actual_api_usage",
        ):
            assert key in vis
    finally:
        db.close()
        eng.dispose()
