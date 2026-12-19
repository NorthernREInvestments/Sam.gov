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


# --- Shared PIEE Mandatory vs. Informational Classifier (Rule 5) --------------

_PIEE_MENTION_RE = re.compile(r"(?i)(?:piee\.eb\.mil|(?<![A-Za-z0-9])piee(?![A-Za-z0-9])|(?<![A-Za-z0-9])wawf(?![A-Za-z0-9]))")
_PIEE_MANDATORY_RE = re.compile(
    r"(?i)("
    r"mandatory[\s_-]+piee|"
    r"piee[\s_-]+(?:login|portal|account|submission|registration)[\s_-]+required|"
    r"(?:must|shall|required\s+to|only)\s+(?:be\s+)?(?:submit(?:ted)?|upload(?:ed)?|transmit(?:ted)?|respond(?:ed)?|access(?:ed)?|download(?:ed)?)\s+(?:via|through|in|on|using)\s+(?:the\s+)?piee|"
    r"proposals?\s+(?:must|shall)\s+be\s+submitted\s+(?:via|through|in|on)\s+piee|"
    r"quotes?\s+(?:must|shall)\s+be\s+submitted\s+(?:via|through|in|on)\s+piee|"
    r"solicitation\s+(?:is\s+)?available\s+only\s+(?:via|through|in|on)\s+piee|"
    r"piee[\s_-]+sol(?:icitation)?[\s_-]+module[\s_-]+(?:only|required|mandatory)|"
    r"login[\s_-]+required.*piee|piee.*login[\s_-]+required"
    r")"
)
_PIEE_INFORMATIONAL_RE = re.compile(
    r"(?i)("
    r"252\.232-7006|252\.232-7003|"
    r"\bwawf\b|wide\s+area\s+work\s*flow|"
    r"invoic(?:e|ing)\s+(?:via|through|in)\s+(?:piee|wawf)|"
    r"payment\s+instructions|"
    r"piee\.eb\.mil/(?:web/)?xhtml/unauth/(?:home|help|training|web/xhtml/help)|"
    r"(?:help|training|guide|tutorial|faq|info(?:rmational)?|optional)\b.*piee|"
    r"piee.*\b(?:help|training|guide|tutorial|faq|info(?:rmational)?|optional|invoic(?:e|ing)|wawf)\b"
    r")"
)


def classify_piee_reference(
    text_or_url: str | None,
    *,
    has_public_solicitation_docs: bool = False,
) -> dict[str, Any]:
    """Distinguish genuinely mandatory PIEE restrictions from informational PIEE/WAWF links.

    Returns:
      - ``mentioned``: bool
      - ``mandatory``: bool (True -> owner-action hold required)
      - ``informational``: bool (True -> non-blocking informational/invoicing reference)
      - ``reason``: machine-readable classification string
    """
    blob = str(text_or_url or "").strip()
    if not blob or not _PIEE_MENTION_RE.search(blob):
        return {
            "mentioned": False,
            "mandatory": False,
            "informational": False,
            "reason": "no_piee_reference",
        }
    if _PIEE_MANDATORY_RE.search(blob):
        return {
            "mentioned": True,
            "mandatory": True,
            "informational": False,
            "reason": "piee_mandatory_access_required",
        }
    if _PIEE_INFORMATIONAL_RE.search(blob):
        return {
            "mentioned": True,
            "mandatory": False,
            "informational": True,
            "reason": "informational_piee_or_wawf_reference",
        }
    # A PIEE solicitation link with NO public SAM solicitation files is a genuine portal blocker;
    # when public SAM solicitation files are already downloadable, a bare PIEE link without
    # mandatory submission language is informational until solicitation text confirms otherwise.
    if has_public_solicitation_docs:
        return {
            "mentioned": True,
            "mandatory": False,
            "informational": True,
            "reason": "informational_piee_link_public_docs_available",
        }
    return {
        "mentioned": True,
        "mandatory": True,
        "informational": False,
        "reason": "piee_login_required",
    }


# --- Food & Medical Tangible Product Guardrail (Step 4 / Rule Clarification) --

