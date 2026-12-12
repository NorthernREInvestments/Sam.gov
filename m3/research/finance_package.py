"""Finance-company package after owner underwriting approval.

Partnership brief for the lender: give them everything they need to decide,
and hide nothing material. Accuracy first — M3 never invents prices, dates,
or a bid amount.

Incompleteness is not an acceptable end state. The facts are out there;
gaps mean research is unfinished. Every gap maps to a find-task (sources +
method). We get good at finding information — we do not fill holes with guesses.

Short 1–2 pages when possible, but transparency beats brevity. Never omit
adverse facts to make a deal look better.

Flow: owner approves underwriting → completeness gate → build package →
Awaiting Lender → lender yay/nay → Ready to Bid only on yay.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings
from m3.models import Opportunity
from m3.research.eligibility_rank import estimate_contract_value
from m3.research.quote_ready import product_title
from m3.research.underwriting import build_underwriting_package
from m3.research.workflow import (
    STAGE_AWAITING_LENDER,
    STAGE_READY_FOR_FINANCING,
    STAGE_READY_TO_BID,
    set_workflow_stage,
)

PACKAGE_KEY = "finance_package"
LENDER_KEY = "lender_decision"

# Gap code → how M3 finds it (never invent). Contract-driven, free sources first.
FIND_TASKS: dict[str, dict[str, Any]] = {
    "solicitation_number": {
        "title": "Confirm solicitation number",
        "find": "Pull from SAM notice / CSV row / opportunity identity — do not invent a sol #.",
        "sources": ["sam.gov notice", "owner CSV", "opportunity record"],
        "checklist_keys": ["solicitation_and_attachments"],
    },
    "selected_supplier_name": {
        "title": "Get a written supplier quote on file",
        "find": "Sam obtains written quotes from researched suppliers; record company name exactly.",
        "sources": ["supplier outreach", "verified_suppliers research"],
        "checklist_keys": ["verified_suppliers"],
    },
    "supplier_product_total": {
        "title": "Find written product pricing",
        "find": "Get extended product total from a written supplier quote (email/PDF). No list-price guesses.",
        "sources": ["supplier written quote"],
        "checklist_keys": ["commercial_pricing_research", "verified_suppliers"],
    },
    "supplier_freight_or_terms": {
        "title": "Find freight cost or freight terms",
        "find": "Ask supplier for freight $ and/or FOB/freight terms; check solicitation shipping clauses.",
        "sources": ["supplier quote", "solicitation shipping section"],
        "checklist_keys": ["packaging_freight", "shipping_destinations"],
    },
    "supplier_delivered_total": {
        "title": "Complete delivered cost",
        "find": "Product total + freight (and accessorials) from the written quote.",
        "sources": ["supplier written quote"],
        "checklist_keys": ["packaging_freight"],
    },
    "supplier_lead_time": {
        "title": "Find supplier estimated lead time",
        "find": "Ask every supplier for estimated lead time / earliest delivery; compare to contract window.",
        "sources": ["supplier written quote", "solicitation delivery clause"],
        "checklist_keys": ["delivery_deadlines"],
    },
    "overall_bid_amount": {
        "title": "Set overall bid from evidence",
        "find": (
            "Derive bid from dated comps + our delivered cost + owner strategy — "
            "enter explicitly. Never invent a bid with no cost/comp basis."
        ),
        "sources": ["dated historical awards", "written quotes", "owner underwriting"],
        "checklist_keys": ["potential_profitability", "historical_award_pricing"],
    },
    "comparable_price_history_with_dates": {
        "title": "Find dated comparable awards",
        "find": (
            "Search USAspending, SAM award history, and opportunity-linked archives for the same/"
            "equivalent product. Keep only rows with unit or total price AND an award date. "
            "Undated hits are not usable — keep searching until dated comps exist."
        ),
        "sources": ["USAspending", "SAM award/history (free first)", "opportunity raw_evidence hits"],
        "checklist_keys": ["historical_award_pricing", "previous_winning_contractor"],
    },
    "selected_quote_misses_contract_delivery": {
        "title": "Find a supplier who can meet delivery",
        "find": (
            "Contract delivery window is known; selected quote is too slow. "
            "Get more quotes / negotiate lead time until an on-time path exists."
        ),
        "sources": ["additional supplier quotes", "solicitation delivery clause"],
        "checklist_keys": ["delivery_deadlines", "verified_suppliers"],
    },
}


def find_plan_for_gaps(
    missing: list[str] | None,
    *,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Turn package gaps into find-tasks. Incomplete = unfinished research, not invent."""
    tasks: list[dict[str, Any]] = []
    for code in missing or []:
        spec = FIND_TASKS.get(code) or {
            "title": code.replace("_", " "),
            "find": "Locate the missing fact from primary sources — do not invent it.",
            "sources": ["solicitation", "supplier", "historical awards"],
            "checklist_keys": [],
        }
        tasks.append(
            {
                "gap": code,
                "title": spec["title"],
                "find": spec["find"],
                "sources": list(spec.get("sources") or []),
                "checklist_keys": list(spec.get("checklist_keys") or []),
                "invent_forbidden": True,
            }
        )
    # Delivery window soft gap → still a find task
    warn_tasks: list[dict[str, Any]] = []
    for w in warnings or []:
        if "delivery window" in w.lower() or "lead-time fit" in w.lower():
            warn_tasks.append(
                {
                    "gap": "contract_delivery_window",
                    "title": "Find contract delivery deadline / days",
                    "find": (
                        "Read solicitation delivery / ARO / period-of-performance clauses "
                        "(and dual-pass shipping_delivery). Extract required days with evidence."
                    ),
                    "sources": ["solicitation PDF/attachments", "dual_pass shipping_delivery"],
                    "checklist_keys": ["delivery_deadlines"],
                    "invent_forbidden": True,
                    "severity": True,
                }
            )
    return {
        "philosophy": (
            "The information is out there. Gaps mean we have not found it yet. "
            "M3’s job is to find accurate facts — never invent them to fill a hole."
        ),
        "tasks": tasks,
        "warning_find_tasks": warn_tasks,
        "task_count": len(tasks) + len(warn_tasks),
        "ready_for_lender_package": len(tasks) == 0,
    }


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}


