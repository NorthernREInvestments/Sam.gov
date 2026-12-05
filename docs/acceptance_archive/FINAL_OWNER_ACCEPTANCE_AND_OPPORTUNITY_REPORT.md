# M3 Supply — Owner Acceptance & Operational Readiness

**Updated:** 2026-12-05 (GPT-10 calibration Worth-path fix)  
**Production URL:** https://app.m3supplyllc.com  
**Deployed commit:** `d4f555c` (historical keyword + unit-price derivation)  
**NextBid:** Locked (`NEXTBID_ENABLED=false`, `NEXTBID_EMERGENCY_STOP=true`)  
**OpenAI paid web_search:** Disabled  

This is the **single current** owner acceptance / deployment report.

### GPT-10 calibration (2026-12-05)

Root cause of 0/10 Worth was execution, not the gate: USAspending keywords used full titles/sol numbers (0 hits), solicitation numbers were treated as MPNs, and award-description quantities were never turned into unit prices.

After fix + re-value on production:
| Sol | Result |
|---|---|
| FA486127Q0003 (Keysight FieldFox ×2) | **Worth** — supported estimate ≈ **$115,610** |
| W912CH27QA005 (Snap-on scan tools ×4) | Value ≈ **$67,058** — still blocked on research-complete (OpenAI dual-pass / line items) |
| W912CH27RA053 (Miller welders) | Historical unit ≈ **$17.6k** — firm qty still missing |
| Others | Docs/FedConnect/identity gaps remain; no gate bypass |

---

## 1. Deployment status

| Item | Result |
|---|---|
| Deployment | **SUCCESS** — controlled production cutover |
| Application URL | https://app.m3supplyllc.com |
| Railway service | M3 Supply · Online · US West |
| Volume | `/data` on `sam.gov-volume` preserved (3.3 GB used) |
| Postgres | Online · separate volume |
| Rollback target | Prior SUCCESS deploy `33e0bbdc…` / commit `e3b06b5` |
| Infrastructure plan change | None |

---

## 2. Database & persistent storage backup

| Backup | Verification |
|---|---|
| Postgres logical dump | `_archives/pre_deploy_20261202/postgres_logical_*.sql.gz` — **40 tables**, **28,224** counted rows, SHA256 prefix `caa97757…`, manifest JSON written |
| Spend ledger | Preserved (`research_spend_events` committed total ≈ **$1.0668** — **not reset**) |
| Railway `/data` volume | Left mounted; not wiped across deploy |
| Local durable snapshot copy | Copied under `_archives/pre_deploy_20261202/local_data_snapshot/` (secondary) |

No production data reset. No synthetic fixtures written into production business tables for smoke.

---

## 3. Migrations

Additive only (`Base.metadata.create_all` + existing ALTERs on startup). No destructive migrations. Compatible with existing opportunity / supplier / spend records.

---

## 4. Railway configuration (verified)

| Setting | Production value |
|---|---|
| OpenAI daily / job / user-day | **$1.00 / $0.50 / $1.00** |
| `OPENAI_DAILY_USD_CAP` | 1.00 (legacy companion var) |
| Paid web search | **false** |
| NextBid | **disabled + emergency stop** |
| SAM federal discovery | **enabled** (existing API key preserved) |
| Product `NAICS_CODES` | **95 product codes** (was facilities-only `561720…` — corrected) |
| `PIEE_FETCH_ENABLED` | **false** |
| DLA live acquisition | Not activated |
| `M3_DISABLE_STARTUP_DISCOVERY` | **1** (no unrestricted startup harvest) |
| `SCHEDULER_ENABLED` | true (existing free-source schedule; some HTML sources error on missing `bs4`) |

Owner company policy + DB `ResearchBudgetPolicy` synced to the same ceilings. Temporary search filters remain independent of permanent policy.

---

## 5. Application startup & smoke tests (production)

| Check | Result |
|---|---|
| `/healthz` | **200** with new BUILD_ID |
| Login | OK |
| `/ops` | OK |
| `/ops/fulfillment` | OK after Jinja `items` hotfix |
| `/ops/command-center` | OK (no paid OpenAI invoked in smoke) |
| `/settings/company-policy` | OK — shows $350k exclusive, 20% GM, 6% financing, $1/$0.50 OpenAI |
| `/ops/suppliers` | OK |
| Opportunity fulfillment | OK (new SAM row + MARC350A) |
| Bid package workspace | OK — checklist, owner/manual language present |
| Auto-submit pathways | None — owner approval / manual submission safeguards intact |

Hotfix note: first deploy surfaced `TypeError` on `/ops/fulfillment` (`dict.items` method vs key). Fixed in `eb7802e` and redeployed successfully.

---

## 6. OpenAI spending (production)

