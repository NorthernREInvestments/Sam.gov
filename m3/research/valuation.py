"""Multi-source ballpark valuation — every price carries its source.

Owner model (2026-12-02 expansion): historical award pricing is valuable but
must NOT be the sole source of a contract's estimated value. A ballpark may
come from any verifiable source, each labeled:

1. committed/stated award value (the buyer's own committed figure)
2. buyer-published estimate / budget / ceiling (extracted from solicitation
   text with the quoted evidence retained)
3. line items x unit price, where the unit price itself is sourced
   (historical awarded, catalog published, or recorded commercial /
   manufacturer pricing)
4. whole quantity x a sourced unit price (same price sources)

Rules that never bend:
- No source -> no number. Nothing is fabricated or "assigned".
- Guaranteed (firm) quantities are distinguished from estimated purchasing
  volumes (IDIQ estimates, "up to", option-year quantities); a ballpark built
  on estimated quantities is labeled as such, never presented as firm.
- Contract ceilings / not-to-exceed figures are labeled ceilings, not values.
- "Value unknown" is only correct after every reachable source was checked;
  the result records which sources were checked so exhaustion is auditable.
- A ballpark prioritizes pursuit. It is NOT a bid price and NOT profitability
  (that waits for firm supplier pricing, per the master directive).
"""

from __future__ import annotations

import re
from typing import Any

# --- Buyer-published value extraction (deterministic, evidence-quoted) ------

_CTX_VALUE = (
    r"(?:estimated\s+(?:contract\s+)?(?:value|cost|amount|price)|"
    r"contract\s+(?:value|ceiling)|estimated\s+budget|budget(?:ed)?\s+(?:amount|of)?|"
    # \bNTE\b — bare NTE previously matched inside brand names (Interacoustics).
    r"not[\s-]to[\s-]exceed|\bNTE\b|ceiling\s+(?:price|amount|value)|"
    r"maximum\s+(?:contract\s+)?(?:value|amount|price|ceiling)|"
    r"anticipated\s+(?:contract\s+)?value|"
    r"independent\s+government\s+(?:cost\s+)?estimate|\bIGCE\b|government\s+estimate|"
    r"total\s+estimated)"
)
# Digits that are product/part/model/catalog identifiers are never budgets.
_IDENTIFIER_NEAR_MONEY_RE = re.compile(
    r"(?i)(?:product|part|model|catalog|stock|item|sku|mpn|nsn|manufacturer)\s*"
    r"(?:number|no\.?|#|id)?\s*[:#-]?\s*$"
)
# NAICS / SBA size standards are regulatory thresholds, never contract value
# (FA462527Q1006: "$12.5 million" size standard → false $12.5M Worth ballpark).
_SIZE_STANDARD_NEAR_MONEY_RE = re.compile(
    r"(?i)(?:\bNAICS\b.{0,80})?(?:small[\s-]business\s+)?size\s+standard|"
    r"SBA\s+size\s+standard|"
    r"size\s+standard\s+(?:for|of|is|under|under\s+NAICS)"
)
# Suffix must end on a word boundary: "A-130, Managing" is not $130 million.
_MONEY = r"\$?\s*([\d][\d,]*(?:\.\d{1,2})?)\s*(?:(k|m|mm|thousand|million)\b)?"
_CTX_HEAD_RE = re.compile(rf"(?i){_CTX_VALUE}")
# FAR/agency clauses state thresholds ("has an estimated value that exceeds
# $700,000", "$750,000 or more") — conditions, never this contract's value.
_THRESHOLD_FILLER_RE = re.compile(
    r"(?i)\b(?:exceed(?:s|ing)?|excess|greater|more\s+than|less\s+than|over|under|"
    r"below|above|threshold|at\s+least|at\s+or|up\s+to|if|whether)\b"
)
_THRESHOLD_TAIL_RE = re.compile(
    r"(?i)^\s*(?:or\s+(?:more|less|greater|higher|above|below)|and\s+(?:above|over|below)|threshold)"
)
# "Office of Management and Budget (OMB) Circular A-130" is a regulation cite.
_REGULATORY_CITE_RE = re.compile(r"(?i)management\s+and\s+budget|\bOMB\b|\bcircular\b")

