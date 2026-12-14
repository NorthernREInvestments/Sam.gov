"""Authoritative quote-worthy evidence gate.

Why the stage was untrustworthy: ``_step_quote_worthy`` treated
requirement_class ≈ product + any downloaded file + a non-blank quantity
string as enough. That skipped set-aside eligibility, construction/food
scope, usable line items, award structure, and shipping evidence.

Quote-worthy (Sam may source when value/lane also pass) requires:
- open live solicitation (not archived/rejected)
- tangible product purchase (not construction/service/perishable food)
- dual-pass complete with usable firm line quantities
- known award basis (purchase structure)
- set-aside compatible with M3 eligibility (unrestricted OK; HUBZone etc. fail)
- no known disqualifying obligation
- solicitation package present (downloaded docs)
- supported award/estimate evidence at or above the $3k hard floor (unknown value
  is not enough). $10k+ is the preferred/ideal band for Sam priority ranking —
  not a second hard reject.

Unknown shipping/FOB is NOT a quote-worthy hard fail — freight terms can be
resolved during sourcing. Clear out-of-country / OCONUS-only ship-to IS a
hard fail (reuse ``overseas_shipping_reject_reason``).

Firm supplier quote is NOT required.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from m3.models import Opportunity
from m3.research.documents import quantity_is_unspecified

# Quote-worthy hard floor (owner 2026-12-14): $3k. Ideal preference remains $10k+.
def _qw_min_usd() -> float:
    try:
        return max(0.0, float(os.getenv("M3_QUOTE_WORTHY_MIN_USD") or "3000"))
    except Exception:
        return 3000.0


def _qw_ideal_usd() -> float:
    try:
        return max(_qw_min_usd(), float(os.getenv("M3_QUOTE_WORTHY_IDEAL_USD") or "10000"))
    except Exception:
        return 10000.0


_AWARD_OK = frozenset(
    {"per_line_item", "all_or_none", "lot_or_group", "single_total_price"}
)

_JUNK_LINE_RE = re.compile(
    r"(?i)("
    r"^\s*(?:each|ea|unit|lot|ls|job)\s*$|"
    r"qualifying\s+country\s+end\s+products|"
    r"free\s+trade\s+agreement\s+country|"
    r"other\s+foreign\s+end\s+products|"
    r"fms\s+case\b|"
    r"data\s+requirements\s+for\s+clin|"
    r"counterfeit\s+prevention\s+plan|"
    r"item\s+description\s*$"
    r")"
)

_CONSTRUCTION_RE = re.compile(
    r"(?i)("
    r"\bconstruction\b|"
    r"accessibility\s+upgrades?|"
    r"renovat(?:e|ion)|"
    r"remodel|"
    r"furnish(?:ing)?\s+and\s+install|"
    r"including\s+installation|"
    r"installation\s+services|"
    r"labor\s+and\s+materials|"
    r"turnkey\s+solution"
    r")"
)

# Shared triage regex misses bare "Bread, Fresh…" commodity titles — catch those here.
_PERISHABLE_COMMODITY_RE = re.compile(
    r"(?i)\b("
    r"bread|bakery|bagel|bun|rolls?|"
    r"fresh\s+(?:bread|produce|meat|dairy|milk)|"
    r"whole\s+wheat\s+(?:bread|roll)|"
    r"hamburger\s+rolls?|hot\s+dog\s+rolls?"
    r")\b"
)

_PRODUCT_CLASSES = frozenset({"product_supply", "product", "goods", "supply"})


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}


def _dual_payload(raw: dict[str, Any]) -> dict[str, Any]:
    dual = dict(raw.get("dual_pass") or {})
    data = dual.get("data") if isinstance(dual.get("data"), dict) else {}
    result = dual.get("result") if isinstance(dual.get("result"), dict) else {}
    # Prefer nested analysis payload; fall back to dual root.
    merged = {**dual, **result, **data}
    return merged


def extract_line_items(raw: dict[str, Any]) -> list[dict[str, Any]]:
    dual = _dual_payload(raw)
    items = (
        dual.get("line_items")
        or raw.get("line_items")
        or (raw.get("doc_capture") or {}).get("line_items")
        or []
    )
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for li in items:
        if isinstance(li, dict):
            out.append(li)
    return out


def line_item_text(li: dict[str, Any]) -> str:
    return str(
        li.get("item")
        or li.get("description")
        or li.get("name")
        or li.get("title")
        or ""
    ).strip()


def is_junk_line_item(li: dict[str, Any]) -> bool:
    text = line_item_text(li)
    if not text:
        return True
    if _JUNK_LINE_RE.search(text):
        return True
    return False


def usable_product_line_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    usable: list[dict[str, Any]] = []
    for li in items:
        if is_junk_line_item(li):
            continue
        qty = li.get("quantity") if li.get("quantity") is not None else li.get("qty")
        if quantity_is_unspecified(qty):
            continue
        usable.append(li)
    return usable


def shipping_delivery_known(dual: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    sd = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    if not sd:
        sd = dual.get("shipping_terms") if isinstance(dual.get("shipping_terms"), dict) else {}
    fob = str(sd.get("fob") or "").strip().lower()
    freight = str(sd.get("freight_paid_by") or "").strip().lower()
    ok = bool(fob) and fob not in {"unknown", "none", "n/a"}
    # Prefer freight known too, but FOB alone can pass with freight unknown flagged.
    return ok, {"fob": fob or None, "freight_paid_by": freight or None, "raw": sd}


def award_basis_known(dual: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    ab = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    atype = str(ab.get("type") or "").strip().lower()
    ok = atype in _AWARD_OK
    return ok, {"type": atype or None, "raw": ab}


def set_aside_ok_for_quote_worthy(set_aside: Any) -> dict[str, Any]:
    """Unrestricted/full-and-open OK. Restricted programs must be in M3 eligibility."""
    from m3.config import get_settings

    text = str(set_aside or "").strip()
    if not text:
        return {
            "ok": True,
            "status": "unknown",
            "detail": "set_aside_unknown_treat_as_open_pending_evidence",
        }
    if re.search(
        r"(?i)^(?:none|n/?a|no\s+set[\s-]?aside|full\s+and\s+open|unrestricted)",
        text,
    ):
        return {"ok": True, "status": "pass", "detail": "unrestricted_or_full_and_open", "set_aside": text}

    programs = (
        ("hubzone", re.compile(r"(?i)hub\s*zone")),
        ("edwosb", re.compile(r"(?i)\bEDWOSB\b|economically\s+disadvantaged\s+wom")),
        ("wosb", re.compile(r"(?i)\bWOSB\b|women[\s-]owned")),
        ("sdvosb", re.compile(r"(?i)\bSDVOSB\b|service[\s-]disabled")),
        ("vosb", re.compile(r"(?i)\bVOSB\b|veteran[\s-]owned")),
        ("8a", re.compile(r"(?i)\b8\s*\(\s*a\s*\)|\b8a\b")),
        ("small_business", re.compile(r"(?i)small\s+business|\btotal\s+small\s+business\b|\bSBA\b")),
    )
    required = next((name for name, rx in programs if rx.search(text)), "unrecognized")
    held = {
        p.strip().lower()
        for p in str(get_settings().m3_set_aside_eligibility or "").split(",")
        if p.strip()
    }
    if required in held:
        return {"ok": True, "status": "pass", "required_program": required, "set_aside": text}
    return {
        "ok": False,
        "status": "blocked",
        "required_program": required,
        "set_aside": text,
        "detail": "set_aside_not_in_m3_eligibility",
    }


def scope_disqualifier(*, title: str, line_blob: str, requirement_class: str | None) -> str | None:
    """Return reason if out of M3 product-resale scope."""
    from m3.research.opportunity_checklist_triage import perishable_food_reason

    rc = str(requirement_class or "").strip().lower()
    if rc and rc not in _PRODUCT_CLASSES and rc not in {"", "unknown", "none"}:
        if rc in {"construction", "services", "service", "maintenance", "mixed_product_service"}:
            return f"requirement_class:{rc}"

    food = perishable_food_reason(title, line_blob)
    if food:
        return food
    blob = f"{title}\n{line_blob}"
    m_food = _PERISHABLE_COMMODITY_RE.search(blob)
    if m_food:
        return f"perishable_food:{m_food.group(0).lower()}"

    # Construction as the buy (not incidental mentions).
    if re.search(r"(?i)\bCONSTRUCTION\s*:", blob) or re.search(
        r"(?i)accessibility\s+upgrades?", blob
    ):
        return "construction_or_facility_upgrade"
    if _CONSTRUCTION_RE.search(title) and re.search(
        r"(?i)\b(1\s*LS|lump\s*sum|upgrade|renovat)", title
    ):
        return "construction_or_facility_upgrade"
    return None


def open_live_now(opp: Opportunity) -> bool:
    if opp.deadline_at is None:
        return False
    dl = opp.deadline_at
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    return dl >= datetime.now(timezone.utc)


def supported_value_ok(opp: Opportunity, raw: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Quote-worthy requires evidenced potential award ≥ $3k (unknown ≠ pass).

    $10k+ is ideal preference (flagged, not a hard reject).
    """
    floor = _qw_min_usd()
    ideal = _qw_ideal_usd()
    value = dict(raw.get("value_research") or {})
    candidates: list[tuple[str, Any]] = [
        ("committed_award_value", getattr(opp, "committed_award_value", None)),
        ("estimated_value_min", getattr(opp, "estimated_value_min", None)),
        ("value_research.amount", value.get("amount")),
        ("estimated_value_max", getattr(opp, "estimated_value_max", None)),
    ]
    best: dict[str, Any] | None = None
    for label, raw_v in candidates:
        if raw_v is None:
            continue
        try:
            amt = float(raw_v)
        except (TypeError, ValueError):
            continue
        ok = amt >= floor
        gate = {
            "ok": ok,
            "unknown": False,
            "value": amt,
            "threshold": floor,
            "ideal_usd": ideal,
            "meets_ideal_10k_band": amt >= ideal,
            "source": label,
            "reason": None if ok else "value_below_quote_worthy_floor",
        }
        if ok:
            return True, gate
        best = gate
    if best is None:
        return False, {
            "ok": False,
            "unknown": True,
            "reason": "value_unknown_not_quote_worthy",
            "threshold": floor,
            "ideal_usd": ideal,
        }
    return False, best


