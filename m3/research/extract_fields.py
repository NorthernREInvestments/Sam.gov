"""Deterministic field extraction from solicitation text/documents (Build 002I).

Never invents quantities, specs, or deadlines. Returns only evidence-backed fields.

Quantity semantics (002I): distinguish ORDERED_QUANTITY from packaging, capacity,
dimensions, weights, model numbers, and ambiguous parenthetical numbers.
"""

from __future__ import annotations

import re
from typing import Any

# Affirmative ordered-quantity language
ORDERED_QTY_RE = re.compile(
    r"(?i)(?:quantity|qty|estimated\s+quantity|order\s+quantity|bid\s+quantity|"
    r"ordered\s+quantity|line\s*item\s*quantity|purchase\s+quantity)"
    r"\s*(?:of|:|=|-)?\s*([\d,]+(?:\.\d+)?)\s*([a-zA-Z]{0,16})?"
)
# DLA Aviation synopsis: "10. Total Line-Item Quantity: L/I 0001 - 316 Each (Range: 79-474)"
# Must beat History "Qty: N" / prior-award "102 each" which appear earlier in the text.
DLA_TOTAL_LINE_ITEM_QTY_RE = re.compile(
    r"(?i)Total\s+Line[-\s]?Item\s+Quantity\s*:\s*"
    r"(?:.*?L/?I\s*0*1\s*[-:]\s*)?"
    r"([\d,]+(?:\.\d+)?)\s*(Each|EA\.?|units?|Lot|LT)?"
)
DLA_LI_LINE_QTY_RE = re.compile(
    r"(?i)\bL/?I\s*(\d+)\s*[-:]\s*([\d,]+(?:\.\d+)?)\s*(Each|EA\.?|units?|Lot|LT)?"
)
HISTORY_QTY_CONTEXT_RE = re.compile(
    r"(?i)\bHistory\s*:|\bAward\s+date\b|\bprior\s+award\b|\bSource:\s*[A-Za-z]"
)
REFER_TO_SOLICITATION_RE = re.compile(
    r"(?i)Total\s+Line[-\s]?Item\s+Quantity\s*:.*?Refer\s+to\s+Solicitation"
)
FURNISH_QTY_RE = re.compile(
    r"(?i)(?:furnish|provide|supply|purchase|buy|procure)\s+"
    r"(?:of\s+|approximately\s+|approx\.?\s+|up\s+to\s+)?"
    r"([\d,]+)\s+"
    r"(each|ea\.?|units?|pcs?|pieces|sets?|kits?|[a-z]{2,16})\b"
)
# Spelled cardinals used in solicitations (Build 002N: beyond twelve)
_WORD_NUM = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000,
}
_WORD_NUM_ALT = "|".join(sorted(_WORD_NUM.keys(), key=len, reverse=True))

# Government titles: "Five (5) New ..." / "One Hundred Sixty (160) ..." — TITLE + schedule text
WORD_PAREN_QTY_RE = re.compile(
    rf"(?i)\b((?:{_WORD_NUM_ALT})(?:[\s\-]+(?:{_WORD_NUM_ALT})){{0,4}})\s*\(\s*(\d{{1,5}})\s*\)"
)
# Spelled quantity without paren: "twenty-five (new) units" / "fifteen each"
SPELLED_QTY_RE = re.compile(
    rf"(?i)\b((?:{_WORD_NUM_ALT})(?:[\s\-]+(?:{_WORD_NUM_ALT})){{0,4}})\s+"
    rf"(?:\(\s*\d+\s*\)\s*)?(?:new\s+|unused\s+)?"
    rf"(each|ea\.?|units?|pcs?|pieces|sets?|kits?|vehicles?|trucks?|trailers?|"
    rf"pumps?|generators?|pagers?|lifts?|meters?|batteries|compactors?|boats?)\b"
)
# Singular product purchase: "purchase of a boom lift" / "one new trailer"
# Negative lookahead blocks "one hundred/thousand..." compound cardinals.
SINGULAR_PURCHASE_RE = re.compile(
    r"(?i)\b(?:purchase|procure|buy|furnish|provide|supply|acquire)\s+"
    r"(?:of\s+)?(?:a|an|(?:one|1)(?!\s+(?:hundred|thousand|million|\d)))\s+"
    r"(?:new\s+|unused\s+)?([a-z][a-z0-9 \-/]{2,60})"
)
# Reject service/construction titles even if a numeric appears
SERVICE_TITLE_REJECT_RE = re.compile(
    r"(?i)\b(maintenance|repairs?|rehabilitat\w*|car\s*wash|cleaning\s+services?|"
    r"system\s+improvements?|construction|install(?:ation)?|replace\s+\w+\s+coils?|"
    r"catalyst\s+fund|grants?|investment\s+fund|professional\s+services?|"
    r"consulting|design[- ]build)\b"
)
# Spreadsheet / schedule style Quantity columns
SCHEDULE_QTY_RE = re.compile(
    r"(?i)(?:(?:^|\n|;|\t|,)\s*(?:qty|quantity|order\s*qty|bid\s*qty)\s*[:\-/\t ]+\s*([\d,]+(?:\.\d+)?))"
    r"|"
    r"(?:([\d,]+(?:\.\d+)?)\s*(?:each|ea\.?|units?)\s*(?:$|\n|;|\t))"
)
# Reject legal/time boilerplate near word-paren matches in body text
WORD_PAREN_REJECT_FOLLOW = re.compile(
    r"(?i)^\s*(?:calendar\s+)?(?:days?|years?|months?|weeks?|hours?|copies|originals?|"
    r"duplicates?|pages?|business\s+days?|working\s+days?|sets?\s+of\s+documents)"
)
# Explicit "N each of <product>"
N_EACH_OF_RE = re.compile(
    r"(?i)\b([\d,]+)\s*(?:each|ea\.?|units?)\s+(?:of\s+)?([a-z][a-z0-9 \-/]{2,40})"
)
LINE_ITEM_RE = re.compile(
    r"(?i)(?:line\s*(?:item|#|no\.?)|item\s*(?:#|no\.?))\s*[:\s]*([A-Z0-9\-]+).{0,80}?"
    r"(?:qty|quantity)\s*[:\s]*([\d,]+)",
)
# Packaging / per-unit capacity — NOT total ordered quantity
PACKAGE_PER_RE = re.compile(
    r"(?i)\(\s*([\d,]+(?:\.\d+)?)\s*per\s+([a-zA-Z]{1,16})\s*\)"
    r"|"
    r"([\d,]+(?:\.\d+)?)\s*(?:units?|ea\.?|each|pcs?|pieces)?\s*per\s+"
    r"(case|box|cup|bag|drum|pallet|roll|pack|carton|gallon|kit)\b"
)
# Ambiguous parenthetical "(300 UNIT)" / "(250 CUP)" without "per"
PAREN_UNIT_RE = re.compile(
    r"(?i)\(\s*([\d,]+(?:\.\d+)?)\s*([a-zA-Z]{1,16})\s*\)"
)
# Bare "500 EA" without quantity keyword — weak; only accept with purchase context nearby
BARE_EA_RE = re.compile(
    r"(?i)(?<!per\s)([\d,]+(?:\.\d+)?)\s*"
    r"(each|ea\.?|units?|pcs?|pieces|sets?|boxes|cases|kits?)\b"
)

# Labeled part numbers. Require number/no/# after "part" so "Manufacturer Part
# Number: X" does not capture the word "Number" as the MPN.
MPN_RE = re.compile(
    r"(?i)(?:"
    r"(?:mfr\.?|manufacturer)\s*part(?:\s*(?:number|no\.?|#))?|"
    r"part\s*(?:number|no\.?|#)|"
    r"product\s*(?:number|no\.?|#)|"
    r"model\s*(?:number|no\.?|#)|"
    r"\bmpn\b|\bp\s*/\s*n\b|\bpn\b"
    r")\s*[:#=\-\s]*([A-Z0-9][A-Z0-9\-/.]{2,})"
)
# Reject label leftovers / solicitation-shaped tokens mistaken for MPNs.
_MPN_REJECT_RE = re.compile(
    r"(?i)^(number|no|model|part|mpn|pn|none|n/?a|unknown|tbd)$"
)
_SOLICITATION_SHAPED_RE = re.compile(
    r"(?i)^(?:"
    r"W\d{3}[A-Z0-9\-]{4,}|"  # W912CH27QA005 / W912CH-27-Q-A005
    r"FA\d{2,}[A-Z0-9\-]+|"  # FA486127Q0003
    r"SPE[A-Z0-9\-]+|"
    r"N[A-Z]?\d{6,}|"
    r"\d{5,}[A-Z]{2,}[\dA-Z\-]+|"  # 89503227QWA000760
    r"\d{2}[A-Z]{2,4}\d{2}[A-Z]\d{3,}|"  # 47QMCA27Q0006 (GSA-style)
    r"[A-Z]{1,3}\d{4,}[A-Z]\d{3,}"  # mixed agency solicitation forms
    r")$"
)
# Title / schedule bare commercial PNs: mixed alnum token with a digit, not a sol#.
_TITLE_MPN_RE = re.compile(
    r"(?i)\b([A-Z]{1,6}\d{1,4}[A-Z0-9\-]{0,12}\d[A-Z0-9\-]{0,12}"
    r"|\d{1,3}[A-Z]{2,6}\d{0,4}[A-Z0-9\-]{2,16}"
    r"|[A-Z]{2,}\d{2,}[A-Z0-9\-]{1,16})\b"
)
NSN_RE = re.compile(r"(?i)\bNSN\s*[:\s]*(\d{4}-\d{2}-\d{3}-\d{4})\b")
DEADLINE_RE = re.compile(
    r"(?i)(?:bid\s*(?:due|opening|deadline)|proposals?\s*due|closing\s*date|due\s*date|"
    r"response\s*due|quotes?\s*due|offers?\s*due|submission\s*deadline)"
    r"[^\n:]{0,20}[:\s]+([A-Za-z0-9,/\- ]{6,40})"
)
BUYER_RE = re.compile(
    r"(?i)(?:buyer|purchasing\s+agent|contracting\s+officer|procurement\s+officer|"
    r"issued\s+by|soliciting\s+agency|agency\s+name|department\s+name)"
    r"\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 &.,/\-]{3,80})"
)
DELIVERY_RE = re.compile(
    r"(?i)(?:deliver(?:y|ed)?\s+(?:to|location|address|site)|ship\s+to|f\.?o\.?b\.?|"
    r"place\s+of\s+performance|destination)"
    r"[^\n:]{0,30}[:\s]+([A-Za-z0-9][A-Za-z0-9 &.,/#\-]{3,120})"
)
SET_ASIDE_RE = re.compile(
    r"(?i)\b("
    r"small\s+business\s+set[\s-]aside|total\s+small\s+business|"
    r"women[\s-]owned|wosb|hubzone|sdvosb|vosb|8\(a\)|"
    r"unrestricted|full\s+and\s+open"
    r")\b"
)