def _money(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return round(float(str(v).replace(",", "").replace("$", "")), 2)
    except Exception:
        return None


def _date_str(v: Any) -> str | None:
    if v is None or v == "":
        return None
    if hasattr(v, "isoformat"):
        try:
            return str(v.isoformat())[:10]
        except Exception:
            pass
    s = str(v).strip()
    if not s:
        return None
    # Prefer YYYY-MM-DD prefix when present
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:32], fmt).date().isoformat()
        except Exception:
            continue
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def package_dir(opp: Opportunity) -> Path:
    p = get_settings().data_root() / "finance_packages" / str(opp.id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    cleaned = "".join(c if c not in bad else "_" for c in name)
    return (cleaned[:160] or "Finance_Package").rstrip(" .")


def extract_dated_comparables(opp: Opportunity, *, limit: int = 8) -> list[dict[str, Any]]:
    """Comparable / historical unit prices that have both a price and a date.

    Incomplete rows (price without date, or date without price) are excluded —
    they must not appear in an automated lender package.
    """
    raw = _raw(opp)
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    awards: list[Any] = []
    for key in ("awards", "hits", "comparable_awards", "rows"):
        chunk = hist.get(key)
        if isinstance(chunk, list):
            awards.extend(chunk)
    profile = hist.get("profile") if isinstance(hist.get("profile"), dict) else {}
    for key in ("exact_awards", "comparable_awards", "awards"):
        chunk = profile.get(key)
        if isinstance(chunk, list):
            awards.extend(chunk)
    # Opportunity-linked evidence sometimes lives under raw_evidence.awards
    if isinstance(raw.get("awards"), list):
        awards.extend(raw["awards"])
    intel = raw.get("historical_intelligence") if isinstance(raw.get("historical_intelligence"), dict) else {}
    if isinstance(intel.get("awards"), list):
        awards.extend(intel["awards"])

    verdicts = {}
    hv = raw.get("historical_validation") if isinstance(raw.get("historical_validation"), dict) else {}
    if isinstance(hv.get("verdicts"), dict):
        verdicts = hv["verdicts"]

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in awards:
        if not isinstance(a, dict):
            continue
        # Skip rejected by validation when verdict present
        key = str(
            a.get("award_id")
            or a.get("id")
            or a.get("piid")
            or f"{a.get('awardee')}|{a.get('award_date')}|{a.get('unit_price')}"
        )
        v = verdicts.get(key) if isinstance(verdicts.get(key), dict) else None
        if v and str(v.get("relevance") or v.get("verdict") or "").upper() in {
            "REJECT",
            "REJECTED",
            "IRRELEVANT",
            "DIFFERENT_PRODUCT",
        }:
            continue
        unit = _money(a.get("unit_price") or a.get("price") or a.get("unitPrice"))
        total = _money(a.get("total_award_value") or a.get("award_amount") or a.get("total"))
        date = _date_str(
            a.get("award_date")
            or a.get("date")
            or a.get("Start Date")
            or a.get("action_date")
            or a.get("signed_date")
        )
        if unit is None and total is None:
            continue
        if not date:
            continue  # incomplete — never include undated comps
        dedupe = f"{date}|{unit}|{total}|{a.get('awardee') or a.get('vendor')}"
        if dedupe in seen:
            continue
        seen.add(dedupe)
        out.append(
            {
                "award_date": date,
                "unit_price": unit,
                "total_award_value": total,
                "quantity": a.get("quantity") or a.get("qty"),
                "awardee": str(a.get("awardee") or a.get("vendor") or a.get("recipient") or "")[:120]
                or None,
                "buyer": str(a.get("buyer") or a.get("awarding_agency") or a.get("agency") or "")[:120]
                or None,
                "solicitation": str(
                    a.get("solicitation_number") or a.get("solicitation_id") or a.get("piid") or ""
                )[:80]
                or None,
                "source": str(a.get("source") or a.get("source_name") or a.get("provider") or "historical")[
                    :64
                ],
                "match_class": str(a.get("match_class") or a.get("relevance") or "")[:64] or None,
            }
        )
    # Newest first
    out.sort(key=lambda r: r.get("award_date") or "", reverse=True)
    return out[:limit]


def _pick_selected_quote(pkg: dict[str, Any], selected_quote_id: str | None) -> dict[str, Any]:
    quotes = list(pkg.get("quotes") or [])
    if selected_quote_id:
        for q in quotes:
            if str(q.get("quote_id") or "") == str(selected_quote_id):
                return q
    return pkg.get("preferred_quote") or (quotes[0] if quotes else {}) or {}


def resolve_overall_bid(
    opp: Opportunity,
    *,
    selected: dict[str, Any] | None = None,
    overall_bid: Any = None,
) -> dict[str, Any]:
    """Overall bid must be explicit — never invent."""
    explicit = _money(overall_bid)
    if explicit is not None and explicit > 0:
        return {"amount": explicit, "source": "owner_package_entry", "unknown": False}
    raw = _raw(opp)
    # Owner-set bid on financing / underwriting blob
    fin = raw.get("financing") if isinstance(raw.get("financing"), dict) else {}
    for key in ("overall_bid", "proposed_bid", "bid_amount"):
        amt = _money(fin.get(key))
        if amt is not None and amt > 0:
            return {"amount": amt, "source": f"financing.{key}", "unknown": False}
    fr = raw.get("finance_review") if isinstance(raw.get("finance_review"), dict) else {}
    amt = _money(fr.get("overall_bid"))
    if amt is not None and amt > 0:
        return {"amount": amt, "source": "finance_review.overall_bid", "unknown": False}
    econ = ((selected or {}).get("economics") or {}) if selected else {}
    amt = _money(econ.get("proposed_bid_value"))
    if amt is not None and amt > 0:
        # Only accept if it came from value_research / owner — estimate_contract_value tracks source
        est = estimate_contract_value(raw)
        if est.get("amount") and abs(float(est["amount"]) - float(amt)) < 0.02:
            return {"amount": amt, "source": f"value:{est.get('source')}", "unknown": False}
        # Still accept economics proposed if present on quote package (Sam/owner entered)
        return {"amount": amt, "source": "quote_economics.proposed_bid_value", "unknown": False}
    est = estimate_contract_value(raw)
    if est.get("amount"):
        return {"amount": float(est["amount"]), "source": est.get("source"), "unknown": False}
    return {"amount": None, "source": None, "unknown": True}


def assess_package_completeness(
    opp: Opportunity,
    *,
    selected_quote_id: str | None = None,
    overall_bid: Any = None,
    require_explicit_bid: bool = False,
) -> dict[str, Any]:
    """Hard gate: incomplete / inaccurate packages are not built.

    Does not call ``build_underwriting_package`` (avoids recursion).
    """
    from m3.research.underwriting import (
        contract_delivery_requirements,
        enrich_quotes_for_underwriting,
    )

    quotes = enrich_quotes_for_underwriting(opp)
    pkg = {
        "solicitation_number": getattr(opp, "solicitation_number", None),
        "quotes": quotes,
        "preferred_quote": next(
            (q for q in quotes if q.get("meets_contract_delivery") is True),
            quotes[0] if quotes else {},
        ),
        "contract": contract_delivery_requirements(opp),
    }
    selected = _pick_selected_quote(pkg, selected_quote_id)
    comps = extract_dated_comparables(opp)
    bid = resolve_overall_bid(opp, selected=selected, overall_bid=overall_bid)
    if require_explicit_bid and _money(overall_bid) is None:
        bid = {"amount": None, "source": None, "unknown": True}
    contract = pkg.get("contract") or {}
    missing: list[str] = []
    warnings: list[str] = []

    if not (pkg.get("solicitation_number") or getattr(opp, "solicitation_number", None)):
        missing.append("solicitation_number")
    if not selected.get("supplier_name") or selected.get("supplier_name") == "—":
        missing.append("selected_supplier_name")
    if _money(selected.get("extended_product_total")) is None:
        missing.append("supplier_product_total")
    freight_ok = _money(selected.get("freight_total")) is not None or bool(
        selected.get("freight_terms") or selected.get("shipping_method")
    )
    if not freight_ok:
        missing.append("supplier_freight_or_terms")
    if _money(selected.get("total_delivered")) is None:
        # derive if possible
        p = _money(selected.get("extended_product_total"))
        f = _money(selected.get("freight_total")) or 0.0
        if p is None:
            missing.append("supplier_delivered_total")
        else:
            selected = {**selected, "total_delivered": round(p + f, 2)}
    if not (selected.get("lead_time") or selected.get("lead_time_days") is not None):
        missing.append("supplier_lead_time")
    if bid.get("unknown") or not bid.get("amount"):
        missing.append("overall_bid_amount")
    if not comps:
        missing.append("comparable_price_history_with_dates")
    if contract.get("unknown_delivery_window") and selected.get("meets_contract_delivery") is None:
        warnings.append(
            "Contract delivery window not found yet — keep researching solicitation delivery clauses "
            "(do not invent days)."
        )
    if selected.get("meets_contract_delivery") is False:
        missing.append("selected_quote_misses_contract_delivery")

    complete = len(missing) == 0
    find_plan = find_plan_for_gaps(missing, warnings=warnings)
    disclosures = collect_disclosures(
        pkg=pkg,
        selected=selected,
        comps=comps,
        bid=bid,
        contract=contract,
        warnings=warnings,
    )
    return {
        "ok": complete,
        "complete": complete,
        "missing": missing,
        "warnings": warnings,
        "find_plan": find_plan,
        "disclosures": disclosures,
        "selected_quote": selected,
        "comparables": comps,
        "overall_bid": bid,
        "contract": contract,
        "package_preview": pkg,
        "note": (
            "Package not ready: required facts are still unfound. "
            "Use the find-plan — locate accurate sources; never invent. "
            "Partnership with the lender depends on completeness and honesty."
            if not complete
            else "Ready to build transparent lender brief (facts found; material risks disclosed)."
        ),
    }


def collect_disclosures(
    *,
    pkg: dict[str, Any],
    selected: dict[str, Any],
    comps: list[dict[str, Any]],
    bid: dict[str, Any],
    contract: dict[str, Any],
    warnings: list[str] | None = None,
) -> list[str]:
    """Material facts a partner lender should see — including adverse ones."""
    out: list[str] = []
    for w in warnings or []:
        out.append(w)

    if contract.get("unknown_delivery_window") or contract.get("delivery_days_required") is None:
        out.append(
            "Contract delivery window not yet extracted from the solicitation — research still finding it "
            "(shown as Unknown until found; not invented)."
        )

    meets = selected.get("meets_contract_delivery")
    if meets is None:
        out.append(
            "Lead-time vs contract delivery not yet verified — still matching quote lead time to found "
            "contract days."
        )
    elif meets is False:
        out.append("Selected supplier lead time does NOT meet the stated contract delivery window.")

    lender_pay = str(selected.get("lender_can_pay_supplier") or "").strip().lower()
    if lender_pay in {"", "unknown", "maybe"}:
        out.append(
            "Lender-direct supplier pay not yet confirmed with the supplier — Sam still collecting that answer."
        )
    elif lender_pay == "no":
        out.append("Supplier indicated lender may NOT pay them directly.")

    bid_amt = _money(bid.get("amount"))
    delivered = _money(selected.get("total_delivered"))
    if bid_amt is not None and delivered is not None:
        pretax = round(bid_amt - delivered, 2)
        if pretax <= 0:
            out.append(
                f"Implied pretax vs delivered cost is ${_fmt(pretax)} — not profitable on these numbers alone."
            )
        elif pretax < 3000:
            out.append(
                f"Implied pretax vs delivered cost is ${_fmt(pretax)} — below M3’s $3,000 Bid Ready info floor "
                "(still disclosed; owner may pursue)."
            )

    quotes = list(pkg.get("quotes") or [])
    cheaper = []
    for q in quotes:
        if str(q.get("quote_id") or "") == str(selected.get("quote_id") or "") and q.get("supplier_name") == selected.get(
            "supplier_name"
        ):
            continue
        qd = _money(q.get("total_delivered"))
        if delivered is not None and qd is not None and qd < delivered:
            reason = "cannot meet delivery" if q.get("meets_contract_delivery") is False else "not selected"
            cheaper.append(
                f"{q.get('supplier_name')}: delivered ${_fmt(qd)} ({reason}; lead {q.get('lead_time_days') or q.get('lead_time') or '—'})"
            )
    if cheaper:
        out.append("Other quotes on file are cheaper than the selected path: " + "; ".join(cheaper[:4]))

    if len(quotes) < 2:
        out.append("Only one written supplier quote is on file — limited price competition so far.")

    if len(comps) < 2:
        out.append(f"Only {len(comps)} dated comparable award(s) attached — historical support is thin.")

    old_comps = [c for c in comps if str(c.get("award_date") or "") < "2022-01-01"]
    if old_comps:
        out.append(
            f"{len(old_comps)} comparable(s) are from before 2022 — older pricing; treat as context, not current market."
        )

    # Deduplicate while preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for d in out:
        if d not in seen:
            seen.add(d)
            uniq.append(d)
    if not uniq:
        uniq.append("No material adverse disclosures identified beyond the figures below.")
    return uniq


def build_lender_brief(
    opp: Opportunity,
    *,
    selected_quote_id: str | None = None,
    overall_bid: Any = None,
    owner_note: str = "",
) -> dict[str, Any]:
    """Build transparent lender brief. Fails closed if incomplete; never hides risks."""
    gate = assess_package_completeness(
        opp, selected_quote_id=selected_quote_id, overall_bid=overall_bid
    )
    if not gate.get("complete"):
        return {
            "ok": False,
            "error": "incomplete_package",
            "missing": gate.get("missing"),
            "warnings": gate.get("warnings"),
            "disclosures": gate.get("disclosures"),
            "gate": gate,
        }

    selected = gate["selected_quote"]
    comps = gate["comparables"]
    bid = gate["overall_bid"]
    contract = gate["contract"]
    pkg = gate.get("package_preview") or {}
    disclosures = gate.get("disclosures") or collect_disclosures(
        pkg=pkg, selected=selected, comps=comps, bid=bid, contract=contract, warnings=gate.get("warnings")
    )
    product = product_title(opp)
    sol = opp.solicitation_number or pkg.get("solicitation_number")
    deadline = (
        opp.deadline_at.strftime("%b %d, %Y")
        if getattr(opp, "deadline_at", None)
        else "—"
    )
    delivered = _money(selected.get("total_delivered"))
    product_cost = _money(selected.get("extended_product_total"))
    freight = _money(selected.get("freight_total"))
    bid_amt = float(bid["amount"])
    pretax = None
    if delivered is not None:
        pretax = round(bid_amt - delivered, 2)

    lines = [
        "M3 SUPPLY — LENDER PARTNERSHIP BRIEF",
        f"Generated {_utc()[:10]}  ·  Preliminary financing decision requested (yay / nay)",
        "",
        "HOW WE WORK WITH YOU",
        "  We want a long-term financing partnership built on respect and trust.",
        "  This brief gives you what you need to decide — and does not hide material facts.",
        "  Every dollar and date below was found from a written quote or a dated historical award.",
        "  We do not invent figures. If research is still finding something, we say so plainly.",
        "",
        "SOLICITATION",
        f"  Product: {product}",
        f"  Solicitation #: {sol}",
        f"  Bid deadline: {deadline}",
        "",
        "SELECTED SUPPLIER PATH (written quote)",
        f"  Supplier: {selected.get('supplier_name')}",
        f"  Product cost: ${_fmt(product_cost)}   [verified quote]",
        f"  Freight / delivery: ${_fmt(freight)}   [verified quote / terms]",
        f"  Total delivered cost: ${_fmt(delivered)}   [verified]",
        f"  Supplier lead time: {selected.get('lead_time') or (str(selected.get('lead_time_days')) + ' days')}   [verified quote]",
        f"  Meets contract delivery: {_yes_no(selected.get('meets_contract_delivery'))}",
        f"  Payment terms: {selected.get('payment_terms') or 'Unknown'}",
        f"  Lender can pay supplier: {selected.get('lender_can_pay_supplier') or 'Unknown'}",
        "",
        "OTHER WRITTEN QUOTES ON FILE (full disclosure)",
    ]
    other_quotes = list(pkg.get("quotes") or [])
    if len(other_quotes) <= 1:
        lines.append("  None yet — only the selected quote is on file.")
    else:
        for q in other_quotes:
            mark = ""
            if str(q.get("quote_id") or "") == str(selected.get("quote_id") or "") and q.get(
                "supplier_name"
            ) == selected.get("supplier_name"):
                mark = "  ← selected"
            lines.append(
                f"  {q.get('supplier_name')}: delivered ${_fmt(q.get('total_delivered'))} · "
                f"lead {q.get('lead_time_days') or q.get('lead_time') or '—'} · "
                f"meets delivery {_yes_no(q.get('meets_contract_delivery'))}{mark}"
            )

    lines.extend(
        [
            "",
            "CONTRACT DELIVERY",
            f"  Required: {contract.get('delivery_days_required') or 'Unknown'} days"
            + (f"  ({contract.get('delivery_summary')})" if contract.get("delivery_summary") else ""),
            f"  Ship to: {contract.get('ship_to') or 'Unknown'}",
            f"  FOB: {contract.get('fob') or 'Unknown'}",
            "",
            "COMPARABLE PRICE HISTORY (dated awards only — undated excluded)",
        ]
    )
    for c in comps[:6]:
        unit_bit = f"unit ${_fmt(c.get('unit_price'))}" if c.get("unit_price") is not None else ""
        tot_bit = f"total ${_fmt(c.get('total_award_value'))}" if c.get("total_award_value") is not None else ""
        price_bit = " · ".join(x for x in (unit_bit, tot_bit) if x)
        who = c.get("awardee") or c.get("buyer") or "—"
        match = f" · match {c.get('match_class')}" if c.get("match_class") else ""
        lines.append(f"  {c.get('award_date')}  ·  {price_bit}  ·  {who}{match}")
        if c.get("solicitation") or c.get("source"):
            lines.append(
                f"           sol {c.get('solicitation') or '—'}  ·  source {c.get('source') or '—'}"
            )

    lines.extend(
        [
            "",
            "OUR OVERALL BID",
            f"  Bid amount: ${_fmt(bid_amt)}   [source: {bid.get('source')}]",
            f"  Implied pretax vs selected delivered cost: ${_fmt(pretax)}"
            if pretax is not None
            else "  Implied pretax: Unknown",
            "  (Pretax here is informational before financing fees; not a guarantee.)",
            "",
            "RISKS, UNKNOWNS & OTHER MATERIAL FACTS (nothing hidden)",
        ]
    )
    for d in disclosures:
        lines.append(f"  • {d}")

    lines.extend(
        [
            "",
            "OWNER / COMPANY CONSTRAINTS",
            "  $0 owner cash upfront · no personal guarantee · no personal credit pull",
            "  Prefer lender pays supplier directly when the supplier allows it",
            "",
        ]
    )
    if owner_note:
        lines.extend(["OWNER NOTE TO LENDER", f"  {owner_note[:700]}", ""])
    lines.extend(
        [
            "DECISION REQUESTED",
            "  Please reply APPROVED (yay) or DECLINED (nay).",
            "  Yay → M3 bids this solicitation with your preliminary support.",
            "  Nay → M3 will not bid on this financing path; we may return with a better package.",
            "",
            "ACCURACY COMMITMENT",
            "  Figures are found facts: written supplier quotes or dated historical awards.",
            "  We do not invent prices, dates, or bids. Adverse facts are disclosed on purpose — we want your trust.",
            "",
        ]
    )
    body = "\n".join(lines)
    dest = package_dir(opp) / f"{_safe_name(product)} - Lender Brief.txt"
    dest.write_text(body, encoding="utf-8")
    docx_path = None
    try:
        docx_path = _write_brief_docx(opp, product, lines)
    except Exception:
        docx_path = None

    return {
        "ok": True,
        "product": product,
        "path": str(dest),
        "docx_path": docx_path,
        "selected_quote": selected,
        "comparables": comps,
        "overall_bid": bid,
        "disclosures": disclosures,
        "body_preview": body,
        "page_target": "1-2",
        "transparency": "full_disclosure",
        "at": _utc(),
        "gate": gate,
    }


# Back-compat name used by earlier callers
def build_finance_package_text(
    opp: Opportunity,
    *,
    selected_quote_id: str | None = None,
    owner_note: str = "",
    overall_bid: Any = None,
) -> dict[str, Any]:
    return build_lender_brief(
        opp,
        selected_quote_id=selected_quote_id,
        owner_note=owner_note,
        overall_bid=overall_bid,
    )


def _fmt(v: Any) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):,.2f}"
    except Exception:
        return str(v)


