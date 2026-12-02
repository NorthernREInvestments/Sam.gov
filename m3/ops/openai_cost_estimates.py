"""Planning estimates for OpenAI document analysis under current ceilings.

These are deterministic planning figures — not invoices. Actual spend is metered
separately. Budget exhaustion must pause work; never skip, truncate, or false-pass.
"""

from __future__ import annotations

from typing import Any

from m3.policy.owner_settings import load_owner_settings


# Conservative planning assumptions (USD) for gpt-class analysis under current models.
# Owner may raise ceilings via company policy before serious bidding ops.
PER_PAGE_PASS1_USD = 0.008
PER_PAGE_PASS2_USD = 0.006
HISTORICAL_RESEARCH_JOB_USD = 0.12
BID_EDITORIAL_REVIEW_USD = 0.18
COMMERCIAL_ANALYSIS_USD = 0.08
BASE_SOLICITATION_OVERHEAD_USD = 0.05


def estimate_solicitation_analysis(*, pages: int = 40, documents: int = 4) -> dict[str, Any]:
    pass1 = pages * PER_PAGE_PASS1_USD + BASE_SOLICITATION_OVERHEAD_USD
    return {
        "scenario": "complete_solicitation_analysis_pass1",
        "pages": pages,
        "documents": documents,
        "estimated_usd": round(pass1, 4),
        "note": "Every page; budget pause if ceiling hit — never false-complete.",
    }


def estimate_independent_verification(*, pages: int = 40) -> dict[str, Any]:
    cost = pages * PER_PAGE_PASS2_USD + 0.03
    return {
        "scenario": "independent_second_pass_verification",
        "pages": pages,
        "estimated_usd": round(cost, 4),
        "note": "Must catch intentional first-pass omissions; separate from pass1 budget accounting.",
    }


def estimate_historical_award_research() -> dict[str, Any]:
    return {
        "scenario": "historical_award_research",
        "estimated_usd": HISTORICAL_RESEARCH_JOB_USD,
        "note": "Interpretation of free-source evidence; paid web_search remains locked unless authorized.",
    }


def estimate_bid_prep_editorial() -> dict[str, Any]:
    return {
        "scenario": "bid_preparation_and_editorial_review",
        "estimated_usd": BID_EDITORIAL_REVIEW_USD + COMMERCIAL_ANALYSIS_USD,
        "note": "Draft language only; owner reviews, signs, and submits manually.",
    }


def estimate_daily_batch(*, solicitations: int, pages_each: int = 40) -> dict[str, Any]:
    settings = load_owner_settings()
    daily = float(settings.get("openai_daily_budget_usd") or 1.0)
    per_job = float(settings.get("openai_per_job_budget_usd") or 0.50)
    unit = (
        estimate_solicitation_analysis(pages=pages_each)["estimated_usd"]
        + estimate_independent_verification(pages=pages_each)["estimated_usd"]
        + estimate_historical_award_research()["estimated_usd"]
        + estimate_bid_prep_editorial()["estimated_usd"]
    )
    total = unit * solicitations
    jobs_fit = int(daily // max(unit, 0.01)) if unit else 0
    return {
        "solicitations": solicitations,
        "pages_each": pages_each,
        "estimated_usd_per_solicitation": round(unit, 4),
        "estimated_usd_total": round(total, 4),
        "openai_daily_budget_usd": daily,
        "openai_per_job_budget_usd": per_job,
        "fits_current_daily_ceiling": total <= daily,
        "approx_solicitations_per_day_at_ceiling": jobs_fit,
        "pause_behavior": "Budget exhaustion pauses affected analysis; unrelated ops continue; progress checkpointed.",
    }


def planning_snapshot() -> dict[str, Any]:
    return {
        "complete_solicitation_analysis": estimate_solicitation_analysis(),
        "independent_second_pass": estimate_independent_verification(),
        "historical_award_research": estimate_historical_award_research(),
        "bid_prep_editorial": estimate_bid_prep_editorial(),
        "batch_10": estimate_daily_batch(solicitations=10),
        "batch_20": estimate_daily_batch(solicitations=20),
        "batch_50": estimate_daily_batch(solicitations=50),
        "hard_rules": [
            "Never skip information because of API limits",
            "Never truncate documents and treat as complete",
            "Never falsely pass a requirement on budget exhaustion",
            "Pause + checkpoint; resume without re-buying completed work",
        ],
        "ceilings_editable_by_primary_owner": True,
        "calculation_authority": "m3.ops.openai_cost_estimates",
    }