# Explicit SF-18 / SF-1449 selections — never treat FAR clause menus or form titles alone.
# Both branches share the words "IS NOT A SMALL BUSINESS SET-ASIDE"; only the mark
# position decides. Do NOT match bare "is not a … set-aside" — that hits both.
# IS selected:  ``THIS RFQ x IS _ IS NOT A SMALL BUSINESS SET-ASIDE``
# NOT selected: ``THIS RFQ _ IS x IS NOT A SMALL BUSINESS SET-ASIDE``
_SF18_IS_SET_ASIDE_RE = re.compile(
    r"(?i)"
    r"(?:this\s+rfq|this\s+solicitation)\s+[xX✗☑☒✓✔]\s+is\s+(?:_+\s*)?is\s+not\s+"
    r"a\s+small\s+business\s+set[\s-]aside|"
    r"(?:this\s+rfq|this\s+solicitation).{0,80}is\s+a\s+small\s+business\s+set[\s-]aside"
)
_SF18_NOT_SET_ASIDE_RE = re.compile(
    r"(?i)"
    r"(?:this\s+rfq|this\s+solicitation)\s+_+\s+is\s+[xX✗☑☒✓✔]\s+is\s+not\s+"
    r"a\s+small\s+business\s+set[\s-]aside|"
    r"(?:this\s+rfq|this\s+solicitation).{0,40}is\s+[xX✗☑☒✓✔]\s+is\s+not\s+"
    r"a\s+small\s+business\s+set[\s-]aside|"
    r"not\s+set[\s-]aside\s+for\s+small\s+business|"
    r"this\s+acquisition\s+is\s+not\s+set[\s-]aside"
)
_ACQUISITION_UNRESTRICTED_RE = re.compile(
    r"(?i)(?:this\s+acquisition\s+is\s+unrestricted|"
    r"10\.?\s*this\s+acquisition\s+is\s+unrestricted|"
    r"10unrestrictedcheckbox\s*[:=]\s*yes|"
    r"acquisition\s+is\s+unrestricted\s+or)"
)
_CHECKED_PROGRAM_RE = re.compile(
    r"(?i)("
    r"(?:☑|☒|✓|✔|\[\s*[xX]\s*\]|\(\s*[xX]\s*\))\s*"
    r"(?:total\s+)?(?:small\s+business|women[\s-]owned|wosb|edwosb|hubzone|"
    r"sdvosb|service[\s-]disabled|veteran[\s-]owned|8\s*\(\s*a\s*\))"
    r"|"
    r"(?:set\s+aside|set-aside)\s*[:=]\s*"
    r"(?:total\s+)?(?:small\s+business|women[\s-]owned|wosb|edwosb|hubzone|"
    r"sdvosb|8\s*\(\s*a\s*\))"
    r"|"
    r"10(?:smallbusiness|wosb|edwosb|hubzone|sdvosb|8a)checkbox\s*[:=]\s*yes"
    r")"
)
_FORM_TITLE_WOSB_RE = re.compile(
    r"(?i)women[\s-]owned\s+small\s+business\s*\(wosb\)\s*"
    r"solicitation/contract/order\s+for\s+commercial"
)
_UNRESTRICTED_CHECKBOX_YES_RE = re.compile(
    r"(?i)10unrestrictedcheckbox\s*[:=]\s*yes"
)
# Off marks corroborate unrestricted *only* with an unrestricted Yes / SF-18 IS NOT.
# Never treat a lone Off (e.g. WOSB Off on a total SB set-aside) as no set-aside.
_OFF_PROGRAM_CHECKBOX_RE = re.compile(
    r"(?i)10(?:smallbusiness|wosb|edwosb|hubzone|sdvosb|8a)checkbox\s*[:=]\s*off"
)


def extract_set_aside_decision(text: Any) -> dict[str, Any]:
    """Resolve set-aside from *selected* form marks — not FAR menus or form titles.

    SF-18 often reads ``THIS RFQ _ IS x IS NOT A SMALL BUSINESS SET-ASIDE``.
    SF-1449 often prints ``WOMEN-OWNED SMALL BUSINESS (WOSB) SOLICITATION…`` as the
    form title while block 10 is ``UNRESTRICTED``. Keyword-first matching treated
    those labels as the award set-aside.
    """
    blob = str(text or "")
    if not blob.strip():
        return {"status": "unknown", "set_aside": None, "evidence": None, "source": None}

    # SF-18 IS mark must win before the NOT mark (shared "IS NOT … SET-ASIDE" text).
    if _SF18_IS_SET_ASIDE_RE.search(blob):
        m = _SF18_IS_SET_ASIDE_RE.search(blob)
        return {
            "status": "small_business",
            "set_aside": "SMALL BUSINESS SET-ASIDE",
            "evidence": (m.group(0) if m else "")[:180],
            "source": "sf18_is_set_aside",
        }
    if _SF18_NOT_SET_ASIDE_RE.search(blob):
        m = _SF18_NOT_SET_ASIDE_RE.search(blob)
        return {
            "status": "unrestricted",
            "set_aside": "unrestricted",
            "evidence": (m.group(0) if m else "")[:180],
            "source": "sf18_or_checkbox_not_set_aside",
        }
    if _UNRESTRICTED_CHECKBOX_YES_RE.search(blob):
        m = _UNRESTRICTED_CHECKBOX_YES_RE.search(blob)
        return {
            "status": "unrestricted",
            "set_aside": "unrestricted",
            "evidence": (m.group(0) if m else "")[:180],
            "source": "sf1449_acquisition_unrestricted",
        }
    if _ACQUISITION_UNRESTRICTED_RE.search(blob) and not _CHECKED_PROGRAM_RE.search(blob):
        m = _ACQUISITION_UNRESTRICTED_RE.search(blob)
        return {
            "status": "unrestricted",
            "set_aside": "unrestricted",
            "evidence": (m.group(0) if m else "")[:180],
            "source": "sf1449_acquisition_unrestricted",
        }
    checked = _CHECKED_PROGRAM_RE.search(blob)
    if checked:
        label = checked.group(0)
        # Map AcroForm Yes marks to a stable program label.
        if re.search(r"(?i)10wosbcheckbox", label):
            label = "WOSB SET-ASIDE"
        elif re.search(r"(?i)10smallbusinesscheckbox", label):
            label = "SMALL BUSINESS SET-ASIDE"
        elif re.search(r"(?i)10edwosbcheckbox", label):
            label = "EDWOSB SET-ASIDE"
        elif re.search(r"(?i)10hubzonecheckbox", label):
            label = "HUBZONE SET-ASIDE"
        elif re.search(r"(?i)10sdvosbcheckbox", label):
            label = "SDVOSB SET-ASIDE"
        elif re.search(r"(?i)108acheckbox", label):
            label = "8(a) SET-ASIDE"
        return {
            "status": "program",
            "set_aside": label.strip()[:80],
            "evidence": checked.group(0)[:180],
            "source": "checked_program_mark",
        }
    # Off-only program boxes without an unrestricted Yes → still unknown; do not
    # invent unrestricted from absence of a check.
    if _OFF_PROGRAM_CHECKBOX_RE.search(blob) and not _CHECKED_PROGRAM_RE.search(blob):
        return {
            "status": "unknown",
            "set_aside": None,
            "evidence": "program_checkboxes_off_without_unrestricted_yes",
            "source": "insufficient_selection_evidence",
        }
    # Strip form title / offeror-representation menus before any keyword fallback.
    scrubbed = _FORM_TITLE_WOSB_RE.sub(" ", blob)
    scrubbed = re.sub(
        r"(?i)52\.219-[0-9]+.{0,400}?(?:small\s+business|women[\s-]owned|hubzone|sdvosb|8\s*\(\s*a\s*\))",
        " ",
        scrubbed,
    )
    # Offeror representation blocks are not the government's set-aside selection.
    scrubbed = re.sub(
        r"(?i)(?:representation|certif(?:y|ication)).{0,80}"
        r"(?:small\s+business|women[\s-]owned|hubzone|sdvosb|veteran).{0,200}",
        " ",
        scrubbed,
    )
    m = SET_ASIDE_RE.search(scrubbed)
    if m:
        hit = m.group(1).strip()
        # Bare "women-owned" after scrub usually still means form chrome — require
        # nearby "set-aside" / "set aside for" language.
        if re.search(r"(?i)women|wosb", hit) and not re.search(
            r"(?i)set[\s-]aside\s+for|total\s+small\s+business|wosb\s+set",
            scrubbed[max(0, m.start() - 80) : m.end() + 80],
        ):
            return {
                "status": "unknown",
                "set_aside": None,
                "evidence": f"ignored_form_label:{hit}"[:180],
                "source": "insufficient_selection_evidence",
            }
        return {
            "status": "program" if "unrestricted" not in hit.lower() and "full and open" not in hit.lower() else "unrestricted",
            "set_aside": hit[:80],
            "evidence": m.group(0)[:180],
            "source": "keyword_with_context",
        }
    return {"status": "unknown", "set_aside": None, "evidence": None, "source": "not_found"}
SOLICITATION_NO_RE = re.compile(
    r"(?i)(?:solicitation|IFB|RFP|RFQ|ITB|bid)\s*(?:no\.?|number|#)\s*[:\s]*([A-Z0-9][A-Z0-9\-_/]{3,})"
)
SUBMISSION_RE = re.compile(
    r"(?i)((?:submit|submission|bids?\s+must\s+be\s+(?:submitted|received)|"
    r"electronic\s+submission|submit\s+via|upload\s+(?:bids?|proposals?)|"
    r"sealed\s+bid|email\s+bids?\s+to)[^\n]{0,160})"
)
PRODUCT_DESC_RE = re.compile(
    r"(?i)(?:item\s+description|product\s+description|commodit(?:y|ies)|"
    r"scope\s+of\s+(?:supply|purchase)|furnish(?:ing)?\s+(?:the\s+)?following|"
    r"purchase\s+of|procurement\s+of)"
    r"[^\n:]{0,40}[:\s]+([^\n]{10,240})"
)
FIXED_QTY_MARKERS = re.compile(
    r"(?i)\b(firm\s+quantity|fixed\s+quantity|definite\s+quantity|one[\s-]time\s+purchase)\b"
)
ESTIMATED_QTY_MARKERS = re.compile(
    r"(?i)\b("
    r"estimated\s+quantit(?:y|ies)|quantity\s+estimated|"
    r"approximately\s+[\d,]+|approx\.?\s+[\d,]+|"
    r"up\s+to\s+[\d,]+|not\s+to\s+exceed\s+[\d,]+|"
    r"estimated\s+(?:annual|total)?\s*usage"
    r")\b"
)
IDIQ_MARKERS = re.compile(
    r"(?i)\b(indefinite\s+quantity|idiq|requirements\s+contract|blanket\s+purchase\s+agreement|"
    r"purchase\s+as[\s-]needed|ordered\s+as[\s-]needed|quantit(?:y|ies)\s+as[\s-]needed)\b"
)

# Spec/weight/dimension/time/electrical units are NOT purchase quantities
REJECT_QTY_UNITS = {
    "lb",
    "lbs",
    "pound",
    "pounds",
    "gvwr",
    "kg",
    "kilogram",
    "kilograms",
    "mhz",
    "ghz",
    "vac",
    "vdc",
    "volt",
    "volts",
    "kv",
    "kilovolt",
    "kilovolts",
    "amp",
    "amps",
    "psi",
    "psig",
    "btu",
    "hp",
    "kw",
    "inch",
    "inches",
    "ft",
    "foot",
    "feet",
    "mm",
    "cm",
    "meter",
    "meters",
    "year",
    "years",
    "yr",
    "yrs",
    "month",
    "months",
    "day",
    "days",
    "hour",
    "hours",
    "hr",
    "hrs",
    "watt",
    "watts",
    "va",
    "kva",
}

