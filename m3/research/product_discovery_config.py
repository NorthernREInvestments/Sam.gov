"""Canonical tangible-product discovery configuration for M3 Supply.

M3 is a nationwide tangible-product reseller — not facilities/janitorial services.
Discovery uses broad product NAICS + local classification; eligibility is separate.
"""

from __future__ import annotations

import os
from typing import Any


# Broad product NAICS — examples spanning industrial, medical, IT, MRO, furniture, etc.
# Not an allowlist that excludes unexpected agency NAICS; classification happens after list.
PRODUCT_NAICS_CODES: tuple[str, ...] = (
    # Computer / electronics / networking
    "334111",
    "334118",
    "334210",
    "334220",
    "334290",
    "334310",
    "334419",
    "334513",
    "335999",
    "423430",
    "423690",
    # Industrial machinery / pumps / compressors / HVAC / material handling
    "333120",
    "333131",
    "333132",
    "333241",
    "333242",
    "333248",
    "333318",
    "333413",
    "333415",
    "333914",
    "333921",
    "333922",
    "333923",
    "333991",
    "333992",
    "333993",
    "333994",
    "333995",
    "333996",
    "333999",
    "423830",
    "423840",
    # Electrical / transformers / utility equipment
    "335311",
    "335312",
    "335313",
    "335314",
    "423610",
    # Medical equipment / consumables / laboratory
    "339112",
    "339113",
    "339114",
    "339115",
    "339116",
    "423450",
    "423460",
    # Tools / MRO / safety
    "332212",
    "332216",
    "332510",
    "332991",
    "332999",
    "339920",
    "339991",
    "339999",
    "423710",
    # Furniture / office / school / appliances
    "337122",
    "337127",
    "337211",
    "337214",
    "337215",
    "423210",
    "423220",
    "423420",
    "335210",
    "335220",
    # Construction materials (product without installation)
    "327390",
    "331110",
    "331210",
    "332312",
    "332321",
    "423310",
    "423320",
    "423330",
    "423390",
    # Vehicles / fleet / agricultural / material handling (where commercially executable)
    "336111",
    "336112",
    "336120",
    "336211",
    "336212",
    "336992",
    "333111",
    "423110",
    "423120",
    "423820",
    # Commercial cleaning equipment / bulk consumables (equipment & dry goods, not chemicals)
    "423850",
    "424130",
)

# Owner scope exclusions — never product discovery targets, even if an env
# NAICS list still carries them: utilities/services, chemicals & pharma,
# cleaning chemicals, chemical wholesale, perishable ready-mix.
EXCLUDED_NAICS_CODES: frozenset[str] = frozenset(
    {
        "221122",  # electric power utility service
        "325412",  # pharmaceutical preparations (chemicals)
        "325413",  # in-vitro diagnostics (chemicals)
        "325414",  # biological products (chemicals)
        "325611",  # soap / detergents (chemicals)
        "325612",  # polish / sanitation chemicals
        "424690",  # chemical & allied products merchant wholesalers
        "327320",  # ready-mix concrete (perishable)
    }
)

import re as _re