def _yes_no(v: Any) -> str:
    if v is True:
        return "Yes"
    if v is False:
        return "No"
    return "Unknown"


def _write_brief_docx(opp: Opportunity, product: str, lines: list[str]) -> str | None:
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    style = doc.styles["Normal"]
    style.font.size = Pt(10)
    style.font.name = "Calibri"
    for block in lines:
        p = doc.add_paragraph(block)
        if block.startswith("M3 SUPPLY") or block in {
            "HOW WE WORK WITH YOU",
            "SOLICITATION",
            "SELECTED SUPPLIER PATH (written quote)",
            "OTHER WRITTEN QUOTES ON FILE (full disclosure)",
            "CONTRACT DELIVERY",
            "COMPARABLE PRICE HISTORY (dated awards only — undated excluded)",
            "OUR OVERALL BID",
            "RISKS, UNKNOWNS & OTHER MATERIAL FACTS (nothing hidden)",
            "OWNER / COMPANY CONSTRAINTS",
            "OWNER NOTE TO LENDER",
            "DECISION REQUESTED",
            "ACCURACY COMMITMENT",
        }:
            for run in p.runs:
                run.bold = True
    dest = package_dir(opp) / f"{_safe_name(product)} - Lender Brief.docx"
    doc.save(dest)
    return str(dest)


