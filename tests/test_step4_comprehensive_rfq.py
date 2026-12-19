"""Option B Step 4 regression tests:
- Food & medical classification fix (never misclassified as services/construction)
- Mandatory PIEE vs informational PIEE/WAWF distinction
- Single authoritative 3-stage commercial qualification policy (Preliminary, RFQ Readiness, Final Bid Readiness)
- Complete upload-to-RFQ Step 4 single-writer orchestrator:
  * HIGH_PRIORITY comprehensive review + amendments + historical/commercial pricing + >=2 suppliers (prior winners excluded) + non-sending RFQ draft packets
  * NEEDS_M3_INVESTIGATION targeted investigation resolves missing docs & advances automatically
  * Deferred DIBBS-only routing at $0
  * Strict zero-fabrication (missing ZIP blocks RFQ readiness)
  * Live deadline recheck (<4 calendar days disqualified at $0)
  * Shared $1.50/$2.00/$60.00 OpenAI budget enforcement & cross-day resumption without duplicate paid research
  * Preservation of existing historical evidence
"""

from __future__ import annotations

import csv
import hashlib
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"

from m3.db import Base
from m3.models import (
    CatalogProduct,
    CatalogUpload,
    Opportunity,
    PackageDocument,
    PreliminaryAssessment,
    SolicitationPackage,
    Supplier,
    SupplierContact,
    UploadBatchItem,
)
from m3.policy.owner_rules import (
    QUAL_STAGE_FINAL_BID_READINESS,
    QUAL_STAGE_PRELIMINARY,
    QUAL_STAGE_RFQ_READINESS,
    classify_piee_reference,
    evaluate_commercial_qualification,
    is_tangible_food_or_medical_product,
)
from m3.research import documents as doc_extract
from m3.research.batch_comprehensive import (
    STAGE4_DEFERRED_DIBBS,
    STAGE4_DISQUALIFIED,
    STAGE4_NEEDS_INVESTIGATION,
    STAGE4_RFQ_READY,
    batch_step4_visibility,
    run_batch_step4_orchestrator,
)
from m3.research.batch_documents import classify_resource_access
from m3.research.batch_intake import ingest_upload_batch
from m3.research.batch_preliminary import (
    TIER_HIGH_PRIORITY,
    TIER_LOW_PRIORITY,
    TIER_NEEDS_M3_INVESTIGATION,
    TIER_REJECT_CONFIRMED_DISQUALIFIER,
    run_batch_preliminary_qualification,
    validate_and_enforce_owner_rules,
)