def evaluate_quote_worthy_evidence(opp: Opportunity) -> dict[str, Any]:
    """Fail-closed evidence assessment feeding evaluate_readiness."""
    raw = _raw(opp)
    dual_root = dict(raw.get("dual_pass") or {})
    dual = _dual_payload(raw)
    pkg = dict(raw.get("package_retrieval") or {})
    title = str(opp.display_title or opp.title or "")
    status = str(opp.status or "").strip().lower()

    blockers: list[str] = []
    unknowns: list[str] = []
    details: dict[str, Any] = {}

    if status in {"archived", "rejected", "not_interested"}:
        blockers.append(f"status_{status}_not_quote_worthy")

    open_live = open_live_now(opp)
    if not open_live:
        blockers.append("not_open_live")

    dual_complete = bool(dual_root.get("complete") or dual.get("complete"))
    if not dual_complete:
        blockers.append("dual_pass_incomplete")

    downloaded = int(pkg.get("downloaded_count") or 0)
    sol_complete = bool(pkg.get("ok")) and downloaded > 0
    if not sol_complete:
        blockers.append("solicitation_package_incomplete")

    items = extract_line_items(raw)
    usable = usable_product_line_items(items)
    details["line_item_count"] = len(items)
    details["usable_line_item_count"] = len(usable)
    details["usable_line_items_sample"] = [
        {
            "item": line_item_text(li)[:100],
            "qty": li.get("quantity") if li.get("quantity") is not None else li.get("qty"),
            "uom": li.get("uom") or li.get("unit"),
        }
        for li in usable[:5]
    ]

    firm_qty = bool(usable)
    # Opp.quantity alone is not enough — that was the prior bug.
    if not firm_qty:
        blockers.append("firm_quantities_unverified")
        if items and not usable:
            blockers.append("line_items_unusable_or_clause_polluted")

    award_ok, award_meta = award_basis_known(dual)
    details["award_basis"] = award_meta
    if not award_ok:
        blockers.append("award_basis_unknown")

    ship_ok, ship_meta = shipping_delivery_known(dual)
    details["shipping_delivery"] = ship_meta
    # Unknown FOB/freight is resolvable during sourcing — not a demotion.
    if not ship_ok:
        unknowns.append("shipping_terms")
    elif str(ship_meta.get("freight_paid_by") or "").lower() in {"", "unknown"}:
        unknowns.append("freight_payer")

    # Out-of-country / OCONUS-only ship-to is a hard fail.
    from m3.research.product_discovery_config import overseas_shipping_reject_reason

    sd_raw = ship_meta.get("raw") if isinstance(ship_meta.get("raw"), dict) else {}
    buyer = str(getattr(opp, "buyer_name", None) or "")
    dest_bits = " ".join(
        [
            title,
            buyer,
            str(getattr(opp, "geo_location", None) or ""),
            str(sd_raw.get("destination") or ""),
            str(sd_raw.get("evidence") or ""),
            str((dual.get("shipping_delivery") or {}).get("destination") or "")
            if isinstance(dual.get("shipping_delivery"), dict)
            else "",
            str((dual.get("shipping_delivery") or {}).get("evidence") or "")
            if isinstance(dual.get("shipping_delivery"), dict)
            else "",
        ]
    )
    overseas = overseas_shipping_reject_reason(dest_bits)
    # Foreign embassy / non-US post ship-to (Ashgabat, Canberra, etc.).
    if not overseas and re.search(r"(?i)\bembassy\b", dest_bits):
        if not re.search(
            r"(?i)\b(washington|conus|united\s+states|u\.?s\.?a\.?\b)",
            dest_bits,
        ) or re.search(
            r"(?i)embassy\s+(?:in\s+)?(?!washington)[a-z]{3,}",
            dest_bits,
        ):
            # "US Embassy Ashgabat" / "Embassy Canberra" = out of country.
            if re.search(
                r"(?i)embassy.{0,60}\b(ashgabat|canberra|london|berlin|tokyo|seoul|"
                r"baghdad|kuwait|doha|manama|bogot|mexico\s+city|ottawa|"
                r"turkmen|australia|germany|japan|korea|iraq|qatar)\b",
                dest_bits,
            ) or re.search(r"(?i)\.us\s+embassy\s+[a-z]", dest_bits):
                overseas = "overseas_shipping:foreign_embassy_delivery"
    details["overseas_shipping"] = overseas
    if overseas:
        blockers.append(overseas)

    line_blob = "\n".join(line_item_text(li) for li in items[:30])
    scope = scope_disqualifier(
        title=title, line_blob=line_blob, requirement_class=opp.requirement_class
    )
    if scope:
        blockers.append(f"out_of_scope:{scope}")

    sa = set_aside_ok_for_quote_worthy(opp.set_aside)
    details["set_aside"] = sa
    eligibility_verified: bool | None
    if sa.get("status") == "unknown":
        eligibility_verified = None
        unknowns.append("set_aside")
    elif sa.get("ok"):
        eligibility_verified = True
    else:
        eligibility_verified = False
        blockers.append(f"set_aside_ineligible:{sa.get('required_program') or sa.get('detail')}")

    known_disq = bool(raw.get("known_disqualifying_obligation"))
    if known_disq:
        blockers.append("known_disqualifying_obligation")

    value_ok, value_meta = supported_value_ok(opp, raw)
    details["value"] = value_meta
    if not value_ok:
        if value_meta.get("unknown"):
            blockers.append("value_unknown_not_quote_worthy")
        else:
            blockers.append("value_below_3k_threshold")
    elif value_meta.get("ok") and not value_meta.get("meets_ideal_10k_band"):
        # Ideal band is preference only — still quote-worthy.
        unknowns.append("below_ideal_10k_preference")

    # Product verified only when in scope and we have usable product lines.
    product_verified = bool(
        firm_qty
        and not scope
        and (not opp.requirement_class or str(opp.requirement_class).lower() in _PRODUCT_CLASSES | {"", "unknown", "none"})
    )
    if not product_verified and "product_not_verified" not in blockers and not firm_qty:
        # evaluate_readiness maps !product_verified → discovered
        pass

    # Disqualifying obligations include set-aside / scope / overseas ship-to.
    known_disqualifying = bool(
        known_disq
        or eligibility_verified is False
        or scope
        or overseas
        or status in {"archived", "rejected", "not_interested"}
    )

    quote_worthy_ok = bool(
        open_live
        and product_verified
        and sol_complete
        and dual_complete
        and firm_qty
        and award_ok
        and value_ok
        and not known_disqualifying
        and not overseas
        and status not in {"archived", "rejected", "not_interested"}
    )

    return {
        "ok": quote_worthy_ok,
        "product_verified": product_verified,
        "solicitation_complete": sol_complete,
        "firm_quantities_verified": firm_qty,
        "open_live": open_live,
        "dual_pass_complete": dual_complete,
        "award_basis_ok": award_ok,
        "shipping_ok": ship_ok,
        "shipping_required_for_quote_worthy": False,
        "known_disqualifying_obligation": known_disqualifying,
        "eligibility_verified": eligibility_verified,
        "blockers": sorted(set(blockers)),
        "unknowns": sorted(set(unknowns)),
        "details": details,
        "at": _utc(),
        "gate_version": "2026-12-14-qw-gate-v1",
    }