def owner_approve_for_finance(
    opp: Opportunity,
    *,
    selected_quote_id: str = "",
    note: str = "",
    overall_bid: Any = None,
    actor: str = "owner",
) -> dict[str, Any]:
    """Owner underwriting approval → completeness gate → brief → Awaiting Lender."""
    # Persist overall bid on opportunity before build when provided
    if _money(overall_bid) is not None:
        raw0 = _raw(opp)
        fin0 = dict(raw0.get("financing") or {}) if isinstance(raw0.get("financing"), dict) else {}
        fin0["overall_bid"] = _money(overall_bid)
        raw0["financing"] = fin0
        opp.raw_evidence = raw0
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass

    # Approve requires an explicit overall bid entry (no silent estimate fallback).
    gate = assess_package_completeness(
        opp,
        selected_quote_id=selected_quote_id or None,
        overall_bid=overall_bid,
        require_explicit_bid=True,
    )
    if not gate.get("complete"):
        return {
            "ok": False,
            "error": "incomplete_package",
            "missing": gate.get("missing"),
            "warnings": gate.get("warnings"),
            "gate": gate,
            "note": "Complete missing items before building the lender package. M3 will not invent figures.",
        }

    built = build_lender_brief(
        opp,
        selected_quote_id=selected_quote_id or None,
        owner_note=note,
        overall_bid=overall_bid,
    )
    if not built.get("ok"):
        return {
            "ok": False,
            "error": built.get("error") or "package_build_failed",
            "missing": built.get("missing"),
            "warnings": built.get("warnings"),
            "gate": built.get("gate"),
        }

    raw = _raw(opp)
    raw[PACKAGE_KEY] = {
        "at": built["at"],
        "path": built["path"],
        "docx_path": built.get("docx_path"),
        "selected_quote_id": selected_quote_id
        or (built.get("selected_quote") or {}).get("quote_id"),
        "selected_supplier": (built.get("selected_quote") or {}).get("supplier_name"),
        "overall_bid": (built.get("overall_bid") or {}).get("amount"),
        "overall_bid_source": (built.get("overall_bid") or {}).get("source"),
        "comparable_count": len(built.get("comparables") or []),
        "disclosure_count": len(built.get("disclosures") or []),
        "disclosures": list(built.get("disclosures") or [])[:20],
        "owner_note": str(note or "")[:1000],
        "actor": str(actor)[:64],
        # Owner downloads and sends manually — nothing is emailed/auto-sent.
        "status": "ready_for_download",
        "delivery": "owner_download_only",
        "auto_send": False,
        "format": "lender_partnership_brief",
        "transparency": "full_disclosure",
        "completeness_ok": True,
    }
    fin = dict(raw.get("financing") or {}) if isinstance(raw.get("financing"), dict) else {}
    fin.update(
        {
            "owner_approved_underwriting": True,
            "awaiting_lender": True,
            "package_sent": False,
            "lender_approved": False,
            "overall_bid": (built.get("overall_bid") or {}).get("amount"),
            "reviewed_at": _utc(),
        }
    )
    raw["financing"] = fin
    raw[LENDER_KEY] = {
        "status": "pending",
        "decision": None,
        "at": _utc(),
    }
    fr = dict(raw.get("finance_review") or {}) if isinstance(raw.get("finance_review"), dict) else {}
    fr.update(
        {
            "decision": "approve_for_finance",
            "note": str(note or "")[:1000],
            "selected_quote_id": selected_quote_id or None,
            "overall_bid": (built.get("overall_bid") or {}).get("amount"),
            "at": _utc(),
            "actor": str(actor)[:64],
        }
    )
    raw["finance_review"] = fr
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    set_workflow_stage(
        opp,
        STAGE_AWAITING_LENDER,
        reason="owner_approved_complete_lender_brief",
        actor=actor,
        force=True,
    )
    return {
        "ok": True,
        "stage": STAGE_AWAITING_LENDER,
        "package": raw[PACKAGE_KEY],
        "download_path": built["path"],
        "docx_path": built.get("docx_path"),
        "overall_bid": built.get("overall_bid"),
        "comparable_count": len(built.get("comparables") or []),
    }


