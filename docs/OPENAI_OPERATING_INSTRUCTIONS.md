# OpenAI Operating Instructions

Canonical ceilings and tool responsibilities for M3 research / command-center AI.

## Ceilings (absolute — not targets)

| Limit | Default |
|---|---:|
| Daily | **$1.00** |
| Per-job | **$0.50** |
| Per-user daily | **$1.00** |
| Paid web_search | **Disabled** unless owner explicitly authorizes |
| Automatic budget increases | **Prohibited** |

Owner may raise ceilings only through the primary-owner company policy UI / audited settings write. Spending counters must not be reset to evade limits.

## What AI may do

- Analyze retrieved solicitation text (dual-pass) within budget.
- Interpret free-source historical evidence already retrieved.
- Draft bid narrative for owner review.
- Drive command-center tools that call authorized M3 functions.

## What AI must not do

- Skip pages, truncate packages, or mark incomplete requirements satisfied when budget pauses.
- Invent unit prices, firm supplier quotes, inventory, financing approval, or eligibility.
- Contact contracting officers or submit bids.
- Treat historical IDIQ ceilings or unrelated award totals as unit prices.
- Use paid web_search unless `openai_paid_web_search_authorized` is true.

## Budget behavior

1. Estimate before substantial jobs.
2. Reserve against remaining daily / per-job headroom (account for concurrent work).
3. On exhaustion: pause, preserve checkpoints/coverage, continue free work; resume later.
4. Meter actual token usage into `ResearchSpendEvent` (application estimate — not invoice).

## Related modules

- `m3/config.py`, `m3/policy/owner_settings.py`, `m3/research/budget.py`
- `m3/research/dual_pass_analysis.py`, `m3/research/openai_client.py`
- `m3/research/command_center.py`, `m3/ops/openai_cost_estimates.py`
