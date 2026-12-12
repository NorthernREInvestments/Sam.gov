"""Stage B — eligibility, ranking preferences, HOLD, potential profitability.

Owner rules (2026-12-12 unified funnel):
- Unknown ≠ reject; cheap rejects only for clear disqualifiers (Stage A).
- Specialized inspection/testing → HOLD (stop spend), not NO-GO.
- Ordinary government receiving/acceptance ≠ specialized inspection.
- $20k / $50k are ranking preferences, not auto-reject floors.
- Potential profitability before quotes; $3k pre-tax hard only at Bid Ready.
- Max allowable supplier cost when enough evidence exists; never invent wholesale.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from m3.policy.qualification import (
    BID_READY_PRETAX_PROFIT_FLOOR_USD,
    RANK_PREFER_VALUE_HIGH_USD,
    RANK_PREFER_VALUE_USD,
)

STAGE_B_KEY = "stage_b"

# Clear specialized inspection / operational testing (HOLD, not reject).
_SPECIALIZED_INSPECTION_RE = re.compile(
    r"(?i)\b("
    r"first\s+article\s+test(?:ing)?|"
    r"\bFAT\b|"
    r"source\s+inspection|"
    r"government\s+source\s+inspection|\bGSI\b|"
    r"in[- ]process\s+inspection|"
    r"pre[- ]award\s+survey|"
    r"quality\s+conformance\s+inspection|"
    r"lot\s+acceptance\s+test(?:ing)?|"
    r"operational\s+test(?:ing)?\s+(?:and\s+)?evaluation|\bOT&?E\b|"
    r"special(?:ized)?\s+inspection|"
    r"mandatory\s+(?:special(?:ized)?\s+)?(?:inspection|testing)|"
    r"witness(?:ed)?\s+(?:test|inspection)|"
    r"destructive\s+test(?:ing)?"
    r")\b"
)

# Ordinary receiving / acceptance — must NOT trigger HOLD by itself.
_ORDINARY_ACCEPTANCE_RE = re.compile(
    r"(?i)\b("
    r"inspection\s+and\s+acceptance|"
    r"government\s+acceptance|"
    r"receiving\s+inspection|"
    r"destination\s+inspection|"
    r"origin\s+inspection|"
    r"visual\s+inspection|"
    r"standard\s+inspection|"
    r"DD[- ]?250|"
    r"material\s+inspection\s+and\s+receiving\s+report"
    r")\b"
)

_HARD_PORTAL_RE = re.compile(
    r"(?i)\b(dibbs|dla\s+internet\s+bid\s+board|ebuy\s+only|gsa\s+ebuy|"
    r"only\s+via\s+dibbs|must\s+use\s+dibbs)\b"
)

_OEM_BARRIER_RE = re.compile(
    r"(?i)\b("
    r"authorized\s+(?:dealer|distributor|reseller)\s+only|"
    r"oem\s+only|"
    r"manufacturer\s+only|"
    r"must\s+be\s+(?:an?\s+)?authorized\s+(?:dealer|distributor)"
    r")\b"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _d(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _text_blob(*parts: Any) -> str:
    return "\n".join(str(p or "") for p in parts)


def detect_specialized_inspection(*text_parts: Any) -> dict[str, Any]:
    """Return HOLD signal for mandatory specialized inspection/testing.

    Ordinary receiving/acceptance language alone never triggers HOLD.
    """
    blob = _text_blob(*text_parts)
    if not blob.strip():
        return {"hold": False, "reason": None, "matched": None}
    # If only ordinary acceptance phrases appear, do not HOLD.
    specialized = _SPECIALIZED_INSPECTION_RE.search(blob)
    if not specialized:
        return {"hold": False, "reason": None, "matched": None}
    # Prefer specialized match even when ordinary acceptance also appears.
    matched = specialized.group(0)
    ordinary_only = _ORDINARY_ACCEPTANCE_RE.search(blob) and not specialized
    if ordinary_only:
        return {"hold": False, "reason": None, "matched": None}
    return {
        "hold": True,
        "reason": "specialized_inspection_or_testing",
        "matched": matched[:120],
        "note": "HOLD not NO-GO — stop spend until owner clears path",
    }


def detect_ordinary_acceptance_only(*text_parts: Any) -> bool:
    blob = _text_blob(*text_parts)
    return bool(_ORDINARY_ACCEPTANCE_RE.search(blob)) and not bool(
        _SPECIALIZED_INSPECTION_RE.search(blob)
    )


def evaluate_eligibility(
    *,
    title: str = "",
    body: str = "",
    set_aside: str = "",
    notice_type: str = "",
    deadline_at: Any = None,
    min_lead_days: int = 5,
    firm_quantities: bool | None = None,
    accessible_submission: bool | None = None,
) -> dict[str, Any]:
    """Stage B eligibility. Fail closed only on clear disqualifiers; else pending/pass."""
    from m3.research.disposition import (
        RESULT_HOLD,
        RESULT_PENDING,
        RESULT_REJECT,
        RESULT_RETAIN,
        cheap_screen_item,
    )
    from m3.research.research_complete import set_aside_eligibility

    blob = _text_blob(title, body)
    reasons: list[str] = []
    result = RESULT_RETAIN

    cheap = cheap_screen_item(
        {
            "title": title,
            "procurement_type": notice_type,
            "deadline_at": deadline_at,
            "set_aside": set_aside,
        },
        min_lead_days=min_lead_days,
    )
    cheap_result = str(cheap.get("result") or "")
    if cheap_result == RESULT_REJECT:
        return {
            "result": RESULT_REJECT,
            "reasons": [str(cheap.get("reason") or "cheap_screen_reject")],
            "set_aside": set_aside_eligibility(set_aside),
            "inspection_hold": detect_specialized_inspection(blob),
            "stop_spend": False,
        }
    if cheap_result == RESULT_PENDING:
        reasons.append(str(cheap.get("reason") or "pending_verification"))
        result = RESULT_PENDING

    elig = set_aside_eligibility(set_aside)
    elig_status = str(elig.get("status") or "")
    if elig_status in {"fail", "blocked"}:
        # Blocked = Sam not confirmed on that program — pending, not keyword-reject,
        # unless clearly unrestricted (handled in cheap_screen).
        reasons.append(f"set_aside_needs_review:{elig.get('required_program')}")
        result = RESULT_PENDING
    elif elig_status not in {"pass", "n/a", "unknown", ""}:
        reasons.append("set_aside_needs_review")
        result = RESULT_PENDING

    insp = detect_specialized_inspection(blob)
    if insp.get("hold"):
        return {
            "result": RESULT_HOLD,
            "reasons": [str(insp.get("reason")), str(insp.get("matched") or "")],
            "set_aside": elig,
            "inspection_hold": insp,
            "stop_spend": True,
        }

    if _HARD_PORTAL_RE.search(blob):
        reasons.append("hard_or_restricted_portal")
        result = RESULT_PENDING

    if _OEM_BARRIER_RE.search(blob):
        reasons.append("oem_or_authorized_dealer_barrier")
        result = RESULT_PENDING

    if firm_quantities is False:
        reasons.append("firm_quantities_missing")
        result = RESULT_PENDING
    if accessible_submission is False:
        reasons.append("submission_channel_inaccessible")
        result = RESULT_PENDING

    return {
        "result": result,
        "reasons": reasons or ["passed_eligibility_screen"],
        "set_aside": elig,
        "inspection_hold": insp,
        "stop_spend": False,
    }


def estimate_contract_value(raw: dict[str, Any] | None = None, *, amount: Any = None) -> dict[str, Any]:
    """Best available value for ranking — never invents an amount."""
    raw = raw if isinstance(raw, dict) else {}
    candidates: list[tuple[str, Decimal]] = []
    if amount is not None:
        d = _d(amount)
        if d is not None and d > 0:
            candidates.append(("explicit", d))
    vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    for key, label in (
        ("amount", "value_research"),
        ("estimated_value", "value_research.estimated_value"),
        ("supported_preliminary_estimate", "value_research.supported_preliminary_estimate"),
    ):
        d = _d(vr.get(key))
        if d is not None and d > 0:
            candidates.append((label, d))
    for path, label in (
        (("financial_targets", "estimated_solicitation_value"), "financial_targets"),
        (("commercial_promise", "estimated_value"), "commercial_promise"),
        (("historical_intelligence", "comparable_value"), "historical"),
    ):
        cur: Any = raw
        for p in path:
            cur = cur.get(p) if isinstance(cur, dict) else None
        d = _d(cur)
        if d is not None and d > 0:
            candidates.append((label, d))
    if not candidates:
        return {"amount": None, "source": None, "unknown": True}
    # Prefer explicit / value_research over weaker labels by first found order
    src, val = candidates[0]
    return {"amount": float(_money(val)), "source": src, "unknown": False}


def rank_opportunity(
    *,
    eligibility: dict[str, Any] | None = None,
    value_amount: float | None = None,
    has_supplier_relationship: bool = False,
    supplier_count: int = 0,
    ease_score: float | None = None,
    potential_profit_usd: float | None = None,
    days_to_deadline: float | None = None,
    nsn_qty_in_description: bool = False,
    specialized_inspection_hold: bool = False,
) -> dict[str, Any]:
    """Multi-factor rank. Higher is better. Preferences are soft boosts."""
    prefer = float(RANK_PREFER_VALUE_USD)
    prefer_high = float(RANK_PREFER_VALUE_HIGH_USD)
    elig = eligibility if isinstance(eligibility, dict) else {}
    result = str(elig.get("result") or "")

    # Base: eligibility quality
    if result == "reject":
        base = 0.0
    elif result == "hold":
        base = 35.0
    elif result == "pending_verification":
        base = 55.0
    else:
        base = 75.0

    components: dict[str, float] = {"eligibility": base}

    # Suppliers
    supplier = 0.0
    if has_supplier_relationship:
        supplier += 15.0
    supplier += min(10.0, float(max(0, supplier_count)) * 3.0)
    components["suppliers"] = supplier

    # Ease
    ease = float(ease_score) if ease_score is not None else 0.0
    if nsn_qty_in_description:
        ease += 10.0
    if specialized_inspection_hold:
        ease -= 20.0
    components["ease"] = ease

    # Potential profit (soft)
    profit = 0.0
    if potential_profit_usd is not None:
        p = float(potential_profit_usd)
        if p >= float(BID_READY_PRETAX_PROFIT_FLOOR_USD):
            profit += 12.0
        elif p > 0:
            profit += 4.0
        else:
            profit -= 5.0
    components["potential_profit"] = profit

    # Value preferences (not hard gates)
    value = 0.0
    if value_amount is not None:
        v = float(value_amount)
        if v >= prefer_high:
            value += 20.0
        elif v >= prefer:
            value += 12.0
        elif v > 0:
            value += 4.0
    components["value_preference"] = value

    # Deadline: sooner (but past min lead) ranks slightly higher among open set
    deadline = 0.0
    if days_to_deadline is not None:
        d = float(days_to_deadline)
        if d < 0:
            deadline -= 50.0
        elif d < 5:
            deadline -= 25.0
        elif d <= 14:
            deadline += 8.0
        elif d <= 30:
            deadline += 5.0
        else:
            deadline += 2.0
    components["deadline"] = deadline

    total = sum(components.values())
    return {
        "score": round(total, 2),
        "components": components,
        "prefer_value_usd": prefer,
        "prefer_value_high_usd": prefer_high,
        "ranking_order": [
            "eligibility",
            "suppliers",
            "ease",
            "potential_profit",
            "value_preference",
            "deadline",
        ],
        "note": "value bands are preferences only — not reject floors",
    }


def max_allowable_supplier_cost(
    *,
    proposed_bid_value: Any,
    freight: Any = None,
    financing_fees: Any = None,
    other_expenses: Any = None,
    pretax_profit_target: Any = None,
) -> dict[str, Any]:
    """Max product/supplier cost so pretax profit still clears the bid-ready floor.

    Never invents bid or cost inputs — returns unknown when revenue missing.
    """
    revenue = _d(proposed_bid_value)
    target = _d(pretax_profit_target)
    if target is None:
        target = BID_READY_PRETAX_PROFIT_FLOOR_USD
    if revenue is None:
        return {
            "max_allowable_supplier_cost": None,
            "unknown": True,
            "reason": "proposed_bid_value_unknown",
            "pretax_profit_target_usd": float(target),
        }
    freight_d = _d(freight) or Decimal("0")
    fin_d = _d(financing_fees) or Decimal("0")
    other_d = _d(other_expenses) or Decimal("0")
    max_cost = revenue - freight_d - fin_d - other_d - target
    return {
        "max_allowable_supplier_cost": float(_money(max_cost)),
        "unknown": False,
        "proposed_bid_value": float(_money(revenue)),
        "freight": float(_money(freight_d)),
        "financing_fees": float(_money(fin_d)),
        "other_expenses": float(_money(other_d)),
        "pretax_profit_target_usd": float(_money(target)),
        "formula": "bid - freight - financing - other - pretax_target",
        "never_invent_wholesale": True,
    }


def potential_profitability(
    *,
    proposed_or_estimated_value: Any = None,
    estimated_landed_cost: Any = None,
    estimated_freight: Any = None,
    estimated_financing_fees: Any = None,
    other_expenses: Any = None,
) -> dict[str, Any]:
    """Potential profitability before firm quotes — planning only, never invents."""
    revenue = _d(proposed_or_estimated_value)
    landed = _d(estimated_landed_cost)
    freight = _d(estimated_freight) or Decimal("0")
    fin = _d(estimated_financing_fees)
    other = _d(other_expenses) or Decimal("0")

    if revenue is None:
        return {
            "ok": False,
            "unknown": True,
            "reason": "value_unknown",
            "potential_pretax_profit": None,
            "clears_bid_ready_floor_if_quoted": None,
            "bid_ready_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
            "go_requires_hard_3k": False,
        }

    # Financing planning assumption when omitted
    if fin is None:
        try:
            from m3.policy.owner_settings import estimated_financing_expense

            fe = estimated_financing_expense(float(revenue))
            fin = _d(fe.get("expense")) if fe.get("ok") else Decimal("0")
        except Exception:
            fin = Decimal("0")

    if landed is None:
        mac = max_allowable_supplier_cost(
            proposed_bid_value=revenue,
            freight=freight,
            financing_fees=fin,
            other_expenses=other,
        )
        return {
            "ok": False,
            "unknown": True,
            "reason": "landed_cost_unknown",
            "potential_pretax_profit": None,
            "clears_bid_ready_floor_if_quoted": None,
            "bid_ready_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
            "max_allowable_supplier_cost": mac.get("max_allowable_supplier_cost"),
            "go_requires_hard_3k": False,
            "note": "GO may proceed on potential profitability without hard $3k; Bid Ready requires $3k after quotes",
        }

    pretax = revenue - landed - freight - fin - other
    floor = BID_READY_PRETAX_PROFIT_FLOOR_USD
    mac = max_allowable_supplier_cost(
        proposed_bid_value=revenue,
        freight=freight,
        financing_fees=fin,
        other_expenses=other,
    )
    return {
        "ok": True,
        "unknown": False,
        "potential_pretax_profit": float(_money(pretax)),
        "clears_bid_ready_floor_if_quoted": bool(pretax >= floor),
        "bid_ready_floor_usd": float(floor),
        "max_allowable_supplier_cost": mac.get("max_allowable_supplier_cost"),
        "go_requires_hard_3k": False,
        "planning_only": True,
    }


def bid_ready_pretax_profit_ok(pretax_profit: Any) -> dict[str, Any]:
    """Hard gate for Bid Ready only."""
    p = _d(pretax_profit)
    floor = BID_READY_PRETAX_PROFIT_FLOOR_USD
    if p is None:
        return {
            "ok": False,
            "unknown": True,
            "floor_usd": float(floor),
            "pretax_profit": None,
            "reason": "pretax_profit_unknown",
        }
    ok = p >= floor
    return {
        "ok": ok,
        "unknown": False,
        "floor_usd": float(floor),
        "pretax_profit": float(_money(p)),
        "reason": None if ok else "pretax_profit_below_bid_ready_floor",
    }


def apply_stage_b(
    opp: Any,
    *,
    body_text: str = "",
    min_lead_days: int = 5,
    persist: bool = True,
) -> dict[str, Any]:
    """Evaluate Stage B on an opportunity and optionally persist to raw_evidence."""
    raw = opp.raw_evidence if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    title = str(getattr(opp, "title", None) or getattr(opp, "display_title", None) or "")
    set_aside = str(getattr(opp, "set_aside", None) or raw.get("set_aside") or "")
    notice_type = str(raw.get("notice_type") or raw.get("procurement_type") or "")
    deadline = getattr(opp, "deadline_at", None) or raw.get("deadline_at")
    body = body_text or str(raw.get("description_text") or raw.get("body_text") or "")[:20000]

    elig = evaluate_eligibility(
        title=title,
        body=body,
        set_aside=set_aside,
        notice_type=notice_type,
        deadline_at=deadline,
        min_lead_days=min_lead_days,
        firm_quantities=raw.get("firm_quantities_verified"),
        accessible_submission=raw.get("accessible_submission"),
    )

    value = estimate_contract_value(raw)
    suppliers = raw.get("suppliers") if isinstance(raw.get("suppliers"), dict) else {}
    supplier_count = int(suppliers.get("count") or len(suppliers.get("candidates") or []) or 0)
    has_rel = bool(suppliers.get("known_relationship") or raw.get("known_supplier_relationship"))

    days = None
    if deadline is not None:
        try:
            dl = deadline if isinstance(deadline, datetime) else datetime.fromisoformat(
                str(deadline).replace("Z", "+00:00")
            )
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            days = (dl - datetime.now(timezone.utc)).total_seconds() / 86400.0
        except Exception:
            days = None

    nsn_qty = bool(
        re.search(r"(?i)\bNSN\b", _text_blob(title, body))
        and re.search(r"(?i)\b\d+\s*(EA|EACH|KT|PG|BX|CN)\b", _text_blob(title, body))
    )
    insp_hold = bool((elig.get("inspection_hold") or {}).get("hold"))

    # Potential profitability when value + cost hints exist
    landed = None
    vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    landed = vr.get("estimated_landed_cost") or raw.get("estimated_landed_cost")
    pot = potential_profitability(
        proposed_or_estimated_value=value.get("amount"),
        estimated_landed_cost=landed,
        estimated_freight=raw.get("estimated_freight"),
    )

    ranking = rank_opportunity(
        eligibility=elig,
        value_amount=value.get("amount"),
        has_supplier_relationship=has_rel,
        supplier_count=supplier_count,
        potential_profit_usd=pot.get("potential_pretax_profit"),
        days_to_deadline=days,
        nsn_qty_in_description=nsn_qty,
        specialized_inspection_hold=insp_hold,
    )

    payload = {
        "at": _utc(),
        "eligibility": elig,
        "value": value,
        "ranking": ranking,
        "potential_profitability": pot,
        "stop_spend": bool(elig.get("stop_spend") or insp_hold),
        "bid_ready_profit_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
        "rank_prefer_value_usd": float(RANK_PREFER_VALUE_USD),
        "rank_prefer_value_high_usd": float(RANK_PREFER_VALUE_HIGH_USD),
    }

    if persist:
        new_raw = dict(raw)
        new_raw[STAGE_B_KEY] = payload
        if insp_hold or str(elig.get("result") or "") == "hold":
            new_raw["workflow_hold"] = str(
                (elig.get("inspection_hold") or {}).get("reason") or "specialized_inspection_or_testing"
            )
            # Durable hold marker — do not clear owner_worth_hold
            hold = new_raw.get("stage_b_hold")
            if not isinstance(hold, dict):
                hold = {}
            hold.update(
                {
                    "reason": (elig.get("inspection_hold") or {}).get("reason")
                    or "specialized_inspection_or_testing",
                    "matched": (elig.get("inspection_hold") or {}).get("matched"),
                    "at": _utc(),
                    "stop_spend": True,
                }
            )
            new_raw["stage_b_hold"] = hold
            try:
                from m3.research.workflow import STAGE_ON_HOLD, set_workflow_stage

                opp.raw_evidence = new_raw
                set_workflow_stage(
                    opp,
                    STAGE_ON_HOLD,
                    reason=str(hold.get("reason") or "hold"),
                    actor="stage_b",
                    force=True,
                )
                new_raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else new_raw
            except Exception:
                new_raw["workflow"] = dict(new_raw.get("workflow") or {})
                if isinstance(new_raw["workflow"], dict):
                    new_raw["workflow"]["stage"] = "on_hold"
        opp.raw_evidence = new_raw
        try:
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(opp, "raw_evidence")
        except Exception:
            pass

    return payload


def should_stop_spend(opp: Any) -> bool:
    """True when Stage B / inspection HOLD says stop metered research spend."""
    raw = opp.raw_evidence if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    if raw.get("stage_b_hold") and isinstance(raw["stage_b_hold"], dict):
        if raw["stage_b_hold"].get("stop_spend"):
            return True
    sb = raw.get(STAGE_B_KEY) if isinstance(raw.get(STAGE_B_KEY), dict) else {}
    if sb.get("stop_spend"):
        return True
    hold = raw.get("owner_worth_hold")
    if isinstance(hold, dict) and hold.get("reason"):
        return True
    if raw.get("workflow_hold"):
        return True
    return False