def mark_package_sent(
    opp: Opportunity,
    *,
    finance_company: str = "",
    actor: str = "owner",
) -> dict[str, Any]:
    raw = _raw(opp)
    pkg = dict(raw.get(PACKAGE_KEY) or {}) if isinstance(raw.get(PACKAGE_KEY), dict) else {}
    if not pkg.get("path"):
        return {"ok": False, "error": "no_package"}
    # Tracker only — owner already sent the downloaded file themselves.
    pkg["status"] = "owner_sent_manually"
    pkg["sent_at"] = _utc()
    pkg["finance_company"] = str(finance_company or "")[:200]
    pkg["sent_by"] = str(actor)[:64]
    pkg["auto_send"] = False
    pkg["delivery"] = "owner_download_only"
    raw[PACKAGE_KEY] = pkg
    fin = dict(raw.get("financing") or {}) if isinstance(raw.get("financing"), dict) else {}
    fin["package_sent"] = True
    fin["awaiting_lender"] = True
    raw["financing"] = fin
    lender = dict(raw.get(LENDER_KEY) or {}) if isinstance(raw.get(LENDER_KEY), dict) else {}
    lender["status"] = "pending"
    lender["finance_company"] = pkg.get("finance_company")
    raw[LENDER_KEY] = lender
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    set_workflow_stage(
        opp,
        STAGE_AWAITING_LENDER,
        reason="owner_marked_brief_sent_manually",
        actor=actor,
        force=True,
    )
    return {"ok": True, "package": pkg, "auto_send": False}