_TANGIBLE_FOOD_OR_MEDICAL_RE = re.compile(
    r"(?i)\b("
    r"dairy|milk|cheese|yogurt|butter|bread|bakery|bagel|bun|rolls?|"
    r"meat|beef|pork|poultry|chicken|fish|seafood|produce|fruit|vegetable|grocer(?:y|ies)|"
    r"national\s+menu|subsistence|food\s+(?:items?|products?|supply|supplies)|ration|mre|"
    r"radiopharmaceuticals?|pharmaceuticals?|medication|medicine|drug|vaccine|"
    r"medical\s+(?:supply|supplies|device|equipment|kit|instrument|consumable)|"
    r"surgical|syringe|catheter|glove|bandage|gauze|platelet|blood\s+storage|diagnostic\s+kit|"
    r"reagent|specimen|iv\s+bag|dental\s+(?:supply|supplies|equipment)"
    r")\b"
)
_PURE_SERVICE_OR_CONSTRUCTION_RE = re.compile(
    r"(?i)\b("
    r"maintenance\s+(?:and\s+repair\s+)?services?|"
    r"repair\s+services?|service\s+agreement|full[- ]service\s+maintenance|"
    r"preventive\s+maintenance|calibration\s+services?|load\s+bank\s+testing|"
    r"testing\s+services?|inspection\s+services?|janitorial|custodial|groundskeeping|"
    r"landscaping|trash\s+removal|waste\s+disposal|security\s+guard|staffing|"
    r"consulting\s+services?|training\s+services?|water\s+treatment\s+services?|"
    r"elevator\s+maintenance|construction\s+services?|renovation|roofing|paving|demolition"
    r")\b"
)


def is_tangible_food_or_medical_product(
    title: str | None,
    description: str | None = None,
    rationale: str | None = None,
) -> bool:
    """Return True when solicitation describes physical food/medical goods (not pure services/construction)."""
    text = " ".join(str(x or "") for x in (title, description, rationale)).strip()
    if not text:
        return False
    if _PURE_SERVICE_OR_CONSTRUCTION_RE.search(str(title or "")):
        return False
    return bool(_TANGIBLE_FOOD_OR_MEDICAL_RE.search(text))


# --- Authoritative Consolidated 3-Stage Commercial Qualification Policy -------
# Stages:
#   1. PRELIMINARY_QUALIFICATION  (Step 3 — triage / prioritization)
#   2. RFQ_READINESS              (Step 4 — ready to send verified supplier RFQs; no firm quote yet)
#   3. FINAL_BID_READINESS        (Step 5+ — firm quote + >= $3,000 pre-tax profit + $0 owner cash)

QUAL_STAGE_PRELIMINARY = "PRELIMINARY_QUALIFICATION"
QUAL_STAGE_RFQ_READINESS = "RFQ_READINESS"
QUAL_STAGE_FINAL_BID_READINESS = "FINAL_BID_READINESS"

_ZIP5_RE = re.compile(r"\b\d{5}(?:-\d{4})?\b")