def _make_session(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("M3_DATA_DIR", str(data_dir))
    monkeypatch.setenv("M3_DATA_ROOT", str(data_dir))

    pg_url = os.environ.get("TEST_POSTGRES_URL")
    if pg_url:
        eng = create_engine(pg_url, future=True)
        Base.metadata.drop_all(bind=eng)
        Base.metadata.create_all(bind=eng)
    else:
        eng = create_engine(f"sqlite:///{tmp_path / 'step4.db'}", future=True)
        Base.metadata.create_all(bind=eng)
    Session = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    return eng, Session(), data_dir


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    cols = [
        "Notice ID",
        "Solicitation Number",
        "Title",
        "Notice Type",
        "Department/Ind.Agency",
        "Sub-Tier",
        "Office",
        "Posted Date",
        "Response Deadline",
        "Set-Aside",
        "NAICS Code",
        "Classification Code",
        "Link",
        "Package Attachment Count (Public)",
        "Description",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    return path


def _row(
    notice_id: str,
    *,
    title: str,
    deadline: str = "2026-12-28",
    set_aside: str = "Total Small Business Set-Aside (FAR 19.5)",
    att_count: str = "1",
    desc: str = "",
) -> dict[str, str]:
    return {
        "Notice ID": notice_id,
        "Solicitation Number": notice_id,
        "Title": title,
        "Notice Type": "Combined Synopsis/Solicitation",
        "Department/Ind.Agency": "DEPT OF DEFENSE",
        "Sub-Tier": "NAVY",
        "Office": "NAVSUP",
        "Posted Date": "2026-12-17",
        "Response Deadline": deadline,
        "Set-Aside": set_aside,
        "NAICS Code": "333914",
        "Classification Code": "4320",
        "Link": f"https://sam.gov/opp/{uuid.uuid4().hex}/view",
        "Package Attachment Count (Public)": att_count,
        "Description": desc,
    }


def _seed_extracted_doc(
    db,
    opp: Opportunity,
    data_dir: Path,
    *,
    filename: str,
    text: str,
    is_amendment: bool = False,
    version_label: str = "Base",
) -> PackageDocument:
    pkg = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .first()
    )
    if pkg is None:
        pkg = SolicitationPackage(
            identity_key=opp.external_key,
            opportunity_id=opp.id,
            source_key="sam_gov",
            package_status="complete",
        )
        db.add(pkg)
        db.flush()

    raw_bytes = text.encode("utf-8")
    chash = hashlib.sha256(raw_bytes).hexdigest()
    fpath = data_dir / f"{chash[:12]}_{filename}"
    fpath.write_bytes(raw_bytes)

    doc_extract.save_extracted_document_cache(
        chash,
        {
            "version": doc_extract.EXTRACTION_VERSION,
            "content_hash": chash,
            "pages": {"1": text},
            "page_count": 1,
            "char_count": len(text),
        },
        version=doc_extract.EXTRACTION_VERSION,
    )
    pdoc = PackageDocument(
        package_id=pkg.id,
        source_url=f"https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{chash[:16]}/download",
        source_url_hash=hashlib.sha256(f"{opp.id}:{filename}".encode()).hexdigest(),
        original_filename=filename,
        document_type="amendment" if is_amendment else "solicitation",
        download_status="downloaded",
        extraction_status="extracted",
        storage_path=str(fpath),
        content_hash=chash,
        file_size=len(raw_bytes),
        extracted_excerpt=text[:600],
        meta={"page_count": 1, "extracted_char_count": len(text)},
        is_amendment=is_amendment,
        version_label=version_label,
    )
    db.add(pdoc)
    db.flush()
    return pdoc


def test_step4_food_medical_guardrail_and_piee_distinction():
    # 1. Food & medical products are physical goods, NEVER pure services or construction!
    for title in (
        "National Menu FY27 QTR2 DAIRY",
        "2ND QTR NATIONAL MENU BREAD",
        "6505--RFQ VISN2 GENERAL RADIOPHARMACEUTICALS",
        "NATIONAL MENU QTR 2 FY27 MEAT",
    ):
        assert is_tangible_food_or_medical_product(title) is True
        res = validate_and_enforce_owner_rules(
            {
                "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
                "confirmed_disqualifier": "confirmed_pure_service_or_construction_not_product",
                "supporting_evidence": [{"source": "metadata", "fact": f"Solicitation for {title}", "rule_ref": "scope"}],
                "unresolved_questions": [],
                "next_research_action": "none_rejected",
                "rationale": f"{title} does not align with industrial equipment.",
            },
            {
                "metadata": {
                    "notice_id": "FOOD1",
                    "title": title,
                    "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
                    "calendar_days_remaining": 10,
                    "extracted_docs_count": 1,
                    "public_attachment_count_csv": 1,
                }
            },
        )
        assert res["classification"] == TIER_LOW_PRIORITY
        assert res["confirmed_disqualifier"] is None
        assert res["rule_checks"]["is_commercial_product"] == "yes"

    # Genuine pure maintenance service STILL cleanly rejects!
    assert is_tangible_food_or_medical_product("Generator Load Bank Testing Services") is False
    svc = validate_and_enforce_owner_rules(
        {
            "classification": TIER_REJECT_CONFIRMED_DISQUALIFIER,
            "confirmed_disqualifier": "confirmed_pure_service_or_construction_not_product",
            "supporting_evidence": [{"source": "attachment:SOW.pdf", "fact": "Annual generator load bank testing labor only.", "rule_ref": "scope"}],
            "unresolved_questions": [],
            "next_research_action": "none_rejected",
        },
        {
            "metadata": {
                "notice_id": "SVC1",
                "title": "Generator Load Bank Testing Services",
                "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
                "calendar_days_remaining": 10,
                "extracted_docs_count": 1,
                "public_attachment_count_csv": 1,
            }
        },
    )
    assert svc["classification"] == TIER_REJECT_CONFIRMED_DISQUALIFIER

    # 2. Mandatory PIEE vs informational PIEE/WAWF distinction
    info_wawf = classify_piee_reference(
        "DFARS 252.232-7006 Electronic Invoicing via WAWF in PIEE https://piee.eb.mil",
        has_public_solicitation_docs=True,
    )
    assert info_wawf["mandatory"] is False
    assert info_wawf["informational"] is True

    info_link_with_docs = classify_resource_access(
        {"type": "link", "name": "PIEE Portal Link", "url": "https://piee.eb.mil/sol/xhtml/unauth/search/oppMgmtLink"},
        has_public_solicitation_docs=True,
    )
    assert info_link_with_docs["genuine_restriction"] is False
    assert info_link_with_docs["informational_piee"] is True

    mandatory_piee_only = classify_resource_access(
        {"type": "link", "name": "PIEE Solicitation Portal", "url": "https://piee.eb.mil/sol/xhtml/unauth/search/oppMgmtLink"},
        has_public_solicitation_docs=False,
    )
    assert mandatory_piee_only["genuine_restriction"] is True

    mandatory_explicit = classify_piee_reference(
        "Proposals must be submitted via PIEE Solicitation Module only.",
        has_public_solicitation_docs=True,
    )
    assert mandatory_explicit["mandatory"] is True

    # DIBBS links cleanly tagged deferred
    dibbs_cls = classify_resource_access(
        {"type": "link", "name": "DIBBS RFQ", "url": "https://www.dibbs.bsm.dla.mil/rfq/rfqrec.aspx?sn=SPE7L327U0853"}
    )
    assert dibbs_cls["deferred_dibbs"] is True
    assert dibbs_cls["reason"] == "external_link_dibbs_deferred"


def test_step4_consolidated_three_stage_qualification_policy():
    # Stage 2 RFQ-ready DOES NOT require a firm supplier quote; Stage 3 Final Bid-Ready DOES!
    q_rfq = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        set_aside="Total Small Business Set-Aside (FAR 19.5)",
        is_tangible_product=True,
        preliminary_tier=TIER_HIGH_PRIORITY,
        solicitation_and_amendments_reviewed=True,
        exact_product_identified=True,
        firm_guaranteed_quantity=True,
        verified_quantity_uom=True,
        shipping_address_complete=True,
        shipping_zip_code="93555",
        delivery_timeline_verified=True,
        pricing_benchmark_available=True,
        estimated_pretax_profit_usd=6500.0,
        verified_supplier_count=2,
        firm_supplier_quote_on_file=False,
    )
    assert q_rfq["hard_gross_margin_enforced"] is False
    assert q_rfq["bid_ready_pretax_profit_min_usd"] == 3000.0
    assert q_rfq["stages"][QUAL_STAGE_PRELIMINARY]["status"] == "qualified_for_comprehensive"
    assert q_rfq["stages"][QUAL_STAGE_RFQ_READINESS]["rfq_ready"] is True
    assert q_rfq["stages"][QUAL_STAGE_FINAL_BID_READINESS]["bid_ready"] is False
    assert q_rfq["overall_status"] == "rfq_ready"

    # Missing shipping ZIP blocks RFQ readiness (zero fabrication!)
    q_no_zip = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        set_aside="Unrestricted",
        is_tangible_product=True,
        preliminary_tier=TIER_HIGH_PRIORITY,
        solicitation_and_amendments_reviewed=True,
        exact_product_identified=True,
        firm_guaranteed_quantity=True,
        verified_quantity_uom=True,
        shipping_address_complete=False,
        shipping_zip_code=None,
        delivery_timeline_verified=True,
        pricing_benchmark_available=True,
        verified_supplier_count=2,
    )
    assert q_no_zip["stages"][QUAL_STAGE_RFQ_READINESS]["rfq_ready"] is False
    assert "complete_shipping_address_with_zip_code" in q_no_zip["stages"][QUAL_STAGE_RFQ_READINESS]["missing_requirements"]

    # Final Bid-Readiness passes ONLY with firm quote + >=$3,000 pre-tax profit + $0 owner cash + compliance
    q_bid = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        set_aside="Total Small Business Set-Aside (FAR 19.5)",
        is_tangible_product=True,
        preliminary_tier=TIER_HIGH_PRIORITY,
        solicitation_and_amendments_reviewed=True,
        exact_product_identified=True,
        firm_guaranteed_quantity=True,
        verified_quantity_uom=True,
        shipping_address_complete=True,
        shipping_zip_code="93555",
        delivery_timeline_verified=True,
        pricing_benchmark_available=True,
        estimated_pretax_profit_usd=5200.0,
        verified_supplier_count=2,
        firm_supplier_quote_on_file=True,
        firm_projected_pretax_profit_usd=4800.0,
        zero_owner_cash_verified=True,
        financing_or_credit_track="track_a_financed",
        compliance_all_verified=True,
    )
    assert q_bid["stages"][QUAL_STAGE_FINAL_BID_READINESS]["bid_ready"] is True
    assert q_bid["overall_status"] == "bid_ready"


