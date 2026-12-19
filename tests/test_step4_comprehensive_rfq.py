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

        # Case 2a: Exact MPN match WITHOUT verified quantity -> stays context-only (Check #4)!
        no_qty_res = _run_historical_and_commercial_pricing(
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
        assert no_qty_res["historical_exact_match_count"] == 1
        assert no_qty_res["historical_median_award_total_usd"] is None
        assert no_qty_res["historical_context_award_totals_usd"] == [27893.0]
        assert no_qty_res["pricing_benchmark_available"] is False

        # Case 2b: Exact MPN match WITH verified quantity, UOM, and compatible supply scope -> populates benchmark!
        review["quantity_verification"]["primary_uom"] = "EA"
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
                        "quantity": 1,
                        "uom": "EA",
                        "unit_price": 27893.0,
                    }
                ]
            },
        )
        assert exact_res["historical_exact_match_count"] == 1
        assert exact_res["historical_median_award_total_usd"] == 27893.0
        assert exact_res["historical_comparisons"][0]["uom_match"] is True
        assert exact_res["historical_comparisons"][0]["award_scope"] == "verified_single_item_comparable_qty"
        assert exact_res["pricing_benchmark_available"] is True

        # Literal "null" / "N/A" / "none" contact strings on Barry Control Group must sanitize to None!
        sups = _identify_verified_suppliers(
            db, opp, review, exact_res, allow_independent_discovery=False
        )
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


def test_final_acceptance_check1_owner_business_rules_five_specific_solicitations():
    """Check #1: Deterministic owner business-rule enforcement on all 5 owner-flagged cases
    plus hazmat gas swap & OEM-authorized-reseller-only mandates."""
    from m3.policy.owner_rules import detect_full_text_business_rule_flags

    # 1. SPMYM327Q4014: IDIQ HAS guaranteed minimum (50 units), BUT NNPI/DD2345 triggers HOLD_OWNER_ACTION!
    f_mount = detect_full_text_business_rule_flags(
        title="Isolation Mount IDIQ",
        full_text="Base Year CLIN 0001: Minimum of 50 units up to a maximum of 75 units. "
        "Security Agreement For Protection of NNPI 4014. Must submit approved form DD2345.",
    )
    assert f_mount["is_idiq_or_bpa"] is True
    assert f_mount["idiq_guaranteed_minimum_found"] is True
    assert f_mount["jcp_dd2345_or_nnpi_in_text"] is True
    q_mount = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        jcp_or_export_controlled=f_mount["jcp_dd2345_or_nnpi_in_text"],
        firm_guaranteed_quantity=True,
    )
    assert q_mount["overall_status"] == "hold_owner_action"

    # 2. 36C24727Q0150_1: Email submission + VAAR invoicing -> NO mandatory PIEE hold!
    f_va = detect_full_text_business_rule_flags(
        title="Desktop Barcode and Mobile Printers",
        full_text="Email your quote to Steven.timmons@va.gov. Electronic invoicing per VAAR 852.232-72.",
    )
    assert f_va["mandatory_piee_submission_in_text"] is False

    # 3. 12444527Q0015: Snowmobiles + emergency vehicle upfitting/installation -> DISQUALIFIED!
    f_snow = detect_full_text_business_rule_flags(
        title="WO LEI 900cc Class Trail/Crossover Snowmobiles",
        full_text="Contractor shall furnish, install, test, document, and deliver three snowmobiles with LED warning lights.",
    )
    assert f_snow["prohibited_vehicle_or_powersports_dealer"] is True
    assert f_snow["bundled_maintenance_or_onsite_service"] is True
    q_snow = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        verified_prohibited_dealer_license=f_snow["prohibited_vehicle_or_powersports_dealer"],
        bundled_service_or_maintenance_required=f_snow["bundled_maintenance_or_onsite_service"],
    )
    assert q_snow["overall_status"] == "disqualified"

    # 4. W911RX-27-Q-A009: Utility/All-terrain Vehicle (4WD hard cab HVAC) -> DISQUALIFIED!
    f_atv = detect_full_text_business_rule_flags(
        title="Utility/All-terrain Vehicle",
        full_text="4WD Utility Vehicle with enclosed hard cab and HVAC system.",
    )
    assert f_atv["prohibited_vehicle_or_powersports_dealer"] is True
    q_atv = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        verified_prohibited_dealer_license=f_atv["prohibited_vehicle_or_powersports_dealer"],
    )
    assert q_atv["overall_status"] == "disqualified"

    # 5. SV0109-27: Mimaki Ink + 72-hour on-site maintenance service -> DISQUALIFIED!
    f_mimaki = detect_full_text_business_rule_flags(
        title="Mimaki Ink and Maintenance",
        full_text="Contractor must be able to be on-site within 72 hours. Monthly service fee covering parts and labor.",
    )
    assert f_mimaki["bundled_maintenance_or_onsite_service"] is True
    q_mimaki = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        bundled_service_or_maintenance_required=f_mimaki["bundled_maintenance_or_onsite_service"],
    )
    assert q_mimaki["overall_status"] == "disqualified"

    # 6. Bonus: Unguaranteed IDIQ without minimum -> blocks RFQ readiness!
    q_idiq_un = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        solicitation_and_amendments_reviewed=True,
        dual_pass_full_coverage_complete=True,
        exact_product_identified=True,
        firm_guaranteed_quantity=False,
        idiq_without_guaranteed_minimum=True,
        verified_quantity_uom=False,
        shipping_address_complete=True,
        shipping_zip_code="39529",
        delivery_timeline_verified=True,
        verified_supplier_count=2,
    )
    assert q_idiq_un["overall_status"] == "needs_investigation"
    assert "idiq_lacks_firm_guaranteed_minimum_quantity" in q_idiq_un["stages"][QUAL_STAGE_RFQ_READINESS]["missing_requirements"]

    # 7. Cutover Check #2: 36C24727Q0150 / 36C24727Q0150_1 pinned on owner review until reconciled!
    from m3.policy.owner_rules import owner_review_hold_reason

    assert owner_review_hold_reason("36C24727Q0150") is not None
    assert owner_review_hold_reason("36C24727Q0150_1") is not None
    assert owner_review_hold_reason("N0042127Q1059") is None

    # 8. Cutover Check #3: Normal authorized reseller requirement remains ACCEPTABLE for RFQ_READINESS
    # when M3 can obtain authorization during supplier RFQ outreach (enforced at Final Bid Readiness)!
    q_auth = evaluate_commercial_qualification(
        deadline_at=date(2026, 12, 28),
        reference_date=date(2026, 12, 18),
        is_tangible_product=True,
        oem_authorized_reseller_unverified=True,
        solicitation_and_amendments_reviewed=True,
        dual_pass_full_coverage_complete=True,
        exact_product_identified=True,
        firm_guaranteed_quantity=True,
        verified_quantity_uom=True,
        shipping_address_complete=True,
        shipping_zip_code="39529",
        delivery_timeline_verified=True,
        verified_supplier_count=2,
    )
    assert q_auth["overall_status"] == "rfq_ready"
    assert q_auth["stages"][QUAL_STAGE_RFQ_READINESS]["rfq_ready"] is True
    assert q_auth["stages"][QUAL_STAGE_RFQ_READINESS]["authorized_reseller_required"] is True
    assert q_auth["stages"][QUAL_STAGE_FINAL_BID_READINESS]["bid_ready"] is False
    assert "obtain_oem_or_distributor_reseller_authorization" in q_auth["stages"][QUAL_STAGE_FINAL_BID_READINESS]["missing_requirements"]


