"""Compare the page-loop planner with a single structured extract on local text.

Figures are application estimates from published token rates and the in-repo
planner. They are not an OpenAI invoice. Actual spend is whatever
``commit_spend`` records from response usage.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from m3.research.budget import MODEL_RATES
from m3.research.dual_pass_analysis import _estimate_job_usd


def _tokens(chars: int) -> int:
    return max(1, int(chars) // 4)


def structured_extract_usd(
    *,
    text_chars: int,
    output_tokens: int = 1500,
    model: str = "gpt-4o-mini",
) -> float:
    """One Responses call on already-extracted text. No web search. No second pass."""
    rates = MODEL_RATES.get(model) or MODEL_RATES["gpt-4o-mini"]
    input_tokens = _tokens(text_chars) + 800
    cost = (Decimal(input_tokens) / Decimal(1_000_000)) * rates[0]
    cost += (Decimal(output_tokens) / Decimal(1_000_000)) * rates[1]
    return float(round(cost, 4))


def explain_document_cost(*, pages: int, text_chars: int, model: str = "gpt-4o-mini") -> dict[str, Any]:
    """Why the $0.01 review figure and the $0.18–$0.32 plan figure differ."""
    planner_dual = _estimate_job_usd(pages=pages, dual=True)
    planner_single = _estimate_job_usd(pages=pages, dual=False)
    structured = structured_extract_usd(text_chars=text_chars, model=model)
    luna = structured_extract_usd(text_chars=text_chars, model="gpt-6-luna")
    return {
        "pages": pages,
        "text_chars": text_chars,
        "planner_dual_pass_usd": planner_dual,
        "planner_single_pass_usd": planner_single,
        "structured_text_usd": structured,
        "structured_model": model,
        "structured_gpt6_luna_usd": luna,
        "actual_usd": None,
        "actual_basis": "unset_until_response_usage_is_committed",
        "discrepancy": (
            "The ~$0.01 figure is one structured call on local text at mini-model "
            "token rates (about 4 characters per token, plus a short JSON answer). "
            "The $0.18–$0.32 figure is `_estimate_job_usd`: a flat $0.08 plus "
            "$0.012 per page, doubled when both passes run. That planner pads a "
            "page-by-page loop. It is not a measurement of one text extract. "
            "Local PDF text, a deterministic schedule parse, and a corpus-hash "
            "cache make the model call optional. A call that does run is billed "
            "from token usage on the existing $1 day and $0.50 job ceilings."
        ),
    }