# Numbers that are electrical ratings / service windows, not counts
NON_QUANTITY_CONTEXT_RE = re.compile(
    r"(?i)("
    r"\d+\s*k\s*v\b|\d+\s*kv\b|\d+\s*kilovolt|"
    r"\d+\s*hours?\s*(?:per\s*day|/|/?\s*7|technical\s+support|telephone)|"
    r"\d+\s*hour\s*(?:technical\s+)?support|"
    r"24\s*/\s*7|24x7|"
    r"\$\s*[\d,]+|\d+\s*(?:million|billion)\b|"
    r"option\s*(?:year|period|term)s?|renewal\s+options?"
    r")"
)
# SF-1449 / standard federal form column headers: "21. QUANTITY 22. UNIT 23. UNIT PRICE"
# The form field number 22 must never become the ordered quantity.
SF1449_FORM_QTY_HEADER_RE = re.compile(
    r"(?i)(?:"
    r"\b2[01]\.\s*QUANTITY\s*22\b|"
    r"\bQUANTITY\s*22\s*\.?\s*UNIT(?:\s*PRICE|\s*23\.|\b)|"
    r"SCHEDULE\s+OF\s+SUPPLIES.{0,60}?\bQUANTITY\s*22\b|"
    r"\bITEM\s+NO\.?\b.{0,80}?\bQUANTITY\s*22\b"
    r")"
)
PACKAGE_UNITS = {
    "case",
    "cases",
    "box",
    "boxes",
    "cup",
    "cups",
    "bag",
    "bags",
    "drum",
    "drums",
    "pallet",
    "pallets",
    "pack",
    "packs",
    "carton",
    "cartons",
    "roll",
    "rolls",
}
PURCHASE_LIKE_UNITS = {
    "unit",
    "units",
    "each",
    "ea",
    "pc",
    "pcs",
    "piece",
    "pieces",
    "set",
    "sets",
    "kit",
    "kits",
    "lot",
    "gallon",
    "gallons",
    "ton",
    "tons",
}

# Semantics that may count as defined purchase quantity for Stage C
ORDERED_SEMANTICS = {
    "ORDERED_QUANTITY",
    "LINE_ITEM_QUANTITY",
    "ESTIMATED_QUANTITY",
    "MINIMUM_GUARANTEED_QUANTITY",
    "MAXIMUM_AUTHORIZED_QUANTITY",
}


def _num(s: str) -> float | None:
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def _unit_norm(unit: str | None) -> str:
    return ((unit or "").strip().lower().rstrip("."))


def _parse_spelled_number(words: str) -> float | None:
    """Parse 'twenty-five' / 'one hundred sixty' into a number. No invention beyond map."""
    parts = re.split(r"[\s\-]+", (words or "").strip().lower())
    if not parts or parts == [""]:
        return None
    if any(p not in _WORD_NUM for p in parts):
        return None
    total = 0
    current = 0
    for p in parts:
        val = _WORD_NUM[p]
        if val == 100:
            current = (current or 1) * 100
        elif val == 1000:
            total += (current or 1) * 1000
            current = 0
        else:
            current += val
    total += current
    return float(total) if total > 0 else None


