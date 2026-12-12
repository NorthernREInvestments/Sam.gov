"""Owner-approved NextBid search filters for live product discovery.

Current stack (one search call — no extras):
1) open=true
2) tradelines=commodities
3) sources=sam.gov when federal_only_mode (default); else state/local portals

After search (same credit, before get_opportunity): drop non-competitive notices
and obvious service titles — no extra API call.
"""

from __future__ import annotations

import re
from typing import Any

# Federal supplemental (SAM sheet is primary; NextBid finds open federal seats
# not already in the daily CSV / DB). DIBBS stays out until separately unlocked.
OWNER_FEDERAL_SOURCES = "sam.gov"

# Non-federal portals only — used when federal_only_mode is off.
# InstantMarkets omitted for now — can syndicate federal notices.
OWNER_NON_FEDERAL_SOURCES = "opengov,bonfire,planetbids,calprocure,publicpurchase"


def owner_discovery_sources() -> str:
    """Active NextBid ``sources`` filter for the current operating mode."""
    from m3.config import get_settings

    if bool(getattr(get_settings(), "federal_only_mode", True)):
        return OWNER_FEDERAL_SOURCES
    return OWNER_NON_FEDERAL_SOURCES


def owner_product_search_filters() -> dict[str, Any]:
    return {
        "open": "true",
        "tradelines": "commodities",
        "sources": owner_discovery_sources(),
    }


# Back-compat snapshot (tests / callers that read the constant). Prefer helpers.
OWNER_PRODUCT_SEARCH_FILTERS: dict[str, Any] = {
    "open": "true",
    "tradelines": "commodities",
    "sources": OWNER_FEDERAL_SOURCES,
}

# Not open competitive product bids — do not spend get_opportunity on these.
NON_COMPETITIVE_LISTING_RE = re.compile(
    r"(?i)\b("
    r"sole\s*source|single[\s-]*source|only\s+source|"
    r"request\s+for\s+exemption|notice\s+of\s+exemption|exemption\s+notice|"
    r"intent\s+to\s+(?:award|negotiate|sole)|notice\s+of\s+intent|"
    r"product\s+demo|request\s+for\s+product\s+demos?|demonstration\s+only|"
    r"brand\s+name\s+only|proprietary\s+purchase|"
    r"piggyback\s+only|cooperative\s+contract\s+use\s+notice|"
    r"informational\s+only|no\s+bids?\s+accepted"
    r")\b"
)

# Obvious service / labor / construction / lease titles — skip before get_opportunity.
# Keep narrow enough not to kill "Passenger Van", "Switch Vehicles", "Furniture".
SERVICE_LISTING_RE = re.compile(
    r"(?i)("
    r"\bservices\b|"
    r"\bstaffing\b|"
    r"\bjanitorial\s+services\b|"
    r"\bcustodial\s+services\b|"
    r"\bconsulting\b|"
    r"\bhelicopter\s+transport\b|"
    r"\btransport\s+services\b|"
    r"\bprofessional\s+services\b|"
    r"\bmanaged\s+services\b|"
    r"\bpest\s+control\s+services\b|"
    r"\bfire\s+protection\s+services\b|"
    r"\bsecurity\s+services\b|"
    r"\btraining\s+services\b|"
    r"\bmaintenance\s+services\b|"
    r"\brepair\s+services\b|"
    r"\binstallation\s+services\b|"
    r"\bsupport\s+services\b|"
    r"\bcleaning\s+services\b|"
    r"\brenovation|\broofing\b|\bpaving\b|\bdemolition\b|"
    r"\bconstruction\b|\bdesign[\s-]?build\b|"
    r"\blease\s+of\b|\brental\s+of\b|\bequipment\s+rental\b|"
    r"\bsoftware\s+license\b|\bsaas\b|"
    r"\binsurance\b|\bcall\s+center\b"
    r")"
)

# Must see a goods/supply signal before spending get_opportunity (unknown ≠ product).
PRODUCT_LISTING_HINT_RE = re.compile(
    r"(?i)\b("
    r"suppl(?:y|ies)|equipment|furniture|appliance|generator|pump|trailer|"
    r"golf\s*cart|ppe|glove|respirator|mower|tractor|signage|\bsigns?\b|"
    r"hardware|plumbing|electrical|hvac|medical|office\s+suppl|tools?\b|"
    r"materials?\b|commodit|vehicle|truck|van|pick[\s-]?up|parts?\b|uniforms?|"
    r"extinguisher|first\s+aid|paper\s+products?|"
    r"janitorial|custodial"
    r")\b"
)


def owner_product_search_params(*, page: int = 1, page_size: int = 25, sort: str = "posted") -> dict[str, Any]:
    """Search params. Default sort=posted so first pages are not all short-lead closings."""
    return {
        **owner_product_search_filters(),
        "page": page,
        "page_size": page_size,
        "sort": sort,
    }


def listing_non_competitive_reason(title: str, *, notice_type: str | None = None) -> str | None:
    """Return skip reason if listing is clearly not an open competitive bid."""
    blob = f"{title or ''} {notice_type or ''}".strip()
    if not blob:
        return None
    m = NON_COMPETITIVE_LISTING_RE.search(blob)
    if m:
        return f"non_competitive_listing:{m.group(0).lower()}"
    return None


def listing_service_title_reason(title: str, *, notice_type: str | None = None) -> str | None:
    """Return skip reason if listing title is an obvious service/labor buy."""
    blob = f"{title or ''} {notice_type or ''}".strip()
    if not blob:
        return None
    m = SERVICE_LISTING_RE.search(blob)
    if m:
        return f"service_title:{m.group(0).lower()}"
    return None


def listing_missing_product_hint_reason(title: str, *, notice_type: str | None = None) -> str | None:
    """Skip vague titles with no goods/supply signal — do not pay to find out."""
    blob = f"{title or ''} {notice_type or ''}".strip()
    if not blob:
        return "missing_product_hint:empty_title"
    if PRODUCT_LISTING_HINT_RE.search(blob):
        return None
    return "missing_product_hint"


def listing_excluded_scope_reason(title: str, *, notice_type: str | None = None) -> str | None:
    """Hard owner skip: chemicals / bulk fuels — do not spend get_opportunity."""
    from m3.research.product_discovery_config import excluded_scope_reason

    return excluded_scope_reason(title, notice_type)


def listing_skip_before_detail_reason(title: str, *, notice_type: str | None = None) -> str | None:
    """Pre-get_opportunity gate: scope, non-competitive, service, or no product hint."""
    return (
        listing_excluded_scope_reason(title, notice_type=notice_type)
        or listing_non_competitive_reason(title, notice_type=notice_type)
        or listing_service_title_reason(title, notice_type=notice_type)
        or listing_missing_product_hint_reason(title, notice_type=notice_type)
    )


def is_competitive_listing_candidate(title: str, *, notice_type: str | None = None) -> bool:
    """True only if we should spend a get_opportunity credit on this listing."""
    return listing_skip_before_detail_reason(title, notice_type=notice_type) is None
