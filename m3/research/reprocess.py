"""Reprocess existing packages/candidates for quantity + procurement fit.

Uses stored excerpts first — no unnecessary re-download. Never invents fields.

Owns the permanent ordered solicitation analysis path (all sources):
body first → reject non-product → extract → gap attachments → obligations →
reconcile lines → verify closing/eligibility/submission → promote only when verified.
"""

from __future__ import annotations

import re
from typing import Any


from m3.models import SolicitationPackage
from m3.research.commercial_criteria import (
    INITIAL_EXCLUDE_CLASSES,
    STAGE_C,
    evaluate_bid_eligibility,
    evaluate_procurement_pipeline,
)
from m3.research.extract_fields import enrich_item_from_text
from m3.research.identity import apply_identity

_PLACEHOLDER = re.compile(r"(?i)^(unknown|none|n/?a|na|not\s*known|not_known|tbd|null|\-|—)?$")
_HIDDEN_OBLIGATION_RE = re.compile(
    r"(?i)\b("
    r"bid\s*bond|performance\s*bond|payment\s*bond|surety|"
    r"install(?:ation)?\s+required|furnish\s+and\s+install|"
    r"contractor\s+license|prevailing\s+wage|davis[\s-]bacon|"
    r"liquidated\s+damages|insurance\s+requirements?|"
    r"amendment\s+(?:no\.?|#)?\s*\d+|addendum\s+(?:no\.?|#)?\s*\d+"
    r")\b"
)
_SERVICE_BODY_HARD = re.compile(
    r"(?i)\b("
    r"freelance|content\s+contributor|consulting\s+services|advisory\s+services|"
    r"professional\s+services|staffing\s+services|temporary\s+(?:labor|personnel)|"
    r"janitorial\s+services|custodial\s+services|maintenance\s+services|"
    r"installation\s+services|construction\s+services|roadway\s+improvements|"
    r"building\s+automation\s+system\s+install"
    r")\b"
)
_TANGIBLE_GOODS = re.compile(
    r"(?i)\b("
    r"purchase\s+of|procurement\s+of\s+(?:equipment|supplies|materials|vehicles|goods)|"
    r"furnish(?:ing)?\s+(?:and\s+deliver)?|supply\s+of|"
    r"equipment|supplies|materials|vehicles?|trucks?|pumps?|furniture|commodit"
    r")\b"
)
_MIN_BODY_CHARS = 200
_REQUIRED_FOR_PROMOTE = (
    "title",
    "product_or_line_items",
    "quantity_or_lines",
    "deadline",
)


def package_to_candidate(pkg: SolicitationPackage) -> dict[str, Any]:
    from m3.research.classify import classify_requirement

    hint = pkg.classification_hint or {}
    detail = pkg.detail_fields or {}
    title = pkg.title or ""
    # Skip cancellations / conference-only notices as procurement fits
    if re_search_cancel(title):
        req = "not_applicable_non_solicitation"
    else:
        req = hint.get("requirement_class") or "unknown_mixed"
        if req in {"unknown_mixed", "unknown", "pending_classification", ""}:
            clf = classify_requirement(title, document_text=str(hint.get("description_excerpt") or "")[:2000])
            req = clf.get("requirement_class") or req
    item: dict[str, Any] = {
        "external_key": pkg.external_key,
        "title": title,
        "solicitation_number": pkg.solicitation_number,
        "buyer_name": pkg.buyer,
        "official_url": pkg.authoritative_url,
        "source_key": pkg.source_key,
        "requirement_class": req,
        "solicitation_status": detail.get("solicitation_status")
        or hint.get("solicitation_status")
        or ("open" if "la_ramp" in (pkg.source_key or "") or "hf3r" in (pkg.source_key or "") else "unknown"),
        "quantity": hint.get("quantity") or detail.get("extracted_quantity"),
        "quantity_kind": hint.get("quantity_kind") or detail.get("extracted_quantity_kind"),
        "quantity_evidence": hint.get("quantity_evidence") or detail.get("extracted_quantity_evidence"),
        "record_type": detail.get("record_type"),
        "verified_individual_solicitation": detail.get("record_type") == "INDIVIDUAL_SOLICITATION"
        or pkg.url_kind in {"detail", "document"}
        or bool(pkg.solicitation_number),
        "package_status": pkg.package_status,
        "classification_hint": hint,
        "detail_fields": detail,
    }
    return apply_identity(item)


