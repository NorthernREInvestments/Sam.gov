# Historical Research Workflow (on demand)

Historical pricing is **optional**. Missing history → `UNKNOWN`. Do not block evaluation solely because awards were not found.

Canonical code: `run_historical_award_research` (`m3/research/engine.py`), `historical_match.py`, `historical_usaspending.py`, `auto_pipeline.sync_historical_pricing_into_opportunity`, commercial panel, opportunity detail UI.

## SAM.gov allowance (hard rule)

Active solicitation document retrieval owns the SAM Opportunities API / PDF budget.

Historical pricing **must not** spend those credits by default. Free channels first; `hist_sam_api_enabled` stays false until the owner explicitly unlocks after free alternatives are exhausted. Status stamp when blocked: `sam_api_blocked_pending_owner_approval`.

## When it starts

Only for an **active** opportunity with enough product identity to search (title + MPN/NSN when available).  
Do not scrape unrelated histories in the background. Scheduler stays off for historical jobs.

## Free-first quantity / unit-price chain

Search by exact MPN, NSN, solicitation #, award #, description, agency, prior awardee. Same agency is not required.

1. Existing opportunity evidence + cached archive hits.
2. USAspending award description / detail / modifications (free).
3. Cached falextract Description qty (already retained hits — no bulk re-download).
4. Public SAM.gov notice HTML via cached notice links (no API key).
5. DIBBS procurement history — only when separately unlocked.
6. State/local bid tabs and other free agency archives already in the allowlist.
7. **Only with owner approval:** metered SAM Opportunities API / PDF for a specific historical notice.

Then: verify identity, awarded qty, UoM, configuration, award scope → unit $ = award total ÷ verified discrete qty. Persist via `sync_historical_pricing_into_opportunity` so valuation actually uses the price.

Jobs: `hist-revalue` (use prices we already have), `hist-free-qty` (free lookups only), `hist-archive-qty` (stream/hits; no Opportunities API).

## Steps

1. **Understand current solicitation** — products, MPN/NSN, qty, UoM, delivery (existing SOP / AI read). Current firm qty × hist unit $ is how contract value is formed.
2. **Select sources** — free-first list above. Do not blindly hit every source; no bulk historical dumps.
3. **Targeted search** — exact NSN → MPN → model → description. Prefer free structured APIs.
4. **Retrieve only relevant evidence** — award notice, tab, PO, catalog schedule. No archive dumps.
5. **OpenAI comprehension** — read retrieved text; emit `match_class` + **`match_reason`** (why it matches / doesn’t) + `pricing_type`.
6. **Verify comparison** — deterministic ID overrides when both sides have NSN/MPN (`classify_identifier_match`).
7. **Apply** — rebuild pricing profile + re-run value research; commercial evidence uses unit price only when relevance is not `MARKET_CONTEXT_ONLY` / `UNUSABLE`.
8. **Stop** — enough verified/qualified evidence, or free sources exhausted → finish (SAM API still requires owner unlock). Empty list is success with UNKNOWN.

## Stopping conditions

- At least one `VERIFIED_COMPARABLE` or `QUALIFIED_COMPARABLE` unit price for the line(s) in scope, **or**
- No remaining qualified free sources without login/CAPTCHA/paid spend, **or**
- Owner budget / OpenAI monthly comfort band exhausted for the period.

## OpenAI role

Research + comprehension + **match explanation**. Never invent awards. Every unit price must cite a retrieved source URL/document.