def test_step4_end_to_end_upload_to_rfq_targeted_investigation_and_budget(tmp_path, monkeypatch):
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        # Seed 3 active suppliers (1 will match prior award winner and MUST be excluded from RFQs!)
        s1 = Supplier(
            name="Grainger Industrial Supply",
            normalized_key="grainger-industrial-supply",
            organization_kind="supplier",
            record_status="active",
            website="https://www.grainger.com",
            catalog_url="https://www.grainger.com/search",
            product_categories=["drums", "gloves", "pumps", "valves", "industrial"],
            brands=["Skolnik", "Mechanix", "Goulds"],
            net30_available="yes",
        )
        s2 = Supplier(
            name="Uline Industrial Packaging",
            normalized_key="uline-industrial-packaging",
            organization_kind="supplier",
            record_status="active",
            website="https://www.uline.com",
            catalog_url="https://www.uline.com/search",
            product_categories=["drums", "packaging", "gloves", "industrial"],
            brands=["Skolnik", "Mechanix"],
            net30_available="yes",
            accepts_lender_direct_pay="yes",
        )
        s_winner = Supplier(
            name="Prior Winner Industrial LLC",
            normalized_key="prior-winner-industrial-llc",
            organization_kind="supplier",
            record_status="active",
            website="https://priorwinner.example.com",
            catalog_url="https://priorwinner.example.com",
            product_categories=["drums", "industrial"],
            brands=["Skolnik"],
        )
        db.add_all([s1, s2, s_winner])
        db.flush()
        db.add_all(
            [
                SupplierContact(supplier_id=s1.id, name="Alex Sales", email="govquotes@grainger.com", phone="800-555-0101", is_primary=True),
                SupplierContact(supplier_id=s2.id, name="Jordan Gov", email="rfq@uline.com", phone="800-555-0102", is_primary=True),
                SupplierContact(supplier_id=s_winner.id, name="Incumbent", email="bid@priorwinner.example.com", is_primary=True),
            ]
        )
        cu = CatalogUpload(
            supplier_id=s1.id,
            original_filename="grainger_test.csv",
            stored_path=str(data_dir / "grainger_test.csv"),
            content_type="text/csv",
            status="parsed",
        )
        db.add(cu)
        db.flush()
        db.add(
            CatalogProduct(
                catalog_upload_id=cu.id,
                supplier_id=s1.id,
                row_index=1,
                mpn="SK-55-OT",
                description="55 Gallon Steel Open Top Drum",
                manufacturer="Skolnik",
                published_price=145.0,
            )
        )
        db.commit()

        # 5 test opportunities covering every Step 4 route:
        # 1. SOLDRUM01 -> HIGH_PRIORITY with Base + Amendment 0001 -> RFQ_READY (>=2 suppliers, prior winner excluded)
        # 2. SOLINV02  -> NEEDS_M3_INVESTIGATION missing docs -> targeted doc acquisition resolves & advances to RFQ_READY!
        # 3. SOLNOZIP3 -> HIGH_PRIORITY missing shipping ZIP -> MUST block RFQ readiness (zero fabrication!)
        # 4. SOLDIBBS4 -> NEEDS_M3_INVESTIGATION DIBBS-only -> cleanly routed to stage4_deferred_dibbs at $0!
        # 5. SOLEXP05  -> deadline drops under 4 days on Day 2 recheck -> disqualified at $0!
        csv_path = _write_csv(
            tmp_path / "step4_batch.csv",
            [
                _row("SOLDRUM01", title="55 Gallon Steel Drums Open Top x 150", deadline="2026-12-28", att_count="2"),
                _row("SOLINV02", title="Mechanix Gloves XL Black Qty 10000", deadline="2026-12-28", att_count="1"),
                _row("SOLNOZIP3", title="Industrial Centrifugal Pumps Qty 20", deadline="2026-12-29", att_count="1"),
                _row("SOLDIBBS4", title="48--VALVE,SOLENOID", deadline="2026-12-29", att_count="1"),
                _row("SOLEXP05", title="Hydraulic Jacks Qty 8", deadline="2026-12-22", att_count="1"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        items_by_nid = {
            it.notice_id: it
            for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
        }
        opps_by_nid = {
            nid: db.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one()
            for nid, it in items_by_nid.items()
        }

        # Pre-seed existing historical evidence on SOLDRUM01 to prove Step 4 preserves it!
        opps_by_nid["SOLDRUM01"].raw_evidence = {
            **(opps_by_nid["SOLDRUM01"].raw_evidence or {}),
            "historical_research": {
                "source": "preexisting_verified_history",
                "awards": [
                    {
                        "award_id": "NASA-2025-DRUM-1",
                        "recipient_name": "Prior Winner Industrial LLC",
                        "unit_price": 240.0,
                        "award_amount": 36000.0,
                        "quantity": 150,
                    }
                ],
            },
        }
        db.add(opps_by_nid["SOLDRUM01"])

        # Seed extracted Base + Amendment 0001 for SOLDRUM01 (Amendment raises qty 100 -> 150!)
        _seed_extracted_doc(
            db,
            opps_by_nid["SOLDRUM01"],
            data_dir,
            filename="SF1449_Base.pdf",
            text="Base RFQ: 100 EA 55-Gallon Open Top Steel Drum Skolnik SK-55-OT. Ship to NASA Stennis Space Center, Bldg 1100, Stennis Space Center, MS 39529. Delivery 30 days ARO.",
            is_amendment=False,
            version_label="Base",
        )
        _seed_extracted_doc(
            db,
            opps_by_nid["SOLDRUM01"],
            data_dir,
            filename="SF30_Amend_0001.pdf",
            text="Amendment 0001: Quantity increased from 100 EA to 150 EA firm fixed price. All other terms including ship-to ZIP 39529 unchanged.",
            is_amendment=True,
            version_label="Amend 0001",
        )
        _seed_extracted_doc(
            db,
            opps_by_nid["SOLNOZIP3"],
            data_dir,
            filename="Pumps_RFQ.pdf",
            text="20 EA Goulds 3196 Centrifugal Pump. Delivery 45 days ARO. Ship to US Navy Warehouse, Virginia (street and ZIP omitted).",
        )
        _seed_extracted_doc(
            db,
            opps_by_nid["SOLEXP05"],
            data_dir,
            filename="Jacks_RFQ.pdf",
            text="8 EA MLG Axle Floor Jack. Ship to Tinker AFB, OK 73145. Delivery 30 days ARO.",
        )

        # Seed DIBBS-only external link on SOLDIBBS4
        pkg_d = SolicitationPackage(identity_key=opps_by_nid["SOLDIBBS4"].external_key, opportunity_id=opps_by_nid["SOLDIBBS4"].id, source_key="sam_gov", package_status="partial")
        db.add(pkg_d)
        db.flush()
        db.add(
            PackageDocument(
                package_id=pkg_d.id,
                source_url="https://www.dibbs.bsm.dla.mil/rfq/rfqrec.aspx?sn=SOLDIBBS4",
                source_url_hash=hashlib.sha256(b"dibbs4").hexdigest(),
                original_filename="DIBBS_Link",
                document_type="external_link",
                download_status="external_link",
                extraction_status="skipped",
                failure_reason="external_link_dibbs_deferred",
                meta={"access_classification": {"deferred_dibbs": True, "external_link": True}},
            )
        )

        # Mark stage2_docs_ready on items with docs; leave SOLINV02 & SOLDIBBS4 pending
        opps_by_nid["SOLINV02"].official_url = f"https://sam.gov/opp/{uuid.uuid4().hex}/view"
        db.add(opps_by_nid["SOLINV02"])
        for nid in ("SOLDRUM01", "SOLNOZIP3", "SOLEXP05"):
            items_by_nid[nid].stage = "stage2_docs_ready"
            db.add(items_by_nid[nid])
        db.commit()

        # Run Step 3 preliminary qualification
        def fake_prelim_ai(*, system_prompt, user_prompt, model, max_output_tokens=500):
            import json as _json

            context = _json.loads(user_prompt)
            nid = context["metadata"]["notice_id"]
            if nid in {"SOLDRUM01", "SOLNOZIP3", "SOLEXP05"} or (
                nid == "SOLINV02" and context["metadata"]["extracted_docs_count"] > 0
            ):
                return {
                    "ok": True,
                    "data": {
                        "classification": TIER_HIGH_PRIORITY,
                        "confidence": 0.9,
                        "commercial_promise_score": 90,
                        "supporting_evidence": [{"source": "attachment", "fact": "Commercial product with firm quantity.", "rule_ref": "rule_7"}],
                        "unresolved_questions": ["Verify shipping ZIP and supplier pricing"],
                        "next_research_action": "deep_research_dual_pass",
                        "rule_checks": {"is_commercial_product": "yes", "firm_guaranteed_quantity": "firm"},
                        "rationale": "Strong commercial product fit.",
                    },
                    "input_tokens": 500,
                    "output_tokens": 150,
                }
            return {
                "ok": True,
                "data": {
                    "classification": TIER_NEEDS_M3_INVESTIGATION,
                    "confidence": 0.6,
                    "commercial_promise_score": 55,
                    "supporting_evidence": [{"source": "metadata", "fact": "Attachments not yet acquired.", "rule_ref": "rule_7"}],
                    "unresolved_questions": ["Acquire solicitation attachment to verify firm qty and ship-to ZIP"],
                    "next_research_action": "acquire_or_ocr_attachments",
                    "rule_checks": {"is_commercial_product": "yes", "firm_guaranteed_quantity": "unclear"},
                    "rationale": "Needs attachment extraction.",
                },
                "input_tokens": 400,
                "output_tokens": 120,
            }

        run_batch_preliminary_qualification(
            db,
            batch_id,
            max_items=20,
            as_of_date=date(2026, 12, 18),
            ai_call_fn=fake_prelim_ai,
            commit=True,
        )

        # Fake Step 2 doc acquisition for SOLINV02 targeted investigation
        def fake_list_resources(hex_id: str, **kwargs):
            return {
                "ok": True,
                "resources": [
                    {"resourceId": "res_gloves_1", "name": "Gloves_RFQ.txt", "type": "file", "accessLevel": "public"}
                ],
            }

        def fake_download_resource(*, notice_id: str, resource_id: str, filename: str, attachment_meta=None):
            txt = (
                "RFQ: 10000 PR Mechanix Gloves XL Black OEM Part # MG-55-011. "
                "Firm Fixed Price. Ship to NASA Stennis Space Center, Bldg 1100, Stennis Space Center, MS 39529. "
                "Delivery required within 21 days ARO. FOB Destination."
            ).encode("utf-8")
            p = data_dir / f"dl_{filename}"
            p.write_bytes(txt)
            return {
                "ok": True,
                "status_code": 200,
                "path": str(p),
                "content_hash": hashlib.sha256(txt).hexdigest(),
                "byte_size": len(txt),
            }

        comp_calls: list[str] = []

        def fake_comp_ai(*, metadata, text_blocks, unresolved_questions, model):
            nid = metadata["notice_id"]
            comp_calls.append(nid)
            if nid == "SOLDRUM01":
                return {
                    "ok": True,
                    "data": {
                        "solicitation_and_amendments_reviewed": True,
                        "amendments_noted": ["Base", "Amend 0001"],
                        "is_tangible_product": True,
                        "confirmed_pure_service_or_construction": False,
                        "product_summary": "55 Gallon Open Top Steel Drum (Skolnik SK-55-OT)",
                        "line_items": [
                            {
                                "clin": "0001",
                                "description": "55 Gallon Open Top Unlined Steel Drum with Lid",
                                "manufacturer": "Skolnik",
                                "part_number": "SK-55-OT",
                                "quantity": 150,
                                "uom": "EA",
                                "firm_guaranteed": True,
                            }
                        ],
                        "quantity_verification": {
                            "firm_guaranteed_quantity": True,
                            "contract_type": "firm_fixed_price",
                            "total_firm_units": 150,
                            "primary_uom": "EA",
                            "evidence_quote": "Amendment 0001: Quantity increased to 150 EA firm fixed price.",
                        },
                        "shipping_destination": {
                            "complete_address_found": True,
                            "recipient_facility": "NASA Stennis Space Center, Bldg 1100",
                            "street": "Bldg 1100",
                            "city": "Stennis Space Center",
                            "state": "MS",
                            "zip_code": "39529",
                            "fob_terms": "FOB Destination",
                        },
                        "delivery_timeline": {"verified": True, "aro_days": 30, "delivery_terms_text": "30 days ARO"},
                        "compliance_and_disqualifiers": {
                            "verified_mandatory_origin_inspection": False,
                            "verified_mandatory_fat": False,
                            "mandatory_piee_submission": False,
                            "piee_reference_context": "informational_wawf_invoicing",
                        },
                        "named_oems_or_distributors": [{"name": "Skolnik Industries", "role": "oem", "website": "https://www.skolnik.com"}],
                        "unresolved_questions": [],
                        "confidence": 0.95,
                    },
                    "input_tokens": 1800,
                    "output_tokens": 420,
                }
            if nid == "SOLINV02":
                return {
                    "ok": True,
                    "data": {
                        "solicitation_and_amendments_reviewed": True,
                        "amendments_noted": ["Base"],
                        "is_tangible_product": True,
                        "confirmed_pure_service_or_construction": False,
                        "product_summary": "Mechanix Gloves XL Black MG-55-011",
                        "line_items": [
                            {
                                "clin": "0001",
                                "description": "Glove, mechanics, XL, Black",
                                "manufacturer": "Mechanix Wear",
                                "part_number": "MG-55-011",
                                "quantity": 10000,
                                "uom": "PR",
                                "firm_guaranteed": True,
                            }
                        ],
                        "quantity_verification": {
                            "firm_guaranteed_quantity": True,
                            "contract_type": "firm_fixed_price",
                            "total_firm_units": 10000,
                            "primary_uom": "PR",
                        },
                        "shipping_destination": {
                            "complete_address_found": True,
                            "recipient_facility": "NASA Stennis Space Center, Bldg 1100",
                            "street": "Bldg 1100",
                            "city": "Stennis Space Center",
                            "state": "MS",
                            "zip_code": "39529",
                            "fob_terms": "FOB Destination",
                        },
                        "delivery_timeline": {"verified": True, "aro_days": 21, "delivery_terms_text": "21 days ARO"},
                        "compliance_and_disqualifiers": {},
                        "named_oems_or_distributors": [],
                        "unresolved_questions": [],
                        "confidence": 0.93,
                    },
                    "input_tokens": 1200,
                    "output_tokens": 350,
                }
            # SOLNOZIP3 intentionally lacks ZIP code!
            return {
                "ok": True,
                "data": {
                    "solicitation_and_amendments_reviewed": True,
                    "amendments_noted": ["Base"],
                    "is_tangible_product": True,
                    "confirmed_pure_service_or_construction": False,
                    "product_summary": "Goulds 3196 Centrifugal Pump",
                    "line_items": [
                        {
                            "clin": "0001",
                            "description": "Goulds 3196 Centrifugal Pump",
                            "manufacturer": "Goulds",
                            "part_number": "3196",
                            "quantity": 20,
                            "uom": "EA",
                            "firm_guaranteed": True,
                        }
                    ],
                    "quantity_verification": {
                        "firm_guaranteed_quantity": True,
                        "contract_type": "firm_fixed_price",
                        "total_firm_units": 20,
                        "primary_uom": "EA",
                    },
                    "shipping_destination": {
                        "complete_address_found": False,
                        "recipient_facility": "US Navy Warehouse",
                        "street": None,
                        "city": None,
                        "state": "VA",
                        "zip_code": None,
                        "fob_terms": "FOB Destination",
                    },
                    "delivery_timeline": {"verified": True, "aro_days": 45, "delivery_terms_text": "45 days ARO"},
                    "compliance_and_disqualifiers": {},
                    "unresolved_questions": ["Missing complete ship-to street address and ZIP code"],
                    "confidence": 0.85,
                },
                "input_tokens": 1000,
                "output_tokens": 300,
            }

        def fake_hist(item_d):
            return {
                "ok": True,
                "normalized_awards": [
                    {"award_id": "HIST-1", "recipient_name": "Other Awardee Inc", "unit_price": 12.50, "award_amount": 125000.0}
                ],
                "profile": {"median_unit_price": 12.50},
            }

        # Run Step 4 on 2026-12-19 (so SOLEXP05 due 2026-12-22 has only 3 calendar days -> LIVE DEADLINE RECHECK DISQUALIFIES AT $0!)
        res = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=20,
            as_of_date=date(2026, 12, 19),
            comprehensive_ai_fn=fake_comp_ai,
            prelim_ai_fn=fake_prelim_ai,
            historical_fn=fake_hist,
            list_resources_fn=fake_list_resources,
            download_resource_fn=fake_download_resource,
            commit=True,
        )
        assert res["ok"] is True
        assert res["deadline_expired_skipped"] == 1  # SOLEXP05 disqualified at $0!
        assert "SOLEXP05" not in comp_calls
        assert res["deferred_dibbs_routed"] == 1  # SOLDIBBS4 cleanly parked!
        assert "SOLDIBBS4" not in comp_calls
        assert res["investigations_resolved_to_comprehensive"] == 1  # SOLINV02 resolved & advanced!
        assert res["rfq_ready_count"] == 2  # SOLDRUM01 + SOLINV02!

        # Verify SOLDRUM01: preserved historical evidence, excluded prior award winner, >=2 RFQ draft packets with ZIP 39529, auto-send disabled!
        db.refresh(opps_by_nid["SOLDRUM01"])
        drum_raw = opps_by_nid["SOLDRUM01"].raw_evidence
        assert drum_raw["historical_research"]["source"] == "preexisting_verified_history"
        rfq_drum = drum_raw["step4_rfq_packets"]
        assert rfq_drum["auto_send_disabled"] is True
        assert rfq_drum["meets_two_supplier_rfq_ready"] is True
        sup_names = [p["supplier"]["name"] for p in rfq_drum["packets"]]
        assert "Prior Winner Industrial LLC" not in sup_names
        assert "Grainger Industrial Supply" in sup_names
        assert "Uline Industrial Packaging" in sup_names
        for pkt in rfq_drum["packets"]:
            assert pkt["status"] == "rfq_draft_not_sent"
            assert pkt["sent_at"] is None
            assert pkt["shipping_destination"]["zip_code"] == "39529"
            assert pkt["line_items"][0]["quantity"] == 150
            assert len(pkt["required_attachments"]) == 2
            assert len(pkt["requested_quote_fields"]) == 5

        # Verify SOLNOZIP3 was NOT marked rfq_ready (missing ZIP never fabricated!)
        db.refresh(items_by_nid["SOLNOZIP3"])
        assert items_by_nid["SOLNOZIP3"].stage == STAGE4_NEEDS_INVESTIGATION
        db.refresh(opps_by_nid["SOLNOZIP3"])
        nozip_q = opps_by_nid["SOLNOZIP3"].raw_evidence["step4_qualification"]
        assert nozip_q["stages"][QUAL_STAGE_RFQ_READINESS]["rfq_ready"] is False
        assert "complete_shipping_address_with_zip_code" in nozip_q["stages"][QUAL_STAGE_RFQ_READINESS]["missing_requirements"]

        # Verify SOLINV02 transitioned from NEEDS_M3_INVESTIGATION -> STAGE4_RFQ_READY!
        db.refresh(items_by_nid["SOLINV02"])
        assert items_by_nid["SOLINV02"].stage == STAGE4_RFQ_READY
        db.refresh(items_by_nid["SOLDIBBS4"])
        assert items_by_nid["SOLDIBBS4"].stage == STAGE4_DEFERRED_DIBBS
        db.refresh(items_by_nid["SOLEXP05"])
        assert items_by_nid["SOLEXP05"].stage == STAGE4_DISQUALIFIED

        # Day-3 re-run: ZERO duplicate paid OpenAI calls on already-completed items!
        calls_before = len(comp_calls)
        res_day3 = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=20,
            as_of_date=date(2026, 12, 20),
            comprehensive_ai_fn=fake_comp_ai,
            prelim_ai_fn=fake_prelim_ai,
            historical_fn=fake_hist,
            list_resources_fn=fake_list_resources,
            download_resource_fn=fake_download_resource,
            commit=True,
        )
        # SOLNOZIP3 re-checked via cache at $0 (doc_fingerprint unchanged!), all terminal stages skipped!
        assert len(comp_calls) == calls_before
        assert res_day3["run_openai_cost_usd"] == 0.0

        vis = batch_step4_visibility(db, batch_id, as_of_date=date(2026, 12, 19))
        assert vis["ok"] is True
        assert vis["rfq_ready_count"] == 2
        assert vis["auto_send_disabled"] is True
    finally:
        db.close()
        eng.dispose()


def test_usaspending_exact_vs_market_context_separation_and_null_contact_sanitization(tmp_path, monkeypatch):
    """Exact USAspending product awards populate pricing benchmarks while GENERAL_MARKET_CONTEXT_ONLY
    awards never pollute product profitability, and literal 'null' OEM strings are never valid contacts."""
    from m3.research.batch_comprehensive import (
        _identify_verified_suppliers,
        _run_historical_and_commercial_pricing,
    )

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        opp = Opportunity(
            external_key="sam_csv:70ZU0327P60020Y00",
            solicitation_number="70ZU0327P60020Y00",
            title="Easy-Laser XT770 Shaft Alignment System",
            buyer_name="USCG Yard",
            raw_evidence={},
        )
        db.add(opp)
        db.commit()

        review = {
            "product_summary": "Easy-Laser XT770",
            "line_items": [{"part_number": "XT770", "description": "Easy-Laser XT770", "manufacturer": "Easy-Laser"}],
            "quantity_verification": {"total_firm_units": 1.0, "verified_quantity_uom": True},
            "named_oems_or_distributors": [
                {"name": "Barry Control Group", "role": "oem", "email": "null", "phone": "N/A", "website": "none"},
                {"name": "Easy-Laser AB", "role": "oem", "email": "sales@easylaser.example", "phone": None, "website": "https://easylaser.example"},
            ],
        }

        # Case 1: Only GENERAL_MARKET_CONTEXT_ONLY ($61M NASA contract) -> must NOT pollute pricing_benchmark_available!
        ctx_only = _run_historical_and_commercial_pricing(
            db,
            opp,
            review,
            allow_live_historical=False,
            allow_live_supplier_site_fetch=False,
            historical_fn=lambda _: {
                "normalized_awards": [
                    {
                        "awardee": "KBR WYLE SERVICES, LLC",
                        "match_class": "GENERAL_MARKET_CONTEXT_ONLY",
                        "relevance": "MARKET_CONTEXT_ONLY",
                        "total_award_value": 61572707.59,
                        "unit_price": None,
                    }
                ]
            },
        )
        assert ctx_only["historical_award_count"] == 1
        assert ctx_only["historical_exact_match_count"] == 0
        assert ctx_only["historical_market_context_count"] == 1
        assert ctx_only["historical_median_award_total_usd"] is None
        assert ctx_only["pricing_benchmark_available"] is False

        # Case 2: Exact MPN match ($27,893) -> populates exact benchmark accurately!
        exact_res = _run_historical_and_commercial_pricing(
            db,
            opp,
            review,
            allow_live_historical=False,
            allow_live_supplier_site_fetch=False,
            historical_fn=lambda _: {
                "normalized_awards": [
                    {
                        "awardee": "PRIOR WINNER INC",
                        "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
                        "total_award_value": 27893.0,
                        "unit_price": None,
                    }
                ]
            },
        )
        assert exact_res["historical_exact_match_count"] == 1
        assert exact_res["historical_median_award_total_usd"] == 27893.0
        assert exact_res["pricing_benchmark_available"] is True

        # Literal "null" / "N/A" / "none" contact strings on Barry Control Group must sanitize to None!
        sups = _identify_verified_suppliers(db, opp, review, exact_res)
        by_name = {s["name"]: s for s in sups["verified_suppliers"]}
        assert by_name["Barry Control Group"]["contact_email"] is None
        assert by_name["Barry Control Group"]["contact_phone"] is None
        assert by_name["Barry Control Group"]["website"] is None
        assert by_name["Barry Control Group"]["has_direct_contact"] is False
        assert by_name["Easy-Laser AB"]["contact_email"] == "sales@easylaser.example"
        assert by_name["Easy-Laser AB"]["has_direct_contact"] is True

        # Consolidated qualification: complete commercial RFQ without prior pricing benchmark is
        # RFQ-ready with an explicit pricing_advisory, while FINAL_BID_READINESS remains blocked.
        q = evaluate_commercial_qualification(
            deadline_at=date(2026, 12, 30),
            reference_date=date(2026, 12, 18),
            is_tangible_product=True,
            solicitation_and_amendments_reviewed=True,
            exact_product_identified=True,
            firm_guaranteed_quantity=True,
            verified_quantity_uom=True,
            shipping_address_complete=True,
            shipping_zip_code="21226",
            delivery_timeline_verified=True,
            pricing_benchmark_available=False,
            verified_supplier_count=2,
        )
        assert q["stages"][QUAL_STAGE_RFQ_READINESS]["rfq_ready"] is True
        assert q["stages"][QUAL_STAGE_RFQ_READINESS]["pricing_evidence_verified"] is False
        assert q["stages"][QUAL_STAGE_RFQ_READINESS]["pricing_advisory"] is not None
        assert q["stages"][QUAL_STAGE_FINAL_BID_READINESS]["bid_ready"] is False
    finally:
        db.close()
        eng.dispose()