def re_search_cancel(title: str) -> bool:
    import re

    return bool(
        re.search(
            r"(?i)\b(cancellation|cancelled|bid\s+solicitation\s+cancellation|"
            r"pre-quote\s+conference|means\s+to\s+access\s+state\s+contracts)\b",
            title or "",
        )
    )


def collect_package_text(pkg: SolicitationPackage, *, max_chars: int = 100000) -> str:
    parts: list[str] = []
    detail = pkg.detail_fields or {}
    if detail.get("description_excerpt"):
        parts.append(str(detail["description_excerpt"]))
    hint = pkg.classification_hint or {}
    if hint.get("description_excerpt"):
        parts.append(str(hint["description_excerpt"]))
    for d in pkg.documents or []:
        if d.extracted_excerpt:
            parts.append(d.extracted_excerpt)
        if sum(len(p) for p in parts) >= max_chars:
            break
    return "\n".join(parts)[:max_chars]


def _is_placeholder(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, (list, dict)) and not val:
        return True
    s = str(val).strip()
    return not s or bool(_PLACEHOLDER.fullmatch(s))


def _missing_fields(item: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if _is_placeholder(item.get("title")):
        missing.append("title")
    has_product = not _is_placeholder(item.get("product_description") or item.get("description"))
    has_lines = bool(item.get("verified_line_items") or item.get("line_items"))
    if not has_product and not has_lines:
        missing.append("product_or_line_items")
    has_qty = item.get("quantity") not in (None, "", 0) or (
        item.get("quantity_semantic") == "MULTI_LINE_ITEM"
        and (item.get("verified_line_items") or item.get("line_items"))
    )
    if not has_qty:
        missing.append("quantity_or_lines")
    deadline = (
        item.get("deadline_at")
        or item.get("response_deadline")
        or item.get("closing_date")
        or item.get("deadline_extracted")
    )
    if _is_placeholder(deadline):
        missing.append("deadline")
    if _is_placeholder(item.get("buyer_name") or item.get("buyer") or item.get("buyer_extracted")):
        missing.append("buyer")
    if _is_placeholder(
        item.get("submission_instructions")
        or item.get("submission_method")
        or item.get("submission_instructions_extracted")
    ):
        missing.append("submission")
    return missing


def _scan_hidden_obligations(text: str) -> list[str]:
    hits: list[str] = []
    for m in _HIDDEN_OBLIGATION_RE.finditer(text or ""):
        hit = re.sub(r"\s+", " ", m.group(0)).strip()[:80]
        if hit and hit.lower() not in {h.lower() for h in hits}:
            hits.append(hit)
        if len(hits) >= 12:
            break
    return hits


def run_ordered_solicitation_analysis(
    item: dict[str, Any],
    *,
    body_text: str | None = None,
    attachment_texts: list[dict[str, Any]] | None = None,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Permanent ordered gate for all procurement sources.

    Steps: body → classify/reject → extract → gap attachments (stored only unless
    allow_network) → hidden obligations → line reconcile via enrich → eligibility →
    promote only when complete+verified. Never guesses; never promotes incomplete.
    """
    from m3.research.classify import classify_solicitation_item
    from m3.research.owner_queues import map_to_primary_disposition

    if allow_network:
        raise RuntimeError(
            "ordered_solicitation_analysis: network retrieval requires explicit owner authorization"
        )

    work = apply_identity(dict(item))
    trail: list[str] = ["ordered_analysis:body_first"]
    body = (body_text or work.get("document_text") or work.get("description") or "")
    body = str(body or "")
    listing_only = bool(work.get("is_listing_preview_only"))
    if not body.strip() and _is_placeholder(work.get("title")):
        trail.append("ordered_analysis:no_body_text")
        return {
            "item": work,
            "rejected": False,
            "reject_reason": None,
            "missing_fields": ["solicitation_body"],
            "hidden_obligations": [],
            "pipeline": {"stage": None, "excluded": False, "reasons": ["no_solicitation_body"]},
            "bid": {"bid_eligible": False, "ready_to_submit": False},
            "disposition": "verified_product_information_needed",
            "promoted": False,
            "complete_verified": False,
            "trail": trail,
        }

    # 1–2. Classify from title+body; hard-reject service/install/maint/construction
    # even when the stored body is still thin (do not wait for a perfect package).
    work["document_text"] = body
    work = classify_solicitation_item(work)
    req = str(work.get("requirement_class") or "")
    title_blob = f"{work.get('title') or ''}\n{body[:3000]}"
    if _SERVICE_BODY_HARD.search(title_blob) and not _TANGIBLE_GOODS.search(title_blob):
        req = "services"
        work["requirement_class"] = "services"
        work["include_in_product_resale"] = False
        trail.append("ordered_analysis:hard_service_body_override")
    trail.append(f"ordered_analysis:class={req}")
    if req in INITIAL_EXCLUDE_CLASSES or req in {
        "services",
        "professional_services",
        "maintenance_repair_services",
        "construction",
        "product_with_significant_installation",
        "vendor_qualification",
    }:
        pipe = {
            "stage": None,
            "excluded": True,
            "reasons": [f"class:{req}"],
            "product_opportunity": False,
            "quantity_defined": False,
        }
        return {
            "item": work,
            "rejected": True,
            "reject_reason": f"class:{req}",
            "missing_fields": [],
            "hidden_obligations": _scan_hidden_obligations(body),
            "pipeline": pipe,
            "bid": {"bid_eligible": False, "ready_to_submit": False},
            "disposition": "confirmed_disqualification",
            "promoted": False,
            "complete_verified": False,
            "trail": trail + ["ordered_analysis:rejected_non_product"],
        }

    body_incomplete = listing_only or len(body.strip()) < _MIN_BODY_CHARS
    if body_incomplete:
        trail.append("ordered_analysis:body_incomplete_or_listing_preview")
        return {
            "item": work,
            "rejected": False,
            "reject_reason": None,
            "missing_fields": ["solicitation_body_complete"],
            "hidden_obligations": [],
            "pipeline": {
                "stage": None,
                "excluded": False,
                "reasons": ["solicitation_body_incomplete_in_store"],
                "product_opportunity": True,
                "quantity_defined": False,
            },
            "bid": {"bid_eligible": False, "ready_to_submit": False},
            "disposition": "verified_product_information_needed",
            "promoted": False,
            "complete_verified": False,
            "trail": trail,
        }

    # 3. Extract all available fields from solicitation body
    work = enrich_item_from_text(work, body, source="ordered_body")
    # Title is often the product identity when class is already product
    if _is_placeholder(work.get("product_description") or work.get("description")) and not _is_placeholder(
        work.get("title")
    ):
        if req in {"product_supply", "product_with_incidental_services", "mixed_product_service"} or work.get(
            "include_in_product_resale"
        ):
            work["product_description"] = str(work.get("title") or "").strip()
            trail.append("ordered_analysis:product_description_from_title")
    trail.append("ordered_analysis:body_extract")

    # 4. Gap-driven stored attachment pass only
    missing = _missing_fields(work)
    used_attachments: list[str] = []
    for att in attachment_texts or []:
        if not missing:
            break
        label = str(att.get("label") or att.get("doc_type") or att.get("source") or "attachment")
        att_text = str(att.get("text") or "")
        if len(att_text.strip()) < 40:
            continue
        # Prefer attachments that look relevant to remaining gaps / obligations
        low = f"{label}\n{att_text[:800]}".lower()
        gap_relevant = any(
            key in low
            for key in (
                "schedule",
                "quantity",
                "line item",
                "spec",
                "amend",
                "addendum",
                "submission",
                "instruction",
                "bid form",
                "pricing",
            )
        ) or bool(missing)
        if not gap_relevant:
            continue
        before = set(missing)
        work = enrich_item_from_text(work, att_text, source=f"ordered_attachment:{label[:40]}")
        missing = _missing_fields(work)
        if set(missing) != before:
            used_attachments.append(label[:80])
            trail.append(f"ordered_analysis:attachment_filled={label[:60]}")

    # 5. Hidden obligations (always), even if product fields look complete
    combined_for_oblig = body
    if attachment_texts:
        combined_for_oblig += "\n" + "\n".join(
            str(a.get("text") or "")[:8000] for a in attachment_texts if a.get("text")
        )
    obligations = _scan_hidden_obligations(combined_for_oblig)
    work["hidden_obligations"] = obligations
    if obligations:
        trail.append(f"ordered_analysis:hidden_obligations={len(obligations)}")

    # 6–8. Pipeline + eligibility; promote only when complete+verified
    if not work.get("verified_individual_solicitation"):
        work["verified_individual_solicitation"] = True
        work["record_type"] = work.get("record_type") or "INDIVIDUAL_SOLICITATION"
    pipe = evaluate_procurement_pipeline(work, document_text=body)
    if pipe.get("enriched_fields"):
        work.update({k: v for k, v in pipe["enriched_fields"].items() if v is not None})
    bid = evaluate_bid_eligibility(work, pipe, document_text=body)
    missing = _missing_fields(work)
    complete = not any(m in missing for m in _REQUIRED_FOR_PROMOTE)
    # Never promote incomplete, expired, or unresolved gates as verified.
    # AI analysis alone (if present) never satisfies promotion — bid gates are deterministic.
    promoted = bool(
        complete
        and pipe.get("stage") == STAGE_C
        and pipe.get("quantity_defined")
        and bid.get("bid_eligible")
        and not pipe.get("excluded")
        and not (bid.get("deadline_gate") or {}).get("expired")
        and bid.get("supplier_quote_ready")
    )
    if not complete:
        trail.append(f"ordered_analysis:incomplete:{','.join(missing)}")
        # Fail-closed: incomplete never bid-eligible
        bid = dict(bid)
        bid["bid_eligible"] = False
        bid["ready_to_submit"] = False
        bid["incomplete_required_fields"] = list(missing)

    disposition = map_to_primary_disposition(work, pipe, bid=bid)
    if pipe.get("excluded"):
        disposition = "confirmed_disqualification"
    elif promoted:
        disposition = "verified_bid_opportunities"
    elif pipe.get("product_opportunity") and not complete:
        disposition = "verified_product_information_needed"

    work["procurement_pipeline"] = pipe
    work["bid_eligibility"] = bid
    work["ordered_analysis"] = {
        "missing_fields": missing,
        "hidden_obligations": obligations,
        "attachments_used": used_attachments,
        "promoted": promoted,
        "complete_verified": promoted,
        "trail": trail,
    }
    return {
        "item": work,
        "rejected": bool(pipe.get("excluded")),
        "reject_reason": (pipe.get("reasons") or [None])[0] if pipe.get("excluded") else None,
        "missing_fields": missing,
        "hidden_obligations": obligations,
        "pipeline": pipe,
        "bid": bid,
        "disposition": disposition,
        "promoted": promoted,
        "complete_verified": promoted,
        "attachments_used": used_attachments,
        "trail": trail,
    }