# Clear out-of-scope commodities — checked before any OpenAI/API spend.
# NOTE: maintenance / installation / service *wording* is deliberately NOT a
# hard kill. Mixed product+service solicitations may contain separately
# biddable product line items; OpenAI reads the full solicitation and decides
# (see checklist prompt separable-product rule). Commodity scope that is
# never biddable for M3 — chemicals + bulk fuels/petroleum — kills on sight,
# with perishables.
_EXCLUDED_SCOPE_RE = _re.compile(
    r"(?i)("
    r"\bchemicals?\b|\bherbicides?\b|\bpesticides?\b|\binsecticides?\b|"
    r"\bfungicides?\b|\bfertilizers?\b|\bdisinfectants?\b|\bsanitizers?\b|"
    r"\bsolvents?\b|\bdegreasers?\b|\bchlorine\b|\banhydrous\s+ammonia\b|"
    r"\bsodium\s+hypochlorite\b|\bcleaning\s+chemicals?\b|"
    # Owner master directive: no chemicals. Sealing compounds / aerospace
    # sealants (e.g. PR-1664) are chemical commodities, not hardware seals/gaskets.
    r"\bsealing\s+(?:compounds?|cmpd\.?|comp\.?)\b|\bsealants?\b|\bpolysulfide\b|"
    r"\baerospace\s+sealant\b|\badhesive\s+compounds?\b|"
    r"\bgoo\s+gone\b|\badhesive\s+removers?\b|\bsolvent\s+cleaners?\b|"
    # Bulk oils / lubricants (chemical commodities, not equipment).
    r"\blubricants?\b|\bmotor\s+oils?\b|\bengine\s+oils?\b|"
    r"\bfluids?\s+and\s+lubricants?\b|\bhydraulic\s+fluids?\b|"
    # Bulk fuel / petroleum commodities (not fuel nozzles, pumps, filters, parts).
    r"\bpetroleum\s+products?\b|\bpetroleum\b|"
    r"\b(?:aviation|jet)\s+fuel\b|"
    r"\b(?:diesel|gasoline|petrol|propane|heating\s+oil)\s+fuel\b|"
    r"\bfuel\s+(?:oil|supply|delivery|deliveries)\b|"
    r"\b(?:diesel|gasoline|petrol|propane)\b(?!\s*(?:engine|generator|pump|nozzle|"
    r"filter|hose|tank\s+gauge|line|feed|injector|system|part|kit|pump))"
    r")"
)

# Fuel *hardware* — never treat as bulk-fuel exclusion.
_FUEL_HARDWARE_RE = _re.compile(
    r"(?i)\b(?:fuel|diesel|gasoline|propane)\s*(?:nozzles?|pumps?|filters?|hoses?|"
    r"lines?|feed\s*lines?|injectors?|gauges?|caps?|senders?|parts?|kits?)\b|"
    r"\bfuel[\s-]?water\s+separator\b"
)