def evaluate_commercial_qualification(
    *,
    deadline_at: datetime | date | None = None,
    reference_date: date | None = None,
    set_aside: str | None = None,
    confirmed_unheld_set_aside: bool = False,
    is_tangible_product: bool | None = None,
    confirmed_pure_service_or_construction: bool = False,
    verified_mandatory_origin_inspection: bool = False,
    verified_mandatory_fat: bool = False,
    verified_prohibited_dealer_license: bool = False,
    mandatory_piee_required: bool = False,
    jcp_or_export_controlled: bool = False,
    preliminary_tier: str | None = None,
    # Comprehensive solicitation / RFQ readiness evidence
    solicitation_and_amendments_reviewed: bool = False,
    exact_product_identified: bool = False,
    firm_guaranteed_quantity: bool | None = None,
    verified_quantity_uom: bool = False,
    shipping_address_complete: bool = False,
    shipping_zip_code: str | None = None,
    delivery_timeline_verified: bool = False,
    pricing_benchmark_available: bool = False,
    estimated_pretax_profit_usd: float | None = None,
    verified_supplier_count: int = 0,
    target_supplier_count: int = 2,
    # Final Bid-Readiness evidence (distinct from RFQ Readiness!)
    firm_supplier_quote_on_file: bool = False,
    firm_projected_pretax_profit_usd: float | None = None,
    zero_owner_cash_verified: bool = False,
    financing_or_credit_track: str | None = None,
    compliance_all_verified: bool = False,
) -> dict[str, Any]:
    """Single authoritative commercial qualification evaluation under M3's 10 owner rules.

    Explicitly separates:
      - ``preliminary_qualification``
      - ``rfq_readiness`` (firm supplier quote NOT required)
      - ``final_bid_readiness`` (requires firm supplier quote + >= $3,000 pre-tax profit + $0 owner cash)

    Never invents a hard 20% gross margin rule, never auto-rejects on missing info,
    and treats contract value strictly as prioritization (Rule 9).
    """
    days_left = calendar_days_remaining(deadline_at, reference_date=reference_date)
    sa_info = classify_set_aside(set_aside)

    disqualifiers: list[str] = []
    owner_holds: list[str] = []

    if days_left is not None and days_left < MIN_CALENDAR_DAYS_BEFORE_CLOSE:
        disqualifiers.append(f"deadline_under_{MIN_CALENDAR_DAYS_BEFORE_CLOSE}_calendar_days:{days_left}d")
    if confirmed_pure_service_or_construction:
        disqualifiers.append("confirmed_pure_service_or_construction_not_product")
    if verified_mandatory_origin_inspection and VERIFIED_MANDATORY_ORIGIN_INSPECTION_DISQUALIFIES:
        disqualifiers.append("verified_mandatory_origin_inspection")
    if verified_mandatory_fat and VERIFIED_MANDATORY_FAT_DISQUALIFIES:
        disqualifiers.append("verified_mandatory_fat")
    if verified_prohibited_dealer_license and PROHIBITED_DEALER_LICENSE_DISQUALIFIES:
        disqualifiers.append("verified_prohibited_dealer_license")
    if confirmed_unheld_set_aside and sa_info.get("category") not in {
        "small_business_set_aside",
        "unrestricted_federal",
        "held_set_aside_program",
    }:
        disqualifiers.append(f"confirmed_unheld_restricted_set_aside:{sa_info.get('program') or 'restricted'}")

    if jcp_or_export_controlled:
        owner_holds.append("jcp_dd2345_or_export_controlled_tdp")
    if mandatory_piee_required:
        owner_holds.append("mandatory_piee_access_required")

    # --- Stage 1: Preliminary Qualification ---
    if disqualifiers:
        prelim_status = "disqualified"
    elif owner_holds:
        prelim_status = "hold_owner_action"
    elif preliminary_tier in {"HIGH_PRIORITY", "MEDIUM_PRIORITY"}:
        prelim_status = "qualified_for_comprehensive"
    elif preliminary_tier == "LOW_PRIORITY":
        prelim_status = "low_priority"
    else:
        prelim_status = "needs_investigation"

    # --- Stage 2: RFQ Readiness (firm supplier quote NOT required) ---
    rfq_missing: list[str] = []
    if not solicitation_and_amendments_reviewed:
        rfq_missing.append("complete_solicitation_and_amendment_review")
    if is_tangible_product is not True:
        rfq_missing.append("confirm_tangible_commercial_product")
    if not exact_product_identified:
        rfq_missing.append("exact_product_specifications_and_part_numbers")
    if firm_guaranteed_quantity is not True or not verified_quantity_uom:
        rfq_missing.append("verified_firm_guaranteed_quantity_and_uom")
    zip_ok = bool(shipping_zip_code and _ZIP5_RE.search(str(shipping_zip_code)))
    if not shipping_address_complete or not zip_ok:
        rfq_missing.append("complete_shipping_address_with_zip_code")
    if not delivery_timeline_verified:
        rfq_missing.append("required_delivery_timeline")
    pricing_advisory: str | None = None
    if not pricing_benchmark_available:
        pricing_advisory = (
            "No verified product-level historical or commercial pricing benchmark found yet — "
            "obtain >= 2 firm supplier quotes via RFQ to establish cost and profitability before bidding."
        )
    if int(verified_supplier_count or 0) < int(target_supplier_count or 2):
        rfq_missing.append(
            f"verified_suppliers_below_target:{int(verified_supplier_count or 0)}_of_{int(target_supplier_count or 2)}"
        )

    profit_floor = float(BID_READY_PRETAX_PROFIT_MIN_USD)
    prelim_profit_note: str | None = None
    if estimated_pretax_profit_usd is not None and float(estimated_pretax_profit_usd) < profit_floor:
        prelim_profit_note = (
            f"Preliminary estimated pre-tax profit (${float(estimated_pretax_profit_usd):,.2f}) is below "
            f"${profit_floor:,.0f} Bid-Ready target — verify supplier pricing before bidding."
        )

    if disqualifiers:
        rfq_status = "disqualified"
    elif owner_holds:
        rfq_status = "hold_owner_action"
    elif not rfq_missing:
        rfq_status = "rfq_ready"
    else:
        rfq_status = "needs_investigation"

    # --- Stage 3: Final Bid Readiness (firm quote + >= $3,000 pre-tax profit + $0 owner cash) ---
    bid_missing: list[str] = list(rfq_missing)
    if not firm_supplier_quote_on_file:
        bid_missing.append("firm_written_supplier_quote")
    if firm_projected_pretax_profit_usd is None:
        bid_missing.append("verified_projected_pretax_profit_from_firm_quote")
    elif float(firm_projected_pretax_profit_usd) < profit_floor:
        bid_missing.append(
            f"projected_pretax_profit_below_{int(profit_floor)}_usd:{float(firm_projected_pretax_profit_usd):.2f}"
        )
    if not zero_owner_cash_verified:
        bid_missing.append("verified_zero_owner_cash_financing_or_supplier_credit")
    if not compliance_all_verified:
        bid_missing.append("all_mandatory_compliance_requirements_verified")

    if disqualifiers:
        bid_status = "disqualified"
    elif owner_holds:
        bid_status = "hold_owner_action"
    elif not bid_missing:
        bid_status = "bid_ready"
    elif rfq_status == "rfq_ready":
        bid_status = "awaiting_supplier_quotes_and_financing"
    else:
        bid_status = "not_ready"

    return {
        "policy_version": "owner_rules_consolidated_v1_20261218",
        "calendar_days_remaining": days_left,
        "set_aside": sa_info,
        "disqualifiers": disqualifiers,
        "owner_holds": owner_holds,
        "hard_gross_margin_enforced": HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED,
        "bid_ready_pretax_profit_min_usd": profit_floor,
        "max_owner_cash_before_gov_payment_usd": float(MAX_OWNER_CASH_BEFORE_GOV_PAYMENT_USD),
        "financing_or_credit_track": financing_or_credit_track or "unknown_investigate",
        "stages": {
            QUAL_STAGE_PRELIMINARY: {
                "status": prelim_status,
                "preliminary_tier": preliminary_tier,
            },
            QUAL_STAGE_RFQ_READINESS: {
                "status": rfq_status,
                "rfq_ready": rfq_status == "rfq_ready",
                "missing_requirements": rfq_missing,
                "pricing_evidence_verified": bool(pricing_benchmark_available),
                "pricing_advisory": pricing_advisory,
                "preliminary_profit_note": prelim_profit_note,
                "verified_supplier_count": int(verified_supplier_count or 0),
                "target_supplier_count": int(target_supplier_count or 2),
            },
            QUAL_STAGE_FINAL_BID_READINESS: {
                "status": bid_status,
                "bid_ready": bid_status == "bid_ready",
                "missing_requirements": bid_missing,
            },
        },
        # Convenience top-level flags
        "overall_status": (
            "disqualified"
            if disqualifiers
            else (
                "hold_owner_action"
                if owner_holds
                else (
                    "bid_ready"
                    if bid_status == "bid_ready"
                    else ("rfq_ready" if rfq_status == "rfq_ready" else "needs_investigation")
                )
            )
        ),
    }
