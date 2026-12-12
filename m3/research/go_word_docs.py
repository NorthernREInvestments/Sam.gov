"""GO Word packages for Samantha + finance underwriting (P4).

Owner naming:
  ``{Product Name} - Suppliers.docx``
  ``{Product Name} - Finance.docx``  (2–3 page working underwriting report)

Generated only after ``completion_audit`` passes (GO = ready for supplier quotes).
Does not invent wholesale prices. Max allowable supplier cost is labeled when evidence exists.
Previous winners are flagged as not suppliers.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.models import Opportunity
from m3.policy.qualification import BID_READY_PRETAX_PROFIT_FLOOR_USD
from m3.research.eligibility_rank import (
    estimate_contract_value,
    max_allowable_supplier_cost,
    potential_profitability,
)

GO_DOCS_KEY = "go_word_docs"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def product_name_for_docs(opp: Opportunity) -> str:
    title = str(getattr(opp, "display_title", None) or getattr(opp, "title", None) or "Opportunity")
    # Strip leading NSN-style codes like "16--" for cleaner filenames
    title = re.sub(r"^\d{2}--\s*", "", title)
    title = re.sub(r"[\\/:*?\"<>|]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    return (title[:80] or "Opportunity").rstrip(" .")


def go_docs_dir(opp: Opportunity) -> Path:
    p = get_settings().data_root() / "go_word_docs" / str(opp.id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def _audit_ok(opp: Opportunity) -> bool:
    raw = _raw(opp)
    if raw.get("go_supplier_ready"):
        return True
    cl = raw.get("research_checklist") if isinstance(raw.get("research_checklist"), dict) else {}
    audit = cl.get("last_audit") if isinstance(cl.get("last_audit"), dict) else {}
    return bool(audit.get("go_ready") or audit.get("research_complete_for_go"))


def _line_items(raw: dict[str, Any]) -> list[dict[str, Any]]:
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    items = dual.get("line_items") or raw.get("line_items") or []
    return [i for i in items if isinstance(i, dict)][:40]


def _suppliers(raw: dict[str, Any]) -> list[dict[str, Any]]:
    sr = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    cands = sr.get("candidates") or sr.get("suppliers") or raw.get("suppliers") or []
    if isinstance(cands, dict):
        cands = cands.get("candidates") or []
    out = [c for c in cands if isinstance(c, dict)]
    return out[:20]


def _winners_not_suppliers(raw: dict[str, Any]) -> list[str]:
    """Prior award winners — never treat as prospective suppliers."""
    try:
        from m3.research.historical_comparison_policy import collect_prior_award_winners

        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        competitive = (
            raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
        )
        return collect_prior_award_winners(hist, competitive)[:10]
    except Exception:
        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        winners = hist.get("prior_winners") or hist.get("awardees") or []
        names: list[str] = []
        if isinstance(winners, list):
            for w in winners[:10]:
                if isinstance(w, str) and w.strip():
                    names.append(w.strip())
                elif isinstance(w, dict):
                    n = str(w.get("name") or w.get("awardee") or w.get("vendor") or "").strip()
                    if n:
                        names.append(n)
        return names


def _add_heading(doc: Any, text: str, level: int = 1) -> None:
    doc.add_heading(text, level=level)


def _add_para(doc: Any, text: str, *, bold: bool = False) -> None:
    p = doc.add_paragraph()
    run = p.add_run(text)
    run.bold = bold


def build_suppliers_docx(opp: Opportunity) -> dict[str, Any]:
    from docx import Document

    raw = _raw(opp)
    product = product_name_for_docs(opp)
    doc = Document()
    _add_heading(doc, f"{product} — Suppliers", 0)
    _add_para(
        doc,
        "Samantha: request written price, availability, freight, lead time, and payment terms only. "
        "Do not qualify the contract, interpret specs, or research licensing.",
    )
    _add_heading(doc, "Contract", 1)
    _add_para(doc, f"Solicitation: {opp.solicitation_number or '—'}")
    _add_para(doc, f"Title: {opp.title or product}")
    _add_para(doc, f"Agency / buyer: {getattr(opp, 'buyer_name', None) or raw.get('buyer_name') or '—'}")
    _add_para(doc, f"Deadline: {getattr(opp, 'deadline_at', None) or raw.get('deadline_at') or '—'}")

    value = estimate_contract_value(raw)
    pot = potential_profitability(proposed_or_estimated_value=value.get("amount"))
    mac = pot.get("max_allowable_supplier_cost")
    if mac is None and value.get("amount"):
        mac = max_allowable_supplier_cost(proposed_bid_value=value.get("amount")).get(
            "max_allowable_supplier_cost"
        )

    _add_heading(doc, "Pricing guardrails", 1)
    _add_para(
        doc,
        f"Estimated contract value: "
        f"{('$' + format(float(value['amount']), ',.2f')) if value.get('amount') else 'unknown'} "
        f"({value.get('source') or 'n/a'}).",
    )
    _add_para(
        doc,
        f"Max allowable supplier / product cost (so pretax can clear "
        f"${float(BID_READY_PRETAX_PROFIT_FLOOR_USD):,.0f} Bid Ready floor after freight/finance): "
        f"{('$' + format(float(mac), ',.2f')) if mac is not None else 'unknown — do not invent wholesale'}.",
    )
    _add_para(
        doc,
        "Never use retail list price as cost. Never treat previous award winners as suppliers.",
    )

    _add_heading(doc, "Line items / specs to quote", 1)
    items = _line_items(raw)
    if not items:
        _add_para(doc, "Line items not yet extracted — attach solicitation schedule before outreach.")
    else:
        for i, it in enumerate(items, 1):
            desc = str(it.get("description") or it.get("item") or it.get("name") or "item")[:200]
            qty = it.get("quantity") or it.get("qty") or "?"
            uom = it.get("uom") or it.get("unit") or ""
            _add_para(doc, f"{i}. {qty} {uom} — {desc}".strip())

    _add_heading(doc, "Verified supplier candidates", 1)
    suppliers = _suppliers(raw)
    if not suppliers:
        _add_para(doc, "No verified supplier candidates on file yet — research must complete before GO outreach.")
    else:
        for s in suppliers:
            name = str(s.get("name") or s.get("supplier") or "Supplier")
            contact = str(s.get("email") or s.get("phone") or s.get("contact") or "")
            note = str(s.get("note") or s.get("why") or "")[:160]
            _add_para(doc, f"• {name}" + (f" — {contact}" if contact else "") + (f" ({note})" if note else ""))

    winners = _winners_not_suppliers(raw)
    if winners:
        _add_heading(doc, "Previous winners (NOT suppliers)", 1)
        for w in winners:
            _add_para(doc, f"• {w} — do not solicit as a supplier solely because they won before.")

    _add_heading(doc, "Ask for (written)", 1)
    for ask in (
        "Unit and extended price per line item",
        "Freight / shipping terms to each delivery location",
        "Lead time / availability",
        "Payment terms",
        "Any minimum order or brand-substitution constraints",
    ):
        _add_para(doc, f"• {ask}")

    dest = go_docs_dir(opp) / f"{product} - Suppliers.docx"
    doc.save(dest)
    return {"ok": True, "path": str(dest), "kind": "suppliers", "product": product}


def build_finance_docx(opp: Opportunity) -> dict[str, Any]:
    from docx import Document

    raw = _raw(opp)
    product = product_name_for_docs(opp)
    doc = Document()
    _add_heading(doc, f"{product} — Finance", 0)
    _add_para(
        doc,
        "Working underwriting report (2–3 pages). Preliminary only — not guaranteed funding. "
        "Final financing confirmation is post-award for fulfillment.",
    )

    # Page-ish section 1
    _add_heading(doc, "1. Opportunity snapshot", 1)
    _add_para(doc, f"Solicitation: {opp.solicitation_number or '—'}")
    _add_para(doc, f"Product: {product}")
    _add_para(doc, f"Set-aside: {getattr(opp, 'set_aside', None) or raw.get('set_aside') or '—'}")
    _add_para(doc, f"Deadline: {getattr(opp, 'deadline_at', None) or raw.get('deadline_at') or '—'}")
    _add_para(
        doc,
        f"Workflow: {((_raw(opp).get('workflow') or {}) if isinstance(_raw(opp).get('workflow'), dict) else {}).get('stage') or '—'}",
    )

    value = estimate_contract_value(raw)
    _add_heading(doc, "2. Value & potential profitability", 1)
    _add_para(
        doc,
        f"Estimated value: "
        f"{('$' + format(float(value['amount']), ',.2f')) if value.get('amount') else 'unknown'} "
        f"(source: {value.get('source') or 'n/a'}).",
    )
    pot = potential_profitability(
        proposed_or_estimated_value=value.get("amount"),
        estimated_landed_cost=(raw.get("value_research") or {}).get("estimated_landed_cost")
        if isinstance(raw.get("value_research"), dict)
        else raw.get("estimated_landed_cost"),
        estimated_freight=raw.get("estimated_freight"),
    )
    if pot.get("potential_pretax_profit") is not None:
        _add_para(
            doc,
            f"Potential pretax profit (planning): ${float(pot['potential_pretax_profit']):,.2f}. "
            f"Clears Bid Ready ${float(BID_READY_PRETAX_PROFIT_FLOOR_USD):,.0f} floor if quoted as modeled: "
            f"{'yes' if pot.get('clears_bid_ready_floor_if_quoted') else 'no'}.",
        )
    else:
        _add_para(
            doc,
            f"Potential pretax profit: unknown ({pot.get('reason')}). "
            f"GO does not require the ${float(BID_READY_PRETAX_PROFIT_FLOOR_USD):,.0f} floor; Bid Ready does after written quotes.",
        )
    mac = pot.get("max_allowable_supplier_cost")
    _add_para(
        doc,
        f"Max allowable supplier cost: "
        f"{('$' + format(float(mac), ',.2f')) if mac is not None else 'unknown'}.",
    )

    _add_heading(doc, "3. Delivery, award basis, obligations", 1)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    _add_para(doc, f"Award basis: {award.get('type') or award.get('summary') or 'unknown — confirm before bid'}")
    _add_para(
        doc,
        f"Shipping / FOB: {ship.get('fob') or ship.get('summary') or raw.get('shipping_terms') or 'unknown'}",
    )
    _add_para(
        doc,
        f"Delivery places: {ship.get('places') or raw.get('place_of_performance') or 'see solicitation'}",
    )
    if raw.get("known_disqualifying_obligation"):
        _add_para(doc, "DISQUALIFYING OBLIGATION FLAG PRESENT — do not finance until cleared.", bold=True)

    _add_heading(doc, "4. Financing posture (owner constraints)", 1)
    for line in (
        "Owner cash required upfront: $0",
        "Personal guarantees: not acceptable",
        "Personal credit inquiries: not acceptable",
        "Preliminary financing ~6% of revenue is a planning assumption, not lender pricing",
        f"Bid Ready requires written quotes + ≥ ${float(BID_READY_PRETAX_PROFIT_FLOOR_USD):,.0f} pretax profit + pre-award financing qualification",
    ):
        _add_para(doc, f"• {line}")

    _add_heading(doc, "5. Open items before Bid Ready", 1)
    cl = raw.get("research_checklist") if isinstance(raw.get("research_checklist"), dict) else {}
    outstanding = []
    items = cl.get("items") if isinstance(cl.get("items"), dict) else {}
    for key, row in items.items():
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "")
        if st not in {"Verified", "Not Applicable"}:
            outstanding.append(f"{key}: {st}")
    if not outstanding:
        _add_para(doc, "Checklist terminal for GO — remaining work is supplier quotes + finance terms.")
    else:
        for o in outstanding[:25]:
            _add_para(doc, f"• {o}")

    _add_para(doc, f"Generated {_utc()} — working document; update after quotes.", bold=False)

    dest = go_docs_dir(opp) / f"{product} - Finance.docx"
    doc.save(dest)
    return {"ok": True, "path": str(dest), "kind": "finance", "product": product}


def generate_go_word_docs(
    opp: Opportunity,
    *,
    require_audit: bool = True,
    include_suppliers: bool = False,
) -> dict[str, Any]:
    """Finance Word only by default. Suppliers Word retired — use Quote Ready in-app form.

    ``include_suppliers=True`` kept for offline tests / legacy only.
    """
    if require_audit and not _audit_ok(opp):
        return {
            "ok": False,
            "error": "completion_audit_required",
            "note": "Finance Word only after Quote Ready completion audit passes.",
        }
    suppliers = None
    if include_suppliers:
        suppliers = build_suppliers_docx(opp)
    finance = build_finance_docx(opp)
    raw = dict(_raw(opp))
    raw[GO_DOCS_KEY] = {
        "at": _utc(),
        "product": product_name_for_docs(opp),
        "suppliers_path": (suppliers or {}).get("path"),
        "finance_path": finance.get("path"),
        "require_audit": require_audit,
        "suppliers_via_ui": True,
    }
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {
        "ok": bool(finance.get("ok")),
        "suppliers": suppliers,
        "finance": finance,
        "product": product_name_for_docs(opp),
        "note": "Supplier quotes are captured in /ops/quote-ready — not Word.",
    }


def load_go_docs_meta(opp: Opportunity) -> dict[str, Any] | None:
    raw = _raw(opp)
    meta = raw.get(GO_DOCS_KEY)
    return dict(meta) if isinstance(meta, dict) else None