def apply_quote_worthy_gate(db: Session, opp: Opportunity) -> dict[str, Any]:
    """Evaluate + persist readiness; never invent a pass."""
    from m3.ops.readiness import evaluate_readiness, persist_readiness

    raw = _raw(opp)
    gate = evaluate_quote_worthy_evidence(opp)
    value = dict(raw.get("value_research") or {})
    amount = value.get("amount")
    dual = dict(raw.get("dual_pass") or {})

    ready = evaluate_readiness(
        product_verified=bool(gate.get("product_verified")),
        solicitation_complete=bool(gate.get("solicitation_complete")),
        eligibility_verified=gate.get("eligibility_verified"),
        open_live=bool(gate.get("open_live")),
        committed_award_value=opp.committed_award_value,
        has_firm_supplier_quote=False,
        quote_expired=False,
        availability_confirmed=False,
        delivery_feasible=False,
        firm_quantities_verified=bool(gate.get("firm_quantities_verified")),
        known_disqualifying_obligation=bool(gate.get("known_disqualifying_obligation")),
        proposed_bid_value=float(amount) if amount is not None else None,
        landed_cost=None,
        financing_fees=None,
        owner_cash_required=0,
        compliance_complete=bool(dual.get("complete")),
        bid_docs_complete=False,
        owner_approved_current_version=False,
        submitted=False,
    )

    # Merge gate-specific blockers into readiness blockers for owner visibility.
    rb = list(ready.get("blockers") or [])
    for b in gate.get("blockers") or []:
        if b not in rb:
            rb.append(b)
    ready["blockers"] = sorted(set(rb))
    ru = list(ready.get("unknowns") or [])
    for u in gate.get("unknowns") or []:
        if u not in ru:
            ru.append(u)
    ready["unknowns"] = sorted(set(ru))

    # If gate says not quote_worthy, never leave stage at quote_worthy.
    if not gate.get("ok") and ready.get("stage") == "quote_worthy":
        if gate.get("product_verified"):
            ready["stage"] = "product_verified"
        else:
            ready["stage"] = "discovered"
        ready["quote_worthy"] = False
        ready["actionable_for_sam_priority"] = False

    prior = (opp.readiness_stage or "").strip()
    protected = {
        "commercially_verified",
        "financeable_candidate",
        "bid_ready",
        "owner_approved",
        "submitted",
        "awarded",
    }
    if prior not in protected:
        persist_readiness(db, opp, ready)

    raw = _raw(opp)
    raw["quote_worthy_eval"] = {
        "stage": ready.get("stage"),
        "quote_worthy": bool(ready.get("quote_worthy") and gate.get("ok")),
        "blockers": ready.get("blockers"),
        "unknowns": ready.get("unknowns"),
        "gate": {
            "ok": gate.get("ok"),
            "blockers": gate.get("blockers"),
            "unknowns": gate.get("unknowns"),
            "details": gate.get("details"),
            "gate_version": gate.get("gate_version"),
        },
        "dual_pass_complete": gate.get("dual_pass_complete"),
        "at": _utc(),
    }
    # If demoted from quote_worthy, clear idle-sourcing assumption.
    pipe = dict(raw.get("auto_pipeline") or {})
    if prior == "quote_worthy" and ready.get("stage") != "quote_worthy":
        pipe["quote_worthy_demoted_at"] = _utc()
        pipe["quote_worthy_demote_reasons"] = gate.get("blockers")
        raw["auto_pipeline"] = pipe
    opp.raw_evidence = raw
    db.add(opp)
    return {
        "ok": True,
        "stage": ready.get("stage"),
        "quote_worthy": bool(ready.get("quote_worthy") and gate.get("ok")),
        "gate": gate,
        "readiness": {
            "stage": ready.get("stage"),
            "blockers": ready.get("blockers"),
            "actionable_for_sam_priority": ready.get("actionable_for_sam_priority"),
        },
    }