# Owner 2026-12-12: commercially available products are in; very specific /
# hard-to-source parts are out (mil-spec, aircraft-platform, source-controlled).
# General O-rings / COTS commodity parts stay in.
_HARD_TO_SOURCE_PART_RE = _re.compile(
    r"(?i)("
    r"\bmil[\s-]?spec(?:ification)?s?\b|"
    r"\bmil[\s-]?std(?:ard)?[\s-]?\d+\b|"
    r"\bmil[\s-]?prf[\s-]?\d+\b|"
    r"\bmil[\s-]?dtl[\s-]?\d+\b|"
    r"\bqpl\b|\bqualified\s+products?\s+list\b|"
    r"\bdscc\s+drawing\b|\bms\s*\d{4,5}\b|"
    r"\bsource[\s-]?controlled\b|"
    r"\bno\s+commercial\s+(?:equivalent|substitute|alt(?:ernate)?)\b|"
    r"\boe?m[\s-]?only\b|\bproprietary\s+part\b|"
    r"\bexact\s+(?:oem|manufacturer)\s+part\s+only\b|"
    r"\bcritical\s+application\s+item\b"
    r")"
)
# Require real MDS hyphens / names — bare A10/B1/P8 false-hit addresses & parks.
# Title matcher may use nicknames; free-doc body uses MDS/phrases only (no bare
# "apache"/"B-2") so place names and attachment labels do not archive commercial seats.
_AIRCRAFT_MDS_BODY_RE = _re.compile(
    r"(?i)("
    r"\bC-?130\b|\bC-?17\b|\bC-5\b|\bKC-?135\b|\bKC-?46\b|"
    r"\bF-?15\b|\bF-?16\b|\bF-?18\b|\bF/A-?18\b|\bF-?22\b|\bF-?35\b|"
    r"\bB-1B\b|\bB-52\b|\bA-10\b|\bUH-?60\b|\bAH-?64\b|"
    r"\bCH-?47\b|\bV-22\b|"
    # Ambiguous short MDS in PDF body: require platform name (not "Attachment B-2"
    # near the words "aircraft parts" elsewhere on the page).
    r"\bB-2(?:A|B)?\s+(?:spirit|bomber)\b|\b(?:spirit|bomber)\s+B-2(?:A|B)?\b|"
    r"\bP-8(?:A)?\s+(?:poseidon|aircraft)\b|\b(?:poseidon)\s+P-8(?:A)?\b|"
    r"\bE-3(?:[AB])?\s+(?:sentry|awacs|aircraft)\b|\b(?:sentry|awacs)\s+E-3(?:[AB])?\b|"
    r"\bairframe\b|(?<!no\s)(?<!not\s)\baircraft\s+parts?\b|(?<!no\s)(?<!not\s)\bhelicopter\s+parts?\b|"
    r"\bavionics\s+(?:module|lru|box)\b|"
    r"\bnaval\s+aircraft\b|\bmilitary\s+aircraft\b"
    r")"
)
_AIRCRAFT_PLATFORM_RE = _re.compile(
    r"(?i)("
    r"\bC-?130\b|\bC-?17\b|\bC-5\b|\bKC-?135\b|\bKC-?46\b|"
    r"\bF-?15\b|\bF-?16\b|\bF-?18\b|\bF/A-?18\b|\bF-?22\b|\bF-?35\b|"
    r"\bB-1B\b|\bB-2\b|\bB-52\b|\bA-10\b|\bUH-?60\b|\bAH-?64\b|"
    r"\bCH-?47\b|\bV-22\b|\bP-8\b|\bE-3\b|"
    r"\bairframe\b|\baircraft\s+parts?\b|\bhelicopter\s+parts?\b|"
    r"\bavionics\s+(?:module|lru|box)\b|"
    r"\bnaval\s+aircraft\b|\bmilitary\s+aircraft\b|"
    # Fort Apache (BIA) is not the AH-64 helicopter.
    r"(?<!fort\s)\bapache\b|\bhercules\b|\bstratofortress\b|\bposeidon\b"
    r")"
)
# Clear overseas / OCONUS ship-to — M3 needs a US domestic delivery point.
# US states/territories with normal domestic freight (incl. AK/HI/PR) stay in;
# foreign countries + classic OCONUS bases / APO-FPO are out.
_OVERSEAS_SHIP_RE = _re.compile(
    r"(?i)("
    r"\boconus\b|\boutside\s+(?:the\s+)?(?:continental\s+)?(?:u\.?s\.?|united\s+states)\b|"
    r"\boverseas\s+(?:shipment|delivery|destination|ship(?:ping)?|location)\b|"
    r"\bship(?:ping)?\s+overseas\b|\bdeliver(?:y|ed)?\s+overseas\b|"
    r"\b(?:ship|deliver)(?:ing|y)?\s+to\s+(?:apo|fpo|dpo)\b|"
    r"\b(?:apo|fpo|dpo)\s*(?:ae|ap|aa)?\s*\d{5}\b|"
    r"\bkadena\b|\bramstein\b|\byokota\b|\bmisawa\b|\bosan\b|\bkunsan\b|"
    r"\blakenheath\b|\baviano\b|\bspangdahlem\b|"
    r"\bgermany\b|\bjapan\b|\bsouth\s+korea\b|\brepublic\s+of\s+korea\b|"
    r"\bitaly\b|\bunited\s+kingdom\b|\bengland\b|"
    r"\bguam\b|\bokinawa\b|\bdjibouti\b|"
    r"\bbahrain\b|\bqatar\b|\bkuwait\b|\biraq\b|\bafghanistan\b|"
    r"\bphilippines\b|\bsingapore\b|\baustralia\b|\bcanada\b|"
    r"\bcolombia\b|\bbogot[aá]\b|\boconus\b"
    r")"
)
# Domestic US signal — when present with overseas ambiguity, prefer retain/pending.
_DOMESTIC_SHIP_RE = _re.compile(
    r"(?i)("
    r"\bconus\b|\bcontinental\s+u\.?s\.?\b|"
    r"\b(?:fob|ship(?:ping)?|deliver(?:y|ed)?)\s+(?:to\s+)?(?:u\.?s\.?a?\.?|united\s+states)\b|"
    r"\b\d{5}(?:-\d{4})?\b|"  # ZIP
    r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|"
    r"MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|"
    r"UT|VT|VA|WA|WV|WI|WY|DC)\b"
    r")"
)


