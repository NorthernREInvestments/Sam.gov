"""Authoritative M3 Owner Commercial Qualification Rules (Option B Policy).

Encodes the 10 locked-in owner business rule rulings confirmed on 2026-12-18.
No new thresholds, hard margin requirements, or unsupported screening
disqualifiers may be added here without explicit owner approval.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

# --- Locked-in Owner Business Rule Constants (2026-12-18) ---------------------

# Rule 1: Unrestricted federal solicitations are acceptable; Small Business set-asides preferred.
UNRESTRICTED_FEDERAL_ACCEPTABLE = True
SMALL_BUSINESS_SET_ASIDE_PREFERENCE = True

# Rule 2: Four calendar days minimum remaining before bid close for newly screened opportunities.
MIN_CALENDAR_DAYS_BEFORE_CLOSE = 4

# Rule 3: Verified mandatory origin inspection or first article testing disqualifies.
# (Must be verified from full solicitation context — never bare clause-menu mention.)
VERIFIED_MANDATORY_ORIGIN_INSPECTION_DISQUALIFIES = True
VERIFIED_MANDATORY_FAT_DISQUALIFIES = True

# Rule 4 & 5: JCP/DD2345/restricted TDP and mandatory PIEE remain on owner-action hold.
HOLD_KIND_NONE = "none"
HOLD_KIND_NEEDS_M3_INVESTIGATION = "needs_m3_investigation"
HOLD_KIND_OWNER_ACTION = "hold_owner_action"

# Rule 6: Normal authorized reseller acceptable; prohibited dealer licensing is not.
NORMAL_AUTHORIZED_RESELLER_ACCEPTABLE = True
PROHIBITED_DEALER_LICENSE_DISQUALIFIES = True

# Rule 7: Require firm guaranteed purchase quantities; IDIQ estimates/ceilings != guaranteed revenue.
REQUIRE_FIRM_GUARANTEED_QUANTITIES = True
IDIQ_ESTIMATES_COUNT_AS_GUARANTEED = False

# Rule 8: Preserve $3,000 projected pre-tax profit minimum for standard Bid-Ready.
# Do NOT introduce a hard 20% gross margin requirement without separate owner approval.
BID_READY_PRETAX_PROFIT_MIN_USD = Decimal("3000")
HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED = False

# Rule 9: Contract value is prioritization only; unknown value -> investigate, never reject.
# Preserve future Track A (larger financed) and Track B (smaller supplier-credit) without
# inventing hard value or profit thresholds.
CONTRACT_VALUE_IS_PRIORITIZATION_ONLY = True
TRACK_A_FINANCED_HARD_FLOOR_USD: Decimal | None = None
TRACK_B_CREDIT_HARD_FLOOR_USD: Decimal | None = None

# Rule 10: Initial contracts must require $0 owner cash before government payment;
# verify financing / supplier credit separately from estimated profit.
MAX_OWNER_CASH_BEFORE_GOV_PAYMENT_USD = Decimal("0")

# --- Locked-in Operational Spend & Retry Ceilings -----------------------------
OPENAI_PREFERRED_DAILY_USD = Decimal("1.50")
OPENAI_ABSOLUTE_DAILY_USD = Decimal("2.00")
OPENAI_MONTHLY_CEILING_USD = Decimal("60.00")
SAM_KEYED_DAILY_LIMIT = 100
MAX_DOC_ACQUISITION_RETRIES = 3


_SET_ASIDE_PROGRAMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hubzone", re.compile(r"(?i)hub\s*zone")),
    ("edwosb", re.compile(r"(?i)\bEDWOSB\b|economically\s+disadvantaged\s+wom")),
    ("wosb", re.compile(r"(?i)\bWOSB\b|women[\s-]owned")),
    ("sdvosb", re.compile(r"(?i)\bSDVOSB\b|service[\s-]disabled")),
    ("vosb", re.compile(r"(?i)\bVOSB\b|veteran[\s-]owned")),
    ("8a", re.compile(r"(?i)\b8\s*\(\s*a\s*\)|\b8a\b")),
    ("indian_small_business", re.compile(r"(?i)indian\s+small\s+business|\bISBEE\b|\bIEE\b")),
    ("small_business", re.compile(r"(?i)small\s+business|\bFAR\s*19\.5\b|\bSBA\b")),
)

_UNRESTRICTED_RE = re.compile(
    r"(?i)^(?:none|n/?a|no\s+set[\s-]?aside|full\s+and\s+open|unrestricted)\b"
)


def _default_business_date() -> date:
    """Default operating business date in America/Denver (matching M3 budget day)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/Denver")).date()
    except Exception:
        return datetime.now(timezone.utc).date()