def test_final_acceptance_check2_full_doc_dual_pass_blocks_abbreviated_and_incomplete(tmp_path, monkeypatch):
    """Check #2: Large multi-segment docs execute BOTH Pass 1 and Pass 2 across 100% of
    segments with 0% truncation; unacquired or scanned-unreadable docs NEVER count as complete!"""
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        csv_path = _write_csv(
            tmp_path / "check2.csv",
            [
                _row("FULLDUAL01", title="Honeywell PM45 Barcode Printers", deadline="2026-12-30", att_count="1"),
                _row("INCOMP02", title="Industrial Compressor Incomplete", deadline="2026-12-30", att_count="2"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        items = {it.notice_id: it for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()}
        opps = {nid: db.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one() for nid, it in items.items()}

        # FULLDUAL01: 30,000+ chars across 2 pages -> forces 2 segments (0% truncation!)
        long_p1 = "Section A Solicitation Instructions. " + ("Standard FAR clauses text. " * 1000)
        long_p2 = "B.2 Price Schedule: CLIN 0001 8 EA Honeywell PM45 MPM45-PM45-VA. Ship to Atlanta VA Medical Center, 1670 Clairmont Rd, Decatur, GA 30033. Delivery 30 days ARO."
        pkg1 = SolicitationPackage(identity_key=opps["FULLDUAL01"].external_key, opportunity_id=opps["FULLDUAL01"].id, source_key="sam_gov", package_status="complete")
        db.add(pkg1)
        db.flush()
        raw_bytes = (long_p1 + "\n" + long_p2).encode("utf-8")
        chash = hashlib.sha256(raw_bytes).hexdigest()
        fpath = data_dir / "va_printers.docx"
        fpath.write_bytes(raw_bytes)
        from m3.research import documents as doc_extract
        doc_extract.save_extracted_document_cache(
            chash,
            {"version": doc_extract.EXTRACTION_VERSION, "content_hash": chash, "pages": {"1": long_p1, "2": long_p2}, "page_count": 2, "char_count": len(long_p1) + len(long_p2)},
            version=doc_extract.EXTRACTION_VERSION,
        )
        db.add(
            PackageDocument(
                package_id=pkg1.id,
                source_url="https://sam.gov/api/prod/opps/v3/opportunities/resources/files/va1/download",
                source_url_hash=hashlib.sha256(b"va1").hexdigest(),
                original_filename="36C24727Q0150_1.docx",
                document_type="solicitation",
                download_status="downloaded",
                extraction_status="extracted",
                storage_path=str(fpath),
                content_hash=chash,
                file_size=len(raw_bytes),
                meta={"page_count": 2, "extracted_char_count": len(long_p1) + len(long_p2), "access_classification": {"public_file": True}},
            )
        )

        # INCOMP02: 1 extracted doc + 1 unacquired public doc -> MUST BE BLOCKED before dual-pass!
        _seed_extracted_doc(db, opps["INCOMP02"], data_dir, filename="Base.pdf", text="10 EA Rotary Compressor Ship to ZIP 21226.")
        pkg2 = db.query(SolicitationPackage).filter(SolicitationPackage.opportunity_id == opps["INCOMP02"].id).one()
        db.add(
            PackageDocument(
                package_id=pkg2.id,
                source_url="https://sam.gov/api/prod/opps/v3/opportunities/resources/files/inc2/download",
                source_url_hash=hashlib.sha256(b"inc2").hexdigest(),
                original_filename="Amendment_Missing.pdf",
                document_type="amendment",
                download_status="failed",
                extraction_status="pending",
                failure_reason="http_503",
                meta={"access_classification": {"public_file": True}},
            )
        )

        for nid in ("FULLDUAL01", "INCOMP02"):
            items[nid].stage = "stage3_prelim_ready"
            db.add(items[nid])
            db.add(PreliminaryAssessment(opportunity_id=opps[nid].id, tier="HIGH_PRIORITY", model="gpt-4o-mini", payload_json={"commercial_promise_score": 90, "extracted_docs_count": 1}))
        db.commit()

        seen_calls: list[tuple[str, str, int, int]] = []

        def dual_ai(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", pass1_data=None, segment_index=1, segment_count=1):
            seen_calls.append((metadata["notice_id"], pass_name, segment_index, segment_count))
            if pass_name == "pass1":
                if segment_index == 1:
                    return {"ok": True, "data": {"solicitation_and_amendments_reviewed": True, "is_tangible_product": True, "line_items": []}, "input_tokens": 500, "output_tokens": 120}
                return {
                    "ok": True,
                    "data": {
                        "solicitation_and_amendments_reviewed": True,
                        "is_tangible_product": True,
                        "product_summary": "Honeywell PM45 Barcode Printer",
                        "line_items": [{"clin": "0001", "description": "Honeywell PM45", "manufacturer": "Honeywell", "part_number": "MPM45-PM45-VA", "quantity": 8, "uom": "EA", "firm_guaranteed": True}],
                        "quantity_verification": {"firm_guaranteed_quantity": True, "contract_type": "firm_fixed_price", "total_firm_units": 8, "primary_uom": "EA"},
                        "shipping_destination": {"complete_address_found": True, "city": "Decatur", "state": "GA", "zip_code": "30033"},
                        "delivery_timeline": {"verified": True, "aro_days": 30},
                        "compliance_and_disqualifiers": {},
                    },
                    "input_tokens": 500,
                    "output_tokens": 180,
                }
            return {"ok": True, "data": {"confirmed_pure_service_or_construction": False, "firm_guaranteed_quantity_confirmed": True, "disagreements": [], "audit_notes": "Verified full segment."}, "input_tokens": 400, "output_tokens": 80}

        res = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=10,
            as_of_date=date(2026, 12, 18),
            allow_live_doc_acquisition=False,
            allow_live_historical=False,
            allow_independent_supplier_discovery=False,
            comprehensive_ai_fn=dual_ai,
            commit=True,
        )
        # FULLDUAL01 ran Pass 1 (seg 1 & 2) + Pass 2 (seg 1 & 2) = 4 calls; INCOMP02 was BLOCKED at $0!
        assert seen_calls == [
            ("FULLDUAL01", "pass1", 1, 2),
            ("FULLDUAL01", "pass1", 2, 2),
            ("FULLDUAL01", "pass2", 1, 2),
            ("FULLDUAL01", "pass2", 2, 2),
        ]
        assert res["incomplete_package_blocked"] == 1
        assert res["comprehensive_completed"] == 1
        assert res["visibility"]["comprehensive_research_completed"] == 1
        db.refresh(opps["FULLDUAL01"])
        cov = opps["FULLDUAL01"].raw_evidence["step4_comprehensive"]["coverage_ledger"]
        assert cov["dual_pass_complete"] is True
        assert cov["coverage_pct"] == 100.0
        assert cov["truncated_docs"] == 0
        assert cov["segment_count"] == 2
    finally:
        db.close()
        eng.dispose()


def test_final_acceptance_check3_and_5_independent_supplier_discovery_and_two_tier_rfq_gate(tmp_path, monkeypatch):
    """Checks #3 & #5: Broad category DB fallbacks (Global Industrial / Wynn Depot) stay in
    general_category_match and NEVER inflate RFQ readiness; M3 independently discovers new
    legitimate product-level suppliers beyond its existing DB with real contact info!"""
    from m3.research.batch_comprehensive import (
        _build_supplier_rfq_packets,
        _identify_verified_suppliers,
    )

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        # Seed ONLY broad general-category fallback suppliers (NOT Honeywell barcode printer dealers!)
        g1 = Supplier(name="Global Industrial", normalized_key="global_industrial", organization_kind="supplier", record_status="active", website="https://www.globalindustrial.com", product_categories=["industrial", "equipment"], brands=[])
        g2 = Supplier(name="Wynn Depot", normalized_key="wynn_depot", organization_kind="supplier", record_status="active", website="https://www.wynndepot.com", product_categories=["industrial", "equipment"], brands=[])
        db.add_all([g1, g2])
        db.flush()
        db.add_all([
            SupplierContact(supplier_id=g1.id, name="Sales", email="sales@globalindustrial.com", is_primary=True),
            SupplierContact(supplier_id=g2.id, name="Sales", email="sales@wynndepot.com", is_primary=True),
        ])
        opp = Opportunity(external_key="sam_csv:36C24727Q0150_1", solicitation_number="36C24727Q0150_1", title="Desktop Barcode and Mobile Printers", buyer_name="VA", product_category="equipment", raw_evidence={})
        db.add(opp)
        db.commit()

        review = {
            "product_summary": "Honeywell PM45 Barcode Printer",
            "exact_product_identified": True,
            "line_items": [{"clin": "0001", "description": "Honeywell PM45 Industrial Barcode Printer", "manufacturer": "Honeywell", "part_number": "MPM45-PM45-VA", "quantity": 8, "uom": "EA"}],
            "quantity_verification": {"verified_quantity_uom": True, "firm_guaranteed_quantity": True, "total_firm_units": 8, "primary_uom": "EA"},
            "shipping_destination": {"complete_address_found": True, "city": "Decatur", "state": "GA", "zip_code": "30033"},
            "delivery_timeline": {"verified": True, "aro_days": 30},
            "coverage_ledger": {"dual_pass_complete": True, "coverage_pct": 100.0},
            "named_oems_or_distributors": [],
        }
        pricing = {"prior_award_winners_excluded_from_rfq": ["Incumbent Printers LLC"]}

        # Case A: Without independent discovery -> Global Industrial & Wynn Depot stay general_category_match (0 verified product suppliers!)
        no_disc = _identify_verified_suppliers(db, opp, review, pricing, allow_independent_discovery=False)
        assert no_disc["verified_product_supplier_count"] == 0
        assert no_disc["general_category_supplier_count"] >= 0

        # Case B: With independent public web discovery -> discovers 2 NEW legitimate product-level barcode distributors!
        def fake_search(query: str):
            return [
                {"url": "https://www.amazon.com/dp/B000FAKE", "title": "Amazon marketplace (must exclude)"},
                {"url": "https://www.sam.gov/opp/123", "title": "SAM gov (must exclude)"},
                {"url": "https://www.barcodesinc.com/honeywell/part-mpm45-pm45-va.htm", "title": "Honeywell PM45 at BarcodesInc", "supplier_name": "BarcodesInc"},
                {"url": "https://www.posguys.com/barcode-printers/honeywell-pm45", "title": "Honeywell PM45 at POSGuys", "supplier_name": "POSGuys"},
            ]

        def fake_fetch(url: str) -> str:
            if "barcodesinc" in url:
                return '<html><body>Contact sales@barcodesinc.com or 800-351-9962 <a href="/request-a-quote">Quote</a></body></html>'
            return '<html><body>Call 800-903-6571 or email quotes@posguys.com</body></html>'

        with_disc = _identify_verified_suppliers(
            db,
            opp,
            review,
            pricing,
            allow_independent_discovery=True,
            discovery_search_fn=fake_search,
            discovery_fetch_fn=fake_fetch,
        )
        assert with_disc["verified_product_supplier_count"] == 2
        assert with_disc["independently_discovered_count"] == 2
        names = {s["name"] for s in with_disc["verified_suppliers"]}
        assert names == {"BarcodesInc", "POSGuys"}
        assert all(s["supplier_tier"] == "verified_product_supplier" for s in with_disc["verified_suppliers"])
        assert all(s["has_direct_contact"] is True for s in with_disc["verified_suppliers"])
        # Newly discovered suppliers are persisted as candidate rows in Supplier table for reuse!
        assert db.query(Supplier).filter(Supplier.name == "BarcodesInc").first() is not None

        # Verify RFQ draft packets pass ONLY for verified_product_supplier with direct contact!
        fake_item = UploadBatchItem(notice_id="36C24727Q0150_1", solicitation_number="36C24727Q0150_1", deadline_at=datetime(2026, 12, 30, tzinfo=timezone.utc))
        bundle = _build_supplier_rfq_packets(
            item=fake_item,
            opp=opp,
            review=review,
            pkg_info={"documents": [{"filename": "36C24727Q0150_1.docx", "version_label": "Base", "is_amendment": False, "content_hash": "abc"}]},
            supplier_info=with_disc,
        )
        assert bundle["auto_send_disabled"] is True
        assert bundle["complete_packets_count"] == 2
        assert bundle["meets_two_supplier_rfq_ready"] is True
    finally:
        db.close()
        eng.dispose()


def test_final_acceptance_check4_historical_pricing_scope_qty_uom_never_verifies_profit(tmp_path, monkeypatch):
    """Check #4: Historical award values alone (missing qty/UOM or bundled services) NEVER
    establish verified profitability or estimated profit."""
    from m3.research.batch_comprehensive import (
        _compute_preliminary_profitability,
        _run_historical_and_commercial_pricing,
    )

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        opp = Opportunity(external_key="sam_csv:CHECK4", solicitation_number="CHECK4", title="Signal Generator", raw_evidence={})
        db.add(opp)
        db.commit()

        review = {
            "line_items": [{"part_number": "AP5002A", "description": "Keysight AP5002A Signal Generator", "manufacturer": "Keysight"}],
            "quantity_verification": {"total_firm_units": 2.0, "primary_uom": "EA", "verified_quantity_uom": True},
            "compliance_and_disqualifiers": {"bundled_service_or_maintenance_required": False},
        }
        pricing = _run_historical_and_commercial_pricing(
            db,
            opp,
            review,
            allow_live_historical=False,
            allow_live_supplier_site_fetch=False,
            historical_fn=lambda _: {
                "normalized_awards": [
                    {
                        "awardee": "CONTRACTOR A",
                        "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
                        "total_award_value": 150000.0,
                        "unit_price": None,
                        "description": "Supply and on-site installation and preventive maintenance",
                    }
                ]
            },
        )
        assert pricing["historical_median_award_total_usd"] is None
        assert pricing["historical_median_context_award_usd"] == 150000.0
        assert pricing["historical_comparisons"][0]["award_scope"] in {
            "service_or_install_bundled",
            "contract_level_total_unknown_qty_or_scope",
        }

        prof = _compute_preliminary_profitability(review, pricing)
        assert prof["profitability_verified"] is False
        assert prof["firm_supplier_quote_required_for_bid_ready"] is True
        assert prof["estimated_award_revenue_usd"] is None
        assert prof["estimated_pretax_profit_usd"] is None
    finally:
        db.close()
        eng.dispose()


def test_final_acceptance_checks_6_7_8_automatic_workflow_resumption_and_legacy_isolation(tmp_path, monkeypatch):
    """Checks #6, #7, #8: Automatic CSV->Docs->Prelim->Step4 cycle with multi-wave attachment
    resumption across restarts, plus strict runtime isolation of legacy parallel_lanes/drain."""
    from types import SimpleNamespace

    from m3.research import nextbid_schedule as nbs
    from m3.research import parallel_lanes as pl
    from m3.research import scheduler as sched
    from m3.research.batch_comprehensive import (
        resume_incomplete_batch_attachments,
        run_automatic_batch_pipeline_cycle,
    )

    # Check #8: Strict legacy isolation when M3_BATCH_ORCHESTRATOR_ENABLED=1
    monkeypatch.setenv("M3_BATCH_ORCHESTRATOR_ENABLED", "1")
    assert pl.parallel_lanes_enabled() is False
    assert nbs.start_auto_pipeline_scheduler() is False
    drain_res = nbs.run_auto_pipeline_drain(force=False)
    assert drain_res.get("skipped") == "isolated_by_batch_orchestrator"

    calls: list[str] = []
    fake_settings = SimpleNamespace(
        nextbid_emergency_stop=True,
        nextbid_enabled=False,
        batch_orchestrator_enabled=True,
    )
    monkeypatch.setattr(sched, "get_settings", lambda: fake_settings)
    monkeypatch.setattr("m3.research.nextbid_killswitch.engage_emergency_stop", lambda **kw: None)
    monkeypatch.setattr("m3.research.nextbid_schedule.pause_scheduler", lambda **kw: None)
    monkeypatch.setattr(sched, "start_unified_watchdog", lambda: calls.append("watchdog") or True)
    monkeypatch.setattr("m3.research.batch_comprehensive.start_batch_orchestrator_loop", lambda: calls.append("batch_orch") or True)
    monkeypatch.setattr("m3.research.sam_sheet.start_sheet_import_worker", lambda: calls.append("sheet") or True)
    monkeypatch.setattr("m3.research.parallel_lanes.start_parallel_lanes", lambda: calls.append("LEGACY_LANES") or True)
    monkeypatch.setattr(sched, "start_auto_pipeline_scheduler", lambda: calls.append("LEGACY_DRAIN") or True)

    boot = sched.start_active_schedulers()
    assert boot["batch_orchestrator_started"] is True
    assert boot["legacy_research_isolated"] is True
    assert boot["parallel_lanes_started"] is False
    assert boot["standalone_auto_pipeline_started"] is False
    assert "LEGACY_LANES" not in calls
    assert "LEGACY_DRAIN" not in calls

    # Checks #6 & #7: Automatic end-to-end cycle + multi-wave attachment resumption across restart!
    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        csv_path = _write_csv(
            tmp_path / "auto_wave.csv",
            [
                _row("AUTO01", title="Keysight AP5002A Signal Generator Qty 2", deadline="2026-12-30", att_count="1"),
                _row("AUTO02", title="Easy-Laser XT770 Alignment System Qty 1", deadline="2026-12-30", att_count="1"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all():
            opp = db.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one()
            opp.official_url = f"https://sam.gov/opp/{uuid.uuid4().hex}/view"
            db.add(opp)
        db.commit()

        def fake_list(hex_id: str, **kw):
            return {
                "ok": True,
                "resources": [
                    {"resourceId": f"res_{hex_id[:8]}", "name": f"{hex_id[:8]}_RFQ.txt", "type": "file", "accessLevel": "public"}
                ],
            }

        def fake_dl(*, notice_id: str, resource_id: str, filename: str, attachment_meta=None):
            p = data_dir / f"dl_{notice_id}_{filename}"
            txt = b"Solicitation RFQ: 2 EA Keysight AP5002A Signal Generator. Ship to Patuxent River, MD 20670. Delivery 30 days ARO."
            p.write_bytes(txt)
            return {"ok": True, "status_code": 200, "path": str(p), "content_hash": hashlib.sha256(txt).hexdigest(), "byte_size": len(txt)}

        # Wave 1 processes ONLY 1 of 2 items (simulating wave limit / restart interruption!)
        w1 = resume_incomplete_batch_attachments(db, batch_id, max_items=1, list_resources_fn=fake_list, download_resource_fn=fake_dl, commit=True)
        assert w1["incomplete_found"] == 2
        assert w1["processed"] == 1
        assert w1["remaining_after_wave"] == 1

        # Wave 2 automatically resumes the remaining 1 item + advances Prelim -> Step 4 with ZERO manual endpoints!
        def stub_prelim(*, system_prompt, user_prompt, model, max_output_tokens=500):
            return {"ok": True, "data": {"tier": "HIGH_PRIORITY", "commercial_promise_score": 88, "is_tangible_product": True, "likely_supply_fit": True, "reasons": ["Clear product"], "unresolved_questions": []}, "input_tokens": 200, "output_tokens": 80}

        def stub_comp(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", **kw):
            if pass_name == "pass2":
                return {"ok": True, "data": {"firm_guaranteed_quantity_confirmed": True, "disagreements": []}, "input_tokens": 150, "output_tokens": 50}
            return {
                "ok": True,
                "data": {
                    "solicitation_and_amendments_reviewed": True,
                    "is_tangible_product": True,
                    "product_summary": "Keysight AP5002A Signal Generator",
                    "line_items": [{"clin": "0001", "description": "Keysight AP5002A", "manufacturer": "Keysight", "part_number": "AP5002A", "quantity": 2, "uom": "EA", "firm_guaranteed": True}],
                    "quantity_verification": {"firm_guaranteed_quantity": True, "contract_type": "firm_fixed_price", "total_firm_units": 2, "primary_uom": "EA"},
                    "shipping_destination": {
                        "complete_address_found": True,
                        "recipient_facility": "NAWCAD Patuxent River",
                        "street": "22473 Millstone Rd",
                        "city": "Patuxent River",
                        "state": "MD",
                        "zip_code": "20670",
                    },
                    "delivery_timeline": {"verified": True, "aro_days": 30},
                    "compliance_and_disqualifiers": {},
                },
                "input_tokens": 250,
                "output_tokens": 100,
            }

        def stub_search(q: str):
            return [
                {"url": "https://www.testequity.com/product/keysight-ap5002a", "title": "TestEquity Keysight", "supplier_name": "TestEquity", "email": "sales@testequity.com"},
                {"url": "https://www.transcat.com/keysight-ap5002a", "title": "Transcat Keysight", "supplier_name": "Transcat", "email": "quotes@transcat.com"},
            ]

        cyc = run_automatic_batch_pipeline_cycle(
            db,
            batch_id=batch_id,
            doc_wave_limit=5,
            prelim_wave_limit=5,
            step4_wave_limit=5,
            as_of_date=date(2026, 12, 18),
            allow_live_historical=False,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
            prelim_ai_fn=stub_prelim,
            comprehensive_ai_fn=stub_comp,
            discovery_search_fn=stub_search,
            commit=True,
        )
        assert cyc["ok"] is True
        assert cyc["work_done"] is True
        b0 = cyc["batches"][0]
        assert b0["stage2_docs"]["processed"] == 1
        assert b0["stage2_docs"]["remaining_after_wave"] == 0
        assert b0["stage3_prelim"]["assessed"] == 2
        assert b0["stage4_comprehensive"]["comprehensive_completed"] == 2
        assert b0["stage4_comprehensive"]["rfq_ready_count"] == 2
    finally:
        db.close()
        eng.dispose()


def test_step4_recovers_from_postgres_ssl_disconnect_without_duplicate_openai(tmp_path, monkeypatch):
    """Reproduce exact production failure: PostgreSQL SSL connection closed unexpectedly
    inside Step 4 pricing/catalog lookup AFTER dual-pass OpenAI completes.

    Verifies:
      1. OpenAI transaction is released BEFORE external AI/HTTP calls (no idle-in-txn).
      2. Paid dual-pass review is durably committed BEFORE downstream pricing/supplier HTTP.
      3. Recovery reconnects on a fresh session and finishes the item cleanly.
      4. ZERO duplicate paid OpenAI calls occur on recovery!
    """
    from sqlalchemy.exc import OperationalError as SAOperationalError

    from m3.research import batch_comprehensive as bc

    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    SessionMaker = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    try:
        csv_path = _write_csv(
            tmp_path / "ssl_recovery.csv",
            [_row("REC-SSL-001", title="Actuator Assembly Part 264367001-29", deadline="2027-01-25")],
        )
        ing = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 19), commit=True)
        batch_id = uuid.UUID(ing["batch_id"])
        item = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).one()
        opp = db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).one()
        _seed_extracted_doc(
            db,
            opp,
            data_dir,
            filename="REC_SSL_001.txt",
            text=(
                "Solicitation REC-SSL-001. Supply 4 EA Honeywell Actuator P/N 264367001-29. "
                "Ship to DLA Distribution, 2001 Mission Dr, New Cumberland, PA 17070. "
                "Delivery required within 30 days ARO."
            ),
        )
        item.stage = "stage3_prelim_ready"
        db.add(item)
        db.add(
            PreliminaryAssessment(
                batch_item_id=item.id,
                opportunity_id=opp.id,
                doc_fingerprint="fp-rec-ssl-001",
                prompt_version="step3_prelim_v4_20261218",
                model="gpt-4o-mini",
                tier="HIGH_PRIORITY",
                confidence=0.9,
                payload_json={"classification": "HIGH_PRIORITY", "commercial_promise_score": 95, "extracted_docs_count": 1},
            )
        )
        db.commit()

        ai_calls: list[str] = []
        in_txn_during_ai: list[bool] = []
        in_txn_during_hist: list[bool] = []

        def stub_ai(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", **kw):
            ai_calls.append(pass_name)
            in_txn_during_ai.append(db.in_transaction())
            if pass_name == "pass2":
                return {"ok": True, "data": {"firm_guaranteed_quantity_confirmed": True, "disagreements": []}, "input_tokens": 120, "output_tokens": 40}
            return {
                "ok": True,
                "data": {
                    "solicitation_and_amendments_reviewed": True,
                    "is_tangible_product": True,
                    "product_summary": "Honeywell Actuator P/N 264367001-29",
                    "line_items": [
                        {
                            "clin": "0001",
                            "description": "Honeywell Actuator",
                            "manufacturer": "Honeywell",
                            "part_number": "264367001-29",
                            "quantity": 4,
                            "uom": "EA",
                            "firm_guaranteed": True,
                        }
                    ],
                    "quantity_verification": {"firm_guaranteed_quantity": True, "contract_type": "firm_fixed_price", "total_firm_units": 4, "primary_uom": "EA"},
                    "shipping_destination": {
                        "complete_address_found": True,
                        "recipient_facility": "DLA Distribution",
                        "street": "2001 Mission Dr",
                        "city": "New Cumberland",
                        "state": "PA",
                        "zip_code": "17070",
                    },
                    "delivery_timeline": {"verified": True, "aro_days": 30},
                    "compliance_and_disqualifiers": {},
                },
                "input_tokens": 200,
                "output_tokens": 80,
            }

        def stub_hist(h_item: dict):
            in_txn_during_hist.append(db.in_transaction())
            return {"ok": True, "normalized_awards": []}

        # Inject the EXACT production PostgreSQL OperationalError on the first
        # post-dual-pass supplier lookup so item-level recovery MUST trigger!
        orig_identify = bc._identify_verified_suppliers
        injected = {"count": 0}

        def flaky_identify(*args, **kwargs):
            if injected["count"] == 0:
                injected["count"] += 1
                raise SAOperationalError(
                    "SELECT catalog_products.id FROM catalog_products WHERE mpn ILIKE :mpn",
                    {"mpn": "%264367001-29%"},
                    Exception("SSL connection has been closed unexpectedly"),
                )
            return orig_identify(*args, **kwargs)

        monkeypatch.setattr(bc, "_identify_verified_suppliers", flaky_identify)

        def stub_search(q: str):
            return [
                {"url": "https://www.grainger-dist.example/264367001-29", "title": "Honeywell 264367001-29", "supplier_name": "Alpha Controls", "email": "sales@alphacontrols.example"},
                {"url": "https://www.beta-supply.example/264367001-29", "title": "Honeywell 264367001-29", "supplier_name": "Beta Supply", "email": "rfq@betasupply.example"},
            ]

        res = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=5,
            as_of_date=date(2026, 12, 19),
            allow_live_doc_acquisition=False,
            allow_live_historical=True,
            allow_independent_supplier_discovery=True,
            comprehensive_ai_fn=stub_ai,
            historical_fn=stub_hist,
            discovery_search_fn=stub_search,
            session_factory=SessionMaker,
            commit=True,
        )

        # 1. Zero open DB transaction during external OpenAI & historical HTTP calls!
        assert in_txn_during_ai == [False, False]
        assert in_txn_during_hist == [False, False]
        # 2. Exact 1x Pass 1 + 1x Pass 2 — ZERO duplicate paid OpenAI calls on recovery!
        assert ai_calls == ["pass1", "pass2"]
        assert res["db_recoveries"] == 1
        assert res["comprehensive_reused_zero_cost"] == 1
        assert res["comprehensive_completed"] == 1
        assert res["rfq_ready_count"] == 1
        assert res["errors"] == 0
    finally:
        db.close()
        eng.dispose()


def test_step4_failed_item_isolated_and_does_not_block_batch(tmp_path, monkeypatch):
    """A persistently failing individual research item must NEVER block subsequent items
    in the same batch, and must enter cooldown/quarantine so it cannot infinite-loop."""
    from m3.research import batch_comprehensive as bc

    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    SessionMaker = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    try:
        csv_path = _write_csv(
            tmp_path / "poison_batch.csv",
            [
                _row("POISON-ITEM-001", title="Poison Item Actuator", deadline="2027-01-25"),
                _row("HEALTHY-ITEM-002", title="Healthy Item Pressure Gauge", deadline="2027-01-25"),
            ],
        )
        ing = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 19), commit=True)
        batch_id = uuid.UUID(ing["batch_id"])
        items = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
        by_notice = {it.notice_id: it for it in items}
        item1 = by_notice["POISON-ITEM-001"]
        item1_id = item1.id
        item2 = by_notice["HEALTHY-ITEM-002"]
        opp1 = db.query(Opportunity).filter(Opportunity.id == item1.opportunity_id).one()
        opp2 = db.query(Opportunity).filter(Opportunity.id == item2.opportunity_id).one()

        _seed_extracted_doc(
            db,
            opp1,
            data_dir,
            filename="poison.txt",
            text="Solicitation POISON-ITEM-001. 5 EA Honeywell Valve P/N V-999. Ship to Denver, CO 80202. 30 days ARO.",
        )
        _seed_extracted_doc(
            db,
            opp2,
            data_dir,
            filename="healthy.txt",
            text="Solicitation HEALTHY-ITEM-002. 10 EA Ashcroft Pressure Gauge P/N 1009-SW. Ship to Columbus, OH 43218. 20 days ARO.",
        )
        for it, opp, score in ((item1, opp1, 99), (item2, opp2, 85)):
            it.stage = "stage3_prelim_ready"
            db.add(it)
            db.add(
                PreliminaryAssessment(
                    batch_item_id=it.id,
                    opportunity_id=opp.id,
                    doc_fingerprint=f"fp-{it.notice_id}",
                    prompt_version="step3_prelim_v4_20261218",
                    model="gpt-4o-mini",
                    tier="HIGH_PRIORITY",
                    confidence=0.9,
                    payload_json={"classification": "HIGH_PRIORITY", "commercial_promise_score": score, "extracted_docs_count": 1},
                )
            )
        db.commit()

        orig_pricing = bc._run_historical_and_commercial_pricing

        def poison_first_item(s, opp, review, **kw):
            if opp.solicitation_number == "POISON-ITEM-001":
                raise RuntimeError("simulated_persistent_poison_failure")
            return orig_pricing(s, opp, review, **kw)

        monkeypatch.setattr(bc, "_run_historical_and_commercial_pricing", poison_first_item)

        def stub_ai(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", **kw):
            if pass_name == "pass2":
                return {"ok": True, "data": {"firm_guaranteed_quantity_confirmed": True, "disagreements": []}, "input_tokens": 100, "output_tokens": 40}
            return {
                "ok": True,
                "data": {
                    "solicitation_and_amendments_reviewed": True,
                    "is_tangible_product": True,
                    "product_summary": metadata["title"],
                    "line_items": [{"clin": "0001", "description": metadata["title"], "manufacturer": "Ashcroft", "part_number": "1009-SW", "quantity": 10, "uom": "EA", "firm_guaranteed": True}],
                    "quantity_verification": {"firm_guaranteed_quantity": True, "contract_type": "firm_fixed_price", "total_firm_units": 10, "primary_uom": "EA"},
                    "shipping_destination": {
                        "complete_address_found": True,
                        "recipient_facility": "DLA Land and Maritime",
                        "street": "3990 E Broad St",
                        "city": "Columbus",
                        "state": "OH",
                        "zip_code": "43218",
                    },
                    "delivery_timeline": {"verified": True, "aro_days": 20},
                    "compliance_and_disqualifiers": {},
                },
                "input_tokens": 150,
                "output_tokens": 60,
            }

        def stub_search(q: str):
            return [
                {"url": "https://www.gauge-dist1.example/1009", "title": "Ashcroft 1009-SW", "supplier_name": "Gauge Dist 1", "email": "sales@gaugedist1.example"},
                {"url": "https://www.gauge-dist2.example/1009", "title": "Ashcroft 1009-SW", "supplier_name": "Gauge Dist 2", "email": "rfq@gaugedist2.example"},
            ]

        res1 = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=5,
            as_of_date=date(2026, 12, 19),
            allow_live_doc_acquisition=False,
            allow_live_historical=False,
            allow_independent_supplier_discovery=True,
            comprehensive_ai_fn=stub_ai,
            discovery_search_fn=stub_search,
            session_factory=SessionMaker,
            commit=True,
        )

        # Item 1 failed cleanly in isolation while Item 2 completed full dual-pass + RFQ ready!
        assert res1["errors"] == 1
        assert res1["comprehensive_completed"] == 1
        assert res1["rfq_ready_count"] == 1

        with SessionMaker() as check_db:
            it1_db = check_db.query(UploadBatchItem).filter(UploadBatchItem.id == item1_id).one()
            err_meta = (it1_db.row_payload_json or {}).get("step4_item_error") or {}
            assert err_meta.get("error_count") == 1
            assert err_meta.get("cooldown_until")

            # Immediate next cycle skips Item 1 while in cooldown (zero repeated poison loop!)
            res2 = run_batch_step4_orchestrator(
                check_db,
                batch_id,
                max_items=5,
                as_of_date=date(2026, 12, 19),
                allow_live_doc_acquisition=False,
                allow_live_historical=False,
                comprehensive_ai_fn=stub_ai,
                session_factory=SessionMaker,
                commit=True,
            )
            assert res2["candidates_selected"] == 0
            assert res2["errors"] == 0
    finally:
        db.close()
        eng.dispose()


def test_orchestrator_and_watchdog_detect_stall_while_heartbeat_alive(monkeypatch):
    """Detect a stalled batch orchestrator even when its thread & heartbeat remain fresh,
    and ensure legitimate budget pauses are NOT falsely flagged as stalls."""
    from datetime import timedelta

    from m3.research import batch_comprehensive as bc
    from m3.research import scheduler as sched

    orig_state = dict(bc._ORCH_STATE)
    orig_thread = bc._ORCH_THREAD

    class _AliveThread:
        def is_alive(self) -> bool:
            return True

    try:
        now = datetime.now(timezone.utc)
        bc._ORCH_THREAD = _AliveThread()  # type: ignore[assignment]
        monkeypatch.setenv("M3_BATCH_ORCHESTRATOR_ENABLED", "1")
        monkeypatch.setattr(bc, "start_batch_orchestrator_loop", lambda: False)

        # Case 1: Fresh heartbeat + alive thread, but 3 consecutive error cycles -> STALLED!
        bc._ORCH_STATE.update(
            {
                "started": True,
                "last_heartbeat": now.isoformat(),
                "last_progress_at": now.isoformat(),
                "active_batches": 1,
                "consecutive_error_cycles": 3,
                "consecutive_no_progress_cycles": 3,
                "budget_paused": False,
                "idle_reason": None,
                "last_error": "OperationalError: SSL connection has been closed unexpectedly",
            }
        )
        st1 = bc.batch_orchestrator_status()
        assert st1["alive"] is True
        assert st1["stalled"] is True
        assert st1["stall_reason"] == "consecutive_cycle_errors:3"

        # Watchdog surfaces the stall cleanly on /healthz/detail telemetry!
        monkeypatch.setattr("m3.db.get_engine", lambda: type("_E", (), {"dispose": lambda self: None})())
        sched._watchdog_tick(tick_index=1)
        wd = sched.unified_watchdog_status()
        assert wd["batch_orch_stalled"] is True
        assert wd["batch_orch_stall_reason"] == "consecutive_cycle_errors:3"

        # Case 2: Fresh heartbeat + 0 errors, but active batch with no progress for 15 min -> STALLED!
        bc._ORCH_STATE.update(
            {
                "last_heartbeat": now.isoformat(),
                "last_progress_at": (now - timedelta(minutes=15)).isoformat(),
                "active_batches": 1,
                "consecutive_error_cycles": 0,
                "consecutive_no_progress_cycles": 2,
                "budget_paused": False,
            }
        )
        st2 = bc.batch_orchestrator_status()
        assert st2["alive"] is True
        assert st2["stalled"] is True
        assert str(st2["stall_reason"]).startswith("no_forward_progress_while_heartbeat_alive:")

        # Case 3: Legitimate daily budget pause with active batch -> NOT falsely stalled!
        bc._ORCH_STATE["budget_paused"] = True
        st3 = bc.batch_orchestrator_status()
        assert st3["stalled"] is False
        assert st3["stall_reason"] is None
    finally:
        bc._ORCH_STATE.clear()
        bc._ORCH_STATE.update(orig_state)
        bc._ORCH_THREAD = orig_thread


def test_step4_pass1_to_pass2_recovery_and_interrupted_spend_reconciliation(tmp_path, monkeypatch):
    """Verify:
    1. If Pass 2 fails/raises after Pass 1 completes, Pass 1 is durably checkpointed and
       NEVER repeated on recovery (only Pass 2 runs on the second attempt!).
    2. Interrupted OpenAI spending reservations (both mid-call exceptions and stale
       orphaned 'reserved' rows from a process crash) are cleanly reconciled so daily
       and monthly OpenAI budgets never leak.
    """
    from datetime import timedelta

    from m3.models import ResearchSpendEvent
    from m3.research.batch_comprehensive import reconcile_stale_spend_reservations

    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    SessionMaker = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    try:
        csv_path = _write_csv(
            tmp_path / "p1_p2_recovery.csv",
            [_row("P1P2-REC-001", title="Fluke 87V Multimeter", deadline="2027-01-25")],
        )
        ing = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 19), commit=True)
        batch_id = uuid.UUID(ing["batch_id"])
        item = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).one()
        opp = db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).one()
        _seed_extracted_doc(
            db,
            opp,
            data_dir,
            filename="P1P2_REC_001.txt",
            text=(
                "Solicitation P1P2-REC-001. Supply 6 EA Fluke 87V Industrial Multimeter. "
                "Ship to Naval Station Norfolk, 1530 Gilbert St, Norfolk, VA 23511. "
                "Delivery required within 21 days ARO."
            ),
        )
        item.stage = "stage3_prelim_ready"
        db.add(item)
        db.add(
            PreliminaryAssessment(
                batch_item_id=item.id,
                opportunity_id=opp.id,
                doc_fingerprint="fp-p1p2-rec-001",
                prompt_version="step3_prelim_v4_20261218",
                model="gpt-4o-mini",
                tier="HIGH_PRIORITY",
                confidence=0.9,
                payload_json={"classification": "HIGH_PRIORITY", "commercial_promise_score": 92, "extracted_docs_count": 1},
            )
        )
        # Seed a stale orphaned 'reserved' spend event from a simulated prior container crash (30m ago)
        stale_ev = ResearchSpendEvent(
            spend_date=date(2026, 12, 19),
            batch_id=batch_id,
            objective="step4_comprehensive_dual_pass_review",
            model="gpt-4o-mini",
            status="reserved",
            estimated_cost_usd=0.25,
            input_tokens=5000,
            output_tokens=1000,
            meta={"notice_id": "CRASHED-OLD"},
        )
        stale_ev.created_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        db.add(stale_ev)
        db.commit()
        stale_id = stale_ev.id

        calls: list[str] = []
        p2_attempts = {"n": 0}

        def stub_ai(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", **kw):
            calls.append(pass_name)
            if pass_name == "pass1":
                return {
                    "ok": True,
                    "data": {
                        "solicitation_and_amendments_reviewed": True,
                        "is_tangible_product": True,
                        "product_summary": "Fluke 87V Industrial Multimeter",
                        "line_items": [{"clin": "0001", "description": "Fluke 87V", "manufacturer": "Fluke", "part_number": "87V", "quantity": 6, "uom": "EA", "firm_guaranteed": True}],
                        "quantity_verification": {"firm_guaranteed_quantity": True, "contract_type": "firm_fixed_price", "total_firm_units": 6, "primary_uom": "EA"},
                        "shipping_destination": {
                            "complete_address_found": True,
                            "recipient_facility": "Naval Station Norfolk",
                            "street": "1530 Gilbert St",
                            "city": "Norfolk",
                            "state": "VA",
                            "zip_code": "23511",
                        },
                        "delivery_timeline": {"verified": True, "aro_days": 21},
                        "compliance_and_disqualifiers": {},
                    },
                    "input_tokens": 220,
                    "output_tokens": 90,
                }
            p2_attempts["n"] += 1
            if p2_attempts["n"] == 1:
                raise TimeoutError("simulated_pass2_network_timeout")
            return {"ok": True, "data": {"firm_guaranteed_quantity_confirmed": True, "disagreements": []}, "input_tokens": 110, "output_tokens": 45}

        def stub_search(q: str):
            return [
                {"url": "https://www.fluke-dist1.example/87v", "title": "Fluke 87V", "supplier_name": "Fluke Dist 1", "email": "sales@flukedist1.example"},
                {"url": "https://www.fluke-dist2.example/87v", "title": "Fluke 87V", "supplier_name": "Fluke Dist 2", "email": "rfq@flukedist2.example"},
            ]

        # Run 1: Pass 1 succeeds & checkpoints; Pass 2 raises TimeoutError.
        # Stale reservation from crash MUST be released; Run 1 spend event MUST be reconciled to committed (Pass 1 actuals, not stuck reserved!).
        res1 = run_batch_step4_orchestrator(
            db,
            batch_id,
            max_items=5,
            as_of_date=date(2026, 12, 19),
            allow_live_doc_acquisition=False,
            allow_live_historical=False,
            allow_independent_supplier_discovery=True,
            comprehensive_ai_fn=stub_ai,
            discovery_search_fn=stub_search,
            session_factory=SessionMaker,
            commit=True,
        )
        assert res1["errors"] == 1
        assert calls == ["pass1", "pass2"]

        with SessionMaker() as s_chk:
            stale_after = s_chk.query(ResearchSpendEvent).filter(ResearchSpendEvent.id == stale_id).one()
            assert stale_after.status == "released"
            assert float(stale_after.estimated_cost_usd) == 0.0
            reserved_left = s_chk.query(ResearchSpendEvent).filter(ResearchSpendEvent.status == "reserved").count()
            assert reserved_left == 0

            # Run 2: Recovery resumes directly at Pass 2 WITHOUT repeating Pass 1!
            res2 = run_batch_step4_orchestrator(
                s_chk,
                batch_id,
                max_items=5,
                as_of_date=date(2026, 12, 19),
                allow_live_doc_acquisition=False,
                allow_live_historical=False,
                allow_independent_supplier_discovery=True,
                comprehensive_ai_fn=stub_ai,
                discovery_search_fn=stub_search,
                session_factory=SessionMaker,
                commit=True,
            )
            assert res2["errors"] == 0
            assert res2["comprehensive_completed"] == 1
            assert res2["rfq_ready_count"] == 1
            # Pass 1 ran ONCE total across both runs; Pass 2 ran on retry and succeeded!
            assert calls == ["pass1", "pass2", "pass2"]
            assert s_chk.query(ResearchSpendEvent).filter(ResearchSpendEvent.status == "reserved").count() == 0
            assert reconcile_stale_spend_reservations(s_chk, commit=True) == 0
    finally:
        db.close()
        eng.dispose()


def test_stage2_twelve_exhausted_items_cannot_block_healthy_thirteenth_and_public_extract_resolves(tmp_path, monkeypatch):
    """Twelve exhausted high-priority items MUST NOT starve a healthy thirteenth item,
    and free public-extract SAM notice ID resolution must work during automatic resumption.
    """
    from m3.research.batch_comprehensive import resume_incomplete_batch_attachments
    from m3.research.batch_documents import (
        STAGE_DOCS_PENDING,
        STAGE_DOCS_READY,
        select_next_batch_items_for_docs,
    )

    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        rows = [
            _row(f"EXH{i:02d}", title=f"Exhausted Industrial Pump {i}", deadline="2026-12-28", att_count="1")
            for i in range(1, 13)
        ]
        # 13th item has later deadline (lower priority than all 12 exhausted items) and NO hex notice ID yet!
        h13_row = _row("HEALTHY13", title="Healthy Fluke 87V Multimeter Qty 5", deadline="2027-01-15", att_count="1")
        h13_row["Link"] = ""
        rows.append(h13_row)
        csv_path = _write_csv(tmp_path / "twelve_exhausted.csv", rows)
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        items = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
        for it in items:
            if str(it.notice_id).startswith("EXH"):
                it.priority_band = 1
                it.priority_score = 100
                it.stage = STAGE_DOCS_PENDING
                it.hold_reason = "doc_acquisition_retries_exhausted:sam_hex_notice_id_unresolved"
                it.existing_evidence_json = {
                    "doc_acquisition": {
                        "attempts": 3,
                        "retries_exhausted": True,
                        "next_retry_at": None,
                    }
                }
                db.add(it)
            else:
                it.priority_band = 2
                it.priority_score = 50
                it.stage = STAGE_DOCS_PENDING
                it.hold_reason = "public_attachments_awaiting_acquisition"
                it.existing_evidence_json = {}
                opp_h = db.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one()
                opp_h.official_url = None
                opp_h.raw_evidence = {}
                db.add(opp_h)
                db.add(it)
        db.commit()

        # Unified selector skips all 12 exhausted items and selects ONLY HEALTHY13!
        unified_selected = select_next_batch_items_for_docs(db, batch_id, limit=12)
        assert [it.notice_id for it in unified_selected] == ["HEALTHY13"]

        healthy_hex = uuid.uuid4().hex
        extract_calls: list[set[str]] = []

        def fake_public_extract(needed: set[str]):
            extract_calls.append(set(needed))
            return {"ok": True, "mapped": {"HEALTHY13": healthy_hex}, "matched": 1, "rows_scanned": 50}

        def fake_list(hex_id: str, **kw):
            assert hex_id == healthy_hex
            return {
                "ok": True,
                "resources": [
                    {"resourceId": "res_h13", "name": "HEALTHY13_RFQ.txt", "type": "file", "accessLevel": "public"}
                ],
            }

        def fake_dl(*, notice_id: str, resource_id: str, filename: str, attachment_meta=None):
            p = data_dir / f"dl_{notice_id}_{filename}"
            txt = b"RFQ HEALTHY13: 5 EA Fluke 87V Industrial Multimeter. Ship to Denver, CO 80202."
            p.write_bytes(txt)
            return {
                "ok": True,
                "status_code": 200,
                "path": str(p),
                "content_hash": hashlib.sha256(txt).hexdigest(),
                "byte_size": len(txt),
            }

        res = resume_incomplete_batch_attachments(
            db,
            batch_id,
            max_items=12,
            use_public_daily_extract=True,
            stream_public_extract_fn=fake_public_extract,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
            commit=True,
        )
        assert res["processed"] == 1
        assert res["docs_ready"] == 1
        assert res["hex_resolved"] >= 1
        assert res["genuine_progress_units"] >= 2
        assert res["queue_diag"]["skipped_retries_exhausted"] == 12
        assert len(extract_calls) == 1

        healthy_after = db.query(UploadBatchItem).filter(UploadBatchItem.notice_id == "HEALTHY13").one()
        assert healthy_after.stage == STAGE_DOCS_READY
        # Exhausted items remain untouched (attempts still 3).
        for exh in db.query(UploadBatchItem).filter(UploadBatchItem.notice_id.like("EXH%")).all():
            assert exh.existing_evidence_json["doc_acquisition"]["attempts"] == 3
    finally:
        db.close()
        eng.dispose()


def test_stage2_backoff_and_owner_held_items_cannot_cause_spin_loops(tmp_path, monkeypatch):
    """Future-backoff, owner-held, and non-retryable items MUST NOT spin-loop
    or trigger false stall alarms.
    """
    from datetime import timedelta

    from m3.policy.owner_rules import HOLD_KIND_OWNER_ACTION
    from m3.research import batch_comprehensive as bc
    from m3.research.batch_documents import STAGE_DOCS_PENDING

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    orig_state = dict(bc._ORCH_STATE)
    orig_thread = bc._ORCH_THREAD

    class _AliveThread:
        def is_alive(self) -> bool:
            return True

    try:
        csv_path = _write_csv(
            tmp_path / "backoff_owner.csv",
            [
                _row("OWN01", title="PIEE Controlled Valve", deadline="2026-12-30", att_count="1"),
                _row("NONRET01", title="Non-retryable Restricted Gear", deadline="2026-12-30", att_count="1"),
                _row("BACKOFF01", title="Transient Retry Delay Sensor", deadline="2026-12-30", att_count="1"),
            ],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

        for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all():
            it.stage = STAGE_DOCS_PENDING
            if it.notice_id == "OWN01":
                it.hold_kind = HOLD_KIND_OWNER_ACTION
                it.hold_reason = "piee_login_required"
            elif it.notice_id == "NONRET01":
                it.existing_evidence_json = {"doc_acquisition": {"attempts": 1, "retryable": False}}
            else:
                it.existing_evidence_json = {
                    "doc_acquisition": {
                        "attempts": 1,
                        "next_retry_at": (t0 + timedelta(minutes=30)).isoformat(),
                    }
                }
            db.add(it)
        db.commit()

        bc._ORCH_THREAD = _AliveThread()  # type: ignore[assignment]
        monkeypatch.setenv("M3_BATCH_ORCHESTRATOR_ENABLED", "1")
        bc._ORCH_STATE.update(
            {
                "started": True,
                "last_heartbeat": datetime.now(timezone.utc).isoformat(),
                "last_progress_at": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
                "consecutive_error_cycles": 0,
                "consecutive_no_progress_cycles": 0,
                "budget_paused": False,
                "idle_reason": None,
            }
        )

        for _ in range(6):
            summary = bc.run_automatic_batch_pipeline_cycle(
                db,
                batch_id=batch_id,
                now=t0,
                as_of_date=date(2026, 12, 19),
                use_public_daily_extract=False,
                commit=True,
            )
            assert summary["work_done"] is False
            assert summary["progress_units"] == 0
            assert summary["eligible_work_pending"] is False
            assert summary["idle_reason"] == "awaiting_retry_backoff"
            assert summary["next_retry_at"] is not None
            assert summary["batches"][0]["stage2_docs"]["processed"] == 0

            wait_sec = bc._record_orchestrator_cycle_state(summary)
            assert wait_sec >= 15  # Must sleep poll_sec, NEVER 5s spin-loop!

        st = bc.batch_orchestrator_status()
        assert st["stalled"] is False
        assert st["idle_reason"] == "awaiting_retry_backoff"
        assert st["consecutive_no_progress_cycles"] == 0
    finally:
        bc._ORCH_STATE.clear()
        bc._ORCH_STATE.update(orig_state)
        bc._ORCH_THREAD = orig_thread
        db.close()
        eng.dispose()


def test_stage2_repeated_noop_cycles_cannot_reset_progress_watchdog(tmp_path, monkeypatch):
    """Repeated Stage 2 attempts that produce zero durable downloads/extractions/transitions
    MUST NOT reset ``last_progress_at`` and MUST trigger genuine stall detection.
    """
    from datetime import timedelta

    from m3.research import batch_comprehensive as bc
    from m3.research.batch_documents import STAGE_DOCS_PENDING

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    orig_state = dict(bc._ORCH_STATE)
    orig_thread = bc._ORCH_THREAD

    class _AliveThread:
        def is_alive(self) -> bool:
            return True

    try:
        rows = [
            _row(f"NOOP{i:02d}", title=f"Transient Failing Pump {i}", deadline="2026-12-30", att_count="1")
            for i in range(1, 15)
        ]
        csv_path = _write_csv(tmp_path / "noop_watchdog.csv", rows)
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all():
            opp = db.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one()
            opp.official_url = f"https://sam.gov/opp/{uuid.uuid4().hex}/view"
            it.stage = STAGE_DOCS_PENDING
            db.add(opp)
            db.add(it)
        db.commit()

        def failing_list(hex_id: str, **kw):
            return {"ok": False, "status_code": 503, "error": "upstream_unavailable"}

        initial_prog_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        bc._ORCH_THREAD = _AliveThread()  # type: ignore[assignment]
        monkeypatch.setenv("M3_BATCH_ORCHESTRATOR_ENABLED", "1")
        bc._ORCH_STATE.update(
            {
                "started": True,
                "last_heartbeat": datetime.now(timezone.utc).isoformat(),
                "last_progress_at": initial_prog_ts,
                "consecutive_error_cycles": 0,
                "consecutive_no_progress_cycles": 0,
                "budget_paused": False,
                "idle_reason": None,
            }
        )

        t_cursor = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        for idx in range(5):
            summary = bc.run_automatic_batch_pipeline_cycle(
                db,
                batch_id=batch_id,
                doc_wave_limit=2,
                now=t_cursor + timedelta(minutes=idx),
                as_of_date=date(2026, 12, 19),
                use_public_daily_extract=False,
                list_resources_fn=failing_list,
                commit=True,
            )
            assert summary["batches"][0]["stage2_docs"]["processed"] == 2
            assert summary["batches"][0]["stage2_docs"]["genuine_progress_units"] == 0
            assert summary["progress_units"] == 0
            assert summary["work_done"] is False
            assert summary["eligible_work_pending"] is True
            bc._record_orchestrator_cycle_state(summary)

        st = bc.batch_orchestrator_status()
        assert st["last_progress_at"] == initial_prog_ts  # NEVER reset by no-op attempts!
        assert st["consecutive_no_progress_cycles"] == 5
        assert st["stalled"] is True
        assert st["stall_reason"] == "no_forward_progress_cycles:5"
    finally:
        bc._ORCH_STATE.clear()
        bc._ORCH_STATE.update(orig_state)
        bc._ORCH_THREAD = orig_thread
        db.close()
        eng.dispose()


def test_stage2_amendments_and_pending_extractions_cannot_be_indefinitely_starved(tmp_path, monkeypatch):
    """Amendments and already-downloaded pending extractions MUST receive guaranteed
    processing slots even behind a larger queue of higher-score fresh items.
    """
    from m3.research.batch_documents import STAGE_DOCS_PENDING, select_stage2_queue_items

    eng, db, _ = _make_session(tmp_path, monkeypatch)
    try:
        rows = [
            _row(f"FRESH{i:02d}", title=f"High Score Fresh Item {i}", deadline="2026-12-25", att_count="2")
            for i in range(1, 21)
        ]
        rows.append(_row("PENDEX01", title="Downloaded Pending Extract 1", deadline="2027-01-20", att_count="1"))
        rows.append(_row("PENDEX02", title="Downloaded Pending Extract 2", deadline="2027-01-21", att_count="1"))
        rows.append(_row("AMEND01", title="Amended Solicitation 1", deadline="2027-01-22", att_count="1"))
        rows.append(_row("AMEND02", title="Amended Solicitation 2", deadline="2027-01-23", att_count="1"))

        csv_path = _write_csv(tmp_path / "anti_starve.csv", rows)
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])

        for it in db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all():
            it.stage = STAGE_DOCS_PENDING
            if str(it.notice_id).startswith("FRESH"):
                it.priority_band = 1
                it.priority_score = 100
                it.hold_reason = "public_attachments_awaiting_acquisition"
            elif str(it.notice_id).startswith("PENDEX"):
                it.priority_band = 3
                it.priority_score = 20
                it.hold_reason = "documents_pending_extraction"
            else:
                it.priority_band = 3
                it.priority_score = 20
                it.import_disposition = "amended"
                it.hold_reason = "amendment_detected_check_new_attachments"
            db.add(it)
        db.commit()

        selected, diag = select_stage2_queue_items(db, batch_id, limit=12)
        selected_ids = {it.notice_id for it in selected}
        assert len(selected) == 12
        assert "PENDEX01" in selected_ids and "PENDEX02" in selected_ids
        assert "AMEND01" in selected_ids and "AMEND02" in selected_ids
        assert diag["eligible_pending_extraction"] == 2
        assert diag["eligible_amendments"] == 2
    finally:
        db.close()
        eng.dispose()