def record_lender_decision(
    opp: Opportunity,
    *,
    decision: str,
    note: str = "",
    finance_company: str = "",
    actor: str = "owner",
) -> dict[str, Any]:
    """approved/yay → Ready to Bid; declined/nay → back to underwriting."""
    decision = str(decision or "").strip().lower()
    approved = decision in {"approved", "yay", "yes", "approve"}
    declined = decision in {"declined", "nay", "no", "decline", "rejected"}
    if not approved and not declined:
        return {"ok": False, "error": "invalid_decision", "allowed": ["approved", "declined"]}

    raw = _raw(opp)
    lender = {
        "status": "decided",
        "decision": "approved" if approved else "declined",
        "note": str(note or "")[:1000],
        "finance_company": str(finance_company or "")[:200]
        or ((raw.get(PACKAGE_KEY) or {}) if isinstance(raw.get(PACKAGE_KEY), dict) else {}).get(
            "finance_company"
        ),
        "at": _utc(),
        "actor": str(actor)[:64],
    }
    raw[LENDER_KEY] = lender
    fin = dict(raw.get("financing") or {}) if isinstance(raw.get("financing"), dict) else {}
    fin["awaiting_lender"] = False
    fin["lender_approved"] = approved
    fin["pre_approved"] = approved
    fin["lender_decided_at"] = lender["at"]
    raw["financing"] = fin
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    if approved:
        set_workflow_stage(
            opp,
            STAGE_READY_TO_BID,
            reason="lender_approved_yay",
            actor=actor,
            force=True,
        )
        if (opp.readiness_stage or "") not in {"bid_ready", "owner_approved", "submitted", "awarded"}:
            opp.readiness_stage = "bid_ready"
        stage = STAGE_READY_TO_BID
    else:
        set_workflow_stage(
            opp,
            STAGE_READY_FOR_FINANCING,
            reason=f"lender_declined:{note or 'nay'}"[:300],
            actor=actor,
            force=True,
        )
        stage = STAGE_READY_FOR_FINANCING

    return {"ok": True, "decision": lender["decision"], "stage": stage, "lender_decision": lender}