def calendar_days_remaining(
    deadline_at: datetime | date | None,
    *,
    reference_date: date | None = None,
) -> int | None:
    """Whole calendar days between ``reference_date`` (default today America/Denver) and deadline date.

    Explicit ``reference_date`` lets validation distinguish historical screening
    replay (e.g. as of 2026-12-17) from currently actionable solicitations (today).
    """
    if deadline_at is None:
        return None
    ref = reference_date or _default_business_date()
    dl_date = deadline_at.date() if isinstance(deadline_at, datetime) else deadline_at
    return (dl_date - ref).days


def classify_set_aside(
    set_aside_text: str | None,
    *,
    held_programs: set[str] | None = None,
) -> dict[str, Any]:
    """Classify set-aside under Owner Rule 1 without unsupported rejection.

    - Small Business set-asides -> acceptable + preferred (priority bonus).
    - Unrestricted / Full & Open / blank -> acceptable (no preference bonus).
    - Restricted programs M3 does not hold -> flagged for verification/hold
      (not blindly hard-rejected from a listing string alone).
    """
    text = str(set_aside_text or "").strip()
    if not text:
        return {
            "category": "unspecified",
            "acceptable": True,
            "preferred": False,
            "requires_verification": True,
            "program": None,
            "raw": "",
        }
    if _UNRESTRICTED_RE.search(text):
        return {
            "category": "unrestricted_federal",
            "acceptable": UNRESTRICTED_FEDERAL_ACCEPTABLE,
            "preferred": False,
            "requires_verification": False,
            "program": "unrestricted",
            "raw": text,
        }

    matched_program = next((name for name, rx in _SET_ASIDE_PROGRAMS if rx.search(text)), None)
    if matched_program == "small_business":
        return {
            "category": "small_business_set_aside",
            "acceptable": True,
            "preferred": SMALL_BUSINESS_SET_ASIDE_PREFERENCE,
            "requires_verification": False,
            "program": "small_business",
            "raw": text,
        }

    if matched_program is not None:
        held = held_programs
        if held is None:
            try:
                from m3.config import get_settings

                held = {
                    p.strip().lower()
                    for p in str(get_settings().m3_set_aside_eligibility or "").split(",")
                    if p.strip()
                }
            except Exception:
                held = {"small_business"}
        if matched_program in held:
            return {
                "category": "held_set_aside_program",
                "acceptable": True,
                "preferred": True,
                "requires_verification": False,
                "program": matched_program,
                "raw": text,
            }
        return {
            "category": "restricted_program_unheld",
            "acceptable": False,
            "preferred": False,
            "requires_verification": True,
            "program": matched_program,
            "raw": text,
        }

    return {
        "category": "ambiguous_set_aside",
        "acceptable": True,
        "preferred": False,
        "requires_verification": True,
        "program": None,
        "raw": text,
    }


def owner_rules_snapshot() -> dict[str, Any]:
    """Serializable summary of the active owner business rules."""
    return {
        "unrestricted_federal_acceptable": UNRESTRICTED_FEDERAL_ACCEPTABLE,
        "small_business_preference": SMALL_BUSINESS_SET_ASIDE_PREFERENCE,
        "min_calendar_days_before_close": MIN_CALENDAR_DAYS_BEFORE_CLOSE,
        "verified_mandatory_origin_inspection_disqualifies": VERIFIED_MANDATORY_ORIGIN_INSPECTION_DISQUALIFIES,
        "verified_mandatory_fat_disqualifies": VERIFIED_MANDATORY_FAT_DISQUALIFIES,
        "jcp_dd2345_restricted_tdp_action": HOLD_KIND_OWNER_ACTION,
        "mandatory_piee_action": HOLD_KIND_OWNER_ACTION,
        "normal_authorized_reseller_acceptable": NORMAL_AUTHORIZED_RESELLER_ACCEPTABLE,
        "prohibited_dealer_license_disqualifies": PROHIBITED_DEALER_LICENSE_DISQUALIFIES,
        "require_firm_guaranteed_quantities": REQUIRE_FIRM_GUARANTEED_QUANTITIES,
        "idiq_estimates_count_as_guaranteed": IDIQ_ESTIMATES_COUNT_AS_GUARANTEED,
        "bid_ready_pretax_profit_min_usd": float(BID_READY_PRETAX_PROFIT_MIN_USD),
        "hard_gross_margin_requirement_enforced": HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED,
        "contract_value_is_prioritization_only": CONTRACT_VALUE_IS_PRIORITIZATION_ONLY,
        "max_owner_cash_before_gov_payment_usd": float(MAX_OWNER_CASH_BEFORE_GOV_PAYMENT_USD),
        "openai_preferred_daily_usd": float(OPENAI_PREFERRED_DAILY_USD),
        "openai_absolute_daily_usd": float(OPENAI_ABSOLUTE_DAILY_USD),
        "openai_monthly_ceiling_usd": float(OPENAI_MONTHLY_CEILING_USD),
        "sam_keyed_daily_limit": int(SAM_KEYED_DAILY_LIMIT),
        "max_doc_acquisition_retries": int(MAX_DOC_ACQUISITION_RETRIES),
    }
