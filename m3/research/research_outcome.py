"""Honest research outcome vocabulary — search ≠ research complete.

A completed search that found nothing is not the same as verified commercial
evidence. Pipeline steps must stamp one of these outcomes and only mark the
step "done" when appropriate.
"""

from __future__ import annotations

from typing import Any

# Canonical outcome codes (persist on channel evidence blobs).
USABLE_EVIDENCE = "usable_evidence"
SEARCH_NO_RESULTS = "search_complete_no_relevant_results"
PARTIAL = "partial"
TECH_FAILURE = "temporary_technical_failure"
ACCESS_RESTRICTED = "access_restricted"
MANUAL_REQUIRED = "manual_intervention_required"
NOT_ATTEMPTED = "not_attempted"

# Mark pipeline step complete (remove from outstanding) for these only.
_COMPLETE_OK = frozenset(
    {
        USABLE_EVIDENCE,
        SEARCH_NO_RESULTS,
        ACCESS_RESTRICTED,
        MANUAL_REQUIRED,
    }
)


def mark_complete_for_outcome(outcome: str | None) -> bool:
    """True when the pipeline may retire this step from outstanding."""
    return str(outcome or "") in _COMPLETE_OK


def stamp(
    payload: dict[str, Any],
    *,
    outcome: str,
    detail: str = "",
    usable: bool = False,
) -> dict[str, Any]:
    out = dict(payload or {})
    out["research_outcome"] = outcome
    out["research_usable"] = bool(usable)
    if detail:
        out["research_outcome_detail"] = str(detail)[:240]
    return out


def exact_match_classes() -> frozenset[str]:
    from m3.research.historical_match import (
        MATCH_BRAND_OR_EQUAL,
        MATCH_EXACT_ID,
        MATCH_EXACT_MPN,
        MATCH_EXACT_NSN,
        MATCH_SPEC,
    )

    return frozenset(
        {
            MATCH_EXACT_NSN,
            MATCH_EXACT_MPN,
            MATCH_EXACT_ID,
            MATCH_BRAND_OR_EQUAL,
            MATCH_SPEC,
        }
    )


def is_exact_or_verified_match(match_class: str | None) -> bool:
    from m3.research.historical_match import normalize_match_class

    return normalize_match_class(match_class) in exact_match_classes()


def is_market_context_only(match_class: str | None) -> bool:
    from m3.research.historical_match import MATCH_MARKET, MATCH_NONE, normalize_match_class

    cls = normalize_match_class(match_class)
    return cls in {MATCH_MARKET, MATCH_NONE} or "MARKET_CONTEXT" in cls