_RANGE_RE = re.compile(
    rf"(?i){_CTX_VALUE}[^$\d]{{0,40}}{_MONEY}\s*(?:-|–|to|through)\s*{_MONEY}"
)
_SINGLE_RE = re.compile(rf"(?i){_CTX_VALUE}[^$\d]{{0,40}}{_MONEY}")


def _money_value(num: str, suffix: str | None) -> float | None:
    try:
        v = float(str(num).replace(",", ""))
    except Exception:
        return None
    s = (suffix or "").lower()
    if s in {"k", "thousand"}:
        v *= 1_000
    elif s in {"m", "mm", "million"}:
        v *= 1_000_000
    return v if v > 0 else None


def _clean_text(text: str) -> str:
    """Strip control/binary garbage so extraction never reads mojibake."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)


def extract_published_estimates(
    text: str | None, *, source: str = "solicitation_text"
) -> list[dict[str, Any]]:
    """Buyer-published budget / estimate / ceiling figures in solicitation text.

    Conservative by construction: a money figure counts only when an
    estimate/budget/ceiling phrase sits immediately before it, the exact
    matched phrase is kept as evidence, and the figure is plausible — a
    currency marker ($ or k/m suffix) or at least $10,000, and never under
    $100 (page numbers and section references are not budgets). Ceilings
    are labeled ceilings.
    """
    body = _clean_text(str(text or ""))
    if not body.strip():
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[float, float | None]] = set()

    def _evidence(m: re.Match[str]) -> str:
        start = max(0, m.start() - 20)
        end = min(len(body), m.end() + 20)
        return re.sub(r"\s+", " ", body[start:end]).strip()[:220]

    def _kind(m: re.Match[str]) -> str:
        head = m.group(0).lower()
        if (
            ("not" in head and "exceed" in head)
            or "ceiling" in head
            or re.search(r"\b(?:maximum|nte)\b", head)
        ):
            return "contract_ceiling"
        if "budget" in head:
            return "buyer_published_budget"
        return "buyer_published_estimate"

    def _plausible(m: re.Match[str], value: float | None, suffix: str | None) -> bool:
        if value is None or value < 100 or value > 10_000_000_000:
            return False
        if "$" in m.group(0) or (suffix or "").strip():
            return True
        return value >= 10_000

    def _looks_like_identifier(m: re.Match[str]) -> bool:
        """Reject Product Number / MPN / NSN digits mistaken for dollars."""
        before = body[max(0, m.start()) : m.start(1) if m.lastindex else m.end()]
        # Immediate left of the captured digits.
        digit_start = m.start(1) if m.lastindex and m.group(1) is not None else m.start()
        left = body[max(0, digit_start - 48) : digit_start]
        if _IDENTIFIER_NEAR_MONEY_RE.search(left):
            return True
        # Whole match spanned a product-number label (NTE-inside-brand case).
        if re.search(
            r"(?i)\b(?:product|part|model|catalog|stock)\s*(?:number|no\.?|#)\b",
            m.group(0),
        ):
            return True
        return False

    def _looks_like_threshold_or_cite(m: re.Match[str]) -> bool:
        """Reject regulatory thresholds and regulation citations."""
        digit_start = m.start(1) if m.group(1) is not None else m.end()
        head = body[m.start() : digit_start]
        ctx = _CTX_HEAD_RE.match(head)
        filler = head[ctx.end() :] if ctx else head
        if _THRESHOLD_FILLER_RE.search(filler):
            return True
        if _THRESHOLD_TAIL_RE.search(body[m.end() : m.end() + 30]):
            return True
        if _REGULATORY_CITE_RE.search(body[max(0, m.start() - 30) : digit_start]):
            return True
        return False

    def _looks_like_size_standard(m: re.Match[str]) -> bool:
        """Reject NAICS/SBA size-standard dollars (never contract value)."""
        start = max(0, m.start() - 100)
        end = min(len(body), m.end() + 60)
        window = body[start:end]
        if _SIZE_STANDARD_NEAR_MONEY_RE.search(window):
            return True
        if _SIZE_STANDARD_NEAR_MONEY_RE.search(m.group(0)):
            return True
        return False

    for m in _RANGE_RE.finditer(body):
        lo = _money_value(m.group(1), m.group(2))
        hi = _money_value(m.group(3), m.group(4))
        if not _plausible(m, lo, m.group(2)) or not _plausible(m, hi, m.group(4)):
            continue
        if _looks_like_identifier(m) or _looks_like_size_standard(m) or _looks_like_threshold_or_cite(m):
            continue
        if hi < lo:
            lo, hi = hi, lo
        key = (lo, hi)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "amount_min": lo,
                "amount_max": hi,
                "kind": _kind(m),
                "source": source,
                "evidence": _evidence(m),
            }
        )
    for m in _SINGLE_RE.finditer(body):
        v = _money_value(m.group(1), m.group(2))
        if not _plausible(m, v, m.group(2)):
            continue
        if _looks_like_identifier(m) or _looks_like_size_standard(m) or _looks_like_threshold_or_cite(m):
            continue
        if (v, None) in seen or any(o["amount_min"] == v for o in out):
            continue
        seen.add((v, None))
        out.append(
            {
                "amount_min": v,
                "amount_max": v,
                "kind": _kind(m),
                "source": source,
                "evidence": _evidence(m),
            }
        )
    return out[:6]


# --- Quantity basis: guaranteed vs estimated volumes -------------------------

_ESTIMATED_QTY_RE = re.compile(
    r"(?i)(est\.?\s*qty|estimated\s+quantit|estimated\s+annual|IDIQ|"
    r"indefinite\s+(?:delivery|quantity)|up\s+to\s+\d|not[\s-]to[\s-]exceed\s+quantit|"
    r"maximum\s+(?:order\s+)?quantit|option\s+(?:year|period)s?\s+quantit|"
    r"anticipated\s+quantit|projected\s+quantit)"
)


def classify_quantity_basis(text: Any) -> str:
    """firm | estimated | unknown — from the quantity's own wording.

    Plain stated quantities on a priced line are the buyer's firm schedule;
    estimated/IDIQ/up-to wording means purchasing volume, not a guarantee.
    """
    s = str(text or "")
    if not s.strip():
        return "unknown"
    if _ESTIMATED_QTY_RE.search(s):
        return "estimated"
    return "firm"


_TITLE_QTY_RE = re.compile(
    r"^\s*([\d][\d,]*(?:\.\d+)?)\s*(?:EA|Each|EACH|units?|pcs?|sets?|kits?)?\s*[—–-]\s+"
)


def parse_title_quantity(display_title: Any) -> float | None:
    """Leading '10 EA — Product' display-title quantity, when present."""
    m = _TITLE_QTY_RE.match(str(display_title or ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except Exception:
        return None


# --- Purchasing-type classification -------------------------------------------

_OPEN_ENDED_RE = re.compile(
    r"(?i)(IDIQ|indefinite[\s-]delivery|blanket\s+purchase|BPA\b|"
    r"requirements\s+contract|open[\s-]ended|no\s+(?:guaranteed\s+)?minimum|"
    r"without\s+a?\s*guaranteed\s+minimum|ordering\s+agreement|"
    r"basic\s+ordering\s+agreement|BOA\b|master\s+(?:agreement|contract))"
)
_ESTIMATED_DEMAND_RE = re.compile(
    r"(?i)(estimated\s+(?:annual\s+)?(?:quantit|demand|usage|volume)|"
    r"projected\s+(?:quantit|demand|usage)|anticipated\s+(?:quantit|demand)|"
    r"historical\s+usage|annual\s+requirements?\s+contract)"
)
_MINIMUM_RE = re.compile(
    r"(?i)(?:guaranteed\s+minimum|minimum\s+(?:guaranteed\s+)?(?:commitment|amount|order))"
    r"\s*(?:of|:|is)?\s*\$?\s*([\d][\d,]*)"
)


def classify_purchasing_type(text: Any) -> dict[str, Any]:
    """firm_purchase | estimated_demand | open_ended_agreement | unknown.

    Open-ended agreements (IDIQ/BPA/requirements) are never valued at their
    ceiling: expected revenue is only the guaranteed minimum when one is
    stated, otherwise uncommitted. Estimated demand keeps its quantities,
    labeled estimates. Nothing here excludes a contract from pursuit.
    """
    s = str(text or "")
    if not s.strip():
        return {"type": "unknown", "guaranteed_minimum": None}
    minimum = None
    m = _MINIMUM_RE.search(s)
    if m and m.group(1):
        try:
            minimum = float(m.group(1).replace(",", ""))
        except Exception:
            minimum = None
    if _OPEN_ENDED_RE.search(s):
        return {
            "type": "open_ended_agreement",
            "guaranteed_minimum": minimum,
            "note": "Purchasing ceiling is not expected revenue; only a stated guaranteed minimum is committed.",
        }
    if _ESTIMATED_DEMAND_RE.search(s) or classify_quantity_basis(s) == "estimated":
        return {"type": "estimated_demand", "guaranteed_minimum": minimum}
    return {"type": "firm_purchase", "guaranteed_minimum": minimum}


# --- Ballpark assembly --------------------------------------------------------

# Chosen-ballpark preference: most specific evidence for THIS buy first.
_SIGNAL_RANK = {
    "committed_award_value": 0,
    "line_items_x_sourced_unit_prices": 1,
    "buyer_published": 2,
    "quantity_x_sourced_unit_price": 3,
}

ALL_SOURCES = [
    "committed_award_value",
    "buyer_published_estimate",
    "historical_awarded_unit_price",
    "catalog_published_price",
    "commercial_or_manufacturer_price",
    "line_item_quantities",
    "solicitation_quantities",
]


def choose_ballpark(signals: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the headline ballpark from labeled signals; never invent one."""
    usable = [s for s in signals if s.get("amount") is not None]
    if not usable:
        return None
    usable.sort(key=lambda s: _SIGNAL_RANK.get(str(s.get("kind")), 9))
    return usable[0]