def extract_quantity_fields(text: str, *, title: str = "") -> dict[str, Any]:
    """Extract quantity with semantic class. Empty / non-ordered = not a Stage-C fit basis."""
    blob = f"{title}\n{text or ''}"
    evidence: list[str] = []
    qty_kind = "unknown"
    # Prefer title + first 4k for contract-type markers so vendor-form boilerplate
    # ("as needed" help text) does not override affirmative line quantities.
    marker_blob = f"{title}\n{(text or '')[:4000]}"
    if IDIQ_MARKERS.search(marker_blob) and not ORDERED_QTY_RE.search(blob):
        qty_kind = "indefinite"
        evidence.append("idiq_or_as_needed_language")
    elif ESTIMATED_QTY_MARKERS.search(marker_blob):
        qty_kind = "estimated"
        evidence.append("estimated_quantity_language")
    elif FIXED_QTY_MARKERS.search(marker_blob):
        qty_kind = "fixed"
        evidence.append("fixed_quantity_language")

    candidates: list[dict[str, Any]] = []

    def _add(
        val: float,
        unit: str | None,
        snippet: str,
        semantic: str,
        *,
        ordered: bool,
        priority: int = 0,
    ) -> None:
        unit_l = _unit_norm(unit)
        if val is None or val <= 0 or val > 10_000_000:
            return
        if 1900 <= val <= 2100 and not unit_l:
            return
        if unit_l in REJECT_QTY_UNITS:
            return
        # Money / fund language is never an ordered product quantity
        if re.search(r"(?i)\b(million|billion|\$|usd|fund|grant)\b", snippet or ""):
            return
        if re.search(r"(?i)\bgvwr\b", snippet):
            return
        # Voltage / 24-hour support / option years are not product counts
        if NON_QUANTITY_CONTEXT_RE.search(snippet or ""):
            return
        if re.search(r"(?i)\b\d+\s*k\s*v\b|\b\d+kv\b", snippet or ""):
            return
        # SF-1449 column header "QUANTITY 22. UNIT" is a form label, not a buy qty.
        if SF1449_FORM_QTY_HEADER_RE.search(snippet or ""):
            return
        if title and SERVICE_TITLE_REJECT_RE.search(title) and ordered:
            return
        # Prior-award History lines are not the current solicitation quantity.
        if ordered and HISTORY_QTY_CONTEXT_RE.search(snippet or ""):
            ordered = False
            semantic = "HISTORICAL_AWARD_QUANTITY"
        candidates.append(
            {
                "value": val,
                "unit": (unit or "")[:32] or None,
                "snippet": snippet[:120],
                "semantic": semantic,
                "counts_as_ordered": ordered,
                "priority": int(priority),
            }
        )

    # 0) DLA/CG synopsis "Total Line-Item Quantity" beats History / bare each counts.
    if REFER_TO_SOLICITATION_RE.search(blob):
        evidence.append("total_line_item_quantity_refers_to_solicitation")
    else:
        for m in DLA_TOTAL_LINE_ITEM_QTY_RE.finditer(blob):
            val = _num(m.group(1))
            unit = m.group(2)
            if val is None:
                continue
            # Range mins in parentheses are not the buy qty when Total Line-Item exists.
            snip = m.group(0)[:160]
            if re.search(r"(?i)\bRange\s*:", snip) and "Total Line" not in snip[:40]:
                continue
            _add(val, unit or "EA", snip, "ORDERED_QUANTITY", ordered=True, priority=100)
            evidence.append("dla_total_line_item_quantity")
            break
        # Additional L/I lines after the Total Line-Item header (multi-line DLA).
        for m in DLA_LI_LINE_QTY_RE.finditer(blob):
            line_no = m.group(1)
            val = _num(m.group(2))
            unit = m.group(3)
            if val is None:
                continue
            # Skip lot/data lines for scalar primary unless they're the only signal.
            if (unit or "").upper() in {"LT", "LOT"} and line_no.lstrip("0") != "1":
                continue
            pri = 90 if line_no.lstrip("0") in {"", "1"} else 40
            _add(
                val,
                unit or "EA",
                m.group(0)[:120],
                "LINE_ITEM_QUANTITY",
                ordered=True,
                priority=pri,
            )

    # 1) Packaging / per-unit — record but never treat as ordered total
    for m in PACKAGE_PER_RE.finditer(blob):
        raw = m.group(1) or m.group(3)
        unit = m.group(2) or m.group(4)
        val = _num(raw or "")
        if val is None:
            continue
        _add(val, unit, m.group(0), "PACKAGE_QUANTITY", ordered=False)

    # 2) Affirmative "Quantity: N"
    for m in ORDERED_QTY_RE.finditer(blob):
        val = _num(m.group(1))
        unit = m.group(2)
        if val is None:
            continue
        # Expand snippet so SF-1449 / History rejection can see surrounding labels.
        snip = blob[max(0, m.start() - 80) : min(len(blob), m.end() + 24)]
        if SF1449_FORM_QTY_HEADER_RE.search(snip):
            continue
        after = blob[m.end() : m.end() + 16]
        if re.match(r"(?i)^\s*\.?\s*UNIT\b", after):
            continue
        sem = "ESTIMATED_QUANTITY" if qty_kind == "estimated" else "ORDERED_QUANTITY"
        _add(val, unit, snip, sem, ordered=True)

    # 3) "furnish/purchase N units" / "purchase of N ..."
    for m in FURNISH_QTY_RE.finditer(blob):
        val = _num(m.group(1))
        unit = m.group(2)
        if val is None:
            continue
        # Reject model years: "Purchase of 2027 Ford ..."
        unit_l = (unit or "").lower()
        if val >= 2000 and val <= 2100 and unit_l in {
            "ford", "chevy", "chevrolet", "gmc", "dodge", "ram", "toyota", "honda",
            "vehicle", "vehicles", "truck", "trucks", "pursuit",
        }:
            continue
        _add(val, unit, m.group(0), "ORDERED_QUANTITY", ordered=True)

    # 3b) "Five (5) / Twenty-Five (25) New ..." — prefer TITLE; also allow bid-schedule excerpts
    # Body legal boilerplate ("one (1) original") rejected via follow-token rules.
    # Schedule qty often sits on page 1 of SF-18 / NAVSUP RFQs well within 12k,
    # but keep headroom past mashed form headers.
    title_and_schedule = f"{title or ''}\n{(text or '')[:12000]}"
    _PRODUCT_CTX = re.compile(
        r"(?i)\b(new|unused|purchase|purchasing|furnish|furnishing|supply|supplied|"
        r"equipment|vehicle|pump|generator|trailer|pager|lift|unit|each|ea\.?|qty|quantity|"
        r"line\s*item|deliver|delivery\s+of|ship\s*to|clin|nsn|nii?n|"
        r"0001[a-z]{0,2}|supplies?/services?|requisition|tailpiece|parts?\s*kit)\b"
    )
    # CLIN / delivery schedule: "0001AA … 35 EA SHIP TO" / "0001AA … 3 KT SHIP TO"
    _CLIN_SCHEDULE_EA = re.compile(
        r"(?i)\b(000\d[A-Z]{0,2})\b(?:[^\n]{0,80}?)\b(\d{1,7})\s*"
        r"(EA|EACH|KT|KITS?|LO|LT|SE|SETS?|BX|BOX(?:ES)?|CN|CO)\b"
    )
    for m in WORD_PAREN_QTY_RE.finditer(title_and_schedule):
        spelled = m.group(1)
        val = _num(m.group(2))
        spelled_val = _parse_spelled_number(spelled)
        if val is None:
            continue
        # Prefer paren digits; if spelled disagrees wildly, skip (corruption/OCR)
        if spelled_val is not None and abs(spelled_val - val) > 0 and spelled_val != val:
            # Allow twenty-five (25) style where spelled sums to digits
            if int(spelled_val) != int(val):
                continue
        after = title_and_schedule[m.end() : m.end() + 48]
        before = title_and_schedule[max(0, m.start() - 80) : m.start()]
        if WORD_PAREN_REJECT_FOLLOW.match(after):
            continue
        if val >= 2000 and val <= 2100 and re.search(
            r"(?i)\b(ford|chevy|chevrolet|gmc|dodge|ram|toyota|honda|vehicle|truck|pursuit)\b",
            after or title or "",
        ):
            continue
        # Only count as ordered when in title or near product/schedule language
        # (inspect BEFORE and AFTER — "purchase of twelve (12)" puts cues before digits)
        in_title = bool(title) and m.group(0).lower() in (title or "").lower()
        near_product = bool(_PRODUCT_CTX.search(before) or _PRODUCT_CTX.search(after or m.group(0)))
        if in_title or near_product:
            _add(val, "EA", m.group(0), "ORDERED_QUANTITY", ordered=True)

    # 3b2) "N each of <product>" / bare "500 EA" with purchase context
    for m in N_EACH_OF_RE.finditer(title_and_schedule):
        val = _num(m.group(1))
        if val is None:
            continue
        if 1900 <= val <= 2100:
            continue
        snip = title_and_schedule[max(0, m.start() - 80) : m.end() + 24]
        _add(val, "EA", snip, "ORDERED_QUANTITY", ordered=True, priority=40)
    # CLIN / ship-to schedule rows beat FAR boilerplate word-paren noise.
    for m in _CLIN_SCHEDULE_EA.finditer(title_and_schedule):
        val = _num(m.group(2))
        if val is None or 1900 <= val <= 2100:
            continue
        snip = title_and_schedule[max(0, m.start() - 20) : m.end() + 24]
        after_unit = title_and_schedule[m.end() : m.end() + 40]
        unit = (m.group(3) or "EA").upper()
        if unit in {"KITS", "KIT"}:
            unit = "KT"
        if unit in {"SETS", "SET"}:
            unit = "SE"
        if unit in {"BOXES", "BOX"}:
            unit = "BX"
        # "1 LO NSP EXHIBIT A" is data/exhibit, not the buy quantity.
        if unit in {"LO", "LT"} and re.search(
            r"(?i)\b(NSP|EXHIBIT|SEE\s+DD\s+FORM)\b", after_unit or snip
        ):
            continue
        _add(
            val,
            unit,
            snip[:160],
            "LINE_ITEM_QUANTITY",
            ordered=True,
            priority=90,
        )
    for m in BARE_EA_RE.finditer(title_and_schedule):
        val = _num(m.group(1))
        unit = m.group(2)
        if val is None:
            continue
        if 1900 <= val <= 2100:
            continue
        # Skip values that are only packaging parentheticals: "(300 UNIT)"
        before = title_and_schedule[max(0, m.start() - 2) : m.start()]
        after = title_and_schedule[m.end() : m.end() + 2]
        if "(" in before and ")" in after:
            continue
        ctx = title_and_schedule[max(0, m.start() - 80) : m.end() + 40]
        if not _PRODUCT_CTX.search(ctx) and not (
            title and m.group(0).lower() in (title or "").lower()
        ):
            continue
        # Title-only bare N UNIT without purchase/qty language stays ambiguous
        if title and m.group(0).lower() in (title or "").lower():
            if not re.search(
                r"(?i)\b(purchase|furnish|supply|qty|quantity|order)\b", title or ""
            ):
                _add(val, unit, ctx[:120], "UNKNOWN_NUMERIC_VALUE", ordered=False)
                continue
        _add(val, unit, ctx[:120], "ORDERED_QUANTITY", ordered=True, priority=50)

    # 3c) Spelled quantities without reliable paren: "fifteen units"
    for m in SPELLED_QTY_RE.finditer(title_and_schedule):
        val = _parse_spelled_number(m.group(1))
        if val is None:
            continue
        _add(val, m.group(2), m.group(0), "ORDERED_QUANTITY", ordered=True)

    # 3d) Singular purchase of one tangible item (title only; never service titles)
    if title and not SERVICE_TITLE_REJECT_RE.search(title):
        for m in SINGULAR_PURCHASE_RE.finditer(title or ""):
            noun = (m.group(1) or "").strip()
            if re.search(
                r"(?i)\b(service|services|maintenance|repair|install|construction|"
                r"license|software|hundred|thousand|million)\b",
                noun,
            ):
                continue
            _add(1.0, "EA", m.group(0), "ORDERED_QUANTITY", ordered=True)

    # 4) Line-item qty columns
    line_items: list[dict[str, Any]] = []
    for m in LINE_ITEM_RE.finditer(blob):
        val = _num(m.group(2))
        if val is None:
            continue
        snip = m.group(0)[:160]
        if SF1449_FORM_QTY_HEADER_RE.search(snip) or SF1449_FORM_QTY_HEADER_RE.search(
            blob[max(0, m.start() - 20) : min(len(blob), m.end() + 20)]
        ):
            continue
        line_items.append(
            {
                "line_ref": m.group(1),
                "quantity": val,
                "snippet": snip,
                "semantic": "LINE_ITEM_QUANTITY",
            }
        )
        _add(val, None, snip, "LINE_ITEM_QUANTITY", ordered=True)
        if len(line_items) >= 20:
            break

    # 4b) Schedule / spreadsheet-style quantity cells
    for m in SCHEDULE_QTY_RE.finditer(blob):
        raw = m.group(1) or m.group(2)
        val = _num(raw or "")
        if val is None:
            continue
        if 1900 <= val <= 2100:
            continue
        snip = blob[max(0, m.start() - 40) : min(len(blob), m.end() + 24)]
        if SF1449_FORM_QTY_HEADER_RE.search(snip):
            continue
        after = blob[m.end() : m.end() + 16]
        if re.match(r"(?i)^\s*\.?\s*UNIT\b", after):
            continue
        _add(val, "EA", snip, "LINE_ITEM_QUANTITY", ordered=True)

    # 5) Ambiguous parenthetical "(300 UNIT)" — NOT ordered without more evidence
    # Exception: title-only "(N units)" on a product purchase title is ordered.
    for m in PAREN_UNIT_RE.finditer(blob):
        # Skip if already classified as PACKAGE via "per"
        if re.search(r"(?i)\bper\b", m.group(0)):
            continue
        val = _num(m.group(1))
        unit = m.group(2)
        unit_l = _unit_norm(unit)
        if val is None:
            continue
        in_title = bool(title) and m.group(0).lower() in (title or "").lower()
        title_product = in_title and not SERVICE_TITLE_REJECT_RE.search(title or "")
        # Bare "(N UNIT)" is packaging/capacity-ambiguous unless affirmative order language
        # also appears (e.g. "Purchase of 300 units" / "Three Hundred (300) Units").
        affirmative = bool(
            re.search(
                r"(?i)\b(purchase\s+of|furnish(?:ing)?|buy\b|ordered?\b|"
                r"qty\.?\s*:|quantity\s*:)\b",
                title or blob,
            )
            or WORD_PAREN_QTY_RE.search(title or "")
        )
        if unit_l in PACKAGE_UNITS and not (title_product and affirmative):
            _add(val, unit, m.group(0), "PACKAGE_QUANTITY", ordered=False)
        elif title_product and affirmative and unit_l in PURCHASE_LIKE_UNITS | {"units", "unit"}:
            _add(val, unit, m.group(0), "ORDERED_QUANTITY", ordered=True)
        elif unit_l in PURCHASE_LIKE_UNITS | {"units", "unit"}:
            _add(val, unit, m.group(0), "UNKNOWN_NUMERIC_VALUE", ordered=False)
        else:
            _add(val, unit, m.group(0), "UNKNOWN_NUMERIC_VALUE", ordered=False)

    # Multi-line product schedules: "two (2) Reach Trucks, one (1) Sit-Down..., four (4) chargers"
    # Do not collapse distinct product lines into a single scalar quantity.
    # Do not duplicate the same requirement when title is echoed in body text.
    multi_line_raw: list[dict[str, Any]] = []
    for m in WORD_PAREN_QTY_RE.finditer(blob):
        words, digits = m.group(1), m.group(2)
        parsed = _parse_spelled_number(words)
        val = _num(digits)
        if parsed is None or val is None or abs(parsed - val) > 0.01:
            continue
        after = blob[m.end() : m.end() + 80]
        if WORD_PAREN_REJECT_FOLLOW.match(after):
            continue
        if NON_QUANTITY_CONTEXT_RE.search(m.group(0) + after):
            continue
        # Capture following product noun phrase (allow "with <accessory>" package)
        noun_m = re.match(
            r"(?i)\s*(?:new\s+|unused\s+)?"
            r"([A-Za-z][A-Za-z0-9 \-/,&]{2,80}?)(?=,|\band\b(?!\s+transport)|\.|$|for\s+(?:the\s+)?(?:Saratoga|region|Lottery))",
            after,
        )
        product = (noun_m.group(1).strip() if noun_m else after.strip()[:60])
        product = re.sub(r"(?i)\s+for\s+(?:the\s+)?\w+.*$", "", product).strip()
        if re.search(
            r"(?i)\b("
            r"service|services|maintenance|repair|hour|hours|day|days|option|"
            r"contracts?|awards?|vendors?|consultants?|bidders?|proposals?|"
            r"will\s+be\s+awarded|to\s+be\s+awarded|"
            # FAR / packaging boilerplate mistaken for product line items
            r"shelf-?life|dod\s+shelf|ends?\s+as\s+follows|combined\s+form|"
            r"action\s+codes?|storage\s+activit|is\s+the\s+dod|^sides$|"
            r"-+"
            r")\b",
            product or "",
        ):
            continue
        multi_line_raw.append(
            {
                "quantity": str(int(val)) if val == int(val) else str(val),
                "unit": "EA",
                "product_description": product,
                "snippet": (m.group(0) + " " + product)[:160],
                "semantic": "LINE_ITEM_QUANTITY",
                "counts_as_ordered": True,
                "span_start": m.start(),
                "span_end": m.end() + len(product),
                "source_offset": m.start(),
            }
        )
        if len(multi_line_raw) >= 20:
            break

    # Companion bare "(N) product" after word-paren lists: "and (4) compatible ... Chargers"
    if multi_line_raw:
        for m in re.finditer(
            r"(?i)(?:and|,)\s*\(\s*(\d{1,5})\s*\)\s+"
            r"((?:compatible\s+|new\s+|unused\s+)?[A-Za-z][A-Za-z0-9 \-/]{2,60}?)(?=,|\.|$|for\s+each|to\s+be)",
            blob,
        ):
            val = _num(m.group(1))
            product = (m.group(2) or "").strip()
            if val is None or not product:
                continue
            if re.search(
                r"(?i)\b("
                r"hour|hours|day|days|option|service|services|"
                r"contracts?|awards?|vendors?|consultants?|bidders?"
                r")\b",
                product,
            ):
                continue
            multi_line_raw.append(
                {
                    "quantity": str(int(val)) if val == int(val) else str(val),
                    "unit": "EA",
                    "product_description": product,
                    "snippet": m.group(0)[:160],
                    "semantic": "LINE_ITEM_QUANTITY",
                    "counts_as_ordered": True,
                    "span_start": m.start(),
                    "span_end": m.end(),
                    "source_offset": m.start(),
                }
            )

    def _norm_item_identity(li: dict[str, Any]) -> tuple[str, str]:
        prod = re.sub(r"\s+", " ", str(li.get("product_description") or "").lower()).strip()
        prod = re.sub(r"[^a-z0-9 ]+", "", prod)[:80]
        return (str(li.get("quantity") or ""), prod)

    def _dedupe_extracted_lines(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop title/body echoes of the same requirement; keep distinct products.

        Identical (qty, normalized description) without distinct line_ref = same
        procurement requirement repeated in the text (e.g. title echoed in body).
        Genuinely separate schedule rows should differ by description, quantity,
        or an explicit line_ref.
        """
        out: list[dict[str, Any]] = []
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        for li in items:
            ident = _norm_item_identity(li)
            if not ident[1]:
                continue
            prev = seen.get(ident)
            if prev is None:
                seen[ident] = li
                out.append(li)
                continue
            # Same identity: keep earliest span (usually title), skip echo
            if li.get("line_ref") and li.get("line_ref") != prev.get("line_ref"):
                # Distinct schedule line numbers — retain both
                out.append(li)
                continue
            # Overlapping/echo duplicate — skip
            continue
        return out

    distinct_lines = _dedupe_extracted_lines(multi_line_raw)

    # Prefer ordered candidates (DLA Total Line-Item / L/I 0001 before History)
    ordered = [c for c in candidates if c.get("counts_as_ordered")]
    ordered.sort(key=lambda c: (-int(c.get("priority") or 0),))
    primary = ordered[0] if ordered else None
    semantic = primary["semantic"] if primary else (
        candidates[0]["semantic"] if candidates else None
    )

    if primary and qty_kind == "unknown":
        if primary["semantic"] == "ESTIMATED_QUANTITY":
            qty_kind = "estimated"
        else:
            qty_kind = "fixed"
        evidence.append("affirmative_ordered_quantity_language")
    elif primary and primary["semantic"] in {"ORDERED_QUANTITY", "LINE_ITEM_QUANTITY"}:
        # Firm ordered extraction wins over distant estimated boilerplate
        qty_kind = "fixed"
        evidence.append("firm_ordered_overrides_estimated_boilerplate")
    elif candidates and not primary:
        evidence.append(f"non_ordered_numeric:{candidates[0]['semantic']}")

    # One unique equipment package (e.g. boom lift with trailer) → single ordered qty
    if len(distinct_lines) == 1:
        only = distinct_lines[0]
        evidence.append("single_requirement_after_dedupe")
        evidence.append(f"source_offset:{only.get('source_offset')}")
        return {
            "quantity": only["quantity"],
            "quantity_unit": only.get("unit") or "EA",
            "quantity_kind": "fixed",
            "quantity_semantic": "ORDERED_QUANTITY",
            "quantity_status": "VERIFIED",
            "quantity_evidence": evidence + [only.get("snippet")],
            "quantity_candidates": candidates[:8],
            "line_items": [
                {
                    "line_ref": only.get("line_ref"),
                    "quantity": only["quantity"],
                    "product_description": only.get("product_description"),
                    "snippet": only.get("snippet"),
                    "semantic": "ORDERED_QUANTITY",
                    "span_start": only.get("span_start"),
                    "span_end": only.get("span_end"),
                    "source_offset": only.get("source_offset"),
                }
            ],
            "quantity_extracted": True,
            "quantity_is_ordered": True,
            "quantity_line_count": 1,
            "verified_line_items": [only],
        }

    # Distinct product lines → do not report a single misleading scalar.
    # But if a high-priority CLIN/schedule ordered qty exists, prefer that over
    # word-paren "multi-line" noise from FAR boilerplate.
    if len(distinct_lines) >= 2:
        strong_ordered = [
            c
            for c in ordered
            if int(c.get("priority") or 0) >= 80
            or (
                c.get("semantic") in {"LINE_ITEM_QUANTITY", "ORDERED_QUANTITY"}
                and re.search(
                    r"(?i)\b(000\d|clin|ship\s*to|nsn)\b",
                    str(c.get("snippet") or ""),
                )
            )
        ]
        if strong_ordered:
            primary = strong_ordered[0]
            qty_kind = "fixed"
            semantic = primary.get("semantic") or "LINE_ITEM_QUANTITY"
            evidence.append("clin_schedule_overrides_word_paren_multiline")
            # Fall through to scalar result using primary
        else:
            evidence.append(f"multi_line_products:{len(distinct_lines)}")
            for li in distinct_lines:
                if not any(
                    _norm_item_identity(x) == _norm_item_identity(li) for x in line_items
                ):
                    line_items.append(
                        {
                            "line_ref": li.get("line_ref"),
                            "quantity": li["quantity"],
                            "product_description": li["product_description"],
                            "snippet": li["snippet"],
                            "semantic": "LINE_ITEM_QUANTITY",
                            "span_start": li.get("span_start"),
                            "span_end": li.get("span_end"),
                            "source_offset": li.get("source_offset"),
                        }
                    )
            result = {
                "quantity": None,
                "quantity_unit": None,
                "quantity_kind": "fixed",
                "quantity_semantic": "MULTI_LINE_ITEM",
                "quantity_status": "MULTI_LINE_ITEM",
                "quantity_evidence": evidence + [li["snippet"] for li in distinct_lines[:6]],
                "quantity_candidates": candidates[:8],
                "line_items": line_items[:20],
                "quantity_extracted": True,
                "quantity_is_ordered": True,
                "quantity_line_count": len(distinct_lines),
                "verified_line_items": distinct_lines,
            }
            return result

    result: dict[str, Any] = {
        "quantity": (
            str(int(primary["value"]))
            if primary and primary["value"] == int(primary["value"])
            else (str(primary["value"]) if primary else None)
        ),
        "quantity_unit": primary.get("unit") if primary else None,
        "quantity_kind": qty_kind if primary or qty_kind != "unknown" else "unknown",
        "quantity_semantic": semantic,
        "quantity_status": (
            "VERIFIED"
            if primary
            else ("AMBIGUOUS" if candidates else "NOT_FOUND_IN_RETAINED_EVIDENCE")
        ),
        "quantity_evidence": evidence + ([primary["snippet"]] if primary else []),
        "quantity_candidates": candidates[:8],
        "line_items": line_items[:20],
        "quantity_extracted": bool(primary),
        "quantity_is_ordered": bool(primary),
    }
    # Surface first non-ordered candidate for investigation (never as quantity field)
    if not primary and candidates:
        result["ambiguous_quantity_candidates"] = candidates[:5]
        result["quantity_evidence"] = evidence + [candidates[0]["snippet"]]
        result["quantity_status"] = "AMBIGUOUS"
    if not primary and not candidates:
        result["quantity_status"] = "NOT_FOUND_IN_RETAINED_EVIDENCE"
    return result


def _clean_mpn_candidate(raw: str | None) -> str | None:
    tok = re.sub(r"^[^A-Z0-9]+|[^A-Z0-9]+$", "", str(raw or "").strip(), flags=re.I)
    if len(tok) < 3 or len(tok) > 40:
        return None
    if not re.search(r"\d", tok):
        return None
    if _MPN_REJECT_RE.search(tok):
        return None
    if _SOLICITATION_SHAPED_RE.search(tok):
        return None
    return tok[:64]


def extract_identity_fields(text: str, *, title: str = "") -> dict[str, Any]:
    """Evidence-backed identity/admin fields from solicitation body. Never invents."""
    out: dict[str, Any] = {}
    blob = text or ""
    title_blob = title or ""
    search_blob = f"{title_blob}\n{blob}" if title_blob else blob
    m = MPN_RE.search(search_blob)
    if m:
        cleaned = _clean_mpn_candidate(m.group(1))
        if cleaned:
            out["manufacturer_part_number"] = cleaned
            out["mpn_evidence"] = m.group(0)[:100]
    if not out.get("manufacturer_part_number"):
        # Bare commercial PN in title first, then body (e.g. PV90-4 / KRSC325MPBO).
        for source_name, region in (("title", title_blob), ("body", blob)):
            if not region or out.get("manufacturer_part_number"):
                continue
            for tm in _TITLE_MPN_RE.finditer(region):
                cleaned = _clean_mpn_candidate(tm.group(1))
                if not cleaned:
                    continue
                if re.search(r"[A-Za-z]", cleaned) and re.search(r"\d", cleaned):
                    out["manufacturer_part_number"] = cleaned
                    out["mpn_evidence"] = f"{source_name}:{tm.group(0)[:80]}"
                    break
    m = NSN_RE.search(blob)
    if m:
        out["nsn"] = m.group(1)
        out["nsn_evidence"] = m.group(0)[:80]
    m = DEADLINE_RE.search(blob)
    if m:
        out["deadline_extracted"] = m.group(1).strip()[:80]
        out["deadline_evidence"] = m.group(0)[:120]
    m = BUYER_RE.search(blob)
    if m:
        buyer = re.sub(r"\s+", " ", m.group(1)).strip(" .:;-")[:120]
        if buyer and not re.fullmatch(r"(?i)unknown|n/?a|none|not\s+known|tbd", buyer):
            out["buyer_extracted"] = buyer
            out["buyer_evidence"] = m.group(0)[:140]
    m = DELIVERY_RE.search(blob)
    if m:
        dest = re.sub(r"\s+", " ", m.group(1)).strip(" .:;-")[:160]
        if dest and not re.fullmatch(r"(?i)unknown|n/?a|none|not\s+known|tbd", dest):
            out["delivery_location_extracted"] = dest
            out["delivery_evidence"] = m.group(0)[:160]
    sa = extract_set_aside_decision(blob)
    if sa.get("set_aside"):
        out["set_aside_extracted"] = str(sa["set_aside"])[:80]
        out["set_aside_evidence"] = str(sa.get("evidence") or "")[:160]
        out["set_aside_status"] = sa.get("status")
        out["set_aside_source"] = sa.get("source")
    elif sa.get("status") == "unrestricted":
        out["set_aside_extracted"] = "unrestricted"
        out["set_aside_evidence"] = str(sa.get("evidence") or "")[:160]
        out["set_aside_status"] = "unrestricted"
        out["set_aside_source"] = sa.get("source")
    m = SOLICITATION_NO_RE.search(blob)
    if m:
        out["solicitation_number_extracted"] = m.group(1).strip()[:64]
    m = SUBMISSION_RE.search(blob)
    if m:
        sub = re.sub(r"\s+", " ", m.group(1)).strip()[:220]
        out["submission_instructions_extracted"] = sub
        out["submission_evidence"] = sub[:160]
    m = PRODUCT_DESC_RE.search(blob)
    if m:
        desc = re.sub(r"\s+", " ", m.group(1)).strip(" .:;-")[:240]
        if desc and not re.fullmatch(r"(?i)unknown|n/?a|none|not\s+known|tbd", desc):
            out["product_description_extracted"] = desc
    return out


def enrich_item_from_text(item: dict[str, Any], text: str, *, source: str = "document") -> dict[str, Any]:
    """Return copy of item with extracted fields when missing. Does not overwrite verified values."""
    out = dict(item)
    qty = extract_quantity_fields(text, title=str(out.get("title") or ""))
    ident = extract_identity_fields(text, title=str(out.get("title") or ""))
    if qty.get("quantity_semantic") == "MULTI_LINE_ITEM" and qty.get("quantity_extracted"):
        out["quantity"] = None  # never collapse multi-line into one scalar
        out["quantity_unit"] = None
        out["quantity_kind"] = qty.get("quantity_kind") or "fixed"
        out["quantity_semantic"] = "MULTI_LINE_ITEM"
        out["quantity_status"] = "MULTI_LINE_ITEM"
        out["quantity_evidence"] = list(qty.get("quantity_evidence") or []) + [f"source:{source}"]
        out["line_items"] = qty.get("line_items") or out.get("line_items")
        out["verified_line_items"] = qty.get("verified_line_items") or []
        out["quantity_line_count"] = qty.get("quantity_line_count")
    elif qty.get("quantity_extracted") and qty.get("quantity_is_ordered") and not out.get("quantity"):
        out["quantity"] = qty["quantity"]
        out["quantity_unit"] = qty.get("quantity_unit")
        out["quantity_kind"] = qty.get("quantity_kind")
        out["quantity_semantic"] = qty.get("quantity_semantic")
        out["quantity_status"] = qty.get("quantity_status") or "VERIFIED"
        out["quantity_evidence"] = list(qty.get("quantity_evidence") or []) + [f"source:{source}"]
        out["line_items"] = qty.get("line_items") or out.get("line_items")
    else:
        # Preserve investigation trail for packaging / ambiguous numbers — do not set quantity
        if qty.get("ambiguous_quantity_candidates") and not out.get("quantity"):
            out["quantity_semantic"] = qty.get("quantity_semantic") or "UNKNOWN_NUMERIC_VALUE"
            out["quantity_kind"] = out.get("quantity_kind") or "unknown"
            out["quantity_evidence"] = list(qty.get("quantity_evidence") or []) + [
                f"source:{source}",
                "rejected_non_ordered_quantity_semantics",
            ]
            out["ambiguous_quantity_candidates"] = qty.get("ambiguous_quantity_candidates")
        elif qty.get("quantity_kind") in {"indefinite", "estimated"} and not out.get("quantity_kind"):
            out["quantity_kind"] = qty["quantity_kind"]
            out["quantity_evidence"] = qty.get("quantity_evidence")
    for k, v in ident.items():
        if v and not out.get(k):
            out[k] = v
    # Map extracted admin fields onto canonical item keys when still empty
    _map_if_empty = (
        ("deadline_extracted", ("deadline_at", "response_deadline", "closing_date")),
        ("buyer_extracted", ("buyer_name", "buyer")),
        ("delivery_location_extracted", ("delivery_location", "ship_to")),
        ("set_aside_extracted", ("set_aside",)),
        ("solicitation_number_extracted", ("solicitation_number",)),
        ("submission_instructions_extracted", ("submission_instructions", "submission_method")),
        ("product_description_extracted", ("product_description", "description")),
        ("manufacturer_part_number", ("mpn",)),
        ("nsn", ("nsn",)),
    )
    for src_key, dest_keys in _map_if_empty:
        val = ident.get(src_key) or out.get(src_key)
        if not val:
            continue
        for dk in dest_keys:
            cur = out.get(dk)
            if cur is None or str(cur).strip() == "" or str(cur).strip().lower() in {
                "unknown",
                "none",
                "n/a",
                "na",
                "not known",
                "not_known",
                "tbd",
                "null",
            }:
                out[dk] = val
                break
    out["_extraction"] = {
        "quantity_extracted": bool(qty.get("quantity_extracted")),
        "quantity_is_ordered": bool(qty.get("quantity_is_ordered")),
        "quantity_semantic": qty.get("quantity_semantic"),
        "source": source,
        "quantity_kind": out.get("quantity_kind") or qty.get("quantity_kind"),
        "identity_fields": [k for k, v in ident.items() if v and not k.endswith("_evidence")],
    }
    return out


OCR_PAGE_TIMEOUT_SEC = 45


def ocr_pdf_bytes(
    data: bytes,
    *,
    max_pages: int | None = 5,
    max_chars: int | None = 20000,
    page_numbers: list[int] | None = None,
    preserve_pages: bool = False,
) -> dict[str, Any]:
    """OCR fallback for scanned PDFs. Optional deps; never fabricates text.

    When ``preserve_pages=True`` (full analysis extraction), per-page text is
    returned in 1-indexed ``pages`` and joined by ``\\f`` without collapsing
    page breaks or silently truncating at 20,000 characters.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {"ok": False, "reason": "pypdfium2_not_installed", "text": "", "pages": {}}
    try:
        import pytesseract
        from PIL import Image
    except ImportError:
        return {"ok": False, "reason": "pytesseract_or_pillow_not_installed", "text": "", "pages": {}}

    try:
        pdf = pdfium.PdfDocument(data)
        total_pdf_pages = len(pdf)
        if page_numbers is not None:
            target_indices = [
                int(p) - 1
                for p in sorted(set(page_numbers))
                if 1 <= int(p) <= total_pdf_pages
            ]
            if max_pages is not None:
                target_indices = target_indices[: max(1, int(max_pages))]
        else:
            cap = total_pdf_pages if max_pages is None else min(total_pdf_pages, max(1, int(max_pages)))
            target_indices = list(range(cap))

        parts: list[str] = []
        pages_out: dict[int, str] = {}
        pages_failed: list[int] = []
        for pos, i in enumerate(target_indices):
            try:
                from m3.research.drain_watchdog import beat as _wd_beat

                _wd_beat("pdf_ocr", f"page {pos + 1}/{len(target_indices)}")
            except Exception:
                pass
            page = pdf[i]
            # 150 dpi — bounded cost
            bitmap = page.render(scale=150 / 72)
            pil = bitmap.to_pil()
            if pil.mode not in ("RGB", "L"):
                pil = pil.convert("RGB")
            try:
                txt = pytesseract.image_to_string(pil, timeout=OCR_PAGE_TIMEOUT_SEC) or ""
            except RuntimeError:  # pytesseract's timeout kills tesseract and raises
                pages_out[i + 1] = ""
                pages_failed.append(i + 1)
                continue
            cleaned_page = re.sub(r"[ \t]+", " ", txt).strip()
            pages_out[i + 1] = cleaned_page
            if cleaned_page:
                if preserve_pages:
                    parts.append(cleaned_page)
                else:
                    parts.append(f"[page {i+1}]\n{cleaned_page}")
            else:
                pages_failed.append(i + 1)

        if preserve_pages:
            # Preserve exact 1..N page boundaries via form-feed; never silently clip.
            ordered_pages = [pages_out.get(p, "") for p in sorted(pages_out)]
            text = "\f".join(ordered_pages)
            if max_chars is not None and max_chars > 0:
                text = text[:max_chars]
        else:
            text = "\n\n".join(parts)
            text = re.sub(r"\s+", " ", text).strip()
            if max_chars is not None and max_chars > 0:
                text = text[:max_chars]

        truncated = (
            page_numbers is None and len(target_indices) < total_pdf_pages
        ) or (
            page_numbers is not None and max_pages is not None and len(target_indices) < len(set(page_numbers))
        )
        nonempty_chars = sum(len(v) for v in pages_out.values())
        return {
            "ok": nonempty_chars >= 40 or len(text) >= 40,
            "text": text,
            "pages": pages_out,
            "page_count": total_pdf_pages,
            "reason": None if (nonempty_chars >= 40 or len(text) >= 40) else "ocr_insufficient_text",
            "pages_ocrd": len(target_indices),
            "pages_failed": sorted(set(pages_failed)),
            "truncated": bool(truncated),
            "method": "pypdfium2+tesseract",
        }
    except Exception as exc:
        return {"ok": False, "reason": f"ocr_error:{type(exc).__name__}", "text": "", "pages": {}}


_SCHEDULE_UOM = (
    "EA|EACH|FT|LF|PK|PKG|BX|CS|PR|SET|SE|LOT|GAL|RL|SH|BUNDLE|REEL"
)
_SCHEDULE_ROW = re.compile(
    rf"(?i)^(?P<ref>[A-Z]{{0,4}}\d{{1,6}})\s+(?P<body>.+?)\s+"
    rf"(?P<qty>\d{{1,6}}(?:\.\d+)?)\s+(?P<uom>{_SCHEDULE_UOM})\b\s*(?P<rest>.*)$"
)
_SCHEDULE_QTY_LEAD = re.compile(
    rf"(?i)^(?P<qty>\d{{1,6}}(?:\.\d+)?)\s+(?P<uom>{_SCHEDULE_UOM})\b\s+(?P<body>.+)$"
)
_SCHEDULE_QTY_NOUN = re.compile(
    r"(?i)^(?P<qty>\d{1,5})\s+(?P<body>[A-Z][A-Z0-9][^\n]{2,120})$"
)
_SCHEDULE_ITEM_ONLY = re.compile(
    r"(?i)^(?P<ref>\d{3,6}|item\s+\d{1,4})\s+(?P<body>[A-Za-z].+)$"
)
# Attachment / Excel pipe tables: "REF | Description,MPN | Brand | EA | 4"
_SCHEDULE_PIPE = re.compile(
    rf"(?i)^(?P<ref>[^|]+?)\s*\|\s*(?P<body>[^|]+?)\s*\|\s*(?P<brand>[^|]+?)\s*\|\s*"
    rf"(?P<uom>{_SCHEDULE_UOM})\s*\|\s*(?P<qty>\d{{1,6}}(?:\.\d+)?)\s*$"
)
# Deterministic xlsx extract: "Quantity: 4 EA line_item:Diagnostic Scan Tool,EEHD754…"
_SCHEDULE_QTY_LINE_ITEM = re.compile(
    rf"(?i)^Quantity:\s*(?P<qty>\d{{1,6}}(?:\.\d+)?)\s*(?P<uom>{_SCHEDULE_UOM})?\s+"
    rf"line_item:(?P<body>.+)$"
)
# Brand-name synopsis: "Product Number: 8531538 o Quantity: 1"
_SCHEDULE_PRODUCT_NUMBER_QTY = re.compile(
    r"(?i)Product\s*Number:\s*(?P<mpn>[A-Z0-9][A-Z0-9\-/.]{1,40}).{0,80}?"
    r"Quantity:\s*(?P<qty>\d{1,6}(?:\.\d+)?)"
)
# Keysight-style mashed schedule: "Keysight 2 EA N9950D-B10 Bandwidth…"
_SCHEDULE_MFR_QTY_MPN = re.compile(
    rf"(?i)(?P<mfr>Keysight|Snap-?On|Miller|Fluke|Cisco|Dell|HP|Lenovo)\s+"
    rf"(?P<qty>\d{{1,6}})\s+(?P<uom>{_SCHEDULE_UOM})\s+"
    rf"(?P<mpn>[A-Z0-9][A-Z0-9\-/.]{{2,40}})\s+(?P<body>[^,;|]{{3,80}}?)(?="
    rf"\s+(?:Keysight|Snap-?On|Miller|Fluke|Cisco|Dell|HP|Lenovo)\s+\d+\s+(?:{_SCHEDULE_UOM})\b|$)"
)
# Mid-line CLIN rows from mashed PDFs: "0001 MILLER XMT WELDER 20 Each".
# Require a leading-zero CLIN (0001-0999) so "1000 FT 2000 FT 6000 FT" does not
# become a fake buy line.
_SCHEDULE_CLIN_INLINE = re.compile(
    rf"(?i)(?<![\d.])(?P<ref>0\d{{3}})\s+"
    rf"(?P<body>[A-Z][A-Za-z][A-Za-z0-9 /,&\-]{{3,70}}?)\s+"
    rf"(?P<qty>\d{{1,6}}(?:\.\d+)?)\s+(?P<uom>{_SCHEDULE_UOM})\b"
)
_SCHEDULE_BODY_REJECT = re.compile(
    r"(?i)^(ft|ea|each|pk|quantity|unit|item|notes?|page|continued|optional form|"
    r"jo-?\s*ybz|supplies|attachment\s+\d+|delivery requested|this requirement is|"
    r"keysight\s+\d+\s+days)\b"
)
# WAPA / utility mashed schedules: "'BRAND NAME OR EQUAL TO' WIRE… 12000 FT Delivery"
# Body must not cross the next brand marker (otherwise qty from a later CLIN binds early).
_SCHEDULE_BRAND_NAME = re.compile(
    rf"(?is)'?BRAND NAME OR EQUAL TO'?\s+"
    rf"(?P<body>(?:(?!'?BRAND NAME OR EQUAL TO'?).){{8,320}}?)"
    rf"(?:Requisition\s*No\.?\s*:\s*[A-Z0-9\-]+\s+|Delivery:\s*\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\s+)?"
    rf"(?P<qty>\d{{1,6}}(?:\.\d+)?)\s+(?P<uom>{_SCHEDULE_UOM})\b"
)
# Delivery schedule prose: "Description: Mobile X-Ray Lab 1 EA"
_SCHEDULE_DESCRIPTION_QTY = re.compile(
    rf"(?i)Description:\s*(?P<body>[A-Za-z][^0-9\n]{{4,100}}?)\s+"
    rf"(?P<qty>\d{{1,6}}(?:\.\d+)?)\s+(?P<uom>{_SCHEDULE_UOM})\b"
)
# Brand-name block without a same-segment quantity (still a purchasing line).
_SCHEDULE_BRAND_NAME_BARE = re.compile(
    r"(?is)'?BRAND NAME OR EQUAL TO'?\s+(?P<body>.{8,280}?)(?="
    r"\s*(?:Requisition\s*No|Delivery:|Continued|NSN|'?BRAND NAME OR EQUAL TO'?|OPTIONAL FORM))"
)
# Quoted OF336 buy-line marker (bare "brand name or equal" is often solicitation prose).
_OF336_QUOTED_BRAND = re.compile(r"(?i)'BRAND NAME OR EQUAL TO'\s+")
_OF336_BRAND_BODY_STOP = re.compile(
    r"(?i)(?:Requisition\s*No|Delivery:|QUANTITY\s*\(C\)|UNIT PRICE|"
    r"TOLERANCE ALLOWED|ITEM NO\.|NSN 7540|'BRAND NAME OR EQUAL TO'|"
    r"0\d{3}\s+'BRAND|0\d{3}\s+SUPPLIES)"
)
_OF336_BODY_REJECT = re.compile(
    r"(?i)^(solicitation|if quoting|this requirement|basis for award|prices of items|"
    r"optional form|continuation sheet|supplies/services)\b"
)
_OF336_PKG_QTY_BEFORE = re.compile(
    r"(?i)(STD\s*PK(?:G)?(?:\s+OF)?|PER\s*BUNDLE|PER\s*REEL|PACKAGED(?:\s+IN)?|"
    r"BOXES\s+OF|/BX|/PK|MIN\s+\d+\s+EACH\s*=|SETS?\s*/|RODS/SET)\s*$"
)
_OF336_QTY_TOKEN = re.compile(
    rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\b"
)
_SCHEDULE_MPN = re.compile(
    r"\b(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{3,}(?:-[A-Z0-9]+)*\b"
)
_FORM_WORDS = re.compile(
    r"(?i)^(unit|units|quantity|item|price|description|schedule|case\s*line|brand|u/?i|qty)\b"
)
_SCHEDULE_SIGNAL = re.compile(
    r"(?i)\b(clin|schedule of supplies|line\s*item|product\s*#|product number|"
    r"unit of measure|attachment\s+\d+|brand name or equal)\b"
)


def _schedule_window(text: str, needle: str) -> str:
    idx = text.lower().find(needle.lower())
    if idx < 0:
        return ""
    start = max(0, idx - 40)
    end = min(len(text), idx + len(needle) + 80)
    return " ".join(text[start:end].split())


def _append_schedule_line(
    verified: list[dict[str, Any]],
    seen: set[str],
    *,
    qty: str,
    body: str,
    uom: str | None,
    mpn: str | None,
    ref: str | None,
    evidence: str,
) -> None:
    body = (body or "").strip(" -|,")
    qty = str(qty or "").strip()
    if not body or not qty:
        return
    # Drop SF-1449 / form boilerplate that look like CLINs.
    if (
        _FORM_WORDS.match(body)
        or _SCHEDULE_BODY_REJECT.match(body)
        or re.search(
            r"(?i)\b(supplies/service|unit price|quanti\s*ty|section description|table of)\b",
            body,
        )
    ):
        return
    alpha_words = re.findall(r"[A-Za-z]{3,}", body)
    if len(alpha_words) < 2 and not (mpn or _SCHEDULE_MPN.search(body or "")):
        return
    cleaned_mpn_early = _clean_mpn_candidate(mpn) if mpn else None
    if not cleaned_mpn_early:
        for tok in _SCHEDULE_MPN.findall(body or ""):
            cleaned_mpn_early = _clean_mpn_candidate(tok)
            if cleaned_mpn_early:
                break
    # Collapse Quantity: / pipe / CLIN duplicates of the same part.
    if cleaned_mpn_early:
        mpn_key = f"mpn:{cleaned_mpn_early.lower()}|{qty}|{(uom or 'EA').upper()}"
        if mpn_key in seen:
            return
        seen.add(mpn_key)
    body_l = (body or "").lower()
    uom_u = (uom or "EA").upper()
    if uom_u == "EACH":
        uom_u = "EA"
    accessory = bool(
        re.search(r"(?i)\b(accessor(?:y|ies)|charger|foot control|cable|adapter)\b", body)
    )
    cleaned_mpn = cleaned_mpn_early
    if not cleaned_mpn:
        for tok in _SCHEDULE_MPN.findall(f"{mpn or ''} {body}"):
            if tok.upper() in {"EA", "FT", "PK", "EACH"} or tok.isdigit():
                continue
            cleaned_mpn = _clean_mpn_candidate(tok)
            if cleaned_mpn:
                break
    # Same qty + overlapping description (pipe vs Quantity: vs CLIN).
    # Prefer the richer row (has MPN) when both describe the same buy.
    for prior in list(seen):
        if not isinstance(prior, str) or not prior.startswith("desc\x1f"):
            continue
        parts = prior.split("\x1f")
        if len(parts) != 4:
            continue
        _, prior_body, prior_qty, prior_uom = parts
        if prior_qty != qty or prior_uom != uom_u:
            continue
        # 48 chars keeps near-duplicate schedule restates collapsed while still
        # distinguishing sized variants (e.g. 7/8" x 16" vs 7/8" x 18" bolts).
        if not (body_l.startswith(prior_body[:48]) or prior_body.startswith(body_l[:48])):
            continue
        prior_row = next(
            (
                row
                for row in verified
                if str(row.get("quantity")) == qty
                and str(row.get("uom") or "").upper().replace("EACH", "EA") == uom_u
                and str(row.get("description") or "").lower().startswith(prior_body[:48])
            ),
            None,
        )
        if prior_row and cleaned_mpn and not prior_row.get("mpn"):
            verified.remove(prior_row)
            seen.discard(prior)
            break
        return
    seen.add(f"desc\x1f{body_l}\x1f{qty}\x1f{uom_u}")
    key = f"{body_l}|{qty}|{uom_u}"
    if key in seen:
        return
    seen.add(key)
    verified.append(
        {
            "line_ref": ref,
            "description": body[:240],
            "quantity": qty,
            "uom": uom_u,
            "mpn": cleaned_mpn,
            "package_qty": None,
            "accessory": accessory,
            "configuration": None,
            "evidence": evidence[:300],
            "quantity_on_line": True,
        }
    )


def _of336_norm_uom(uom: str | None) -> str:
    u = (uom or "EA").upper()
    return "EA" if u == "EACH" else u


def _of336_clean_brand_body(raw: str) -> str:
    body = " ".join((raw or "").split()).strip(" -|,")
    body = re.sub(
        rf"(?i)\s+\d{{1,6}}\s+(?:{_SCHEDULE_UOM})\s*$",
        "",
        body,
    ).strip(" -|,")
    return body


def _extract_of336_quoted_brands(flat: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for match in _OF336_QUOTED_BRAND.finditer(flat):
        rest = flat[match.end() :]
        stop = _OF336_BRAND_BODY_STOP.search(rest)
        raw = rest[: stop.start()] if stop else rest[:280]
        body = _of336_clean_brand_body(raw)
        if len(body) < 12 or _OF336_BODY_REJECT.match(body):
            continue
        out.append((match.start(), body))
    return out


def _extract_of336_order_quantities(flat: str) -> list[tuple[int, str, str, str]]:
    """Order qtys from OF336 column dumps / headers, keyed by digit start."""
    chosen: dict[int, tuple[int, str, str, str]] = {}

    def add_at(digit_start: int, qty: str, uom: str, kind: str) -> None:
        if _OF336_PKG_QTY_BEFORE.search(flat[max(0, digit_start - 48) : digit_start]):
            return
        chosen[digit_start] = (digit_start, qty, _of336_norm_uom(uom), kind)

    patterns = (
        (
            "header",
            rf"(?i)QUANTITY\s*\(C\)\s*UNIT\s*\(D\)\s*(\d{{1,6}})\s+({_SCHEDULE_UOM})\b",
        ),
        (
            "tolerance",
            rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\s+TOLERANCE\s+ALLOWED",
        ),
        ("delivery", rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\s+Delivery\s*:"),
        ("before_unit_price", rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\s+UNIT\s*PRICE"),
        ("continued", rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\s+Continued"),
        ("before_clin", rf"(?i)(\d{{1,6}})\s+({_SCHEDULE_UOM})\s+0\d{{3}}\b"),
    )
    for kind, pat in patterns:
        for match in re.finditer(pat, flat):
            add_at(match.start(1), match.group(1), match.group(2), kind)

    for match in re.finditer(rf"(?i)(?:\d{{1,6}}\s+(?:{_SCHEDULE_UOM})\s*){{2,}}", flat):
        block = match.group(0)
        base = match.start()
        for token in _OF336_QTY_TOKEN.finditer(block):
            add_at(base + token.start(), token.group(1), token.group(2), "column_run")

    return [chosen[key] for key in sorted(chosen)]


def parse_of336_brand_column_schedule(text: str) -> list[dict[str, Any]] | None:
    """Zip quoted OF336 brand-name lines to deferred quantity columns.

    OF336 continuation PDFs often print N item descriptions on one page and the
    matching quantity column on the next. Only returns rows when brand count and
    order-qty count match exactly — never a shifted partial zip.
    """
    flat = " ".join((text or "").split())
    if flat.count("'BRAND NAME OR EQUAL TO'") < 2 and flat.count("'brand name or equal to'") < 2:
        # Case-folded count via regex.
        if len(_OF336_QUOTED_BRAND.findall(flat)) < 2:
            return None
    brands = _extract_of336_quoted_brands(flat)
    qtys = _extract_of336_order_quantities(flat)
    if len(brands) < 2 or len(brands) != len(qtys):
        return None
    rows: list[dict[str, Any]] = []
    for (_pos, body), (_qpos, qty, uom, kind) in zip(brands, qtys):
        evidence = f"{body[:160]} | {qty} {uom} ({kind})"
        rows.append(
            {
                "line_ref": None,
                "description": body[:240],
                "quantity": qty,
                "uom": uom,
                "mpn": None,
                "package_qty": None,
                "accessory": bool(
                    re.search(
                        r"(?i)\b(accessor(?:y|ies)|charger|foot control|cable|adapter)\b",
                        body,
                    )
                ),
                "configuration": None,
                "evidence": evidence[:300],
                "quantity_on_line": kind
                in {"header", "tolerance", "delivery", "before_unit_price", "continued", "before_clin"},
                "of336_qty_kind": kind,
            }
        )
        # Attach first usable MPN from the body.
        for tok in _SCHEDULE_MPN.findall(body):
            cleaned = _clean_mpn_candidate(tok)
            if cleaned:
                rows[-1]["mpn"] = cleaned
                break
    return rows


def parse_purchasing_schedule(text: str) -> dict[str, Any]:
    """Read a purchasing schedule from extracted text.

    A quantity counts only when it sits on the same line (or same mashed
    schedule segment) as the product it belongs to. A number found elsewhere
    in the package is not attached. Rows that look like line items but have
    no quantity stay visible as gaps. If the package clearly contains a
    schedule and nothing verified, that gap is reported — not treated as empty.

    Exception: OF336 brand-name schedules print quantity columns across page
    breaks; those are zipped only when brand and order-qty counts match exactly.
    """
    verified: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    seen: set[str] = set()
    blob = text or ""

    of336_rows = parse_of336_brand_column_schedule(blob)
    of336_mismatch = False
    if of336_rows:
        for row in of336_rows:
            _append_schedule_line(
                verified,
                seen,
                qty=str(row.get("quantity") or ""),
                body=str(row.get("description") or ""),
                uom=str(row.get("uom") or "EA"),
                mpn=row.get("mpn"),
                ref=row.get("line_ref"),
                evidence=str(row.get("evidence") or "")[:280],
            )
            if verified:
                verified[-1]["quantity_on_line"] = bool(row.get("quantity_on_line"))
                if row.get("of336_qty_kind"):
                    verified[-1]["of336_qty_kind"] = row.get("of336_qty_kind")
    else:
        flat_of336 = " ".join(blob.split())
        brand_n = len(_extract_of336_quoted_brands(flat_of336))
        qty_n = len(_extract_of336_order_quantities(flat_of336))
        if brand_n >= 2 and brand_n != qty_n:
            of336_mismatch = True
            incomplete.append(
                {
                    "description": None,
                    "quantity": None,
                    "reason": "of336_brand_qty_column_mismatch",
                    "evidence": f"quoted_brand_lines={brand_n} order_qty_tokens={qty_n}",
                }
            )

    # Cross-line / mashed patterns that still keep qty with the product token.
    for match in _SCHEDULE_PRODUCT_NUMBER_QTY.finditer(blob):
        _append_schedule_line(
            verified,
            seen,
            qty=match.group("qty"),
            body=f"Product Number {match.group('mpn')}",
            uom="EA",
            mpn=match.group("mpn"),
            ref=None,
            evidence=match.group(0)[:240],
        )
    for match in _SCHEDULE_MFR_QTY_MPN.finditer(blob):
        _append_schedule_line(
            verified,
            seen,
            qty=match.group("qty"),
            body=f"{match.group('mpn')} {match.group('body')}".strip(),
            uom=match.group("uom"),
            mpn=match.group("mpn"),
            ref=None,
            evidence=match.group(0)[:240],
        )
    for match in _SCHEDULE_DESCRIPTION_QTY.finditer(blob):
        _append_schedule_line(
            verified,
            seen,
            qty=match.group("qty"),
            body=match.group("body").strip(),
            uom=match.group("uom"),
            mpn=None,
            ref=None,
            evidence=match.group(0)[:240],
        )
    brand_with_qty = 0
    if not of336_rows and not of336_mismatch:
        for match in _SCHEDULE_BRAND_NAME.finditer(blob):
            body = " ".join(match.group("body").split())
            # Keep the product clause; drop trailing requisition crumbs.
            body = re.split(r"(?i)\bRequisition\b", body, maxsplit=1)[0].strip(" -|,")
            _append_schedule_line(
                verified,
                seen,
                qty=match.group("qty"),
                body=body[:240],
                uom=match.group("uom"),
                mpn=None,
                ref=None,
                evidence=match.group(0)[:280],
            )
            brand_with_qty += 1
        if brand_with_qty == 0:
            for match in _SCHEDULE_BRAND_NAME_BARE.finditer(blob):
                body = " ".join(match.group("body").split()).strip(" -|,")
                if len(body) < 12 or _SCHEDULE_BODY_REJECT.match(body):
                    continue
                incomplete.append(
                    {
                        "description": body[:240],
                        "quantity": None,
                        "reason": "brand_name_line_has_no_quantity",
                        "evidence": match.group(0)[:280],
                    }
                )

    for raw_line in blob.splitlines():
        line = " ".join(raw_line.split())
        if not line or len(verified) + len(incomplete) >= 400:
            continue
        if SF1449_FORM_QTY_HEADER_RE.search(line):
            continue
        pipe = _SCHEDULE_PIPE.match(line)
        if pipe and not _FORM_WORDS.match(pipe.group("body").strip()):
            _append_schedule_line(
                verified,
                seen,
                qty=pipe.group("qty"),
                body=pipe.group("body"),
                uom=pipe.group("uom"),
                mpn=None,
                ref=pipe.group("ref").strip(),
                evidence=line,
            )
            continue
        qli = _SCHEDULE_QTY_LINE_ITEM.match(line)
        if qli:
            _append_schedule_line(
                verified,
                seen,
                qty=qli.group("qty"),
                body=qli.group("body"),
                uom=qli.group("uom"),
                mpn=None,
                ref=None,
                evidence=line,
            )
            continue
        match = _SCHEDULE_ROW.match(line) or _SCHEDULE_QTY_LEAD.match(line)
        qty_noun = False
        if match is None:
            noun = _SCHEDULE_QTY_NOUN.match(line)
            if noun and not noun.group("qty").startswith("0") and not _FORM_WORDS.match(noun.group("body")):
                match = noun
                qty_noun = True
        if match is None:
            bare = _SCHEDULE_ITEM_ONLY.match(line)
            if bare and not _FORM_WORDS.match(bare.group("body")):
                incomplete.append(
                    {
                        "line_ref": bare.group("ref"),
                        "description": bare.group("body").strip(),
                        "quantity": None,
                        "reason": "line_has_no_quantity",
                        "evidence": line,
                    }
                )
            continue
        qty = str(match.group("qty"))
        body = str(match.group("body") or "").strip(" -")
        uom = None if qty_noun else str(match.group("uom") or "").upper()
        if not body or qty not in line or body[:12].lower() not in line.lower():
            incomplete.append(
                {
                    "description": body,
                    "quantity": qty,
                    "reason": "quantity_not_bound_to_line",
                    "evidence": line,
                }
            )
            continue
        ref = match.groupdict().get("ref")
        _append_schedule_line(
            verified,
            seen,
            qty=qty,
            body=body,
            uom=uom,
            mpn=None,
            ref=ref,
            evidence=line,
        )

    # CLIN rows last so Quantity:/pipe rows with MPNs win on overlap.
    for match in _SCHEDULE_CLIN_INLINE.finditer(blob):
        _append_schedule_line(
            verified,
            seen,
            qty=match.group("qty"),
            body=match.group("body"),
            uom=match.group("uom"),
            mpn=None,
            ref=match.group("ref"),
            evidence=match.group(0)[:240],
        )

    if not verified and _SCHEDULE_SIGNAL.search(blob):
        incomplete.append(
            {
                "description": None,
                "quantity": None,
                "reason": "schedule_signal_present_but_unparsed",
                "evidence": (_schedule_window(blob, "schedule") or _schedule_window(blob, "product") or blob[:160]),
            }
        )

    award = {"type": "unknown", "evidence": ""}
    for label, kind in (
        ("all or none", "all_or_none"),
        ("all-or-none", "all_or_none"),
        ("award on an all or none", "all_or_none"),
        ("per line item", "per_line_item"),
        ("line item award", "per_line_item"),
        ("single total", "single_total_price"),
        ("lot price", "lot_or_group"),
        ("brand name only", "brand_name_only"),
        ("lowest price technically acceptable", "lowest_price_technically_acceptable"),
        ("basis for award is lowest price", "lowest_price_technically_acceptable"),
        ("award a single, firm-fixed", "single_award"),
        ("intends to award a single", "single_award"),
        ("only one award will be made", "single_award"),
        ("firm-fixed-price contract resulting", "single_award"),
        ("contemplates award of a firm-fixed-price", "single_award"),
        ("basis for award", "basis_for_award_stated"),
    ):
        window = _schedule_window(blob, label)
        if window:
            award = {"type": kind, "evidence": window}
            break

    shipping: dict[str, Any] = {
        "fob": "unknown",
        "freight_paid_by": "unknown",
        "status": "unknown",
        "evidence": "",
    }
    # Prefer explicit FoB Details / party-to-pay clauses over SF-1449 boilerplate.
    party_gov = re.search(
        r"(?i)party to pay transportation cost:\s*government", blob
    )
    party_contractor = re.search(
        r"(?i)party to pay transportation cost:\s*contractor", blob
    )
    fob_details_contractor_dest = _schedule_window(blob, "fob details contractor destination")
    fob_dest = (
        _schedule_window(blob, "fob destination")
        or _schedule_window(blob, "free on board (fob) destination")
        or _schedule_window(blob, "delivery for fob destina")
        or _schedule_window(blob, "fob destina-")
    )
    fob_origin = _schedule_window(blob, "fob origin") or _schedule_window(blob, "f.o.b. origin")
    if party_gov:
        shipping["fob"] = "origin" if (fob_origin or re.search(r"(?i)point type:\s*origin", blob)) else (
            "destination" if fob_dest else "unknown"
        )
        shipping["freight_paid_by"] = "government"
        shipping["status"] = "known"
        shipping["evidence"] = _schedule_window(blob, "party to pay transportation cost")
    elif party_contractor:
        shipping["fob"] = "destination" if fob_dest else ("origin" if fob_origin else "unknown")
        shipping["freight_paid_by"] = "contractor"
        shipping["status"] = "known"
        shipping["evidence"] = _schedule_window(blob, "party to pay transportation cost")
    elif fob_details_contractor_dest:
        shipping["fob"] = "destination"
        shipping["freight_paid_by"] = "contractor"
        shipping["status"] = "known"
        shipping["evidence"] = fob_details_contractor_dest
    elif fob_dest and (
        "delivery for fob" in fob_dest.lower()
        or "fob destination" in fob_dest.lower()
        or "fob destina" in fob_dest.lower()
    ):
        # Prefer the SF-1449 delivery block over generic FAR "f.o.b. origin" prose.
        shipping["fob"] = "destination"
        shipping["evidence"] = fob_dest
    elif fob_origin and "f.o.b. origin offers" not in (fob_origin or "").lower():
        shipping["fob"] = "origin"
        shipping["evidence"] = fob_origin
    elif fob_dest:
        shipping["fob"] = "destination"
        shipping["evidence"] = fob_dest
    elif fob_origin:
        shipping["fob"] = "origin"
        shipping["evidence"] = fob_origin

    if shipping["freight_paid_by"] == "unknown":
        freight = (
            _schedule_window(blob, "freight prepaid")
            or _schedule_window(blob, "shipping included")
            or _schedule_window(blob, "include shipping/delivery fob")
            or _schedule_window(blob, "no separate line item for shipping")
            or _schedule_window(blob, "prices of items shall be quoted fob")
        )
        if freight:
            shipping["freight_paid_by"] = "contractor_prices_include_delivery"
            shipping["evidence"] = freight
        elif re.search(r"(?i)prepaid and add", blob):
            shipping["freight_paid_by"] = "prepaid_and_add"
            shipping["evidence"] = _schedule_window(blob, "prepaid and add")
        elif shipping["fob"] == "destination" and re.search(
            r"(?i)contractor destination|fob details contractor", blob
        ):
            shipping["freight_paid_by"] = "contractor"
            shipping["evidence"] = _schedule_window(blob, "contractor destination") or shipping[
                "evidence"
            ]
        elif shipping["fob"] == "destination" and re.search(
            r"(?i)(?:ship to:.{0,100}days?\s*aro)|(?:days?\s*_+\s*aro.{0,40}ship to:)|"
            r"(?:_\s*days?\s+aro\s+ship to:)",
            blob,
        ):
            shipping["freight_paid_by"] = "contractor"
            shipping["evidence"] = _schedule_window(blob, "ship to") or _schedule_window(
                blob, "aro"
            )

    if shipping["fob"] != "unknown" and shipping["freight_paid_by"] != "unknown":
        shipping["status"] = "known"
    elif shipping["fob"] != "unknown":
        shipping["status"] = "partial"

    # De-dupe brand-name incompletes that already have a verified qty row.
    if verified and incomplete:
        incomplete = [
            row
            for row in incomplete
            if row.get("reason") != "brand_name_line_has_no_quantity"
            or not any(
                str(row.get("description") or "")[:40].lower()
                in str(v.get("description") or "").lower()
                for v in verified
            )
        ]

    return {
        "line_items": verified,
        "incomplete_rows": incomplete,
        "award_basis": award,
        "shipping_delivery": shipping,
        "complete": bool(verified) and not incomplete,
    }


def bind_model_lines_to_source(source_text: str, model_lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep a model line only when its quantity and description share a source span."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    source_lines = [" ".join(row.split()) for row in (source_text or "").splitlines() if row.strip()]
    mashed = " ".join(source_lines)
    for item in model_lines or []:
        if not isinstance(item, dict):
            continue
        qty = str(item.get("quantity") or "").strip()
        desc = str(item.get("description") or "").strip()
        hit = ""
        for src in source_lines:
            if qty and desc and qty in src and desc.lower() in src.lower():
                hit = src
                break
        if not hit and qty and desc and len(desc) >= 8:
            # Mashed PDF schedules: quantity must follow the description in the
            # same segment (not an earlier unrelated number in the document).
            low = mashed.lower()
            dlow = desc.lower()
            pos = low.find(dlow[: min(40, len(dlow))])
            if pos >= 0:
                after = mashed[pos : pos + max(140, len(desc) + 80)]
                if re.search(rf"(?i){re.escape(desc[:40])}.{{0,100}}?\b{re.escape(qty)}\b", after):
                    hit = " ".join(after.split())[:280]
        if not hit:
            dropped.append({**item, "reason": "quantity_not_on_same_line_as_description"})
            continue
        kept.append(
            {
                "line_ref": item.get("line_ref"),
                "description": desc,
                "quantity": qty,
                "uom": item.get("uom") or item.get("quantity_unit") or "EA",
                "mpn": item.get("mpn"),
                "evidence": hit,
                "quantity_on_line": True,
                "source": "model_bound_to_source_line",
            }
        )
    return {"line_items": kept, "dropped": dropped}
