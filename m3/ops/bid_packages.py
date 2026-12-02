"""Outbound bid package assembly — owner reviews, signs, and submits every bid.

Never auto-submits. Material input changes invalidate prior owner approval.
Completeness labels: submission_ready | needs_manual_completion.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.config import get_settings
from m3.models import (
    BidPackage,
    BidPackageVersion,
    Opportunity,
    SolicitationPackage,
    SupplierQuote,
    User,
)
from m3.ops.company_profile import m3_profile
from m3.ops.pricing import evaluate_bid_economics
from m3.ops.readiness import evaluate_readiness


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def _fingerprint(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:40]


def _store_dir(package_id: uuid.UUID, version: int) -> Path:
    root = get_settings().data_root() / "bid_packages" / str(package_id) / f"v{version}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def build_checklist(
    *,
    solicitation_complete: bool,
    eligibility_verified: bool,
    firm_quote: bool,
    availability: bool,
    delivery: bool,
    economics_ok: bool,
    financing_confirmed: bool = False,  # post-award only — not a bid hard gate
    pre_award_financing_qualified: bool = False,
    owner_reviewed_binding_award_risk: bool = False,
    compliance_complete: bool,
    docs_complete: bool,
    company_profile_ok: bool,
    amendment_acks: bool,
    signatures_required: list[str],
    form_fill_reliable: bool,
) -> dict[str, Any]:
    items = [
        {"id": "solicitation_requirements", "ok": solicitation_complete, "label": "Extracted solicitation requirements"},
        {"id": "submission_documents", "ok": docs_complete, "label": "Required submission documents identified"},
        {"id": "pricing_schedule", "ok": firm_quote and economics_ok, "label": "Pricing schedule / line-item pricing"},
        {"id": "technical_compliance", "ok": compliance_complete, "label": "Technical compliance responses"},
        {"id": "company_information", "ok": company_profile_ok, "label": "Company information (CAGE/SAM)"},
        {"id": "certifications", "ok": compliance_complete, "label": "Required certifications"},
        {"id": "amendment_acknowledgments", "ok": amendment_acks, "label": "Amendment acknowledgments"},
        {"id": "supplier_documentation", "ok": firm_quote and availability, "label": "Supplier documentation"},
        {"id": "submission_instructions", "ok": docs_complete, "label": "Submission instructions"},
        {"id": "required_signatures", "ok": False, "label": "Required signatures (owner only)", "owner_action": True},
        {"id": "eligibility", "ok": eligibility_verified, "label": "Verified eligibility"},
        {"id": "delivery_feasibility", "ok": delivery, "label": "Delivery feasibility"},
        {
            "id": "pre_award_financing_qualification",
            "ok": pre_award_financing_qualified,
            "label": "Pre-award financing qualification (not guaranteed funding)",
        },
        {
            "id": "binding_award_risk_owner_review",
            "ok": owner_reviewed_binding_award_risk,
            "label": "Owner reviewed binding-award / financing exposure risk",
            "owner_action": True,
        },
        {
            "id": "post_award_financing_confirmation",
            "ok": financing_confirmed,
            "label": "Post-award financing confirmation (required before fulfillment, not before bid)",
            "fulfillment_gate": True,
        },
        {"id": "form_population", "ok": form_fill_reliable, "label": "Official form field population"},
    ]
    missing = [i["id"] for i in items if not i.get("ok") and not i.get("fulfillment_gate")]
    # Never claim submission_ready if signatures or pre-award financing missing
    hard_missing = [
        x
        for x in missing
        if x
        in {
            "required_signatures",
            "pre_award_financing_qualification",
            "binding_award_risk_owner_review",
            "pricing_schedule",
            "eligibility",
            "solicitation_requirements",
        }
    ]
    if hard_missing or missing:
        label = "needs_manual_completion"
    else:
        label = "submission_ready"
    return {
        "items": items,
        "missing": missing,
        "hard_missing": hard_missing,
        "completeness_label": label,
        "signatures_required": signatures_required,
        "auto_submit_prohibited": True,
        "final_financing_required_for_bid_submission": False,
        "final_financing_required_for_fulfillment": True,
        "guaranteed_funding": False,
    }


def assemble_snapshot(
    db: Session,
    *,
    opportunity: Opportunity,
    quote: SupplierQuote | None = None,
    proposed_bid_value: float | None = None,
    financing_fees: float | None = None,
    financing_confirmed: bool = False,
    pre_award_financing_qualified: bool | None = None,
    owner_reviewed_binding_award_risk: bool = False,
    lender_eligibility_documented: bool = False,
    financing_pathway_documented: bool = False,
    bid_creates_binding_obligation_on_award: bool | None = None,
    m3_may_decline_award_without_consequence: bool | None = None,
    compliance_complete: bool = False,
    bid_docs_complete: bool = False,
    eligibility_verified: bool | None = None,
    availability_confirmed: bool = False,
    delivery_feasible: bool = False,
    solicitation_complete: bool = False,
    amendment_acks: bool = False,
    form_fill_reliable: bool = False,
    line_items: list[dict[str, Any]] | None = None,
    extracted_requirements: list[str] | None = None,
    submission_instructions: str | None = None,
    original_forms: list[dict[str, Any]] | None = None,
    field_values_for_manual_forms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    profile = m3_profile(db)
    company_ok = bool((profile.get("cage_code") or "").strip()) and (
        str(profile.get("sam_registration_status") or "").lower() in {"active", "registered", "ok"}
        or bool(profile.get("cage_code"))
    )
    bid_val = proposed_bid_value
    if bid_val is None:
        bid_val = opportunity.proposed_bid_value
    landed = None
    if quote and quote.total_product_cost is not None:
        landed = (quote.total_product_cost or 0) + (quote.freight_cost or 0) + (quote.other_costs or 0)

    economics = evaluate_bid_economics(
        proposed_bid_value=bid_val,
        product_cost=landed,
        financing_fees=financing_fees,
        owner_cash_required=0,
    )
    firm = bool(quote and quote.status == "firm")
    checkpoint = getattr(opportunity, "financing_checkpoint_status", None)
    readiness = evaluate_readiness(
        product_verified=True,
        solicitation_complete=solicitation_complete,
        eligibility_verified=eligibility_verified,
        open_live=opportunity.status in {"saved", "pursuing", "open", "active"},
        committed_award_value=opportunity.committed_award_value,
        has_firm_supplier_quote=firm,
        quote_expired=bool(quote and quote.status == "expired"),
        availability_confirmed=availability_confirmed,
        delivery_feasible=delivery_feasible,
        proposed_bid_value=bid_val,
        landed_cost=landed,
        financing_fees=financing_fees,
        owner_cash_required=0,
        financing_confirmed=financing_confirmed,
        compliance_complete=compliance_complete,
        bid_docs_complete=bid_docs_complete,
        owner_approved_current_version=False,
        submitted=False,
        financing_lane_id=opportunity.financing_lane_id or "initial_trade_finance",
        lender_eligibility_documented=lender_eligibility_documented,
        financing_pathway_documented=financing_pathway_documented,
        owner_reviewed_binding_award_risk=owner_reviewed_binding_award_risk,
        bid_creates_binding_obligation_on_award=bid_creates_binding_obligation_on_award,
        m3_may_decline_award_without_consequence=m3_may_decline_award_without_consequence,
        financing_checkpoint_status=checkpoint,
    )
    pre_ok = (
        pre_award_financing_qualified
        if pre_award_financing_qualified is not None
        else bool(readiness.get("pre_award_financing_qualified"))
    )
    checklist = build_checklist(
        solicitation_complete=solicitation_complete,
        eligibility_verified=bool(eligibility_verified),
        firm_quote=firm,
        availability=availability_confirmed,
        delivery=delivery_feasible,
        economics_ok=bool(economics.get("commercially_viable")),
        financing_confirmed=financing_confirmed,
        pre_award_financing_qualified=pre_ok,
        owner_reviewed_binding_award_risk=owner_reviewed_binding_award_risk,
        compliance_complete=compliance_complete,
        docs_complete=bid_docs_complete,
        company_profile_ok=company_ok,
        amendment_acks=amendment_acks,
        signatures_required=["owner_authorized_signature"],
        form_fill_reliable=form_fill_reliable,
    )

    sol_pkg = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.solicitation_number == opportunity.solicitation_number)
        .order_by(SolicitationPackage.updated_at.desc())
        .first()
        if opportunity.solicitation_number
        else None
    )

    snapshot = {
        "opportunity": {
            "id": str(opportunity.id),
            "title": opportunity.display_title or opportunity.title,
            "solicitation_number": opportunity.solicitation_number,
            "buyer_name": opportunity.buyer_name,
            "deadline_at": opportunity.deadline_at.isoformat() if opportunity.deadline_at else None,
            "official_url": opportunity.official_url,
            "source_key": opportunity.source_key,
            "committed_award_value": opportunity.committed_award_value,
            "financing_lane_id": opportunity.financing_lane_id,
            "financing_checkpoint_status": readiness.get("financing_checkpoint_status"),
        },
        "financing_workflow": {
            "pre_award_qualified": readiness.get("pre_award_financing_qualified"),
            "checkpoint_status": readiness.get("financing_checkpoint_status"),
            "binding_award_exposure": readiness.get("binding_award_exposure"),
            "final_financing_required_for_bid_ready": False,
            "final_financing_required_for_fulfillment": True,
            "guaranteed_funding": False,
        },
        "company": {
            "legal_name": profile.get("legal_name"),
            "cage_code": profile.get("cage_code"),
            "uei": profile.get("uei"),
            "sam_registration_status": profile.get("sam_registration_status"),
            "state": profile.get("state"),
            "naics_codes": profile.get("naics_codes"),
        },
        "extracted_requirements": extracted_requirements or [],
        "line_items": line_items or [],
        "supplier_quote": {
            "id": str(quote.id) if quote else None,
            "status": quote.status if quote else None,
            "total_product_cost": quote.total_product_cost if quote else None,
            "freight_cost": quote.freight_cost if quote else None,
            "valid_until": quote.valid_until.isoformat() if quote and quote.valid_until else None,
        }
        if quote
        else None,
        "economics": economics,
        "readiness": readiness,
        "submission_instructions": submission_instructions,
        "original_forms": original_forms or [],
        "field_values_for_manual_forms": field_values_for_manual_forms or {},
        "form_fill_reliable": form_fill_reliable,
        "solicitation_package_id": str(sol_pkg.id) if sol_pkg else None,
        "prohibitions": {
            "automated_bid_submission": True,
            "automated_signatures": True,
            "automated_award_acceptance": True,
            "automated_financing_commitments": True,
        },
        "assembled_at": _utc().isoformat(),
    }
    return {"snapshot": snapshot, "checklist": checklist, "economics": economics, "readiness": readiness}


def create_or_version_package(
    db: Session,
    *,
    opportunity: Opportunity,
    actor: User | None,
    quote: SupplierQuote | None = None,
    proposed_bid_value: float | None = None,
    financing_fees: float | None = None,
    financing_confirmed: bool = False,
    pre_award_financing_qualified: bool | None = None,
    owner_reviewed_binding_award_risk: bool = False,
    lender_eligibility_documented: bool = False,
    financing_pathway_documented: bool = False,
    bid_creates_binding_obligation_on_award: bool | None = None,
    m3_may_decline_award_without_consequence: bool | None = None,
    compliance_complete: bool = False,
    bid_docs_complete: bool = False,
    eligibility_verified: bool | None = None,
    availability_confirmed: bool = False,
    delivery_feasible: bool = False,
    solicitation_complete: bool = False,
    amendment_acks: bool = False,
    form_fill_reliable: bool = False,
    line_items: list[dict[str, Any]] | None = None,
    extracted_requirements: list[str] | None = None,
    submission_instructions: str | None = None,
    original_forms: list[dict[str, Any]] | None = None,
    field_values_for_manual_forms: dict[str, Any] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    assembled = assemble_snapshot(
        db,
        opportunity=opportunity,
        quote=quote,
        proposed_bid_value=proposed_bid_value,
        financing_fees=financing_fees,
        financing_confirmed=financing_confirmed,
        pre_award_financing_qualified=pre_award_financing_qualified,
        owner_reviewed_binding_award_risk=owner_reviewed_binding_award_risk,
        lender_eligibility_documented=lender_eligibility_documented,
        financing_pathway_documented=financing_pathway_documented,
        bid_creates_binding_obligation_on_award=bid_creates_binding_obligation_on_award,
        m3_may_decline_award_without_consequence=m3_may_decline_award_without_consequence,
        compliance_complete=compliance_complete,
        bid_docs_complete=bid_docs_complete,
        eligibility_verified=eligibility_verified,
        availability_confirmed=availability_confirmed,
        delivery_feasible=delivery_feasible,
        solicitation_complete=solicitation_complete,
        amendment_acks=amendment_acks,
        form_fill_reliable=form_fill_reliable,
        line_items=line_items,
        extracted_requirements=extracted_requirements,
        submission_instructions=submission_instructions,
        original_forms=original_forms,
        field_values_for_manual_forms=field_values_for_manual_forms,
    )
    snap = assembled["snapshot"]
    checklist = assembled["checklist"]
    fp = _fingerprint({"snapshot": snap, "checklist": checklist})

    pkg = (
        db.query(BidPackage)
        .filter(BidPackage.opportunity_id == opportunity.id)
        .order_by(BidPackage.created_at.desc())
        .first()
    )
    if not pkg:
        pkg = BidPackage(
            opportunity_id=opportunity.id,
            status="draft",
            current_version=0,
            label=label or (opportunity.display_title or opportunity.title)[:255],
            created_by=actor.id if actor else None,
        )
        db.add(pkg)
        db.flush()

    # Invalidate prior approved version on material change
    prior = (
        db.query(BidPackageVersion)
        .filter(BidPackageVersion.package_id == pkg.id, BidPackageVersion.version == pkg.current_version)
        .first()
        if pkg.current_version
        else None
    )
    if prior and prior.status == "owner_approved" and prior.input_fingerprint != fp:
        prior.status = "superseded"
        prior.approval_invalidated_at = _utc()
        prior.approval_invalidation_reason = "material_inputs_changed"
        db.add(prior)

    new_ver = (pkg.current_version or 0) + 1
    store = _store_dir(pkg.id, new_ver)
    manifest_path = store / "package_manifest.json"
    manifest_path.write_text(
        json.dumps({"snapshot": snap, "checklist": checklist}, indent=2, default=str),
        encoding="utf-8",
    )

    version = BidPackageVersion(
        package_id=pkg.id,
        version=new_ver,
        status="draft",
        completeness_label=checklist["completeness_label"],
        proposed_bid_value=proposed_bid_value or opportunity.proposed_bid_value,
        supplier_quote_id=quote.id if quote else None,
        input_fingerprint=fp,
        snapshot=snap,
        checklist=checklist,
        storage_path=str(store),
        created_by=actor.id if actor else None,
    )
    pkg.current_version = new_ver
    pkg.status = "draft"
    db.add(version)
    db.add(pkg)
    db.commit()
    db.refresh(version)
    db.refresh(pkg)

    return {
        "ok": True,
        "package_id": str(pkg.id),
        "version": new_ver,
        "completeness_label": checklist["completeness_label"],
        "checklist": checklist,
        "storage_path": str(store),
        "readiness": assembled["readiness"],
        "auto_submit": False,
    }


def mark_owner_approved(
    db: Session,
    *,
    package_id: uuid.UUID,
    version: int,
    actor: User,
) -> dict[str, Any]:
    """Owner approval only — does NOT submit the bid."""
    ver = (
        db.query(BidPackageVersion)
        .filter(BidPackageVersion.package_id == package_id, BidPackageVersion.version == version)
        .first()
    )
    if not ver:
        return {"ok": False, "error": "version_not_found"}
    ver.status = "owner_approved"
    ver.approved_by = actor.id
    ver.approved_at = _utc()
    pkg = db.query(BidPackage).filter(BidPackage.id == package_id).first()
    if pkg:
        pkg.status = "owner_approved"
        db.add(pkg)
    db.add(ver)
    db.commit()
    return {
        "ok": True,
        "status": "owner_approved",
        "submitted": False,
        "completeness_label": ver.completeness_label,
        "note": (
            "Owner must personally sign and submit. Application will not submit."
            + (
                " Package still labeled needs_manual_completion."
                if ver.completeness_label != "submission_ready"
                else ""
            )
        ),
    }


def record_manual_submission(
    db: Session,
    *,
    package_id: uuid.UUID,
    version: int,
    actor: User,
    channel: str,
    confirmation: str,
) -> dict[str, Any]:
    """Record that the owner already submitted externally — never performs submission."""
    ver = (
        db.query(BidPackageVersion)
        .filter(BidPackageVersion.package_id == package_id, BidPackageVersion.version == version)
        .first()
    )
    if not ver:
        return {"ok": False, "error": "version_not_found"}
    if ver.status != "owner_approved":
        return {"ok": False, "error": "must_be_owner_approved_before_recording_submission"}
    ver.status = "submitted"
    ver.submitted_at = _utc()
    ver.submission_channel = (channel or "")[:128]
    ver.submission_confirmation = confirmation
    pkg = db.query(BidPackage).filter(BidPackage.id == package_id).first()
    if pkg:
        pkg.status = "submitted"
        db.add(pkg)
    db.add(ver)
    db.commit()
    return {"ok": True, "status": "submitted", "recorded_by": str(actor.id), "automated": False}