def build_value_result(
    *,
    signals: list[dict[str, Any]],
    sources_checked: list[dict[str, Any]],
    quantity_basis: str = "unknown",
) -> dict[str, Any]:
    """Assemble the value_research payload from signals + audit of sources.

    `exhausted` is true only when every source channel was checked and no
    signal produced a number — the single legitimate path to value_unknown.
    """
    checked_names = {
        str(c.get("source"))
        for c in sources_checked
        if c.get("status") != "not_searched_yet"
    }
    exhausted = all(name in checked_names for name in ALL_SOURCES)
    chosen = choose_ballpark(signals)
    if chosen is None:
        return {
            "class": "value_unknown",
            "amount": None,
            "reason": "all_pricing_sources_exhausted" if exhausted else "pricing_sources_incomplete",
            "signals": [],
            "sources_checked": sources_checked,
            "sources_exhausted": exhausted,
            "quantity_basis": quantity_basis,
            "needs": ["historical_unit_price", "buyer_published_estimate", "catalog_or_market_price"],
        }
    amount = float(chosen["amount"])
    return {
        "class": "supported_preliminary_estimate",
        "amount": amount,
        "source": chosen.get("source"),
        "ballpark": {
            "amount": amount,
            "kind": chosen.get("kind"),
            "source": chosen.get("source"),
            "evidence": chosen.get("evidence"),
            "quantity_basis": chosen.get("quantity_basis", quantity_basis),
            "note": (
                "Ballpark for prioritization only — not a bid price and not "
                "profitability. Every figure traces to its labeled source."
            ),
        },
        "signals": signals,
        "sources_checked": sources_checked,
        "sources_exhausted": exhausted,
        "quantity_basis": quantity_basis,
    }