def reevaluate_all_quote_worthy(
    db: Session,
    *,
    limit: int = 500,
    include_product_verified_candidates: bool = False,
) -> dict[str, Any]:
    """Demote false quote_worthy rows using the authoritative gate.

    When ``include_product_verified_candidates`` is true, also re-score open
    product_verified rows that already have dual-pass + package evidence so a
    lowered value floor can promote legitimate candidates.
    """
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.readiness_stage == "quote_worthy")
        .order_by(Opportunity.deadline_at.asc().nullslast())
        .limit(limit)
        .all()
    )
    if include_product_verified_candidates:
        extra = (
            db.query(Opportunity)
            .filter(
                Opportunity.readiness_stage == "product_verified",
                Opportunity.status.in_(["saved", "researching", "pursuing"]),
            )
            .order_by(Opportunity.deadline_at.asc().nullslast())
            .limit(limit)
            .all()
        )
        seen = {str(r.id) for r in rows}
        for opp in extra:
            if str(opp.id) in seen:
                continue
            raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
            dual = dict(raw.get("dual_pass") or {})
            pkg = dict(raw.get("package_retrieval") or {})
            if not (dual.get("complete") and pkg.get("ok") and int(pkg.get("downloaded_count") or 0) > 0):
                continue
            rows.append(opp)
    kept: list[dict[str, Any]] = []
    demoted: list[dict[str, Any]] = []
    for opp in rows:
        before = opp.readiness_stage
        result = apply_quote_worthy_gate(db, opp)
        after = result.get("stage")
        entry = {
            "id": str(opp.id),
            "solicitation_number": opp.solicitation_number,
            "title": (opp.display_title or opp.title or "")[:120],
            "before": before,
            "after": after,
            "blockers": (result.get("gate") or {}).get("blockers"),
        }
        if after == "quote_worthy" and result.get("quote_worthy"):
            kept.append(entry)
        else:
            demoted.append(entry)
    db.commit()
    return {
        "scanned": len(rows),
        "kept": kept,
        "demoted": demoted,
        "kept_count": len(kept),
        "demoted_count": len(demoted),
        "at": _utc(),
        "gate_version": "2026-12-14-qw-gate-v1",
    }