| Metric | Value |
|---|---|
| Configured ceilings | **$1 / $0.50 / $1** |
| Today spent (app ledger at smoke) | **$0.00** |
| Cumulative committed (preserved) | **≈ $1.07** |
| Deploy smoke paid OpenAI | **None** |
| Bounded SAM run OpenAI | **$0.00** (triage reported openai_usd=0) |

---

## 7. NextBid lock

Verified production env: `NEXTBID_ENABLED=false`, `NEXTBID_EMERGENCY_STOP=true`. Zero new metered calls authorized or performed.

---

## 8. Bounded production SAM.gov discovery

| Metric | Result |
|---|---|
| Mode | Metadata-only (`read_docs=false`), **2** search API calls |
| Notices listed (pipeline) | 35 screened → kept **7** / trashed **28** |
| Opportunity rows before → after | **378 → 416** (Δ **+38**; includes promote/dedupe side-effects in shared DB) |
| SAM-sourced opportunities | **77** |
| PDF budget this run | No new downloads (`read_docs=false`); prior PDF used remained 49/250 |
| Sources-sought in recent sample | Classifier `sources_sought_like` **0** in sampled recent SAM rows |
| Unstated values | Dominant — belong in **value research**, not confirmed awards |

No speculative historical totals treated as confirmed current contract values.

---

## 9. Qualification snapshot (honest)

| Queue | Count / status |
|---|---|
| Genuinely quote-worthy (firm qty + supported >$350k + eligibility evidence) | **0** verified in production UI/DB stage fields |
| Stated estimated value > $350k | **1** |
| Value-unknown opportunities | **414** (research queues) |
| `readiness_stage` persisted | Mostly unset (`None`) on existing rows — stages compute on demand in bid/readiness paths |
| Bid-ready / submission-ready | **0** — correctly blocked without firm quotes / complete dual-pass |

Quote-worthy still does **not** require a firm supplier quote. Bid-ready does.

---

## 10. Scheduler

- Startup bulk discovery disabled (`M3_DISABLE_STARTUP_DISCOVERY=1`).
- Existing free-source scheduler remains enabled; several HTML portals log `ModuleNotFoundError: bs4` and fail closed for those sources (non-fatal to core app).
- Unrestricted bulk AI analysis remains off; OpenAI hard-capped at $1/day.

---

## 11. Outstanding operational limitations

- DIBBS / PIEE registration incomplete — authenticated automation off.
- Public DLA production acquisition not activated.
- Supplier catalogs still being obtained; `/ops/catalog` path not present (categories/suppliers used instead).
- Full dual-pass package reviews and submission-ready bids **not** re-verified live in this deploy (no paid OpenAI testing).
- Some free HTML scrapers lack `beautifulsoup4` in the production image.
- MARC350A remains historical extended-price research evidence only (2016; unknown qty; noncompetitive).

---

## 12. GPT-10 calibration audit (2026-12-05)

Independent screen of the Dec 3 SAM CSV (10 sols). Baseline audited before any status change; normal pipeline re-run without seeding GPT pricing.

| Result | Count |
|---|---|
| Imported | 10/10 |
| Worth Reviewing after independent research | **0/10** (correct under current evidence) |
| Docs retrieved after re-run | 8/10 (#4/#9 still SAM resource HTTP 400) |
| SAM PDF credits this pass | 52 (114→166 of 900) |

Material methodology bugs found and fixed in-code: SF-1449 `QUANTITY 22` false qty; bare `NTE` matching inside brand names (false $8.6M ceiling); boolean `"True"` written as quantity; dual-pass spin when OpenAI page budget paused. False values scrubbed on the calibration set. Open gaps: notice-level dedup, multi-line BOM parsing, title→MPN, commercial public-price depth, SAM 400 downloads. Evidence under `data/calibration_*_20261205.json`. Canvas: `calibration-gpt10-audit`.

## 13. Remaining owner actions

1. Review https://app.m3supplyllc.com `/ops` and value-research queues.
2. Decide whether to install `beautifulsoup4` for free HTML portals (optional dependency fix).
3. Authorize deeper PDF / dual-pass spend only per-opportunity within $1/day.
4. Continue supplier catalog intake for Sam sourcing.
5. Keep NextBid locked until a deliberate retain/cancel decision.
6. Deploy the calibration extraction fixes so production code matches the scrubbed data.

---

## 14. Rollback readiness

**Ready.** Prior image/commit documented in `docs/DEPLOYMENT.md`. DB backup + volume intact. Do not wipe `/data` on rollback.

---

## Bottom line

M3 is **live in controlled production** at https://app.m3supplyllc.com with restored **$1 / $0.50** OpenAI ceilings, product NAICS discovery, NextBid locked, and owner bid safeguards enforced. Bounded SAM discovery is feeding the canonical pipeline. No submission-ready large contract is claimed.