def hard_to_source_part_reason(*texts: Any) -> str | None:
    """Reject very specific / hard-to-source parts; keep commercially available.

    Owner rule: if a normal supplier can buy it commercially, stay in. Platform-
    unique aircraft parts, mil-spec / source-controlled drawings, and “no
    commercial equivalent” language are out — too hard to source for M3.
    """
    blob = " ".join(str(t or "") for t in texts)
    if not blob.strip():
        return None
    air = _AIRCRAFT_PLATFORM_RE.search(blob)
    if air:
        return f"hard_to_source:{air.group(0).lower()}"
    hard = _HARD_TO_SOURCE_PART_RE.search(blob)
    if hard:
        # Explicit commercial-available wording does not override mil-spec /
        # source-controlled / OEM-only — those are still too specific.
        return f"hard_to_source:{hard.group(0).lower()}"
    return None


def excluded_milspec_aircraft_reason(*texts: Any) -> str | None:
    """Backward-compatible alias for hard_to_source_part_reason."""
    return hard_to_source_part_reason(*texts)


# Packaging / marking standards appear in almost every DoD PDF — not the buy.
_PACKAGING_MILSTD_RE = _re.compile(
    r"(?i)\bmil[\s-]?(?:std(?:ard)?|prf|dtl)[\s-]?(?:129|130|2073|1686|461|810|"
    r"121|131|81705|198|197|5556)[a-z0-9]*\b"
)
_DOC_HARD_PART_RE = _re.compile(
    r"(?i)("
    r"\bmil[\s-]?spec(?:ification)?s?\b|"
    r"\bmil[\s-]?prf[\s-]?\d+\b|"
    r"\bmil[\s-]?dtl[\s-]?\d+\b|"
    r"\bqpl\b|\bqualified\s+products?\s+list\b|"
    r"\bdscc\s+drawing\b|"
    r"\bsource[\s-]?controlled\b|"
    r"\bno\s+commercial\s+(?:equivalent|substitute|alt(?:ernate)?)\b|"
    r"\boe?m[\s-]?only\b|\bproprietary\s+part\b|"
    r"\bexact\s+(?:oem|manufacturer)\s+part\s+only\b"
    r")"
)
# MIL-STD / MS drawing in body only when tied to the part being bought.
_DOC_MILSTD_NEAR_PART_RE = _re.compile(
    r"(?i)(?:"
    r"(?:mil[\s-]?std(?:ard)?[\s-]?\d+[a-z]?|ms\s*\d{4,5})"
    r".{0,40}"
    r"(?:o[\s-]?ring|packing|seal|gasket|part\s+number|nsn|p/?n\b)|"
    r"(?:o[\s-]?ring|packing|seal|gasket|part\s+number|nsn|p/?n\b)"
    r".{0,40}"
    r"(?:mil[\s-]?std(?:ard)?[\s-]?\d+[a-z]?|ms\s*\d{4,5})"
    r")"
)


def hard_to_source_from_free_docs(
    title: str = "",
    doc_text: str = "",
    *,
    delivery_location: str = "",
) -> str | None:
    """Post-PDF/portal free extract: catch hard-to-source + overseas ship-to.

    Title screen may miss these; once free doc text exists we re-check. Ignores
    common packaging MIL-STD boilerplate that appears in almost every DoD PDF.
    """
    title = str(title or "")
    head = str(doc_text or "")[:16000]
    # Strip packaging/marking standards so they do not trip mil-std rejects.
    scrubbed = _PACKAGING_MILSTD_RE.sub(" ", head)
    # Title first (high signal) — nicknames allowed here with Fort Apache guard.
    hit = hard_to_source_part_reason(title)
    if hit:
        return hit
    # Body: MDS / aircraft-part phrases only — no bare nicknames or lone B-2/P-8/E-3.
    air = _AIRCRAFT_MDS_BODY_RE.search(scrubbed)
    if air:
        return f"hard_to_source:{air.group(0).lower()[:80]}"
    hard = _DOC_HARD_PART_RE.search(scrubbed)
    if hard:
        return f"hard_to_source:{hard.group(0).lower()}"
    near = _DOC_MILSTD_NEAR_PART_RE.search(scrubbed)
    if near:
        return f"hard_to_source:{near.group(0).lower()[:80]}"
    overseas = overseas_shipping_reject_reason(
        title, delivery_location, scrubbed[:6000]
    )
    if overseas:
        return overseas
    return None