def valuation_line_completeness(
    *,
    dual_pass: dict[str, Any] | None,
    value_research: dict[str, Any] | None,
) -> dict[str, Any]:
    """Summarize priced vs unpriced purchasing lines — never equate partial subtotal to full value."""
    dual = dual_pass if isinstance(dual_pass, dict) else {}
    vr = value_research if isinstance(value_research, dict) else {}
    lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
    estimates = (
        vr.get("line_item_estimates") if isinstance(vr.get("line_item_estimates"), list) else []
    )
    purchasing_lines = len(lines) if lines else len(estimates)
    priced = 0
    unpriced = 0
    subtotal = 0.0
    for e in estimates:
        if not isinstance(e, dict):
            continue
        tot = e.get("line_total")
        if tot is None and e.get("unit_price") is not None and e.get("quantity") is not None:
            try:
                tot = float(e["unit_price"]) * float(e["quantity"])
            except Exception:
                tot = None
        if tot is not None:
            try:
                subtotal += float(tot)
                priced += 1
            except Exception:
                unpriced += 1
        else:
            unpriced += 1
    if purchasing_lines and priced + unpriced < purchasing_lines:
        unpriced = max(unpriced, purchasing_lines - priced)
    elif not purchasing_lines and (priced or unpriced):
        purchasing_lines = priced + unpriced
    partial = bool(vr.get("estimate_partial")) or (
        purchasing_lines > 0 and unpriced > 0
    )
    ballpark_amt = vr.get("amount")
    try:
        ballpark_amt = float(ballpark_amt) if ballpark_amt is not None else None
    except Exception:
        ballpark_amt = None
    complete = (
        purchasing_lines > 0
        and unpriced == 0
        and priced == purchasing_lines
        and not partial
        and ballpark_amt is not None
    )
    return {
        "purchasing_lines_total": purchasing_lines,
        "lines_with_verified_price": priced,
        "lines_unpriced": unpriced,
        "priced_subtotal": round(subtotal, 2) if priced else None,
        "ballpark_amount": ballpark_amt,
        "ballpark_source": (vr.get("ballpark") or {}).get("source") or vr.get("source"),
        "estimate_partial": partial,
        "complete_contract_value_established": complete,
        "note": (
            "Complete contract value established from priced purchasing lines."
            if complete
            else (
                "Partial — ballpark/subtotal is not the full contract value while lines remain unpriced."
                if purchasing_lines
                else "Purchasing-line inventory not yet available for completeness scoring."
            )
        ),
    }


_DEST_RE = re.compile(
    r"(?i)\b([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z0-9]*)*\s+AFB|[A-Z][A-Za-z .'\-]{2,40}),\s*"
    r"([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b"
)


def parse_shipping_place(shipping: dict[str, Any] | None) -> dict[str, Any]:
    """Extract delivery / place-of-performance cues from dual-pass shipping_delivery."""
    ship = shipping if isinstance(shipping, dict) else {}
    dest = str(ship.get("destination") or "").strip()
    evidence = str(ship.get("evidence") or "").strip()
    blob = f"{dest} {evidence}".strip()
    city = state = zip_code = None
    m = _DEST_RE.search(blob.replace("  ", " "))
    if m:
        city = re.sub(r"\s+", " ", m.group(1)).strip(" ,")
        state = m.group(2).upper()
        zip_code = m.group(3)
    elif dest:
        city = dest[:80]
    return {
        "fob": ship.get("fob"),
        "freight_paid_by": ship.get("freight_paid_by"),
        "destination_raw": dest or None,
        "delivery_city": city,
        "delivery_state": state,
        "delivery_zip": zip_code,
        "evidence": evidence[:240] if evidence else None,
        "status": ship.get("status"),
    }
