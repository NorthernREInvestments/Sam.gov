# Historical Product Matching

Code: `m3/research/historical_match.py`, `m3/research/historical_comparison_policy.py`

## Owner preference (exact preferred, not required)

Historical research is **mandatory to attempt**. An exact historical award is **not** required to complete research or advance to Ready for Quote.

1. Exact manufacturer / model / part with comparable quantities  
2. Exact product with different purchase quantities  
3. Technically equivalent products from other manufacturers  
4. Closely comparable products with documented specification differences  
5. Similar government procurements with comparable scope  

Every comparison records award #/date/amount, quantity, unit $ (only when verified), winner, competing offers, similarities, material differences, install/services/freight inclusion, confidence, and source. Supply-only buys are not compared directly to install/service-inclusive awards without accounting for that difference. Prior award winners are excluded from supplier outreach. After documented limited search with no reliable awards → mark unavailable; do not fabricate; do not auto-reject.

## Match classes

| Class | Meaning |
| --- | --- |
| `EXACT_NSN_MATCH` | Same National Stock Number |
| `EXACT_MANUFACTURER_PART_NUMBER_MATCH` | Same manufacturer part number |
| `EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH` | Other verified identical identifier |
| `VERIFIED_BRAND_OR_EQUAL_MATCH` | Solicitation allows brand-or-equal and historical item satisfies |
| `VERIFIED_SPECIFICATION_MATCH` | Specs match with documented comparison |
| `GENERAL_MARKET_CONTEXT_ONLY` | Similar category/name only |
| `NO_RELIABLE_MATCH` | Unrelated or conflicting identifiers |

## Match reason (required)

Plain-language **why** (1–3 sentences). Shown on the opportunity page as “Why it matches.”  
Used later in bidding so humans/software can trust or discard the price.

Examples:

- Exact: “Same MPN ABC-123 on the 2024 award tab; configuration matches the solicitation.”
- Reject: “Historical MPN ABC-123A adds a revision suffix; not an exact match.”

## Deterministic overrides

When current and historical both have NSN or MPN, `classify_identifier_match` overrides model guesses for exact vs none.

## Packaging

Never assume case/pack counts. `packaging_conversion_supported` requires an explicit pack quantity before case→each conversion.