def overseas_shipping_reject_reason(*texts: Any) -> str | None:
    """Reject clear overseas / OCONUS-only ship-to. Domestic US PoP stays in."""
    blob = " ".join(str(t or "") for t in texts)
    if not blob.strip():
        return None
    hit = _OVERSEAS_SHIP_RE.search(blob)
    if not hit:
        return None
    matched = hit.group(0).lower()
    # APO/FPO/DPO and named OCONUS bases are hard rejects — ZIP-looking APO
    # codes must not count as a domestic US ship point.
    if _re.search(r"(?i)\b(apo|fpo|dpo|oconus|kadena|ramstein|yokota|misawa|osan)\b", matched):
        return f"overseas_shipping:{matched}"
    # If we also see a clear CONUS/US state ship point, do not hard-kill
    # (multi-destination buys with a domestic option).
    if _DOMESTIC_SHIP_RE.search(blob) and not _re.search(
        r"(?i)\boconus\s+only\b|\boverseas\s+only\b|\bno\s+conus\b",
        blob,
    ):
        return None
    return f"overseas_shipping:{matched}"


def excluded_scope_reason(*texts: Any) -> str | None:
    """Owner commodity scope: commercial OK; no hard-to-source, chem/fuel, overseas-only."""
    blob = " ".join(str(t or "") for t in texts)
    hard = hard_to_source_part_reason(blob)
    if hard:
        return hard
    overseas = overseas_shipping_reject_reason(blob)
    if overseas:
        return overseas
    if _FUEL_HARDWARE_RE.search(blob):
        # Hardware titles may still mention "fuel" — only kill true chemicals here.
        m = _re.search(
            r"(?i)("
            r"\bchemicals?\b|\bherbicides?\b|\bpesticides?\b|\binsecticides?\b|"
            r"\bfungicides?\b|\bfertilizers?\b|\bdisinfectants?\b|\bsanitizers?\b|"
            r"\bsolvents?\b|\bdegreasers?\b|\bchlorine\b|\banhydrous\s+ammonia\b|"
            r"\bsodium\s+hypochlorite\b|\bcleaning\s+chemicals?\b"
            r")",
            blob,
        )
        if m:
            return f"excluded_scope:{m.group(0).lower()}"
        return None
    m = _EXCLUDED_SCOPE_RE.search(blob)
    if m:
        return f"excluded_scope:{m.group(0).lower()}"
    return None

# Product Service Codes commonly used for supply (not exhaustive).
PRODUCT_PSC_PREFIXES: tuple[str, ...] = (
    "10",
    "12",
    "13",
    "15",
    "16",
    "17",
    "18",
    "19",
    "20",
    "22",
    "23",
    "24",
    "25",
    "26",
    "28",
    "29",
    "30",
    "31",
    "32",
    "34",
    "35",
    "36",
    "37",
    "38",
    "39",
    "40",
    "41",
    "42",
    "43",
    "44",
    "45",
    "46",
    "47",
    "48",
    "49",
    "51",
    "52",
    "53",
    "54",
    "55",
    "56",
    "58",
    "59",
    "60",
    "61",
    "62",
    "63",
    "65",
    "66",
    "67",
    "68",
    "69",
    "70",
    "71",
    "72",
    "73",
    "74",
    "75",
    "76",
    "77",
    "78",
    "79",
    "80",
    "81",
    "83",
    "84",
    "85",
    "87",
    "88",
    "89",
    "91",
    "93",
    "94",
    "95",
    "96",
    "99",
)

