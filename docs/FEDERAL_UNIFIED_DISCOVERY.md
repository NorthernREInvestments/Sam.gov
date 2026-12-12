# Federal Unified Discovery — SAM + NextBid + FedSift

**Status:** Permanent operating standard  
**Canonical code:** `m3/research/federal_intake.py`, `m3/research/fedsift_client.py`, `m3/research/nextbid_offline_promote.py`, `m3/research/sam_sheet.py`

## Objective

Integrate daily SAM uploads, NextBid, and FedSift into one federal discovery pipeline. Maximize opportunity coverage without paying for duplicate discovery, creating unnecessary database records, or increasing research costs.

## Source roles

| Source | Role |
|--------|------|
| **Daily SAM CSV uploads** | Primary discovery. Every uploaded opportunity gets preliminary screening and a recorded disposition. Retain original source info and which daily upload introduced the row (`raw_evidence.sam_upload_intro`). |
| **NextBid** | Supplemental discovery for federal opportunities missing from SAM uploads / M3 DB. Dedupe first; merge evidence on match; admit only true uniques into normal screening. Do not drop NextBid because SAM already uploads daily. |
| **FedSift** | Federal-only, read-only supplemental discovery **and** research (historical awards, prior winners, competition, supplemental pricing, gap-find). **Not** a qualification authority. |

## Deduplication (before paid work)

Identity match order (see `find_canonical_federal_opportunity`):

1. Exact `external_key`
2. Cross-source keys (`sam:` / `nextbid:` / `fedsift:` + notice ID or solicitation number)
3. `Opportunity.solicitation_number` (exact, then normalized)
4. Notice ID on `raw_evidence` / `source_refs`

On match: **do not create another opportunity**. Merge `source_refs`, attachments/evidence, and stamp `federal_pipeline`. On conflict: flag `source_conflicts`; official government solicitation (SAM) is controlling.

Admit path: `admit_or_merge_federal_notice` (FedSift live admit; NextBid promote uses the same finder).

## Unified research pipeline

```
Daily SAM Uploads + NextBid + FedSift
                 ↓
          Deduplication
                 ↓
          Canonical Record
                 ↓
          Preliminary Screening
                 ↓
          Worth Investigating
                 ↓
          In Pipeline
                 ↓
          Complete Research Audit
                 ↓
          Ready for Quote
```

No source gets a separate qualification standard. Research-complete requirements are identical regardless of origin.

## FedSift constraints

- Read-only MCP (bearer PAT). Write / compliance / auto-AI tools blocked.
- Scores, NAICS profiles, and automated assessments stored as `fedsift_advisory` only — never gate screening, Worth, or Quote Ready.
- M3 independently evaluates the official solicitation, eligibility, specs, delivery, suppliers, and profitability.
- Historical pricing uses strongest evidence from FedSift, USAspending, and SAM; unknown stays unknown (never fabricate).

## Cost and safety

- NextBid: credit limits, daily/monthly tracking, cache, dedupe-before-calls, attachment reuse, rate/retry controls, emergency stop. **Remain locked until separate owner unlock.**
- FedSift: read-only, conservative local rate awareness (60/min · 1000/day), targeted searches, no unrestricted auto-research. Production access only when `FEDSIFT_ENABLED` + `FEDSIFT_API_TOKEN` are set (owner already authorized).
- Planning budget figures ($3/day, $75–$100/month target, $100 monthly hard ceiling) are **not** authorization to change live spend.
- Do not remove Railway PAUSE or raise OpenAI ceilings without separate owner approval.

## Success criteria

1. Process every daily SAM upload.
2. Identify opportunities missing from those uploads through NextBid (when unlocked).
3. Identify additional opportunities through FedSift.
4. Avoid duplicate opportunity records.
5. Preserve useful supplemental information from all three sources.
6. Keep all opportunities in one qualification and research pipeline.
7. Complete research before advancing to Ready for Quote.