def test_restart_cannot_duplicate_paid_research_and_download_counter_never_decreases(tmp_path, monkeypatch):
    """Restarting / re-running cycles MUST NOT duplicate paid Step 3 or Step 4 OpenAI
    research, and ``attachments_downloaded`` MUST NEVER decrease on re-attempts.
    """
    from m3.models import ResearchSpendEvent
    from m3.research.batch_comprehensive import run_automatic_batch_pipeline_cycle
    from m3.research.batch_documents import acquire_documents_for_batch_item, batch_document_visibility

    eng, db, data_dir = _make_session(tmp_path, monkeypatch)
    try:
        csv_path = _write_csv(
            tmp_path / "restart_idempotent.csv",
            [_row("IDEMP01", title="Keysight AP5002A Signal Generator Qty 2", deadline="2026-12-30", att_count="2")],
        )
        intake = ingest_upload_batch(db, csv_path, reference_date=date(2026, 12, 18), commit=True)
        batch_id = uuid.UUID(intake["batch_id"])
        item = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).one()
        opp = db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).one()
        opp.official_url = f"https://sam.gov/opp/{uuid.uuid4().hex}/view"
        db.add(opp)
        db.commit()

        def fake_list(hex_id: str, **kw):
            return {
                "ok": True,
                "resources": [
                    {"resourceId": "r1", "name": "RFQ_Part1.txt", "type": "file", "accessLevel": "public"},
                    {"resourceId": "r2", "name": "RFQ_Part2.txt", "type": "file", "accessLevel": "public"},
                ],
            }

        def fake_dl(*, notice_id: str, resource_id: str, filename: str, attachment_meta=None):
            p = data_dir / f"dl_{notice_id}_{resource_id}_{filename}"
            txt = f"Doc {resource_id}: 2 EA Keysight AP5002A Signal Generator. Ship to Patuxent River, MD 20670. Delivery 30 days ARO.".encode()
            p.write_bytes(txt)
            return {
                "ok": True,
                "status_code": 200,
                "path": str(p),
                "content_hash": hashlib.sha256(txt).hexdigest(),
                "byte_size": len(txt),
            }

        ai_counts = {"prelim": 0, "pass1": 0, "pass2": 0}

        def stub_prelim(*, system_prompt, user_prompt, model, max_output_tokens=500):
            ai_counts["prelim"] += 1
            return {
                "ok": True,
                "data": {
                    "tier": "HIGH_PRIORITY",
                    "commercial_promise_score": 90,
                    "is_tangible_product": True,
                    "likely_supply_fit": True,
                    "reasons": ["Clear product"],
                    "unresolved_questions": [],
                },
                "input_tokens": 200,
                "output_tokens": 80,
            }

        def stub_comp(*, metadata, text_blocks, unresolved_questions, model, pass_name="pass1", **kw):
            ai_counts[pass_name] += 1
            if pass_name == "pass2":
                return {
                    "ok": True,
                    "data": {"firm_guaranteed_quantity_confirmed": True, "disagreements": []},
                    "input_tokens": 150,
                    "output_tokens": 50,
                }
            return {
                "ok": True,
                "data": {
                    "solicitation_and_amendments_reviewed": True,
                    "is_tangible_product": True,
                    "product_summary": "Keysight AP5002A Signal Generator",
                    "line_items": [
                        {
                            "clin": "0001",
                            "description": "Keysight AP5002A",
                            "manufacturer": "Keysight",
                            "part_number": "AP5002A",
                            "quantity": 2,
                            "uom": "EA",
                            "firm_guaranteed": True,
                        }
                    ],
                    "quantity_verification": {
                        "firm_guaranteed_quantity": True,
                        "contract_type": "firm_fixed_price",
                        "total_firm_units": 2,
                        "primary_uom": "EA",
                    },
                    "shipping_destination": {
                        "complete_address_found": True,
                        "recipient_facility": "NAWCAD Patuxent River",
                        "street": "22473 Millstone Rd",
                        "city": "Patuxent River",
                        "state": "MD",
                        "zip_code": "20670",
                    },
                    "delivery_timeline": {"verified": True, "aro_days": 30},
                    "compliance_and_disqualifiers": {},
                },
                "input_tokens": 250,
                "output_tokens": 100,
            }

        # Run 1: Acquires 2 docs + Prelim + Dual-Pass Step 4
        r1 = run_automatic_batch_pipeline_cycle(
            db,
            batch_id=batch_id,
            as_of_date=date(2026, 12, 19),
            use_public_daily_extract=False,
            allow_live_historical=False,
            allow_independent_supplier_discovery=False,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
            prelim_ai_fn=stub_prelim,
            comprehensive_ai_fn=stub_comp,
            commit=True,
        )
        assert r1["progress_units"] > 0
        vis1 = batch_document_visibility(db, batch_id)
        assert vis1["attachments_downloaded"] == 2
        assert ai_counts == {"prelim": 1, "pass1": 1, "pass2": 1}

        # Re-attempt Stage 2 on the same item (e.g. amendment check / restart reuse):
        # attachments_downloaded MUST stay 2 (NEVER drop to 0!).
        db.refresh(item)
        acquire_documents_for_batch_item(
            db,
            item,
            allow_ocr=True,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
        )
        db.commit()
        vis2 = batch_document_visibility(db, batch_id)
        assert vis2["attachments_downloaded"] == 2

        # Run 2 (simulated restart): ZERO duplicate paid OpenAI calls!
        r2 = run_automatic_batch_pipeline_cycle(
            db,
            batch_id=batch_id,
            as_of_date=date(2026, 12, 19),
            use_public_daily_extract=False,
            allow_live_historical=False,
            allow_independent_supplier_discovery=False,
            list_resources_fn=fake_list,
            download_resource_fn=fake_dl,
            prelim_ai_fn=stub_prelim,
            comprehensive_ai_fn=stub_comp,
            commit=True,
        )
        assert r2["progress_units"] == 0
        assert ai_counts == {"prelim": 1, "pass1": 1, "pass2": 1}
        committed_events = (
            db.query(ResearchSpendEvent)
            .filter(ResearchSpendEvent.batch_id == batch_id, ResearchSpendEvent.status == "committed")
            .all()
        )
        assert len(committed_events) == 2  # Exactly 1 Step 3 + 1 Step 4!
    finally:
        db.close()
        eng.dispose()