# Service / facilities NAICS that should not be the *default discovery set*
LEGACY_FACILITIES_SERVICE_NAICS: frozenset[str] = frozenset(
    {
        "561720",
        "561210",
        "561730",
        "561710",
        "562111",
        "561790",
        "561740",
        "562119",
        "561439",
        "541930",
        "811192",
        "238220",
        "562910",
        "484210",
        "484110",
        "492110",
        "711320",
        "532490",
        "561422",
    }
)

NOTICE_TYPES_BIDDABLE = ("o", "k", "p", "r")  # solicitation / combined / presolicitation / sources sought — filter later
NOTICE_TYPES_NON_BIDDABLE_FOR_QUOTE = frozenset(
    {"sources sought", "sources_sought", "rfi", "request for information", "presolicitation", "award notice", "award"}
)


def product_naics_from_env_or_default() -> list[str]:
    """Runtime NAICS list (classification signal / legacy targeted search).

    Products only: service, chemical, and perishable codes in
    ``EXCLUDED_NAICS_CODES`` are stripped from env lists and defaults alike.
    If NAICS_CODES is unset → product defaults.
    If NAICS_CODES is exclusively legacy facilities/services → replace with product defaults
    (operational defect correction). Mixed lists keep non-legacy codes and append products.
    """
    defaults = [c for c in PRODUCT_NAICS_CODES if c not in EXCLUDED_NAICS_CODES]
    raw = (os.getenv("NAICS_CODES") or "").strip()
    if not raw:
        return defaults
    parsed = [c.strip() for c in raw.split(",") if c.strip()]
    if not parsed:
        return defaults
    non_legacy = [
        c
        for c in parsed
        if c not in LEGACY_FACILITIES_SERVICE_NAICS and c not in EXCLUDED_NAICS_CODES
    ]
    if not non_legacy:
        return defaults
    # Prefer explicit product codes; append remaining non-legacy then fill from defaults
    seen = set(non_legacy)
    out = list(non_legacy)
    for c in defaults:
        if c not in seen:
            out.append(c)
            seen.add(c)
    return out


def discovery_config_snapshot() -> dict[str, Any]:
    codes = product_naics_from_env_or_default()
    env_raw = (os.getenv("NAICS_CODES") or "").strip()
    return {
        "naics_count": len(codes),
        "naics_sample": codes[:20],
        "env_naics_set": bool(env_raw),
        "env_was_legacy_facilities_only": bool(env_raw)
        and all(c.strip() in LEGACY_FACILITIES_SERVICE_NAICS for c in env_raw.split(",") if c.strip()),
        "product_psc_prefix_count": len(PRODUCT_PSC_PREFIXES),
        "note": "Discovery is broad; product eligibility and technical compliance are separate gates.",
        "railway_env_required": {
            "NAICS_CODES": ",".join(PRODUCT_NAICS_CODES[:40]) + ",...(full product list in product_discovery_config)",
            "RESEARCH_DAILY_BUDGET_USD": "1.0",
            "RESEARCH_PER_JOB_BUDGET_USD": "0.50",
            "RESEARCH_PER_USER_DAILY_BUDGET_USD": "1.0",
        },
        "do_not_auto_deploy": True,
    }


def looks_like_sources_sought_or_rfi(item: dict[str, Any]) -> bool:
    title = str(item.get("title") or "").lower()
    ptype = str(item.get("procurement_type") or item.get("ptype") or "").lower()
    sol = str(item.get("solicitation_number") or "").lower()
    blob = f"{title} {ptype} {sol}"
    if "sources sought" in blob or "source sought" in blob or "sources_sought" in sol:
        return True
    if "request for information" in blob or re_rfi(blob):
        return True
    if ptype in NOTICE_TYPES_NON_BIDDABLE_FOR_QUOTE:
        return True
    return False


def re_rfi(blob: str) -> bool:
    import re

    return bool(re.search(r"\brfi\b", blob))
