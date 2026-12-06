# M3 Supply — Owner Acceptance & Operational Readiness

**Updated:** 2026-12-05 (historical unit prices from SAM public archives — working retrieval)  
**Production URL:** https://app.m3supplyllc.com  
**Four-phase flag:** `FOUR_PHASE_RESEARCH_ENABLED=true` (production)  
**NextBid:** Locked (`NEXTBID_ENABLED=false`, `NEXTBID_EMERGENCY_STOP=true`)  
**OpenAI paid web_search:** Disabled  
**OpenAI day ceiling:** **$1** (temporary $2 window expired 17:00 Denver)  
**Rollback:** set `FOUR_PHASE_RESEARCH_ENABLED=false` (immediate); prior Railway image redeployable  
**Build:** `20261205-hist-archive-qty` (prior live: `20261205-commercial-validation`)

This is the **single current** owner acceptance / deployment report.

### Historical unit prices — working method (2026-12-05)

**Source that works:** GSA public falextracts (daily + FY archived Contract Opportunities CSVs) — keyless, outside the Opportunities API 1-year window. CLIN/qty in Description → discrete qty → unit $ = award total ÷ qty.

**Validated new unit prices:**

| Current opp | Hist solicitation | Qty | Unit price | Evidence |
|---|---|---:|---:|---|
| SPRPA127QYA56 | SPRPA125QES64 | 3 EA | **$10,705.86** | [SAM notice](https://sam.gov/workspace/contract/opp/ed214dec68354e8c979778b3aa09f13e/view) |
| SPRMM126QGG82 | N0010425QQD32 | 3 EA | **$5,910.67** | [SAM notice](https://sam.gov/workspace/contract/opp/44699d2a8f6344b0b6c4fe8f64228aca/view) |
| SPRHA4-27-R-0034 | SPRHA4-26-R-0191 | 19 EA | **$24,577.32** | archive “19 EA of NSN…” |
| SPRHA4-27-R-0070 / R-0953 | SPRHA4-26-R-0482 | 26 EA | **$26,000.00** | archive “26 each of NSN…” |

Safeguards: heartbeats ≤10s, wall-clock per file, DB closed during scan, archive-only apply (no SAM API stalls). Reject ft/lbs as qty. Job: `hist-archive-qty`.

**Permanent architecture (owner 2026-12-05):** M3 is contract-driven research — not a historical warehouse. Stream/targeted retrieval by default; no permanent mirrors of SAM FY extracts. One-time owner-approved bulk download allowed to finish; then `hist-archive-cleanup` keeps hits + opportunity evidence and deletes raw CSVs.

### Commercial research validation (2026-12-05 night)

End-to-end validation on dual-pass-complete and high-evidence inventory. Objective: usable commercial evidence, not green checkmarks.

| Metric | Before validation pass | After (same DB) |
|---|---:|---:|
| Worth Reviewing | 4 | **2** (honest — false flags cleared) |
| research_complete | 33 | **30** (empty hist stubs no longer count) |
| Independent reseller signal | 92→108 | **118** |
| Usable historical unit prices | 4 | **3** |
| TD API price OK | 0 | **1** |
| Public commercial prices | 0–1 | **1** (e.g. Wynn Depot MPN `084921` = **$265.60** list) |
| dual_pass commercial_prices rows | 0–1 | **2** |
| Valued (estimated_value_min set) | 39 | **40** |

**Supplier truth:** TD SYNNEX auth/PA works (probe OK). Most researched MPNs return honest `product_not_in_catalog` (Keysight FieldFox options, many safety SKUs) — not a silent skip. Public site search now fetches pages; generic “Installation” false prices rejected; decimal/integer near-duplicates dropped.

**Worth blockers on dual-pass-complete non-Worth (top):** `research_not_complete`, `insufficient_commercial_evidence`, `award_basis_extraction_failed`, `value_unproven_above_worth_floor`, extraction failures — not lowered standards. Genuine exclusions (kosher food, regulated fuel, software-only) remain.

**Fixes shipped this pass:** wire `fetch_text` into auto supplier step; multi-MPN TD lookups; preserve prior historical awards on empty refresh; commercial step timeout 45s + heartbeat during wait (15s free timeout was aborting site search); manufacturer public search targets; USAspending detail quantity channel; skip SAM qty lookups when PDF budget exhausted.

**Tonight / tomorrow:** free concurrent commercial research continues under $1 OpenAI / 0 SAM. After SAM reset: validation hold (≥3 live OK) → docs → dual-pass → commercial ladder. No budget/standards/architecture changes.

### Owner evening verify (2026-12-05)

| Check | Finding |
|---|---|
| Worth Reviewing count | **5** still flagged (`W912CH27RA053`, `260237-002`, `FA486127Q0003`, `W912CH27QA005`, `617`). Transient “4” was reporting/filter noise (often `617` archived), not a code wipe of a legitimate fifth. |
| SAM PDF 900 today | Ledger used **900/900**. Last-500: **188 lists + 312 downloads**, **0 OK**. Live probe: **400** = `Download not available for links`; **401** = `User is not authorized` (restricted files — api_key does not help). Public files still 303→S3 unkeyed. |
| Root-cause fix | Classify before download; never download links; clearable access-restricted markers; circuit pause; unkeyed public list/download; post-reset validation hold; concurrent resource locks; gen kill-switch + no stale commit. |
| OpenAI ledger | Denver committed **$0.716**; snapshot today_spent **$0.946** (incl. reservations). |

Worth is flat because PDF credits were burned on link downloads + restricted-file 401s. Fresh SAM day with root-cause fix + validation hold is the capacity test.

### Research efficiency surgical fixes (2026-12-05 evening)

Deployed `20261205-research-efficiency`. Production reopen: **400** false completions reopened; **122** competitive rows reclassified → **85** independent_reseller_signal true / **91** with exact_or_verified_award_count (was 0/0 from match_class bug). USAspending cached; supplier site search on auto drain; catalog URLs no longer count as priced. Usable historical unit $ remains scarce until verified solicitation quantities exist (honest — totals are not unit prices).

### Post-deploy capacity (openai-roi → throughput fix) — measured vs corrected

Evidence: `data/postdeploy_capacity_20261205.json`, `data/postdeploy_doc_diagnose.json`.

**Metric correction:** day-average ~5.1 files/hr mixed pre-fix malfunction. Post-`20261205-openai-roi` (~23:07 UTC) window initially showed **0 new file downloads** while batches reported ~20 advances/12s — those advances were **FedConnect/external-portal terminals** (`downloaded_count=0`), not productive PDF capture.

| Metric | Post-deploy measurement | Notes |
|---|---|---|
| Files downloaded post-deploy (pre-fix window) | **0** | Portal terminals dominated queue head |
| Parallel probe | **20 contracts / 12s → 40 steps** | All sampled SPE* → `researched_external_portal` |
| Same-cohort OpenAI docs-read → research-complete | **18 → 4 (22%)** | Top blockers: award_basis / line_item / shipping extraction failed |
| Same-cohort → Worth | **1 / 18** | Standards held |
| Durable `actual_cost_usd` completes | **n≈0–1** | Field new; incomplete packages in window |
| Quiet-day unique inflow (excl. >500 bulk days) | **~41–166 distinct sols/day** | ≤100-create days ~18–59; Dec 2 discovery ~461 |
| Reopen not_worth lacking OpenAI | **Partial** | 7 `openai_coverage_pending` open; **25** still `not_worth` with docs blocker |

Throughput fixes in this build: skip dual-pass without local pages; parallel free commercial batch; healthz download/phase metrics; shorter idle after productive cycles. Economy model: **not activated**.

### OpenAI document-coverage absolute (2026-12-05) — audit + corrections

**Owner rule:** Deterministic extraction is assist-only. Every potentially viable product contract requires comprehensive OpenAI analysis of the solicitation package before documents-read / research-complete / Worth Reviewing.

**Production audit (10-contract benchmark)** — evidence `data/document_coverage_benchmark_10_20261205.json`:

| Sol | Docs extracted | Pages prepared now | Stored OpenAI pages analyzed | Documents-read (new gate) | Primary gap |
|---|---:|---:|---:|---|---|
| W912CH27RA053 | 5 | 77 | 0 (budget paused) | No | OpenAI not run; 1 doc excerpt-only |
| 89503227QWA000760 | 1 | 65 | none | No | OpenAI not run; prior path silently capped ~28k of ~162k chars |
| 89503227QWA000759 | 1 | 68 | 0 | No | OpenAI not run; same silent-cap class |
| 89503427QWA001352 | 0 | 0 | none | No | Empty / FedConnect |
| FA486127Q0003 | 2 | 2 (excerpt fallback) | 9/9 claimed | Yes (stale stamp) | Prior “9 pages” were synthetic chunks; full-file re-prep still needed on service volume |
| 36C24W27Q0015 | 2 | 43 | 0 | No | Budget paused at 0 analyzed |
| 47QMCA27Q0006 | partial of 16 | 65 | 0 | No | Several attachments unreadable (xlsx/empty); budget paused |
| W912NW27QA006 | 1 | 34 | 0 | No | Budget paused at 0 analyzed |
| 89503427QWA001354 | 0 | 0 | none | No | Empty package |
| W912CH27QA005 | 5 | 59 | 0 | No | Budget paused; some excerpt truncation |

**Summary:** 1/10 currently passes documents-read under stored stamps; 7/10 have prepared pages with **0** OpenAI pages analyzed; 2/10 empty packages. Prior loader silently dropped the majority of text on large PDFs (28k char / 40 “page” caps). Four-phase `verified_local_schedule` could previously satisfy documents-read without OpenAI — **removed**.

**Corrections shipped:** OpenAI-required gates; full-package page prep + coverage ledger; no silent segment/doc caps; reuse prior OpenAI analysis only when package content hash matches; opportunity detail coverage panel.

**Cost:** No durable per-contract `actual_cost_usd` on most benchmark rows (spend meta rarely keyed to opp id). Only FA486127Q0003 has a completed dual-pass coverage stamp; day dual-pass/line-item spend earlier was ~$0.84 aggregate — not a trustworthy per-contract figure until new dual_pass writes `actual_cost_usd` + model (now persisted).

**Remaining limits:** Daily OpenAI ceiling still pauses mid-package (correct — incomplete stays blocked). XLSX/image-only attachments and missing blob files fall back to excerpt and mark prep truncated. OCR still bounded (`ocr_max_pages=40`) with truncation flagged. Deploy build to Railway before production drain uses the new loader.

### OpenAI ROI (2026-12-05) — more contracts per dollar, same coverage

Evidence: `data/openai_roi_benchmark_20261205.json` · Build `20261205-openai-roi`

| Finding | Result |
|---|---|
| Old preflight blocked large packages | 7/8 benchmark packages estimated >$0.50/job before any analysis; real avg call ~$0.00073 |
| New segment-gate + calibrated planner | Those 7 packages can start; mid-job pause still preserves incomplete coverage |
| Token structure (12k seg + heavy Pass2 → 20k seg + lean Pass2) | **~44% fewer calls**, **~27% lower estimated $/package** on real package text |
| Cache / dedupe | Segment hash cache + skip `line_item_profile` when buying profile already complete |
| Quality constraint | Every page still segmented and dual-passed; no silent omission |

Optional next lever (not enabled): set `openai_dual_pass_economy_model=gpt-5-nano` for Pass1 only after a live accuracy sample; Pass2 stays on default.

### Unattended recovery validation (2026-12-05) — PASS

Production architecture = in-process drain daemon (`run_auto_pipeline_drain` every ~90s) + Postgres + `/data` volume. Controlled tests (not code inspection only):

| Test | Result |
|---|---|
| Corrupt PDF returns error (no hang) | PASS |
| Drain exclusive run-lock + release | PASS |
| Undated abandoned busy ages out | PASS |
| Inject abandoned busy → advance resumes; research preserved; busy cleared | PASS |
| OpenAI spend unchanged during recovery tests | PASS ($0.8375) |

Evidence: `data/recovery_validation_20261205.json`. Unit proofs: `tests/test_recovery.py`.

**Material fixes shipped with this validation:** PDF extract timeout/page cap; per-opportunity durable commit; drain run-lock; unfinished slot reclaim; park incomplete = technical blocker (not silent complete).

**Remaining known limits (do not block activation):** FedConnect empty packages stay manual; thin commercial prices leave some research-complete rows value-unestablished; bulk PDF re-extract of corrupt archives should stay checkpointed/time-bounded.

**Owner activated (2026-12-05):** Railway `FOUR_PHASE_RESEARCH_ENABLED=true`. Full open-inventory reassessment started via `open-inventory-reassess` (reuse paid/local evidence; NextBid locked; paid web_search off; temporary $2 OpenAI ceiling until 17:00 Denver). Target: 30–40 Worth Reviewing by Sunday evening if achievable.

### Controlled four-phase pilot — final results (2026-12-05)

Shortlist-only via `m3.research.four_phase_pilot` (global flag **not** flipped). Deterministic understand (`allow_openai=False`). OpenAI delta **$0.00** (day spend unchanged at $0.8375 / $0.16 left).

| # | Sol | Lines | Value | Worth | Research-complete | Notes |
|---|---|---|---|---|---|---|
| 1 | W912CH27RA053 | 2 | **$528,408** | **YES** | Yes | Miller — primary |
| 2 | 89503227QWA000760 | **19** (was 7) | ~$1.5k partial | No | **Yes** | Schedule fixed; commercial coverage thin → unestablished, not false below-$10k |
| 3 | 89503227QWA000759 | **43** (was 12) | ~$0.8k partial | No | **Yes** | Prior ~$8.9k “reject” withdrawn; copper 25k FT now bound |
| 4 | 89503427QWA001352 | 0 | unknown | No | No | FedConnect manual upload |
| 5 | FA486127Q0003 | 10 | **$115,610** | **YES** | Yes | Keysight — primary |
| 6 | 36C24W27Q0015 | 2 | unknown | No | No | No commercial/hist unit price |
| 7 | 47QMCA27Q0006 | 2 | unknown | No | No | No commercial/hist unit price |
| 8 | W912NW27QA006 | 1 | unknown | No | No | Award/commercial incomplete |
| 9 | 89503427QWA001354 | 0 | unknown | No | No | FedConnect manual upload |
| 10 | W912CH27QA005 | 1 | **$67,058** | **YES** | Yes | Snap-on — retention |

**Pilot verdict:** **3 Worth** with correct gates; OF336 schedule defect fixed and proven on 759/760; durable-local package ledger repair works; partial value no longer hard-rejects below $10k.

**Impact sweep (schedule undercount):**
- Stored `package_text` with quoted brand-name lines: **2** packages (759/760) — both already repaired (**0** remaining undercounts).
- `confirmed_below` + incomplete/partial: **2** small rows reassessed deterministically (still sub-$10k / no schedule) — not false OF336 rejects.
- Bulk PDF re-extract of ~2k packages was **paused** after corrupt-PDF decompress thrash; checkpointed scanner remains for resume (`data/schedule_undercount_checkpoint.json`). Do not run unbounded PDF extract in-agent.

**Still blocking global enable:**
- FedConnect empty packages (manual upload).
- Thin commercial/catalog unit prices (759/760 research-complete but value not yet established).
- No OpenAI / NextBid / Railway changes without owner yes.

**Railway global enable (only after owner accepts):** `FOUR_PHASE_RESEARCH_ENABLED=true`  
**Rollback:** unset / `false`.

Evidence: `data/four_phase_pilot_20261205.json`, `data/schedule_undercount_checkpoint.json`, `data/schedule_undercount_impact_20261205.json`.

### GPT-10 calibration baseline (2026-12-05) — production facts

Canvas: `calibration-gpt10-baseline.canvas.tsx` · Evidence: `data/calibration_baseline_live_20261205.json`

**Supplier inventory (production):** 34 active suppliers · 2 catalog URLs (Global Industrial, Wynn Depot) · 1 API (TD SYNNEX) · **2** imported catalog rows (synthetic smoke SKUs only) · **0** catalog_matches on all 10 calibration opps.

| # | Sol | Product/qty | Docs | Hist / value | Worth | Primary blocker |
|---|---|---|---|---|---|---|
| 1 | W912CH27RA053 | Miller welders / qty missing | 5 | unit $14,847.45 (÷2) age-adj ~$17.6k; value unknown | No | firm qty + dual-pass |
| 2 | 89503227QWA000760 | unidentified; false qty22 scrubbed | 1 (budget exhaust on list) | 0 | No | ID + docs/budget |
| 3 | 89503227QWA000759 | unidentified; false qty22 scrubbed | 1 | 0 | No | ID + dual-pass |
| 4 | 89503427QWA001352 | unidentified | **0** | 0 | No | FedConnect/empty package |
| 5 | FA486127Q0003 | **N9950D ×2** | 2 + dual_pass | $155,742÷3=$51,914 → age-adj ×2 = **$115,610** | **YES** | — |
| 6 | 36C24W27Q0015 | Eclipse 8531538 + Equinox 8604244 (1+1) | 2 | 0 | No | multi-line BOM + commercial |
| 7 | 47QMCA27Q0006 | Mobile X-ray + spirometry (1+1) | 16 | 0 | No | no commercial/catalog price |
| 8 | W912NW27QA006 | **PV90-4 ×2** | 1 | GPU awards w/o qty; TD miss | No | hist qty or list price |
| 9 | 89503427QWA001354 | unidentified | **0** | 0 | No | empty package |
| 10 | W912CH27QA005 | **EEHD754AISVP3 ×4** | 5 | $157,876÷12=$13,156 → age-adj ×4 = **$67,058** | No | OpenAI dual-pass / research-complete |

**Why public pricing is missing:** no free list-price HTTP adapter; catalog URLs never fetched; only TD API wired; `commercial_prices` never populated (`H_current_commercial` = not_searched); paid web_search locked.

**Agent 2 blocker map (code locs — do not redesign here):**
- **B1** Public/commercial price path absent — `historical_intelligence.py` H_current_commercial; `_step_historical` passes no `commercial_prices`
- **B2** Catalog URLs unused for prices — `_step_supplier` online_catalog_sources notes only; `dual_discovery.attach_catalog_matches_to_item`; `exact_mpn_matches`
- **B3** Only TD SYNNEX live — `supplier_api.lookup_td_synnex_price`
- **B4** Prelim financial lag after value — `_step_prelim_financial` sequencing
- **B5** Worth needs OpenAI dual-pass even with docs+value — `research_complete.py` / `evaluate_worth_reviewing`
- **B6** Multi-line BOM single-slot identity — `extract_fields.py`; `_line_item_value_estimates`
- **B7** FedConnect / empty packages — `sam_documents.py` type=link skip; SAM PDF budget
- **B8** SF-1449 qty-22 pollution — `extract_fields.py` + stale `doc_capture`
- **B9** Persist priced hist awards preferentially — `_step_historical` `awards[:12]`
- **B10** GPU hist without description qty — `historical_quantity.py` / promote_award_against_current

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