def list_awaiting_lender(db, *, limit: int = 100) -> list[dict[str, Any]]:
    from sqlalchemy.orm import Session

    assert isinstance(db, Session)
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
        .limit(400)
        .all()
    )
    out: list[dict[str, Any]] = []
    for opp in rows:
        raw = _raw(opp)
        wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
        if str(wf.get("stage") or "") != STAGE_AWAITING_LENDER:
            continue
        pkg = raw.get(PACKAGE_KEY) if isinstance(raw.get(PACKAGE_KEY), dict) else {}
        lender = raw.get(LENDER_KEY) if isinstance(raw.get(LENDER_KEY), dict) else {}
        out.append(
            {
                "id": str(opp.id),
                "product": product_title(opp),
                "solicitation_number": opp.solicitation_number,
                "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
                "package_status": pkg.get("status"),
                "overall_bid": pkg.get("overall_bid"),
                "comparable_count": pkg.get("comparable_count"),
                "finance_company": pkg.get("finance_company") or lender.get("finance_company"),
                "selected_supplier": pkg.get("selected_supplier"),
                "href": f"/ops/awaiting-lender/{opp.id}",
            }
        )
        if len(out) >= limit:
            break
    return out


def get_lender_package_view(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    pkg = raw.get(PACKAGE_KEY) if isinstance(raw.get(PACKAGE_KEY), dict) else {}
    lender = raw.get(LENDER_KEY) if isinstance(raw.get(LENDER_KEY), dict) else {}
    under = build_underwriting_package(opp)
    gate = assess_package_completeness(opp)
    return {
        "opportunity_id": str(opp.id),
        "product": product_title(opp),
        "solicitation_number": opp.solicitation_number,
        "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
        "package": pkg,
        "lender_decision": lender,
        "underwriting": under,
        "completeness": gate,
        "download_href": f"/ops/awaiting-lender/{opp.id}/download",
        "auto_send": False,
        "delivery": "owner_download_only",
        "owner_instruction": (
            "Download the brief yourself. Nothing is emailed or sent automatically. "
            "After you send it to the finance company, optionally mark it sent, then "
            "record their yay/nay."
        ),
    }
