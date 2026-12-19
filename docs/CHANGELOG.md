# M3 Development Changelog

Concise running log of material product changes. Prefer updating this file over creating numbered build reports.

## 2026-12-19 — Stage 2 Queue-Rotation, Public-Extract Hex Resolution & True-Progress Fix (`BUILD_ID=20261219-stage2-queue-progress-fix`)

- **Unified Stage 2 eligibility & anti-starvation queue selection (`m3/research/batch_documents.py`, `m3/research/batch_comprehensive.py`)**:
  - Unified acquisition (`select_next_batch_items_for_docs`) and automatic resumption (`resume_incomplete_batch_attachments`) on `evaluate_stage2_item_eligibility` + `select_stage2_queue_items`, skipping owner-held, non-retryable, retry-exhausted, backoff-delayed, and leased items so exhausted high-priority rows cannot starve eligible opportunities.
  - Reserved bounded per-wave slices for `documents_pending_extraction` and amendment checks so neither category can be indefinitely starved.
  - Restored throttled free GSA public daily extract SAM 32-hex notice ID resolution (`ensure_batch_public_extract_hex_resolution`, 0 keyed SAM API calls, no local bulk mirror) during automatic resumption.
  - Protected already-advanced `stage4_*` items from being demoted back to `stage2_docs_ready` during partial-package rechecks and guarded Step 4 against triggering redundant Step 3 paid AI refreshes.
- **Genuine durable progress & legitimate idle-state separation (`m3/research/batch_documents.py`, `m3/research/batch_comprehensive.py`)**:
  - Replaced attempted-count progress with `genuine_progress_units` (new downloads, new extractions, durable Stage 2 exit, new owner holds, durable hex resolution, or durable Step 4 stage/dual-pass/supplier/RFQ transitions) so repeated no-op cycles never reset `last_progress_at` or trigger 5s spin loops.
  - Surfaced `eligible_work_pending`, `idle_reason` (`budget_paused`, `awaiting_retry_backoff`, `owner_action_or_complete`, `eligible_work_no_progress`), and `next_retry_at` in `batch_orchestrator_status()` to distinguish genuine stalls from legitimate waits.
- **Monotonic Stage 2 visibility counters (`m3/research/batch_documents.py`)**:
  - Accumulated per-item `cumulative_metrics` and reconciled `attachments_downloaded` against durable `PackageDocument` provenance so re-attempts can never cause `attachments_downloaded` to decrease; added `packages_complete`, `packages_partial`, `packages_extracted`, and `items_past_stage2`.

## 2026-12-19 — Option B Stall-Recovery & Session-Lifetime Fix (`BUILD_ID=20261219-option-b-stall-fix`)

- **Short DB session lifetimes across external HTTP & OpenAI calls (`m3/research/batch_comprehensive.py`, `m3/research/batch_preliminary.py`)**:
  - Released open DB transactions (`_release_idle_txn`) before SAM attachment downloads, Step 3 OpenAI calls, Step 4 Pass 1/Pass 2 OpenAI calls, USAspending/FPDS historical HTTP lookups, and Bing/DDG supplier discovery so PostgreSQL's `idle_in_transaction_session_timeout=90000` does not sever idle sockets mid-cycle.
  - Isolated Stage 2, Stage 3, and Stage 4 waves in `run_automatic_batch_pipeline_cycle` on short-lived per-stage `SessionLocal()` sessions closed immediately after each wave.
- **PostgreSQL disconnect recovery, per-item isolation, Pass 1→Pass 2 checkpointing & OpenAI spend reconciliation (`m3/research/batch_comprehensive.py`)**:
  - Added `_is_db_connection_error`, `_recover_db_session`, and `_query_with_reconnect` with 1-time session recovery on unexpected PostgreSQL disconnects.
  - Persisted durable `step4_pass1_checkpoint` immediately after Pass 1 and durable `step4_comprehensive` + `committed` spend immediately after Pass 2 (before downstream HTTP) so recovery never repeats paid Pass 1 or completed dual-pass OpenAI calls.
  - Reconciled interrupted/failed OpenAI reservations immediately and added `reconcile_stale_spend_reservations()` to release orphaned `reserved` rows left by process crashes.
  - Isolated per-item failures with `step4_item_error` cooldown (`15m`) and bounded quarantine (`>= 2` errors) so one failing item never stalls a batch.
- **Active-heartbeat stall detection (`m3/research/batch_comprehensive.py`, `m3/research/scheduler.py`)**:
  - Added `last_progress_at`, `consecutive_error_cycles`, `consecutive_no_progress_cycles`, `budget_paused`, `stalled`, and `stall_reason` to `batch_orchestrator_status()` and `m3-runtime-watchdog` (surfaced on `/healthz/detail`), with rate-limited pool disposal + wake on repeating DB error stalls.

## 2026-12-19 — Option B Production Cutover (`BUILD_ID=20261219-option-b-cutover`)

- **Owner-authorized production cutover** following Step 4 final acceptance corrections and all 7 pre-deployment checks:
  - **Check #1 — Full-document segmented dual-pass & supplier verification (`m3/research/batch_comprehensive.py`, `m3/policy/owner_rules.py`)**: Full package text analyzed across ordered `<= 22,000`-char segments with Pass 1 + Pass 2 reconciliation, zero silent truncation, incomplete/scanned packages blocked before OpenAI spend, strict 2-tier supplier separation (`verified_product_supplier` vs `general_category_match`), independent public web supplier discovery, and scope/quantity/UOM historical pricing comparison policy.
  - **Check #2 — Preserve `36C24727Q0150` on owner review (`m3/policy/owner_rules.py`, `m3/research/batch_comprehensive.py`)**: Added explicit `OWNER_REVIEW_RECONCILIATION_HOLDS` pinning `36C24727Q0150` (and `_1` revision variants) to `stage4_hold_owner_action` until exact solicitation version and submission requirements are reconciled against the previous PIEE exclusion.
  - **Check #3 — Normal authorized reseller requirements (`m3/policy/owner_rules.py`, `m3/research/batch_comprehensive.py`)**: Normal OEM/authorized-reseller requirements remain acceptable at Stage 1/2 (`RFQ_READINESS`) when M3 can obtain authorization, with reseller authorization confirmation included in draft RFQ requests and verified before Stage 3 (`FINAL_BID_READINESS`).
  - **Check #4 — Recoverable production backup**: Full Postgres logical export (42 tables, 39,667 rows, `SHA-256: 75ca31ba91cc3231...`) and research state/ledgers archive (`SHA-256: dfbaedac369d43d7...`) stored on Railway volume at `/data/backups/option_b_cutover_20261219/`.
  - **Check #5 — Regression suite vs `359f01d` baseline**: Verified zero newly introduced failures relative to deployed baseline `359f01d`; all 63 Option B Step 1–4 / Wave S1 / pool / historical / budget / SAM tests pass.
  - **Check #6 — Single authoritative orchestrator, restart recovery & active bid/award monitoring (`m3/config.py`, `m3/research/scheduler.py`, `m3/research/parallel_lanes.py`, `m3/research/nextbid_schedule.py`, `m3/research/sam_sheet.py`, `app.py`)**: Single `m3-batch-orchestrator` supervised by `m3-runtime-watchdog`; legacy `parallel_lanes`, standalone `auto-pipeline-drain`, and NextBid isolated; hourly read-only `_run_change_watch_pass()` active bid/award monitoring preserved; `/healthz/detail` exposes `batch_orchestrator` and `scheduler` runtime telemetry; automatic supplier email sending remains disabled (`AUTO_SEND=false`, `QUOTE_OUTREACH_DRY_RUN=true`).
  - **Check #7 — Preserved budgets**: `$1.50` preferred daily OpenAI, `$2.00` absolute daily OpenAI, `$60.00` monthly OpenAI, `100` daily keyed SAM API calls; historical backlog remains isolated and is not automatically reactivated.

## 2026-12-18 — Option B Step 4 Final Acceptance Checks & Targeted Corrections

- **Step 4 local checkpoint committed (`54e5e91`)** prior to final acceptance checks (no push, no Railway deploy).
- **Check #1 — Owner business-rule enforcement (`m3/policy/owner_rules.py`, `m3/research/batch_comprehensive.py`)**:
  - Added deterministic full-text audit `detect_full_text_business_rule_flags()` detecting mandatory PIEE quote submission (distinct from WAWF invoicing), JCP/DD2345/NNPI, motor-vehicle/snowmobile/ATV/UTV dealer licensing, bundled on-site maintenance/installation/upfitting, hazmat compressed-gas cylinder swap/rental services, OEM-authorized-reseller-only mandates, and IDIQ/BPA with vs. without firm guaranteed minimums.
  - Short-circuits confirmed verbatim disqualifiers & owner holds before OpenAI spend (`$0.00`).
- **Check #2 — Full-document segmented dual-pass (`STEP4_VERSION="step4_comp_v2_dualpass_20261218"`)**:
  - Removed silent 24,000-char single-pass truncation: full package text is partitioned into ordered `<= 22,000`-char segments with **Pass 1** and **Pass 2** executed across 100% of segments and conservatively reconciled; removed hardcoded `"quantity": 100` placeholder from prompt schema.
  - Packages with unacquired public attachments, extraction failures, or scanned `< 25`-char unreadable PDFs are blocked before dual-pass; `batch_step4_visibility()` only counts `comprehensive_research_completed` when `dual_pass_complete=True`, `coverage_pct=100.0`, `truncated_docs=0`, `unacquired_public_docs=0`, and `scanned_unreadable_docs=0`.
- **Checks #3 & #5 — Two-tier supplier separation, independent public web discovery & strict RFQ completeness**:
  - Strictly separated `verified_product_supplier` (brand/MPN/catalog/OEM/independently discovered product-level supplier) from `general_category_match` (broad fallbacks like `Global Industrial`/`Wynn Depot`, excluded from RFQ readiness & complete packet counts).
  - Added `_discover_independent_product_suppliers()` (free public Bing/DDG search with root-domain dedup, junk/media/subdomain blocklist, mandatory product+commercial relevance verification on fetched pages, same-domain non-asset RFQ URL validation, prior-winner exclusion, and candidate `Supplier` persistence).
  - `rfq_packet_complete` requires `verified_product_supplier`, direct contact (email/phone/verified same-domain RFQ portal), 100% dual-pass coverage, verified firm qty/UOM, complete shipping ZIP, and delivery timeline.
- **Check #4 — Historical pricing scope/quantity/UOM policy**:
  - Every award is enriched via `enrich_award_with_comparison_policy()` recording `part_number_match`, `historical_qty`, `solicitation_qty`, `quantity_comparability`, `historical_uom`, `solicitation_uom`, `uom_match`, and `award_scope`. Contract-level totals without verified qty/UOM/compatible scope remain context-only and never populate estimated revenue/profit; `profitability_verified` remains `False` until firm written supplier quotes + freight exist.
- **Checks #6, #7, #8 — Automatic end-to-end batch workflow, attachment resumption & strict legacy isolation (`m3/config.py`, `m3/research/sam_sheet.py`, `m3/research/scheduler.py`, `m3/research/parallel_lanes.py`, `m3/research/nextbid_schedule.py`)**:
  - Added canonical in-app `m3-batch-orchestrator` (`run_automatic_batch_pipeline_cycle`, `resume_incomplete_batch_attachments`, `start_batch_orchestrator_loop`, `wake_batch_orchestrator`), woken automatically upon CSV import completion (`run_batch_sheet_import_file`) and supervised by `m3-runtime-watchdog`.
  - Enabled `batch_orchestrator_enabled: bool = True` by default, strictly isolating legacy `parallel_lanes` (`parallel_lanes_enabled() == False`) and standalone `auto-pipeline-drain` (`skipped="isolated_by_batch_orchestrator"`).

## 2026-12-18 — Option B Step 4: Comprehensive Research, Consolidated Qualification, Supplier Matching & Draft RFQs (local, not deployed)

- **Step 3 local checkpoint committed (`1d017db`)** prior to Step 4 work (no push, no Railway deploy).
- **Consolidated 3-stage commercial qualification & Step 3 classification/PIEE fixes (`m3/policy/owner_rules.py`, `m3/research/batch_documents.py`, `m3/research/batch_preliminary.py`)**:
  - Single authoritative `evaluate_commercial_qualification()` distinguishing `PRELIMINARY_QUALIFICATION`, `RFQ_READINESS` (firm supplier quote not required; explicit pricing advisory when no prior product benchmark exists), and `FINAL_BID_READINESS` (firm quote + `>= $3,000` pre-tax profit + `$0` owner cash; no hard 20% gross margin rule).
  - Fixed food & medical physical goods misclassification (`PROMPT_VERSION="step3_prelim_v4_20261218"` + deterministic guardrail: food/dairy/bread/meat/medical products are tangible goods routed to `LOW_PRIORITY`, never rejected as services/construction).
  - Distinguished mandatory PIEE login/submission holds (`piee_login_required`) from informational PIEE/WAWF invoicing references (`informational_piee_or_wawf_reference`, `informational_piee_link_public_docs_available`) and tagged deferred DLA/DIBBS links (`external_link_dibbs_deferred`).
- **Single-writer Step 4 batch orchestrator (`m3/research/batch_comprehensive.py`, `m3/research/historical_comparison_policy.py`)**:
  - Connects validated Step 2/3, Phase 2 cached extraction, USAspending multi-angle historical research (separating exact/comparable product awards from `GENERAL_MARKET_CONTEXT_ONLY`), commercial benchmarks, M3 supplier matching (excluding prior award winners & sanitizing non-contact placeholders), preliminary profitability, and non-sending draft RFQ packets (`status="rfq_draft_not_sent"`, `auto_send_disabled=True`, targeting `>= 2` suppliers with zero fabrication).
  - Routes `HIGH_PRIORITY`/`MEDIUM_PRIORITY` into 9-stage comprehensive research, routes `NEEDS_M3_INVESTIGATION` into targeted gap resolution, parks deferred DIBBS at `$0`, performs live `< 4` calendar-day deadline rechecks before spending, reuses completed research at `$0`, and enforces shared OpenAI (`$1.50` / `$2.00` / `$60.00`) and keyed SAM (`100`/day) budgets.
- **Endpoints & UI (`app.py`, `opportunities_upload.html`)**: added `GET /ops/batches/{batch_id}/step4`, `POST /ops/batches/{batch_id}/run-step4`, and Step 4 visibility metrics on `/opportunities/upload` (zero new schedulers/workers).
- **Validation**: read-only Linux OCR verified on Railway (`Linux 6.18.5+deb13-cloud-amd64`, `tesseract 5.5.0`, `ocr_method="ocr_fallback"`, 98/98 chars extracted verbatim); `37/37` tests pass on SQLite and `12/12` Step 2–4 tests pass on isolated PostgreSQL 17.9; full 2,084-row `12-17-26.csv` isolated PostgreSQL 17.9 validation completed `220` public attachment downloads (`197` extracted), `46` comprehensive reviews, `26` qualified commercial opportunities, `20` RFQ-ready opportunities (`112` verified supplier matches, `111` draft-only RFQ packets, `65` complete packets, `0` emails sent), `20` opportunities with live USAspending historical awards (`3` exact MPN matches), for `$0.1105` total OpenAI spend and `0/100` keyed SAM calls.

## 2026-12-18 — Option B Step 3: Preliminary AI Qualification & Progressive Prioritization (local, not deployed)

- **Step 2 local checkpoint committed (`9212800`)** prior to Step 3 work (no push, no Railway deploy).
- **Step 3 (`m3/research/batch_preliminary.py`, `PROMPT_VERSION="step3_prelim_v3_20261218"`)**: classifies actionable solicitations into exact 6 tiers (`HIGH_PRIORITY`, `MEDIUM_PRIORITY`, `LOW_PRIORITY`, `NEEDS_M3_INVESTIGATION`, `HOLD_OWNER_ACTION`, `REJECT_CONFIRMED_DISQUALIFIER`) with mandatory `supporting_evidence`, `unresolved_questions`, and `next_research_action`. Enforces all 10 owner rules deterministically over AI output (missing info never rejects, Small Business / Unrestricted never falsely rejected as unheld set-asides, `< 4` calendar days rejected, PIEE/JCP holds routed to `HOLD_OWNER_ACTION`, `$3,000` profit floor reference without hard 20% gross-margin cutoff).
- **Progressive queue & cross-day budget/cache controls**: `query_progressive_research_queue()` ranks `HIGH_PRIORITY` → `MEDIUM_PRIORITY` → `NEEDS_M3_INVESTIGATION` → `LOW_PRIORITY` (excluding `HOLD_OWNER_ACTION` and `REJECT_CONFIRMED_DISQUALIFIER`); SHA-256 `doc_fingerprint` + `prompt_version` reuse prevents duplicate paid research across days/batches; `$0` reuse of completed `dual_pass` and unextracted access-restricted holds; enforces `$1.50` preferred daily, `$2.00` absolute daily, `$60.00` monthly OpenAI limits via `ResearchSpendEvent` reserve/commit/release.
- **Endpoints & UI (`app.py`, `opportunities_upload.html`)**: added `GET /ops/batches/{batch_id}/preliminary`, `POST /ops/batches/{batch_id}/qualify-prelim`, and Step 3 visibility panel on `/opportunities/upload` (zero new schedulers/workers).
- **Validation**: `33/33` tests pass on both SQLite and isolated PostgreSQL 17.9 (`test_step1`–`test_step3`, `test_wave_s1_runtime_hygiene`, `test_pool_repair_guards`); full 2,084-row `12-17-26.csv` isolated PostgreSQL 17.9 run completed Stage 1 (`1,751` actionable), Stage 2A (`1,749/1,751` free GSA extract, `0` keyed SAM calls), Stage 2B (`4,468` resources listed across `1,747` notices), Stage 2C (`120` files downloaded, `109` extracted, `11` scanned PDFs flagged for OCR, `46` `stage2_docs_ready`, `216` `hold_owner_action`), Stage 3 (`1,751/1,751` assessed for `$0.6269`, `0` errors, Day-2 resume `$0.00` / `0` duplicate calls), plus live `v3` calibration across all `46` extracted-doc notices (`7` `HIGH_PRIORITY`, `27` `NEEDS_M3_INVESTIGATION`, `12` `REJECT_CONFIRMED_DISQUALIFIER`, `$0.0276`).

## 2026-12-18 — Option B Steps 1–2: Batch Intake, Attachment Acquisition & Phase 2 Extraction (local, not deployed)

- **Step 1 checkpoint (`86198d6`)**: additive batch schema (`upload_batches`, `upload_batch_items`, `preliminary_assessments`, `research_spend_events.batch_id`), locked-in 10 owner rules (`m3/policy/owner_rules.py`), conservative SAM CSV adapter & deduplication (`m3/research/batch_intake.py`), priority Bands 1–3, historical isolation, and DIBBS deferral (`DeferredSourceError`).
- **Step 2 (`m3/research/batch_documents.py`)**: priority-ordered public attachment & amendment acquisition; free-first SAM 32-hex resolution (stored/cache → GSA free public daily CSV stream → budget-capped keyed SAM fallback `<= 100/day`); reuse of valid downloaded `PackageDocument`s + Phase 2 `extract_document_pages_cached` (`doc_extract_v2_20261218`); exact amendment provenance (`is_amendment`, `version_label`, `content_hash`, `source_url`, `retrieved_at`); strict separation of genuine access restrictions (`401`/`403`, `exportControlled`, `explicitAccess`, JCP/DD 2345, PIEE → `hold_owner_action`, zero auto-retries) from resolvable missing info (`needs_m3_investigation`, bounded retries `<= 3`); cross-batch overlap prevention for unchanged solicitations; historical evidence preservation via `merge_raw_evidence_keys`.
- **Web upload & visibility integration (`m3/research/sam_sheet.py`, `app.py`, `opportunities_upload.html`)**: wired existing `sam-sheet-import-worker` to `run_batch_sheet_import_file()` (zero new schedulers/workers), added `/ops/batches`, `/ops/batches/{batch_id}/visibility`, `/ops/batches/{batch_id}/acquire-docs`, and surfaced all 7 batch visibility metrics on `/opportunities/upload`.
- **Validation**: read-only production Postgres overlap check (`837/2,013` matched; `181` with `714` downloaded docs; `475` extracted text; `52` dual-pass complete); isolated PostgreSQL 17.9 validation (`tests/test_step2_batch_documents.py` 5/5 pass + full 2,084-row `12-17-26.csv` run resolving `1,749/1,751` via free public extract with `0` keyed SAM calls and `$0.00` OpenAI spend).

## 2026-12-18 — Wave S1 runtime & concurrency hygiene + pool/repair safety (local, not deployed)

- Canonical scheduler & unified watchdog (`m3/research/scheduler.py`): routes startup through `start_active_schedulers()`, enforces NextBid emergency stop, skips duplicate standalone `auto-pipeline-drain` when `parallel_lanes` is enabled, removes duplicate scheduler boots from `parallel_lanes._funnel_loop`, and merges `drain_watchdog` + `parallel_lanes_watchdog` into one `m3-runtime-watchdog`.
- Atomic key-scoped JSONB merge (`m3/research/raw_evidence.py`): `merge_raw_evidence_keys()` refreshes before updating scoped keys so `_step_supplier` never clobbers concurrent `dual_pass` segment writes after HTTP I/O; includes owner-gated dry-run-by-default `apply_owner_wave_s1_record_cleanup()` for `SPRDL1-27-R-A100` disqualification documentation and clearing stale `supplier_research:` `last_error` on completed rows.
- Pool & repair safety (`m3/research/auto_pipeline.py`): release DB transaction before external HTTP in `_step_supplier`; short-lived catalog sessions; cap free-step workers via `M3_FREE_STEP_WORKERS` (default 8, clamp 1..16); 50-row chunked commits + `_dual_pass_in_progress` and `claim_opportunity_work` guards in `bulk_repair_incorrect_idle` and `scrub_funnel_non_product_duals`; halt `advance_one` immediately on `eliminated`/`funnel_eliminated` rows; mark external site errors without pricing as `TECH_FAILURE` (`mark_complete=False`); clear stale `last_error` on step success; label FAT accurately as `title_requirement_first_article_testing`.
- Released two stale Dec 14 reservations ($0.015) with audit file `/data/backups/phase2_pre_deploy_20261218/orphan_reservation_release_20261218.json`.
- Tests: `tests/test_wave_s1_runtime_hygiene.py` (11 pass) + `tests/test_pool_repair_guards.py` (9 pass) — 20/20 pass.

## 2026-12-15 — Acceptance repair-e (stop funnel hist bounce)

- Root cause of sticky exhausted hist: `funnel_cohort.reopen_incomplete_member` stripped hist on idle and forced `next_action=historical_pricing` even when requeues were exhausted / research_status blocked.
- Funnel reopen skips blocked/exhausted pricing; decide/step hist always advance exhausted seats; mark hist complete without requiring thin `at`/awards stamps.
- Build: `20261215-accept-repair-e`.

## 2026-12-15 — Acceptance repair-d (exhausted hist advance on skip)

- Free-lane focus no longer `continue`s past exhausted `historical_pricing` without retiring — that left ~1k seats sticky on hist.
- In-place `retire_exhausted_hist_pricing_loop` on those picks; force bulk retire cleared remaining stuck seats.
- Build: `20261215-accept-repair-d`.

## 2026-12-15 — Acceptance repair-c (OCR deps + full-package dual gate)

- Scanned PDF OCR still failed: `pytesseract` / `pillow` missing; add both so tesseract can OCR image-only attachments.
- Paid dual blocked when any document fails extract or package is truncated (not only 0-char packages).
- Build: `20261215-accept-repair-c`.

## 2026-12-15 — Acceptance repair-b (PDF extract + empty-package dual gate)

- Root cause of false dual progress: Railway lacked `pdfminer.six` / `pypdfium2` / tesseract; PDF extract returned 0 chars; segment reuse stamped pages without pass1/pass2/CDR.
- Deps: `pdfminer.six`, `pypdfium2`; Dockerfile installs `tesseract-ocr`.
- Extract: in-process path for small PDFs + child-failure fallback (avoid multiprocess tax before OpenAI reserve).
- Dual: hard-skip OpenAI when prep truncated with <40 chars; never feed empty PDF page slots; never reuse prior analysis on truncated/empty prep; OpenAI focus skips extract-incomplete seats.
- Build: `20261215-accept-repair-b`.

## 2026-12-15 — Acceptance repair (OpenAI focus + exhausted hist + budget day)

- Ended failed 24h acceptance window (`2026-12-15T03:31:43Z`); freeze lifted only for these repairs.
- OpenAI: skip parked/reused duals; defer first-pass packages >40 pages until prep persists; heartbeat during package extract; soft-cap focus so small seats can spend.
- Hist: exhausted requeues with completed search evidence no longer re-run or sticky-refresh; `decide_next` / `_step_historical` / bulk retire route onward without wiping awards.
- Stale `next_action`: supplier-completed seats skipped/repaired in focus; hist retire scan prioritizes `next_action=historical_pricing`.
- Budget: Denver `operational_spend_date` for ledgers; standing preferred **$1.50**/day + **$0.50** priority → absolute **$2**/day, **$60**/month; 5pm helper no longer zeroes overnight paid.
- Build: `20261215-accept-repair-a`.

## 2026-12-14 — A–E idle residual + genuine research_complete stamp

- `bulk_repair_incorrect_idle`: unlabeled idle incompletes → eliminated (non-product) / blocked_documents (no qty/docs) / onward next_action.
- `research_complete` requires documented full-package dual coverage (pages/docs + both passes); `bulk_stamp_genuine_research_complete`.
- Acceptance baseline artifact after zero incorrect idle.

## 2026-12-14 — A–E funnel control-flow (no rebuild)

- **A:** No silent idle for incomplete research; exhausted pricing continues to dual deep-eval when docs exist, else explicit `blocked_*` / `written_quote_required` status (written-quote alone ≠ research_complete).
- **B:** `bulk_repair_stale_next_actions` reconciles next_action vs completed (watchdog).
- **C:** Blocked/terminal doc statuses isolated from active doc-lane capacity (`bulk_isolate_blocked_doc_capacity`).
- **D:** Barren hist (qty channels exhausted) skips requeue; preserves awards; routes to supplier/dual. 958 investigation: missing verified quantity (not unit-price counting bug).
- **E:** Free-research batch completion-first + deadline-aware ranking.
- Baseline: `docs/acceptance_archive/BASELINE_20261214_AE_PREDEPLOY.json`.

## 2026-12-14 — Stop infinite historical-pricing churn

- Root cause: exhausted value-pricing requeues were cleared and false-complete hist reopen kept stripping hist + forcing refresh (~1k seats).
- Cap is hard: no more clearing `value_pricing_requeue_exhausted`; false hist reopen max 2; exhausted seats skipped.
- `retire_exhausted_hist_pricing_loop` / `bulk_retire_exhausted_hist_pricing`: clear refresh, keep evidence, advance (written-quote path when dual+supplier already ran).
- Watchdog runs retire each cycle (limit 400).

## 2026-12-14 — Quote-worthy value floor $3k (ideal $10k+)

- Hard quote-worthy floor lowered from $10k to **$3k** evidenced potential.
- **$10k+ remains the ideal/preferred band** (flagged, not a hard reject).
- Financing-lane $10k threshold unchanged.

## 2026-12-14 — Quote-worthy shipping policy

- Unknown FOB/freight: unknown only — not a demotion (resolve during sourcing).
- Clear out-of-country / OCONUS-only ship-to: hard fail via ``overseas_shipping_reject_reason``.

## 2026-12-14 — Quote-worthy gate hardened (fail closed)

- Root cause: `_step_quote_worthy` promoted on requirement_class + any download + non-blank `opp.quantity`, skipping set-aside, scope, usable line items, award basis, and shipping.
- New `m3/research/quote_worthy_gate.py`: dual-pass usable lines with qty, award basis, FOB shipping, set-aside eligibility (HUBZone etc. blocked), construction/perishable rejects, archived/rejected demotion.
- Pipeline step + bulk `reevaluate_all_quote_worthy` remediates false positives in production.

## 2026-12-14 — Spend safeguards + controlled deploy

- Billing-spike controls: conservative reserves sized to `max_output_tokens` + 1.35× pad; all live `responses.create` paths pass enforceable `max_output_tokens`; under-reserved dual_pass/$0.01 paths removed.
- SAM keyed soft buckets 40/30/15/15 with safe flex reallocation (discovery bulk cap stays on own quota; other buckets cannot borrow discovery).
- Admin research page: actual/committed spend, preferred + priority remaining, keyed-by-category, unkeyed attachments, funnel + cost-per metrics.
- Batch API remains **OFF** (`OPENAI_BATCH_ENABLED` unset).
- Deploy: Railway env `RESEARCH_DAILY_BUDGET_USD=1.50`, `RESEARCH_MONTHLY_BUDGET_USD=60`, absolute $2/$60, `SAM_UNKEYED_ATTACHMENT_BUDGET=2500`, `SAM_DAILY_API_BUDGET=100`; targeted `HIST_SAM_API_ENABLED` only after keyed accounting verified.

## 2026-12-14 — Cost ceilings + SAM/OpenAI efficiency (implementation)

- OpenAI absolute hard caps: **$2.00/day**, **$60/month**; preferred operating **$1.50/day** with **$0.50** priority band. Policy/UI/temp bumps clamp; reserve enforces preferred vs priority stages.
- Closed unmetered OpenAI paths: dual_pass always reserves; checklist triage + every-word doc-read reserve/commit; free-source triage fail-closed when snapshot fails.
- SAM keyed dynamic allocation (discovery 40% / hist 30% / amendments 15% / reserve 15%) within the **100** ceiling — discovery must not exhaust daily keyed alone.
- Attachment: search `resourceLinks` can seed downloads; cross-process resource file locks; unkeyed default capacity **2500** (operational max, not a target).
- Batch API helper scaffolded (`openai_batch.py`) — **OFF** until `OPENAI_BATCH_ENABLED=1` + owner review.

## 2026-12-14 — Keyed vs unkeyed SAM accounting (evidence-based)

- Audit: no stored HTTP 429s; unkeyed attachment downloads exceeded 1,000 without GSA 429; prior concurrency race was mistaken for rate limiting.
- Split traffic: `KIND_SEARCH` = keyed Opportunities API; `KIND_PDF` = unkeyed attachment operational keeps only. Listing stays unmetered.
- Telemetry: `sam_http_requests.jsonl` + rate-limit headers; 429 arms backoff (`sam_rate_limit_state.json`). Never report GSA API exhaustion without 429 evidence.
- Search hygiene: clamp posted window to 364 days; skip reuse of prior date-range 400 caches; notice_resolve default 364.
- Ledger/policy persist: unique temps + inter-process locks (uvicorn ↔ parallel_lanes).
- Removed false shared “hard 1000” stop for unkeyed soft-ignore; safety valve `SAM_UNKEYED_SOFT_IGNORE_CEILING` (default 5000).
- **Proposed controlled increase (owner env, no keyed spend change):** set `SAM_UNKEYED_ATTACHMENT_BUDGET=2500` (or raise `SAM_PDF_DOWNLOAD_BUDGET` to 2500). Keeps `SAM_DAILY_API_BUDGET=100`.

## 2026-12-13 — Commercial + open-data pricing expansion (A+B)

- Commercial lane: always search DigiKey/Newark/Mouser/Grainger/Provantage when MPN/NSN exists; skip synth/invalid suppliers; feed dual `commercial_prices` + site hits into valuation/`catalog_matches`.
- Historical: targeted Austin PO, California SCPRS datastore, and USAC E-Rate FRN queries (`historical_opendata.py`) — no bulk downloads, no SAM API.
- Exhausted published pricing → stamp “written supplier quote required” and advance toward Quote Ready (no permanent idle).
- Blind `discovery_export` for owner compare against withheld 50-benchmark (no seeding).

## 2026-12-13 — Post-dual value gap → pricing (no idle)

- After dual completes, sync line-item qty/MPN into capture and requeue hist/supplier when Worth fails on `value_unproven` — do not park `next_action=idle`.
- `_current_solicitation_quantity` reads firm qty from dual/doc `line_items`.
- Drain runs `bulk_requeue_idle_dual_value_gap` so existing idle dual seats re-enter historical pricing.

## 2026-12-13 — Unstick completed package_retrieval seats

- Seats with `package_retrieval` already in `completed` but `next_action` still `package_retrieval` are bulk-repaired to `decide_next_action` (usually value/hist/supplier).
- Sticky `has_pending_files` after successful downloads is cleared so PDF/worth-path lanes stop re-selecting finished packages.
- Drain runs `bulk_repair_stale_package_next_action` every cycle.

## 2026-12-13 — Five calendar-day discovery lead (not 120h)

- Discovery min-lead uses Denver calendar-day difference (`calendar_days_remaining`); Dec 12 → Dec 17 passes.
- Retained seats approaching the floor are flagged `deadline_urgent` — not auto-archived / rejected for short lead.
- Explicit `owner_short_deadline_override` admits shorter deadlines at discovery.
- Past-due still archives; owner budget counters reset on request separately.

## 2026-12-13 — Set-aside checkboxes + full-page coverage evidence

- `extract_set_aside_decision` uses SF-18 marks and SF-1449 AcroForm selections only — not WOSB form titles, unselected Off boxes alone, or FAR 52.219 menus.
- PDF AcroForm fields (e.g. `10unrestrictedcheckbox: Yes`) are appended into package/dual-pass text.
- `openai_every_page` and requirement N/A require real page coverage (pass1+pass2 ≥ pages_total); missing evidence is never Verified/N/A.
- Unrestricted / no set-aside is Stage A NO-GO; PR16378658 and N322-style unrestricted seats cannot stay Quote Ready.
- Sealants remain chemicals per master directive (“no chemicals”).
- Regression tests cover the seven failure modes plus legitimate SB product buys.

## 2026-12-13 — Quote Ready qualification ≠ research completeness

- GO now runs `quote_ready_qualification` (IDIQ/estimated qty, construction vs CLIN, repair services, mandatory similar-contract experience, chemicals/sealants, WOSB vs configured set-aside, FAT/JCP HOLD).
- Dual-pass ledger no longer auto-Verifies eligibility; first-article / DD2345 stay pending, not N/A.
- Sticky Quote Ready stages cannot bypass the gate; failed seats demote on audit / queue load.
- Sealants and sealing compounds are chemical-scope kills.

## 2026-12-13 — Quote Ready seats in Sam’s queue

- Fixed evidence wrapping / award+set-aside evidence so `completion_audit` can GO.
- Durable-doc check finds paid SAM PDFs under `free_source_keep` and `package_blobs` hash prefixes.
- Quote Ready list uses workflow stage / sticky SQL (not a 500-row deadline scan).
- Prior award winners remain competitive intel only — never supplier contacts.
- Promoted first Quote Ready seats for Sam (e.g. N3220527Q7065 and peers).

## 2026-12-13 — Quote Ready checklist after full dual-pass

- After complete OpenAI document review, absent licensing/NMR/insurance/COO map to Not Applicable (searched, not found) — not permanent Not Started.
- Maps dual-pass `testing_inspection` findings; amendments “none found” after full review; supplier leads with contact/catalog count as verified ID.
- Prior award winners excluded from supplier match lists, checklist verified-supplier ID, and Quote Ready outreach (competitive intel only).
- Free POC extract from durable PDFs fills submission/CO when dual-pass missed it; hist/value evidence maps into checklist so finished packages can promote.
- Owner same-day OpenAI ceiling $2.50 until 23:00 Denver (baseline $1) to finish Quote Ready push — spend counters not reset.

## 2026-12-13 — Quote Ready audit crash (contact_email)

- `completion_audit` / checklist sync crashed on missing `Opportunity.contact_email`, so finished research never promoted to Quote Ready. Fixed to read contact from raw/buyer fields.

## 2026-12-13 — Stop early false kills on aircraft nicknames

- Free-doc hard-to-source no longer archives on bare “apache” place names (e.g. Fort Apache UTVs) or lone “B-2” attachment labels in PDF body.
- Nicknames stay on title screen; PDF body uses MDS / clear platform cues only.
- Restored clear false-positive archives for re-screen.

## 2026-12-13 — Dead-code trim after never-stop setup

- Removed unused one-offs: `_tmp_scrub.py`, `_nb_fs.py`, `_ui_smoke.db`, `_p3_audit_data/`.
- Removed unwired modules: `procurement_registry.py`, `queue_deadline_repair.py`, and the `finance_review.py` shim (tests import `underwriting` directly).

## 2026-12-12 — Commercially available in; hard-to-source parts out

- Owner rule: commercially available products stay in; very specific / hard-to-source parts are out (mil-spec, aircraft-platform, source-controlled, no commercial equivalent).
- Also rejects clear OCONUS/overseas-only ship-to. General O-rings / COTS commodity parts stay in.
- Title screen may miss these; free PDF/portal extract re-checks and parks before OpenAI (ignores packaging MIL-STD boilerplate).
- Re-screens prior retains that match these patterns so they stop burning paid work.

## 2026-12-12 — Unblock PDF burn for inventored file seats

- Advanced-queue cap (25) was blocking hundreds of `queued_retrieval_pending` PDF downloads. Ready file seats now download without waiting for free deep-research slots.

## 2026-12-12 — Title screen covers researching + tighter construction/rental kills

- Free title screen now includes `researching` (was saved/pursuing only — Research queue skipped).
- Hard rejects: remodel/restroom, rental services/uniform rental, leading `Construction-`.

## 2026-12-12 — Free sol#→hex via public SAM daily CSV

- Resolve solicitation numbers to real NoticeId hex by streaming GSA’s free `ContractOpportunitiesFullCSV` (0 search credits). Stamp only matched pairs; do not keep the extract.
- Classify lane runs this before burning the 100/day search pool.

## 2026-12-12 — CSV backlog speed (sol-style Notice ID)

- Contract_Notice_Details uses solicitation-style Notice IDs; classify no longer treats those as SAM hex (was failing 80/80 instantly).
- Resolve real hex before inventory; backfill attachment counts/descriptions from the on-volume CSV; zero-attachment seats stamp empty with no API.

## 2026-12-12 — Title/sheet wheelhouse screen (no attachments)

- Classify lane runs `run_title_wheelhouse_screen_batch` before doc inventory: clear service/construction/sources-sought/fuel-chem/short-lead titles archive from sheet fields alone.
- Ambiguous titles stamp pending; product-ish retains get `requirement_class=product` when empty.
- Paid/API gate: SAM inventory, PDF/portal doc capture, and OpenAI advance require `title_screen` retain/pending — unscreened, reject, and hold never burn credits.

## 2026-12-12 — NextBid federal search + FedSift lane

- NextBid under `federal_only_mode` searches open `sam.gov` commodities (not empty state/local deep pages). Cursor resets when sources fingerprint changes.
- NextBid search sort=`posted` (not soonest deadline) so discovery pages are not all <5-day closings; short-lead listings never enter the paid-detail pool.
- FedSift discover→admit loop wired into `parallel_lanes` (read-only MCP); searches use `deadline_within_days=45` + “due next 30 days” queries.
- Federal create admit rejects past-due / short-lead / fuel-chem scope before new rows.

## 2026-12-12 — Streamlined ops UI (owner + Sam)

- Owner nav: Dashboard · Opportunities · Settings · More. Sam: New Suppliers · Quote Ready · Bid follow-ups.
- Opportunities rail: Upload lists → Research → Quote Ready → Underwriting → Awaiting Lender → Ready to Bid (Worth background-only).
- Thin Dashboard inbox (heard back / waiting / needs you / gov updates) + source chips.
- Bid follow-up threads on deals; soft-hide ~6 months after contract complete (`bid_followup_threads` / `_messages`).
- Visual refresh: graphite/teal tokens, Sora + IBM Plex.

## 2026-12-12 — Unified federal discovery contract (SAM + NextBid + FedSift)

- Canonical doc: `docs/FEDERAL_UNIFIED_DISCOVERY.md` (SAM primary; NextBid/FedSift supplemental; one pipeline).
- Cross-source `find_canonical_federal_opportunity` + `admit_or_merge_federal_notice` — dedupe by notice ID / solicitation / external_key **before** create; merge evidence on match; flag `source_conflicts` (SAM controlling).
- FedSift scores/NAICS/assessments stored as advisory only; auto compliance/AI tools blocked; not a qualification gate.
- SAM sheet stamps `sam_upload_intro` (which daily upload introduced the row).
- NextBid offline promote uses the same canonical finder. NextBid spend remains locked; planning $3/day figures are not live authorization.

## 2026-12-12 — FedSift live unlock (read-only MCP bearer)

- Owner Railway vars: `FEDSIFT_ENABLED`, `FEDSIFT_API_TOKEN`, `FEDSIFT_MCP_URL`.
- Live client calls FedSift MCP (`search_opportunities` / `get_opportunity`) with bearer token; soft 60/min · 1000/day awareness; admits into canonical pipeline.
- Read-only only (no propose_change). NextBid remains emergency-stopped.

## 2026-12-12 — Pre-ops readiness bar (commercial + docs + checklist)

- Commercial market pricing: opportunity-specific benchmarks (catalogs if available, public manufacturer/distributor/retailer, comparables); small per-MPN reuse cache; **not** acquisition cost; exhausted → document limitation, do not auto-reject; no bulk catalog downloads.
- Research complete requires durable document **bytes** on volume (phantoms / text excerpts alone fail). Package incremental reuse re-acquires phantoms; retryable SAM download failures may retry after cooldown.
- Checklist `solicitation_and_attachments` maps to durable downloads; Verified needs real evidence (not `sources` alone). Sticky Quote Ready blocked without docs.
- Locks unchanged (NextBid / FedSift / budgets). Lender brief remains download-only.

## 2026-12-12 — Lender brief is download-only (no auto-send)

- Approve builds a downloadable brief (.txt / .docx). Nothing is emailed or sent automatically.
- Awaiting Lender UI: download first; “mark sent” is optional owner tracker after you send it yourself.

## 2026-12-12 — Historical comparison policy (exact preferred, not required)

- Preference order: exact+comparable qty → exact different qty → tech equivalent → closely comparable → similar scope.
- Comparison records capture award #/date/amount, qty, unit $, winner, offers, similarities/differences, install/services/freight, confidence, source.
- Supply-only vs install/service comps gated until differences accounted; no unit $ without verified qty/line costs.
- Exact award not required for research-complete or Ready for Quote; unavailable after documented search ≠ fabricate or auto-reject.
- Prior award winners excluded from Quote Ready supplier outreach (enforced, not advisory only).

## 2026-12-12 — SAM.gov API attachment fallback (NextBid/FedSift)

- When NextBid or FedSift (or any federal row) lacks durable attachment bytes, package retrieval resolves the hex noticeId and pulls files via the SAM.gov API under `SAM_PDF_DOWNLOAD_BUDGET`.
- Prefer source attachments when present; SAM is backfill only (targeted, never bulk mirror). Records `sam_attachment_fallback` on the opportunity.

## 2026-12-12 — Federal unison: SAM + NextBid + FedSift → one pipeline

- Shared `stamp_canonical_pipeline` admits every federal source into the same downstream (disposition → Quote Ready → underwriting → lender → bid).
- NextBid offline promote and FedSift merge stamp `source_refs` + `federal_pipeline` without unlocking spend.
- SAM free-source keeps also stamp. Multi-source rows merge provenance; later workflow stages never regress.
- Locks unchanged (NextBid locked, FedSift off, OpenAI ceilings).

## 2026-12-12 — Flow audit fixes (solicitation → lender → bid)

- Draft quotes no longer sync into Ready for Underwriting (`firm_received` required).
- Ready to Bid requires lender yay (readiness alone cannot skip financing).
- Underwriting numbers readable while Awaiting Lender; firm quote handoff → underwriting; lender yay → Opportunities Ready to Bid.
- Completeness assess no longer recurses through underwriting package; explicit overall bid required on approve.

## 2026-12-12 — Find facts; never invent (lender gaps → find-plan)

- Incompleteness is unfinished research, not a reason to invent. Every lender-package gap maps to a **find-task** (sources + method).
- Underwriting shows the find plan when the brief is not ready. Philosophy: the information is out there — M3 must be excellent at finding it.

## 2026-12-12 — Transparent lender partnership brief

- Brief framed for lender **trust/partnership**: give what they need to decide; hide nothing material.
- Includes selected path, **all other quotes**, dated comps, overall bid, and a **risks/unknowns** section (cheaper alternatives, thin profit, unknown delivery, etc.).
- Completeness gate unchanged — incomplete/inaccurate packages refused; unknowns labeled, never invented.

## 2026-12-12 — Short lender brief (complete & accurate only)

- Lender package is a **1–2 page brief**: solicitation, our costs, dated comparable history, overall bid, yay/nay ask.
- Completeness gate refuses build if supplier costs, lead time, dated comps, or overall bid are missing — no invented figures.
- Undated historical prices excluded from comps. Underwriting UI shows readiness + missing fields.

## 2026-12-12 — Lender gate: package → yay/nay → bid

- After owner underwriting approve: build finance-company package (txt/docx) → **Awaiting Lender**.
- Record package sent; lender **yay** → Ready to Bid; **nay** → back to underwriting.
- Ready to Bid no longer available from owner underwriting alone (lender approval required).

## 2026-12-12 — Ready for Underwriting + multi-quote lead time

- Ops tab **Ready for Underwriting** (`/ops/underwriting`): money + delivery breakdown vs contract window; quote comparison table (price, freight, lead time, meets delivery?, pretax).
- Sam quote form: **estimated lead time required**; shows quotes already on file; keeps adding competing quotes after the first firm quote.
- Firm quote = product total + shipping + lead time → underwriting. Best price flagged unusable when lead time misses contract delivery days.
- Workflow tab label: Ready for Financing → Ready for Underwriting. Locks unchanged.

## 2026-12-12 — P5–P7 offline (FedSift/NextBid locked; finance review; trim)

- **P5:** `fedsift_client` + `federal_intake` status (flagged off); `nextbid_safeguards` preflight wired into `metered_request` (still locked). Config `fedsift_enabled=false`; company-policy FedSift checkbox kept off.
- **P6:** `/ops/finance-review` owner queue after firm Sam quotes — chase / finance-ready / bid path / skip; no profit/margin filter. Underwriting text report on decision.
- **P7:** `blimp_trim` + `docs/acceptance_archive/P7_TRIM_AND_LOCKS_REPORT.md` — park/supersede only; records never deleted. Locks unchanged (NextBid, FedSift, OpenAI ceilings, PAUSE).

## 2026-12-12 — No profit/margin gates on Sam quotes (owner decides)

- Firm quote + shipping always advances to Ready for Financing for owner review.
- Pretax / $3k / margin % still calculated and shown as info only — not used to hide or block chase decisions.

## 2026-12-12 — Quote Ready Contracts (Samantha in-app quotes; no Suppliers Word)

- Renamed product language: **Quote Ready** (not GO). Workflow tab label “Quote Ready”.
- Sam Operations: **Quote Ready Contracts** list (product titles) → fillable quote form matching Example Supplier Quote (requirement, ship-to, delivery, ask-for).
- Form requires shipping accountability (freight cost and/or freight terms); submit writes `SupplierQuote` + `raw_evidence.supplier_quotes`, runs pretax economics; pass → Ready for Financing.
- Suppliers.docx retired for outreach; Finance.docx optional/legacy. Locks unchanged.

## 2026-12-12 — P4 Stage C deep GO path + Word docs (locks preserved)

- `notice_resolve`: sol-style Notice ID → 32-hex via cache or SAM `solnum` search (paid=kept reuse); persists `sam_hex_notice_id`.
- `stage_c_go`: advanced-queue admit; free `list_resources`; budgeted download via existing `sam_documents`; HOLD/stop-spend blocks; completion_audit sync; dual-pass remains on existing lanes after admit.
- `go_word_docs`: `{Product} - Suppliers.docx` + `{Product} - Finance.docx` only after completion audit GO; max allowable supplier cost; prior winners labeled not suppliers.
- Opportunity detail: Stage C panel + generate/download Word (existing UI preserved). Network download not exposed in UI while freeze holds.
- NextBid lock, live OpenAI ceilings, FedSift off, Railway PAUSE unchanged.

## 2026-12-12 — P3 blind CSV audit vs ChatGPT benchmark (locks preserved)

- `csv_blind_audit`: full-file Stage A+B disposition without reading ChatGPT IDs; then optional compare to `chatgpt_benchmark.json`.
- Diff report: coverage, missed-by-M3, extra M3 keeps, HOLD agreement, evidence samples. Manual list is not an answer key.
- Settings → Research: “Run blind audit + compare” (uses inbox `Contract_Notice_Details.csv`). Example schema in `docs/chatgpt_benchmark.example.json`.
- First blind run on owner CSV (2,256 rows): retain 1,644 · pending 171 · reject 425 · hold 0 (title/description-level; package HOLD comes later). Benchmark file empty until owner pastes ~45+5 GO+3 HOLD IDs.
- NextBid lock, live OpenAI ceilings, FedSift off, Railway PAUSE unchanged.

## 2026-12-12 — P2 eligibility / ranking / HOLD / Bid Ready $3k (locks preserved)

- Stage B module `eligibility_rank`: eligibility screen, multi-factor rank (eligibility → suppliers → ease → potential profit → value prefs → deadline), specialized inspection/testing → **HOLD** (stop spend) not NO-GO; ordinary receiving/acceptance does not HOLD.
- Ranking preferences **$20k / $50k** only — not auto-reject floors. Configurable via `M3_RANK_PREFER_VALUE_USD` / `_HIGH_`.
- Bid Ready hard floor **$3,000 pre-tax profit** after written quotes (`M3_BID_READY_PRETAX_PROFIT_FLOOR_USD`); GO / quote-worthy does **not** require $3k. Max allowable supplier cost helper when bid evidence exists.
- Advanced queue refuses admit when HOLD/stop-spend; opportunity detail shows eligibility/rank/HOLD panel (existing UI preserved).
- NextBid lock, live OpenAI ceilings, FedSift off, Railway PAUSE unchanged.

## 2026-12-12 — P1 CSV + business workflow tabs (locks preserved)

- `Contract_Notice_Details` CSV headers aliased; sol-style Notice IDs kept as solicitation # (hex resolve later for attachments).
- Full-file row disposition JSONL on import (retain / reject / hold / pending / duplicate); unknown ≠ automatic reject.
- `source_refs` + research/workflow blobs preserved on opportunity merge.
- Opportunities UI: eight backend workflow tabs with live counts (Worth Investigating → Rejected); In Pipeline shows research %; Ready for Quote gated by completion audit; manual status cannot invent Ready for Quote / Ready to Bid.
- NextBid lock, live OpenAI ceilings, FedSift off, Railway PAUSE unchanged.

## 2026-12-12 — Research completeness checklist (highest priority)

- Persistent `raw_evidence.research_checklist` with owner statuses (Not Started → Disqualifying).
- 22 mandatory full-research requirements; completion % never 100% while mandatory gaps remain.
- Application-enforced `completion_audit` before supplier-quote GO (`go_supplier_ready`); AI “complete” is not enough.
- Historical pricing Unavailable alone does not auto-kill GO when potential profitability is otherwise established.
- Opportunity detail UI: percent, outstanding tasks, blockers, pause reason, cost, full requirement list (existing UI kept).
- Resume metadata (`paused_reason`, `resume_cursor`) on checklist; pairs with bounded advanced queue from P0.

## 2026-12-12 — P0 federal funnel safeguards (offline; locks preserved)

- Federal-only mode parks state/local free-portal discovery (adapters kept; `state_local_discovery_enabled=false`).
- Lead floor default **5 calendar days** (`M3_MIN_LEAD_DAYS`) for quote → underwrite → bid.
- Bounded advanced research queue (`advanced_research_queue_limit`, default 25): finish in-flight before admitting more into SAM PDF / OpenAI hist-review lanes.
- Spend ledger attribution: stage / provider / opportunity_id on reserves/commits; rollups on Research settings (UI preserved). Planning $3/day and $100/mo hard ceiling documented only — **live budgets unchanged** ($1/day, $0.50/job).
- NextBid emergency lock, FedSift production off, Railway PAUSE unchanged (separate owner approval).

## 2026-12-10 — OpenAI budget (owner-authorized) + web price batch

- Budget is $1/day, $0.50/job (owner). A $5/day setting briefly applied 07:03–07:35 CT was a misread and was reverted; ~$0.35 over $1 was spent that budget day.
- Daily OpenAI window settings (`openai_window_daily_usd`, `openai_window_start`) default to the standing $1 from 17:00 Denver.
- Web price batch counts only paid lookups and skips when the budget is empty.
- Historical evidence review (`run_historical_validation_batch`, OpenAI lane, no web search): OpenAI compares free-source awards with the current spec, rejects irrelevant/different-product awards, labels winner type and reliability, and may supply a quantity only by quoting the award text verbatim (code re-checks the quote and divides). Verdicts are kept on `raw_evidence.historical_validation` and re-applied on every profile rebuild. Worth waits (`historical_review_pending`) while a priced award is unreviewed.
- Classification: parts kits titled "overhaul" are products; "open call" events are not firm buys; delivery-address lines are not product lines; web price lookups skip service/construction rows.
- Web list-price batch: product-only prompt (manufacturer/MPN/NSN), bid/aggregator sites rejected, prior accepted prices kept until re-priced, no state written when no lookup ran.
- Historical review: verdict keys returned in brackets ("[A3]") are matched (previously every verdict was dropped); stored answers are re-applied without a new call. "Exact/equivalent" on a part-numbered buy requires the award to show that NSN/part number, otherwise the award is market context only.
- Historical search: a federal supply-class prefix ("48--VALVE") is not a quantity; generic agency words ("Dept", "Office") no longer replace the product keyword.
- Notices of intent and titles that name a service ("Profiling Services") are not product buys; FAR "non-personal services" / "supplies and services" wording alone does not block a supply buy.

## 2026-12-10 — Worth audit: valuation integrity + qualification gate

- Published-estimate extractor rejects regulation citations ("OMB Circular
  A-130" was read as $130M) and FAR threshold wording ("estimated value that
  exceeds $700,000"). Stored regex estimates must re-pass the current rules.
- `committed_award_value` is a buyer fact only: readiness no longer copies
  M3's own estimate into it, and M3-written value methods are never re-read
  as "buyer published" inputs. Unsupported values reset to Unknown.
- Historical unit prices: an award total with an assumed quantity of 1 is not
  a unit price; a pricing profile counts only if one award behind it is usable;
  line match needs ≥50% token overlap.
- Line items: number/unit-only debris, shipping/CDRL lines and option
  quantities are listed but never valued; identical priced twins count once;
  whole-quantity × unit math only when no real line schedule exists.
- Worth gate: IDIQ / BPA / ordering agreements are not pursued (owner rule);
  restricted set-asides fail eligibility unless listed in
  `M3_SET_ASIDE_ELIGIBILITY` (default `small_business`); debris lines do not
  count as extracted.
- Dual pass records critical requirements from the coverage ledger (samples,
  first article, production approval, testing, insurance, bonding, set-aside,
  registrations); shown under Eligibility on the contract page. Reused
  segments keep the paid read's token counts.
- Amendments posted as a separate notice (same solicitation #) alert the
  Worth/held original and link it to the newer notice.
- Deadlines display in the solicitation's own time zone (noon ET no longer
  shows as 5:00 PM). Fuel parts (nozzles, pumps, lines) are no longer
  classified as fuel; category keywords use word boundaries.
- Contract page: historical research labelled required (not optional);
  supplier hit counts without names show as unverified.

## 2026-12-10 — Code cleanup + stall-risk fixes

- Dead code removed (~26.6k lines): 24 unreachable `m3/research` modules
  (one-time audits/repairs/probes), `scripts/_ops_overnight_parallel.py`,
  ~89 uncalled functions, and every `jobs.py` command not referenced by the
  app, schedules, or docs. Kept owner levers (clear trips/circuits, stop lanes).
- OpenAI always runs in its own process (no `M3_OPENAI_PROCESS` toggle, no
  in-drain OpenAI worker). Web list price runs only there.
- NextBid: authorized automatically once per Denver day, hard 200 calls/day;
  restarts do not re-arm.
- One drain at a time: `force` no longer bypasses the drain lock; slot runs
  go through the same drain; the funnel lane waits 30s when one is running.
- Offline paid-NextBid promote runs every 10 min and skips rows already
  promoted from the same paid response. Paid-store lookups use the
  solicitation index (cached) instead of scanning every stored file.
- Every OpenAI client has a timeout (60–180s, 1 retry); OCR has a 45s
  per-page timeout. Research steps and portal fetches release their DB
  transaction before network/OpenAI work.
- A timed-out research step keeps its contract claimed until its thread ends,
  so no second worker starts on the same row.
- SAM budget checks read a cached daily count (ledger re-parsed only when it
  changes) instead of parsing the 900 KB ledger per candidate; ledger keeps 7 days.
- Skipped drain attempts no longer log "starting" or overwrite the running
  drain's status in `/healthz`.
- Tests never touch the Railway database (`tests/conftest.py`); DB tests use
  `M3_TEST_DATABASE_URL` or skip.

## 2026-12-09 (night) — 7-day lead rule + amendment alerts

- Owner rule: contracts closing in 7 days or less are scrapped (not enough
  time for supplier quotes + underwriting). Intake scrap reason
  `closes_within_7_days`; active rows archived with `inside_min_lead_window`
  (`M3_MIN_LEAD_DAYS`, default 7). Exempt until actually past due: status
  `pursuing`, and the 12 Worth rows grandfathered when the rule started
  (`lead_window_grandfathered`). A later amendment that moves the deadline
  out past 7 days brings a scrapped row back for one re-check.
- Amendment alerts: when an uploaded listing is an amendment of a Worth,
  held, or pursued contract, that contract gets an AMENDED badge on the list
  and an "Amendment posted" banner on its page until acknowledged.
- Free-research priority window moved to 7–14 days out.

- Root cause of the 12-hour stall: pure-Python PDF text extraction ran in
  abandoned timeout threads and held the GIL (process pinned at 1 core), a
  budget lock was held across file I/O, and temp-file descriptors leaked
  (9k open). PDF parsing now runs in a killable child process; fd leak and
  lock contention fixed; drain phases each survive a DB error.
- DB uses the Railway private network.
- OpenAI work (dual pass, line profiles, web list price) runs in its own
  supervised process (`python -m m3.research.parallel_lanes openai`).
  Budget reservations take a
  Postgres advisory lock so the $1/day, $0.50/job caps hold across processes.
- Worth: standalone-biddable rule. Blocked when every line is a service,
  when an all-or-none award includes service, or when a per-line award has
  no product line worth >= $10k.
- Sheet duplicates: same exact title AND same solicitation only; the newest
  posting is kept (older = `superseded_by_newer_posting`). Worth/held/pursued
  rows are never archived by dedupe. Contracts removed from the funnel are
  suppressed on later uploads unless the listing is an amendment (newer
  posting, changed deadline, or amendment wording), which re-checks once.
- Free research runs rows closing within 72h first, regardless of cohort seats.
- `/healthz/detail` `stage_age`: count and oldest-untouched hours per stage;
  `STAGE_STUCK` logged for any stage over 6h. Funnel failure and PDF stall
  alarms reset the DB pool.

## 2026-12-09 — Web list-price lookup for value-blocked products

- Owner-authorized (narrow grant `openai_web_price_lookup_authorized`; the
  general `openai_paid_web_search_authorized` stays off). Repair lane runs
  `run_web_list_price_batch`: only rows whose sole Worth blocker is unproven
  value after every free channel came back empty.
- Runs only while paid OpenAI is open (5 PM Denver window, shared $1/day),
  max 10 lookups/day, one call per opportunity, retry after 7 days.
- A price is used only if its source URL is among the search citations and
  the product is an exact/equivalent match. Full response kept on
  `raw_evidence.web_list_prices` and the `value_web_price` ResearchRun.
- Line items match catalog/web prices by exact description before tokens.
- Gate: "overhaul kit" is a parts buy, not a service.

## 2026-12-08 — Worth entry time + NEW badge

- `raw_evidence.worth_entered_at` is stamped only when an item enters Worth
  (re-checks no longer move it); cleared on exit. `worth_history` keeps the
  last 12 entered/left events with exit blockers.
- Opportunities list shows "In Worth since <date> CT" and a NEW badge for
  items that entered in the last 24h. Pre-existing Worth rows were backfilled
  from session logs and flagged `worth_entered_at_estimated` (shown with `~`).

## 2026-12-08 — In-app repair lane (no operator SSH needed)

- New `repair` parallel lane (every 3 min): pages through package docs with
  host-local / `missing_blob` paths and re-points them at bytes that exist on
  `/data`; stamps Worth on dual-complete valued rows whose gate already passes
  (owner holds and value hard-stops still enforced).
- Historical pricing falls back to the line-item NSN when dual only recorded
  it on a line.

## 2026-12-08 — Worth path: blob path heal + promote no-wipe

- Dual-pass resolves Windows laptop `storage_path` values onto
  `/data/package_blobs` (was treating present PDFs as missing blobs and
  reopening doc_capture forever).
- `save_opportunity` merges `raw_evidence` on re-promote so sheet/import
  updates no longer wipe doc/dual/value/auto_pipeline progress.
- Four-phase falls through to legacy dual/worth_gate when coverage is
  incomplete or dual reopened — stops monopolizing the ladder.
- Package step re-pulls SAM when `downloaded_count>0` but no real bytes
  exist on `/data` (phantom package rows were skipping the API forever).

## 2026-12-08 — Never-stop sheet import (tab-safe)

- SAM sheet Confirm→Import queues a durable job on `/data/sam_sheet/jobs`
  and returns immediately; in-app worker finishes screening if the tab/laptop
  closes. Status at `/settings/research/sam-sheet/status`.
- Permanent rule: uploads must not pause research or require redeploy;
  Railway in-app runners are the only overnight authority.

## 2026-12-08 — Login unblock: stop idle-in-transaction stampede

- Classify workers release DB before SAM HTTP (was flooding Postgres with
  idle-in-transaction and starving login after sign-in).
- Parallel lane worker depth capped (6) so web requests keep pool headroom.
- `/healthz` is cheap again; detail moved to `/healthz/detail`.
- Watchdog respects `M3_PARALLEL_LANES_ENABLED=0` (no force-restart when paused).

## 2026-12-08 — SAM Notice ID on rows + exact-title dedupe

- Sheet import + promote now persist `notice_id` / `sam_notice_id` on
  `raw_evidence` (not only inside `external_key`), so UI never shows a blank
  Sam Notice ID for federal SAM rows.
- Upload dedupe: Notice ID first, then exact title (all words 100%) when Sol#
  matches — no fuzzy title merges. Post-import hygiene archives DB duplicates
  the same way.
- Live backfill synced ~11k notice IDs; archived ~4.4k exact title+Sol# dupes.

## 2026-12-08 — Account every doc + never sit idle

- `doc_capture.resource_class` = files|links|empty on every classify stamp;
  limbo rows (classified but neither lane flag) get local retag + re-classify.
- Parallel lanes: accounting snapshot in heartbeat, idle recovery, outer
  60s watchdog force-restarts if heartbeat goes stale.
- In-app supervised classify/funnel/NextBid/PDF (no orphan overnight PID);
  NextBid discovery skips durable-cached pages / prefers uncached detail.

## 2026-12-07 — Always-moving live cadence (API pauses NEW only)

- Free classify lane: public SAM list stamps `link_only` vs `has_pending_files`
  so portal never waits on PDF and PDF only sees known files.
- Drain always runs portal + free commercial + already-paid NextBid promote;
  parks `sam_files` when PDF remain=0 (unless soft-cap ignore); OpenAI lane
  only when paid + remaining ≥ $0.05.
- Offline NextBid promote no longer blocked while metered NextBid is unlocked
  (zero metered calls; paid=kept store only).
- Daily OpenAI window: at 17:00 America/Denver authorize $1 until 23:59, then
  revert to $0 / paid off. Free/docs never wait on OpenAI.
- Live/production only — no local-only funnel execution.

## 2026-12-07 — SAM PDF lane prefers never-tried attachments

- `sam_files` no longer pads batches with already-terminal doc_capture rows.
  Remaining PDF credits go to queued/never-tried product solicitations
  (soonest deadline), not wasted “already_terminal” skips.
- Wider deadline-ordered scan for the SAM files pool.
- Doc lanes no longer truncate batches to funnel capacity (~12–500 seats);
  that cap still applies to research/OpenAI waves only.
- `sam_files` SQL-excludes known portal/link markers and scans a wider
  deadline window so never-tried downloadable attachments are not starved
  by soonest-deadline portal rows.
- Hard file-only PDF gate: spend only when inventory proves downloadable
  SAM files. Link-only / unlisted rows never enter the PDF lane.
- Exhausted PDF budget no longer blocks free portal/HTML doc capture.
- PDF daily ledger meters successful file keeps (and 429 pressure) only —
  link/400/404 failures no longer consume the allotment after a mistaken call.

## 2026-12-07 — SAM PDF lane ignores full funnel cohort

- `sam_files` / `portal_links` doc-capture no longer skip non-members when the
  500-seat funnel is full. Daily PDF credits rank soonest-deadline product rows
  across the backlog so the 900 allotment can actually be spent.
- Note: SAM `type=link` attachments are still not sent to the PDF download API
  (SAM returns 400); those go through the free portal HTML lane instead.

## 2026-12-07 — December NextBid 200/day + OpenAI b2b + fit→funnel

- Owner December 2026 daily NextBid ceiling: **200** credits/day (baseline 100
  after Dec 31). Durable override + env; job still ≤50; daily slot still ≤5/≤10/0 docs.
- STAGE_C acquisition fits auto-promote into Opportunities + auto-pipeline.
- OpenAI: two consecutive API failures pause paid research (audit + owner clear).

## 2026-12-07 — NextBid free-first (SAM-style) daily allotment

- Daily NextBid slot: ≤5 search + ≤10 detail; **0** paid doc credits.
- Per opportunity: probe/fetch original gov links **before** `get_opportunity`;
  skip paid detail when free text/docs already suffice.
- Prefer free boards/SAM for volume; NextBid only for thin gaps.
- Discovery uses owner filter only (`open` + `commodities` + non-federal,
  deadline sort) — no shotgun keyword queries. Pre-detail skip: sole-source,
  services/construction/lease, and titles with no product hint.
- Fail-closed detail pool: no `listings`/`expired` fallback; RFI/sources-sought
  → non-solicitation; `listing_title_hard_reject` + huge-package gate before
  `get_opportunity`.

## 2026-12-07 — NextBid scheduled run SOP decision + fresh discovery

- Daily acquisition binds an owner-authorized SOP acquisition decision so metered
  search/detail are not blocked by `paid_nextbid_blocked_no_approved_acquisition_decision`.
- Refreshes discovery query completion each run (stale checkpoint had been skipping
  all searches). Detail prefers still-open deadlines; worker threads re-bind the
  decision (ContextVar does not cross the pool).

## 2026-12-07 — SAM PDF credits: soonest deadline first

- Parallel SAM file doc lane ranks by attempt class, then soonest `deadline_at`,
  then hist/high-value/funnel soft boosts. Near closes no longer lose PDF budget
  to farther funnel/high-value rows.

## 2026-12-07 — NextBid SAM-style attachment gate

- Probe solicitation/attachment links cheaply before any paid NextBid doc spend.
- Free gov / inventory URLs must be exhausted first; type=link and portals are
  skipped (same class as SAM `skipped_link`). Paid `get_document_download` only
  for real sha256 after free path; returned download URLs are probed too.
- Two consecutive bad paid URLs stop further spend on that opportunity.

## 2026-12-07 — NextBid back-to-back error hard stop

- Two consecutive metered NextBid failures (transport / 429 / 5xx / other 4xx)
  engage emergency stop, pause the scheduler, and write
  `NEXTBID_BACK_TO_BACK_ERROR_AUDIT.json` for owner review before any unlock.
- Success clears the streak. Owner killswitch clear also resets it.

## 2026-12-06 — Paid NextBid → free funnel reuse

- Offline promote: already-paid NextBid packages + `get_opportunity` bodies enter
  the shared free auto-pipeline (same checks as SAM). Emergency lock stays on;
  zero new metered NextBid calls.
- Free ladder hydrates matching seats from `nextbid_paid_responses` by nb_id /
  solicitation. Job: `nextbid-offline-promote`.
  Build: `20261206-paid-nextbid-free-reuse`.

## 2026-12-06 — Verified unit-price gate

- Invented commercial benches (`BENCH-*`, `*benchmark*`, unsourced
  `commercial_or_manufacturer_price`) no longer count as usable hist unit $
  and cannot stamp Worth. Worth stamp also rejects hist-derived value when no
  verified award/catalog/buyer source remains.
- Known amounts under the $10k floor cannot promote via docs/hist alternate
  paths (`value_partial_below_floor_unconfirmed` no longer bypasses).
  Build: `20261206-verified-unit-gate-v2`.

## 2026-12-06 — Value-gap auto-requeue

- When Worth fails for missing verified unit/award/catalog $, seats requeue to
  `historical_pricing` + `supplier_research` (cap 3) instead of idling or
  inventing commercial benches. Audit value-holds clear on requeue.
- Bulk helper `requeue_value_gap_holds` for held demotes.
- Hist “exact match” without a sane unit $ no longer clears Worth; never stamp
  Worth on `value_unknown` / missing amount.
  Build: `20261206-value-requeue-v2`.

## 2026-12-06 — Portal fail-fast (no re-admit)

- External portal fetch: instant same-call retry; second miss releases the
  funnel seat instead of re-chewing dead NECO URLs every drain.
- Cohort admit skips `portal_exhausted` / `external_portal_fetch_failed` so
  dead portals cannot immediately re-occupy seats.
- Drain interval left at 15s (5s idle cut does not help).
  Build: `20261206-portal-no-readmit`.

## 2026-12-06 — Free-path max throughput

- Doc/free worker ceiling raised 64→96; DB pool env-tunable (default 40+40).
- Prod free sprint: workers 80, drain interval 15s, wall 1200s, funnel ~480.
  Build: `20261206-free-max-throughput`.

## 2026-12-06 — Seven-day operations default

- Acquisition + funnel drain run **all 7 days** unless manually disabled
  (`SCHEDULER_*` / NextBid lock) or opted into
  `M3_ACQUISITION_WEEKDAYS_ONLY=true`. Funnel drain defaults on for weekends.
  Build: `20261206-seven-day-ops`.

## 2026-12-06 — Audit gate heal (false Worth blockers)

- Award basis: extract comparative/best-value + LPTA + “make a single award”;
  heal unknown dual types from package text (Kubota was false-blocked).
- Value: incomplete/partial below-$10k estimates are not hard rejects (WAPA);
  reject absurd hist unit prices (≥$500k) that polluted dump-truck totals (~$299M).
  Build: `20261206-audit-gate-heal`.

## 2026-12-06 — Autonomous catch-up (shortlist root causes)

- Kill regex: bare `custom` no longer hard-eliminates (cones “custom stenciling”);
  require `custom print/printing/binding`. Softened SOW/PWS/brand-name/auth/install
  out of funnel hard-kills.
- Discovery: `is_product_only=false` with want=PRODUCT still FETCH_DOCUMENTS;
  step-3 MIX/install-adjacent research-queues instead of trash.
- OpenAI lane advances `doc_capture`/`package` for empty packages and
  finish-line/high-value rows (no more dual seats with 0 pages).
  Build: `20261206-autonomous-catchup`.

## 2026-12-06 — Sticky owner_worth_hold

- `apply_worth_reviewing_flag` honors `raw_evidence.owner_worth_hold` so audit holds
  (CDC mobile labs 47QMCA27Q0006) cannot auto-repromote. Build: `20261206-owner-worth-hold`.

## 2026-12-06 — Reopen duals with missing package blobs

- Dual seats with download stamps but no durable `/data/package_blobs` file were
  looping on truncated 8k excerpts (`package_prep_truncated`) with $0 OpenAI spend.
- `_step_dual_pass` now requeues those to doc_capture. Build: `20261206-missing-blob-reopen`.

## 2026-12-06 — Four-phase idle no longer starves dual/commercial

- `advance_one` falls through to legacy ladder when four-phase returns idle but
  `decide_next_action` still has dual/value/supplier work.
- Clears stale `case.closed=not_worth` that left funnel seats on `dual_pass_review`
  with $0 OpenAI progress. Build: `20261206-fourphase-fallback`.

## 2026-12-06 — Installation blocker: no bare FAR/PWS hits

- Bare `installation` in package text demoted Pressure Gage + Scan Tools (owner keep).
- Require provide/complete/remove-existing/commission phrasing; FAR portable defs and
  “stored prior to installation” no longer block. Build: `20261206-install-hygiene`.

## 2026-12-06 — Funnel dual regex: no trailing word-boundary

- Trailing `\b` on `_NOT_BIDDABLE_PRODUCT_RE` skipped titles like `File Number:` (colon is non-word).
- Added grant/vehicle/playground/NDA/aggregate killers; purged 8 more dual seats (dual 23→15, all product-shaped). Build: `20261206-funnel-product3`.

## 2026-12-06 — Funnel: hard-kill non-product dual seats

- ~80% of funnel dual seats were custodial/roof/MAPS/janitorial mis-tagged `product_supply`.
- `decide_next_action` now hard-eliminates title/scope blockers before OpenAI dual.
- Drain scrub `scrub_funnel_non_product_duals` releases those seats every cycle.
- Expanded non-biddable title regex (support services, paving, barracks, overhaul, etc.). Build: `20261206-funnel-product`.

## 2026-12-06 — Worth hygiene: size standards, ceilings, installation

- Never treat NAICS/SBA size-standard dollars as contract value (blast booth $12.5M false ballpark).
- Contract ceilings stay labeled for display but are excluded from Worth ballpark signals.
- Installation / remove-existing / commissioning block Worth (product-resale only).
- Deduplicate twin dual line items before line×unit valuation (amendment duplicates).
- Owner audit demoted FA462527Q1006 (reject) and 47QMCA27Q0006 (hold). Build: `20261206-worth-hygiene`.

## 2026-12-06 — Drain session revive after parallel free

- After parallel doc/free lanes, plain `rollback` was not enough — main session stayed in `PendingRollbackError` and aborted worth-path / free-general (OpenAI lane result often never collected).
- Revive = ping or close/reopen `SessionLocal` before worth-path and free-general; catch per-phase so one bad session cannot kill the whole drain. Build: `20261206-drain-revive`.

## 2026-12-06 — OpenAI thrift: free kills first, conditional pass2

- Ladder: virgin duals no longer jump ahead of free value/hist/supplier/worth-gate; only mid-OpenAI resumes (`pages_analyzed>0` / `budget_resume_at`) skip ahead.
- Dual analysis default: one strong pass1; pass2 runs when pages≥25, high-value flag, thin/missing buying profile, parse error, or risk unknowns. Env `M3_OPENAI_PASS2_MODE=always|never|conditional`.
- Waived pass2 still stamps `independent_checked` / `pass2_complete` so Worth gates stay honest without a second buy.
- Owner +$1 OpenAI until local midnight ($2 day ceiling, auto-revert). Build: `20261206-openai-thrift`.

## 2026-12-06 — Single-cohort funnel (finish or kill, no soft idle)

- Capacity ≈144 (`workers×6`). Admit that many; maximize steps until **Worth** or **hard eliminate**.
- Soft `idle` does **not** free a seat and does **not** finish a contract — incomplete idle members are reopened onto the ladder.
- Slot frees only on `worth_reviewing` / owner pursuit, or hard kill (parked, expired, non-product, out of scope).
- **Catch-up fill:** free seats go to furthest-along first (dual → worth gate → commercial → docs).
- **Ordered multi-funnel:** finish / commercial / docs may run in parallel, but in order — deeper waves first; virgin doc outsiders wait while seats are full of unfinished deeper work.
- Soft idle ≠ done. Env: `M3_FUNNEL_COHORT_SIZE`. Build: `20261206-funnel-cohort`.

## 2026-12-06 — Finish-line priority (real yield)

- OpenAI drain no longer strips $100k+ / finish_line_priority when packages exceed 40 pages (was starving Miller/GPU duals).
- Finish-line flag jumps dual queue ahead of doc-churn junk.
- Build: `20261206-finish-priority`.

## 2026-12-06 — Fake “incomplete buying profile” gate heal

- Award aliases (LPTA spelling variants, multiple_award, IDIQ prose) normalize instead of `award_basis_extraction_failed`.
- FOB destination with blank freight implies contractor-paid delivery (FAR norm) — stops false `shipping_extraction_failed`.
- Dual write path heals those fields and clears `line_items_complete` when zero usable lines.
- Build: `20261206-profile-gate-heal`.

## 2026-12-06 — Package extract + fulfillment obligations (FieldFox)

- Dual package prep no longer treats extensionless content-hash blobs as excerpt-only: route PDF/XLSX/DOCX via original filename + magic bytes (`_package_blob_kind`).
- Normalize Windows ``\data\...`` storage paths to POSIX on read/write; missing blobs no longer silently freeze dual on short excerpts.
- Worth/commercial gates block multi-day on-site training and multi-year return-to-OEM calibration plans (`fulfillment_obligation:*`) — not incidental warranty/WAWF “training” boilerplate.
- Dual prompts require priced training/calibration/OEM-care lines as separate line items.
- OpenAI drain slices 90s→180s; bind drain generation on OpenAI lane.
- Build: `20261206-pkg-path-heal`.

## 2026-12-06 — Worth accuracy UI: partial value, category, delivery place

- Detail page shows purchasing-line valuation completeness (priced vs unpriced, subtotal, whether full contract value is established) so a buyer ballpark is not mistaken for the whole buy.
- `microwave analyzer` / FieldFox / Keysight classify as `test_measurement`, not kitchen Appliances.
- Shipping/FOB evidence surfaces Delivery destination and Place of performance separately from listing city/state; Nellis AFB parsed for FA486127Q0003.
- Build: `20261206-worth-accuracy-ui`.

## 2026-12-06 — Cap doc workers; keep UI/healthz from DB starvation

- 96 workers + 5m idle-in-txn held ~70 connections; `/healthz` timed out and the site froze.
- Default doc workers 96→24 (cap 64); pool 15+25; idle-in-txn timeout 90s (still above doc step 75s).
- Build: `20261206-db-pool-cap`.

## 2026-12-06 — Fix doc-lane DB storm (idle-in-transaction kills)

- Root cause: 96 doc workers held open DB transactions across SAM/portal HTTP; Postgres `idle_in_transaction_session_timeout=30s` killed them mid-download → OperationalError / PendingRollbackError (365/366 “errors”, near-zero downloads).
- Raise idle-in-txn timeout to 5m (still bounded); enlarge pool (25+55); recycle connections.
- Release/commit txn before SAM download I/O; close pre-check session before network steps; classify `db_conn` skips in logs.
- Build: `20261206-db-idle-txn`.

## 2026-12-06 — Repo hygiene: remove obsolete runners / TEMP / stale docs

- Deleted `scripts/archive/build_runners/*` (Build 001–002p acceptance/runners).
- Cleared `TEMP/` diagnostic dumps and local `data/acceptance` job residue.
- Removed active-docs dumps `BUILD_002I_VERIFIED_OPPORTUNITIES.json` and stale `RELEASE_ROADMAP.md` (002I copy remains in `docs/acceptance_archive/`).
- Kept all `tests/test_*.py` — every module still targets live `m3/` code.

## 2026-12-06 — Worth efficiency: fake dual, bool qty, OpenAI queue

- Clear `review_complete` without OpenAI method (deterministic leftovers); requeue for real dual-pass.
- Scrub boolean/`True` quantity pollution; reject on write.
- OpenAI lane prioritizes dual_pass with local docs + firm qty still needing coverage.
- Jobs: `reopen-fake-dual-pass`, `scrub-bool-qty`. Build: `20261206-worth-efficiency`.

## 2026-12-06 — OpenAI dual-pass concurrent with doc downloads

- Owner: docs and OpenAI should run at the same time. Drain now runs three lanes in parallel — SAM files, portal links, and OpenAI dual-pass (own DB session) for the full wall clock.
- Removes the old “docs first, OpenAI last 120s” reserve that starved dual-pass overnight. Build: `20261206-openai-concurrent`.

## 2026-12-06 — Portal NECO SSL: install curl; never stamp pass on fetch fail

- Prod NECO fetches were failing `CERTIFICATE_VERIFY_FAILED` because the slim image had no `curl` (httpx fallback).
- Dockerfile installs `curl` + `ca-certificates`. Failed portal fetches no longer stamp `portal_addl_docs_pass` (so they retry).
- Build: `20261206-portal-curl-ssl`.

## 2026-12-05 — Double-check all pre-change portal HTML for attachments

- Owner: cannot miss attachments on anything done before the chase. Any portal terminal without `portal_addl_docs_pass=v2` is debt.
- Job `reopen-portal-attachments` queues all ~HTML/legacy/failed portal rows back onto the free portal lane.
- Note text alone no longer clears the debt. Build: `20261205-portal-attach-recheck`.

## 2026-12-05 — All portal HTML checked for attachments

- Owner: **every** external/portal HTML page must be scanned for attachment indexes + PDF/DOCX/XLSX/ZIP (same host) — not NECO-only.
- Labels: Additional Documents / Attachments / View Documents / Download Documents / Supporting Documents / Attached Files.
- Legacy `researched_external_portal_html` without an attachments pass is reopened on the portal lane. Build: `20261205-portal-attach-all`.

## 2026-12-05 — Portal HTML must chase Additional Documents

- Owner: external/portal HTML is not done if the page has attachment links (NECO “Click here for Additional Documents”).
- Detect legacy `researched_external_portal_html` rows that never captured `additional_documents`; portal lane reopens them and downloads free NECO PDFs.
- Anchor-text + `?sol=` / `?soln=` matching hardened. Build: `20261205-portal-addl-docs`.

## 2026-12-05 — Dual doc lanes: SAM files + portal links in parallel

- Why downloads stalled at 442: one worker pool mixed link-only and file pulls; links won.
- Drain now runs **sam_files** and **portal_links** lanes concurrently — both move, neither starves the other.
- Build: `20261205-dual-doc-lanes`.

## 2026-12-05 — Watchdog stays awake (reasonable step leashes)

- Step timeouts pulled back to modest bumps: free 20s / commercial 60s / doc 75s / OpenAI 120s.
- Stall silence stays **15s**; watchdog poll **3s** so hung drains recover fast. Long work must keep beating.
- Throughput wall/workers unchanged; tonight still download until SAM 429 (soft-cap ignored).
- Build: `20261205-watchdog-tight`.

## 2026-12-05 — Throughput: only SAM/OpenAI should pace us

- Drain wall **600s**, interval **45s**; doc/free batches use the full free window (no 55–100s toy slices).
- Doc workers default/prod **96** (cap 256).
- Worth/OpenAI focus uncapped from the old 12 — daily/job budgets remain the spend ceiling.
- Build: `20261205-throughput-unthrottled`.

## 2026-12-05 — SAM downloads stalling: ledger race + empty queue monopoly

- Root cause: concurrent doc workers shared `download_policy.tmp`; one `replace` deleted another's temp → `FileNotFoundError` aborted live `list_resources` / downloads (not 429 / soft-cap).
- Unique temp files for policy + PDF ledger writes; persist failures never kill SAM calls.
- Cache-first path now reuses on-disk `sam_keep` bytes into the package (was returning `saved_documents=[]`).
- Doc batch deprioritizes portal/empty queued rows so never-tried downloads get slots.
- Build: `20261205-sam-dl-race-fix`.

## 2026-12-05 — Park non-product no-qty; CLIN KT/LO units

- Remaining null-qty after docs: extract `KT`/`KIT` CLIN schedule rows (e.g. `3 KT SHIP TO`); ignore `1 LO NSP EXHIBIT` data lines.
- Clear RFI / sources-sought / SOW / service shapes with docs but no firm product qty → `researched_no_firm_product_qty` terminal (drain stops retrying).
- Product-shaped blank SF-1449 (no EA/KT in attachment text) → one synopsis/`noticedesc` attempt before leaving qty null.
- Drain reparse bump `clin_kt_units_v2` for already-researched null-qty packages (no SAM credits).
- Build: `20261205-qty-park-clin-kt`.

## 2026-12-05 — Qty extract + UI refresh after docs (pipeline expansion)

- CLIN/schedule `0001AA … 35 EA SHIP TO` now beats FAR word-paren boilerplate (`two (2) sides` / shelf-life codes) that was wiping scalar qty to null.
- After doc_capture: refresh `unavailable_reasons` / field_status; clear sticky dual_pass `no_extracted_text_yet` when text exists; re-run worth gate.
- Drain reparses researched docs with text but missing qty (no SAM credits).
- Build: `20261205-qty-ui-pipeline-refresh`.

## 2026-12-05 — Ignore 900 soft-cap tonight; probe on production until 429

- Owner: `SAM_PDF_IGNORE_SOFT_CAP=1` — internal 900 ledger no longer blocks file downloads; spend still recorded.
- Limit discovery runs on **production** (`sam-limit-probe`): download files until two consecutive HTTP **429**s, then hard-stop + timestamp.
- Soft-cap 900/100 reserve resumes when the ignore flag is cleared after limit is known.
- Build: `20261205-sam-ignore-softcap-probe`.

## 2026-12-05 — SAM 429-only limit tracking + cache-first links

- Owner protocol: job `sam-limit-probe --owner-authorized`.
- **Only HTTP 429** counts as allowance/rate-limit for hard-stop. 401/403/404/400/5xx recorded separately — never mistaken for exhausted quota.
- **Cache-first:** reuse `sam_keep/documents/*/resources_*.json` and stored portal URLs; live SAM list/download only when that data is missing. Link-only cached listings never trigger download (or a second list) just to re-fetch the web link.
- Soft-cap **900** successful downloads; hold **100** of 1000 as reserve.
- Build: `20261205-sam-429-cache-links`.

## 2026-12-05 — Links + synopsis are evidence (save SAM PDF calls)

- External portal URLs (NECO) are followed as free HTML evidence — no longer a doc-capture dead-end. 63/63 hist-priority NECO opps valued with **0 PDF credits**.
- NECO **Additional Documents** (`necoattach.aspx` → PDF) are downloaded into durable `portal_docs/` and registered on the package — free, no SAM PDF credits.
- Empty/useless attachments fall back to SAM `noticedesc` synopsis (1 search credit, paid=kept, curl + 25s hard timeout — httpx was stalling 60–190s).
- DLA qty parse prefers `Total Line-Item Quantity` over History/prior-award counts.
- Build: `20261205-hist-use-and-free`.

## 2026-12-05 — Hist-priced opps prioritized for active doc retrieval

- Of 76 hist-usable/unvalued: **75** have no solicitation docs downloaded; **1** has a PDF but no firm qty extracted; **0** have OpenAI line qtys unused; **0** proven “no firm qty.”
- Stamp `sam_doc_priority=hist_unit_price_needs_current_qty` + drain boost so after SAM PDF reset these pull current docs first (active retrieval — correct use of allowance).
- No additional valuations possible from local store alone — qty is not in listing text or cached extracts.

## 2026-12-05 — Use captured hist prices + SAM-free hist research

- Root cause of 84 hist-usable vs ~40 valued: archive apply wrote unit $ but never rebuilt `pricing_profile` or re-ran `value_research` (stale completed step).
- `sync_historical_pricing_into_opportunity`: rebuild profile from usable awards → re-run valuation; jobs `hist-revalue` / archive apply call it.
- Historical qty lookups are **free-first** (USAspending text → falextract hits → public notice HTML). SAM Opportunities API for hist is **off by default** (`hist_sam_api_enabled=false`); stamps `sam_api_blocked_pending_owner_approval` until owner unlocks.
- Job `hist-free-qty`: contract-driven free qty/unit $ only — no SAM API credits.
- Build: `20261205-hist-use-and-free`.

## 2026-12-05 — Contract-driven research (no historical warehouse)

- Permanent rule: M3 finds info per opportunity; does not mirror external procurement databases.
- SAM archive path defaults to **stream + hit cache only**; full CSV download requires `--owner-authorized-bulk-download`.
- Job `hist-archive-cleanup`: verify opportunity-linked evidence, then delete raw `sam_archive_keep/files/*.csv`.
- One-time owner-approved FY download may finish; then cleanup raw files (hits + opp evidence retained).

## 2026-12-05 — Historical unit prices from SAM public archives

- Working source beyond Opportunities API: GSA falextracts daily + FY archived CSVs (keyless, privacy=Public).
- `m3.research.sam_archive_extract`: match `Sol#`, parse CLIN/qty from Description, derive unit $ = award total ÷ verified discrete qty.
- Job `hist-archive-qty` (heartbeats + wall-clock caps; DB closed during scan; archive-only apply — no SAM API stalls).
- Reject non-discrete UOMs (ft/lbs) so “25 FT chain” cannot become qty=25.
- Validated on live inventory: new unit prices e.g. SPRPA125QES64 → $10,705.86 (qty 3); N0010425QQD32 → $5,910.67 (qty 3); SPRHA4-26-R-0191 → $24,577.32 (qty 19).
- Build: `20261205-hist-archive-qty`.

## 2026-12-05 — Historical quantity pipeline (award → unit price)

- Exact MPN hits without verified qty are the valuation bottleneck (~1.5k totals, almost no unit $).
- Chain: award → solicitation_id → original notice / schedule → verified qty → unit $.
- Enrich **all EXACT** USAspending hits with award detail (not only top 5) to capture `solicitation_id`.
- Quantity hunt uses **SAM search** budget (not PDF); inactive-first; prefer newest awards; free notice HTML after synopsis miss.
- Local **triage** stamps `not_attempted_sam_eligible` vs `sam_notice_outside_api_window` vs `needs_usaspending_detail` without burning credits.
- Gap summary buckets: **not researched** / **needs alternate document channel** (archive/schedule) / **exhausted free API** — outside SAM API window is NOT final unavailability.
- Raise SAM qty attempts (8) / external lookups (20); preserve prior awards on empty refresh.
- Build: `20261205-hist-qty-pipeline`.

## 2026-12-05 — Commercial research validation fixes

- Wire `fetch_text` into auto `_step_supplier` (site search was activated without HTTP fetch on some paths).
- TD SYNNEX: look up all dual-pass line MPNs (not truncated opp-level stem); classify `product_not_in_catalog` vs parse failure.
- Public price quality: reject generic description queries; drop integer near-duplicates of decimal prices; add manufacturer/specialty search targets.
- Historical: free quantity from USAspending award-detail description; skip SAM quantity lookups when PDF budget exhausted.
- Competitive: persist award samples; research_complete no longer treats empty hist/competitive stubs as searched.
- Build: `20261205-commercial-validation`.

## 2026-12-05 — Research efficiency surgical fixes

- USAspending search/detail **ResearchCache** (72h); stronger keywords from dual-pass identity; skip redundant keyword calls; honest unit-price counting (no raw award totals as unit $).
- Competitive: fix EXACT match_class detection; classify winners (OEM vs reseller) with evidence; exact match alone ≠ independent reseller.
- Supplier: activate public site search on auto drain; attempt TD API without silent `hardware_pa_ok` skip; catalog URLs are leads only until fetched.
- Honest `research_outcome` stamps; reopen false completions (`reopen-false-research` job + drain). Build: `20261205-research-efficiency`.

## 2026-12-05 — SAM root-cause fix (400 links / 401 restricted)

- Forensics: 400 = `Download not available for links`; 401 = `User is not authorized` on real files. Public v3 listing/download are unkeyed; api_key does not fix 401.
- Never call download for `type=link`; classify listing before spend; access-restricted markers are clearable after auth fix; circuit pause on systemic auth / access-restricted streak.
- Concurrent per-resource locks; list cache; reuse kept files; post-reset validation hold (small queue until ≥3 live OK downloads).
- Metrics on `sam_pdf.metrics` (requests/success/fail/dupes/packages). Build: `20261205-sam-rootcause`.

## 2026-12-05 — SAM no-repeat + drain generation kill-switch

- SAM attachment pool: reuse today's paid `resources_YYYY-MM-DD.json` listing; permanent fail markers for 400/401/403/404 (and empty bodies); skip re-buy when durable meta already keeps the resource.
- Drain generation: each drain cycle bumps a generation; stall recovery invalidates it before lock release; worker threads bind generation; SAM list/download and OpenAI dual-pass refuse spend when superseded.
- Build: `20261205-sam-gen-guard`.

## 2026-12-05 — Mandatory drain watchdog (15s silence)

- Heartbeat watchdog: drain phases/steps must `beat()`; **15s silence** ⇒ release run-lock and recover so the next tick restarts (lock stale steal ~20s).
- Soft step timeouts: free **15s**, doc **45s**, OpenAI **90s** — hung opp returns `watchdog_step_timeout` and the batch moves on.
- `/healthz.watchdog` exposes heartbeat age / stall counts. Build: `20261205-drain-watchdog`.

## 2026-12-05 — Post-deploy throughput: portal noise vs real downloads

- Measured burst “20 opps / ~7–12s” is almost entirely FedConnect/external-portal terminals (0 files). Sustained file rate must count `package_documents` downloads, not `advanced_steps`.
- Skip OpenAI dual-pass when no analyzable local package; stop empty-package reopen loops on portal/no-attachment terminals.
- Parallel free commercial batch (value/historical/competitive/supplier/prelim) across opportunities; healthz exposes `phase_timings` / `parallel_docs` / `parallel_free`; idle sleep cuts to 45s after productive/timed-out cycles.
- Build: `20261205-postdeploy-throughput`.

## 2026-12-05 — Four-phase calls dual-pass OpenAI

- Audit follow-up: four-phase Research now invokes `_step_dual_pass` (production path). Cases stay open with `openai_coverage_pending` until OpenAI coverage completes; Worth still cannot pass on deterministic-only schedules.

## 2026-12-05 — OpenAI ROI: more complete contracts per dollar

- Fixed false preflight block: obsolete `$0.012/page×2` planner stopped large packages at 0 pages analyzed; gate now uses one segment-pair estimate and calibrated averages.
- Larger segments (20k chars) + leaner Pass2 prompt (no repeated buying-profile teaching) → ~44% fewer calls / ~27% lower estimated token $ on the 8-package benchmark (all pages still covered).
- Segment content-hash cache (`ResearchCache`, analysis versioned) + skip redundant `line_item_profile` when profile already complete; spend meta includes `identity_key` / content hash.
- Optional `openai_dual_pass_economy_model` for Pass1 with escalate-on-parse-failure (default off).
- Evidence: `data/openai_roi_benchmark_20261205.json`. Coverage standards unchanged.

## 2026-12-05 — OpenAI full-package coverage required (owner absolute)

- Reversed deterministic-only document understanding. Python may assist extract/prep; OpenAI must analyze the solicitation package before documents-read / research-complete / Worth.
- Removed silent dual-pass truncations: 30-doc query cap, 28k/doc char cap, 40 synthetic-page cap, and `max_segments=40` omission. Budget pause + resume only.
- Package prep now records per-doc hashes/pages/methods; incomplete prep or OpenAI coverage is an explicit blocker.
- Opportunity detail shows downloaded/extracted/OpenAI-analyzed page coverage + cost/model.
- Benchmark evidence: `data/document_coverage_benchmark_10_20261205.json`.

## 2026-12-05 — Scale doc workers 5→10 (cap 20)

- `M3_DOC_CAPTURE_WORKERS` default **10**, hard cap **20**; API semaphore scales with workers (max 12 in-flight).
- Parallel doc batch limit **60**; measure queue outflow before considering 20.

## 2026-12-05 — Throughput: clear stuck doc queue + use idle Railway capacity

- Root cause: parallel doc workers never marked `doc_capture` complete → same deadline rows re-ran every cycle; batch capped at 12/60s while CPU sat ~2–4% of 32 vCPU.
- Isolated workers now update pipeline completed/next_action; prefer `queued_retrieval_pending`; default 5 workers; batch 40 / ~100s free slice.
- Restore docs→package before value/historical (owner rule); unknown value is not a priority penalty.
- Drain reports `phase_timings` for audit.

## 2026-12-05 — Hourly production quality audit (catch + fix)

- New free hourly daemon: re-extract downloaded docs stuck as unsupported/failed (`.bin` OOXML), scrub stale `unavailable_reasons`, backfill geo from shipping destination.
- Wired into existing research schedule + `/healthz` (`quality_audit`); CLI: `python -m m3.research.jobs production-quality-audit`.

## 2026-12-05 — Extract .bin OOXML + stop lying about missing fields

- SAM/portal attachments saved as `.bin` are sniffed as DOCX/XLSX/PDF from bytes; package acquire/retry re-extracts stored unsupported blobs without re-buying.
- Detail “Why fields may be missing” drops stale reasons once a field is verified (e.g. deadline already on the opportunity).
- City/state backfill from dual-pass `shipping_delivery.destination` when the listing left geo blank.

## 2026-12-06 — NextBid kept packages enter SAM-style free funnel

- Offline `nextbid-offline-promote`: promote already-kept NextBid packages (+ paid detail reuse) into Opportunities, link `package.opportunity_id`, enqueue auto-pipeline.
- Same path as current SAM free checks: free drain only; OpenAI reserved for Worth / dual-pass later. NextBid emergency lock stays on (0 metered calls).
- Production promote: **455** packages linked, **477** NextBid seats in `researching`; 21 skipped (services/construction/past deadline). Enrich budget parser hardened against comma-only matches.

## 2026-12-05 — Purge Phase 1 harness users from production team list

- Archived all `@example.invalid` ops/HTTP/template/smoke harness accounts (`team_status=archived`, sessions invalidated).
- Kept Owner, Sam (`sammyjustine17@gmail.com`), and `sam.supplier@m3.local` invite shell.
- Cleanup classifier now flags `.invalid` / phase1 naming and no longer auto-flags real Sam accounts; Settings cleanup apply archives team rows (not just `is_active=false`).
- Phase 1 tests now archive harness users after synthetic supplier cleanup so re-runs do not litter Settings.

## 2026-12-05 — Throughput: OpenAI window + parallel doc workers (no methodology change)

- Drain guarantees an OpenAI round each cycle (90s reserve); free general pass only starts if ≥35s remain before that reserve; OpenAI focus raised to 20–30.
- Parallel document retrieve/extract: default **3** workers (`M3_DOC_CAPTURE_WORKERS`, hard cap 5), per-opp inflight mutex, SAM PDF ledger lock, API semaphore.
- Four-phase Understand now calls existing doc_capture/package helpers when corpus is empty (clears doc_capture backlog without restoring legacy dual-pass orchestration).

## 2026-12-05 — Funnel drain throughput: clear orphan run-lock on start

- Production drain was starting every ~90s then exiting in ~20ms with `drain_already_running` after deploy left `sched_runlock_auto_pipeline.json` held.
- Daemon start now clears that lock; stale steal window tightened to ~wall-clock; `/healthz` exposes `skipped`.

## 2026-12-05 — SAM sheet uploads: identical-file skip + solicitation deltas only

- Daily SAM.gov file import hashes content first: bit-identical re-uploads are a no-op.
- Otherwise only **new or changed** solicitations enter the pipeline; unchanged notices are skipped via durable fingerprints.

## 2026-12-05 — Four-phase production activation + open-inventory reassessment

- Owner authorized: `FOUR_PHASE_RESEARCH_ENABLED=true` on Railway; NextBid remains locked; paid web_search off.
- Drain prioritizes known/marked **$100k+** packages within existing completion-first tiers.
- `open-inventory-reassess` queues still-open rejected product rows, undervalued/incomplete evidence, and Active product inventory (reuse paid/local docs).
- Rollback: set `FOUR_PHASE_RESEARCH_ENABLED=false` (immediate); prior Railway image remains redeployable.

## 2026-12-05 — Same-day OpenAI ceiling $2 until 17:00 Denver

- Owner-authorized temporary daily ceiling: **$2** (spend counters untouched; ~$0.84 already used → ~$1.16 remaining).
- Durable marker under `data/nextbid_checkpoints/openai_temporary_daily_budget.json`; drain + budget reads auto-revert to **$1/day** at 17:00 America/Denver.

## 2026-12-05 — Unattended recovery hardening (activation pending owner yes)

- PDF extract: hard timeout + page cap so corrupt/huge PDFs cannot freeze the drain thread.
- Funnel drain: exclusive run-lock with stale steal; per-opportunity `commit` + `flag_modified` after each step.
- Abandoned undated busy locks age out; unfinished scheduler slot claims reclaim after 2h.
- Incomplete dual-pass parking keeps the stage outstanding as a **technical** blocker (not silently completed); drain skips parked rows and continues others.
- Controlled recovery validation evidence: `data/recovery_validation_20261205.json` (ALL_OK). Flag still **off**.

## 2026-12-05 — Controlled four-phase pilot complete (flag still off)

- Shortlist pilot: **3 Worth** (Miller / Keysight / Snap-on); OpenAI delta **$0**; 759/760 schedules **43 / 19** lines and research-complete.
- Impact: **0** remaining OF336 undercounts in stored package_text (759/760 already fixed); 2 unrelated below-threshold partials reassessed.
- Checkpointed undercount scanner + CLI remain for future resume; unbounded PDF extract paused (corrupt decompress noise).

## 2026-12-05 — Checkpointed undercount scan (no silent freeze loss)

- Long impact scans now flush a disk checkpoint after every DB batch (`data/schedule_undercount_checkpoint.json`).
- Default scan is time-bounded + package_text-first (PDF extract opt-in) to avoid SSL drops and agent-shell aborts wiping progress.
- Resume with the same checkpoint; status `paused_runtime` means continue, not lost work.

## 2026-12-05 — OF336 brand/qty column zip + no false below-$10k on partial schedules

- OF336 continuation sheets: quoted brand-name lines zip to deferred quantity columns only when brand count equals order-qty count (page-break safe).
- Brand-name same-segment qty no longer crosses the next brand marker.
- Preliminary value under $10k with incomplete schedule/pricing coverage stays unconfirmed — not `confirmed_below_threshold`.
- Electrical 759/760: schedule now 43 and 19 lines (was 12 and 7); copper wire qtys bind (25k FT / 12k FT). Flag still off.

## 2026-12-05 — Four-phase functional corrections (flag still off)

- Brand-name-or-equal, Description:/qty, CLIN, and Excel schedule patterns expanded; OpenAI bind allows same-segment mashed qty.
- Shipping/award: FoB Details party-to-pay, contractor destination, brand-name-only, single FFP award; research-complete accepts those known types.
- Public prices re-admitted only as `exact_mpn_window` preliminary list tiers (not firm quotes); description-window retail noise excluded.
- Known public search URLs for Grainger / Global Industrial / Wynn; relationship lanes labeled; FedConnect → exact manual-upload links without SAM link re-fetch.
- Capable model default → `gpt-6-luna` (gpt-5-mini retires 2026-12-11); gpt-4o-mini kept; rates added; $1/day unchanged.
- Revalidation: **3 Worth** (Miller, Keysight $115k, Snap-on $67k); one legitimate sub-$10k reject; FedConnect still manual. Flag not enabled.

## 2026-12-05 — Four-phase independent audit fixes (flag still off)

- Deterministic schedule now reads mashed CLIN rows, Quantity:/pipe Excel lines, Product Number+qty, and manufacturer qty+MPN segments; incomplete schedules are flagged instead of silently empty.
- Package extract prefers full stored bytes (PDF up to 120k, Office containers) over 8k acquisition excerpts.
- Understand loads local packages before Research; site/API/catalog search runs before valuation; public-page dollars stay evidence-only until exact catalog/API match.
- Product-sourcing supplier filter excludes financing leads; busy mutex + 30-minute TTL covers four-phase and legacy so they cannot double-research a row.

## 2026-12-05 — Large catalog uploads (Grainger-sized files)

- Price-list uploads stream to disk (no full-file RAM buffer) and release the database transaction before the body is read, so a ~365 MB file no longer dies on the 50 MB cap or the 30s idle-in-transaction timeout.
- Catalog ceiling is 512 MB. Files over 8 MB are saved immediately and imported in the background; the form shows upload progress instead of an endless tab spinner. Excel workbooks over 40 MB are stored with a prompt to Save As CSV.

## 2026-12-05 — Four-phase research behind a default-off flag

- Find, Understand, Research, Decide orchestrator calls the existing screen, history, supplier, value, and Worth functions. Legacy ladder stays the production path until `FOUR_PHASE_RESEARCH_ENABLED` is set.
- A busy four-phase row is not also advanced by the legacy ladder.
- Purchasing-schedule quantities count only on the same line as the product. Local text extract can finish with no model call; a model call is the existing cached text extract and is metered from token usage inside the $1 day.
- Supplier research searches imported catalogs, ready APIs, and public search or price-file pages. Login walls record the upload-or-API action and are not authenticated around.
- External portal links are fetched once when a public file is present. Login, HTTP 400/404, and pages with no file become a manual-upload blocker and are not retried.
- $10,000 remains the retention and Worth floor when value is known. Unknown value is its own lane. $100,000 is a primary-pursuit preference, not a second hard gate.

## 2026-12-05 — GPT-10 calibration production baseline documented

- Live audit of all 10 benchmark opps + supplier inventory (34 suppliers / 2 catalog URLs / 1 API / 2 synthetic catalog rows).
- Selective reassess: scrub SF-1449 false qty 22; promote CDC multi-line items; refresh stale hist keywords; prelim financial after value.
- Agent 2 blocker map recorded in owner acceptance report (no architecture redesign).

## 2026-12-05 — Historical keyword + unit-price derivation fix (Worth path)

- USAspending keywords no longer use full titles or solicitation numbers (they returned 0 hits).
- Strong product tokens are searched one-at-a-time and merged; manufacturer + family combos added.
- Award descriptions that name the product family and a firm qty (e.g. `3 EA KEYSIGHT FIELDFOX`) promote match class and derive historical unit prices.
- Model-comma quantities (`XMT 350,2 EACH`) no longer parse as thousands (3502).
- Sol-shaped MPNs expanded (GSA `47QMCA…`); `_opportunity_mpn` always cleans; dual-pass refresh re-runs historical.

## 2026-12-05 — Honest pricing audit + dual-pass identity refresh

- SAM notice IDs must be 32-hex; solicitation numbers are no longer passed to the resources API.
- Dual-pass line-item MPNs promote to canonical `raw.mpn` and re-trigger supplier + value.
- `sources_checked` no longer claims catalog/commercial “searched” merely because a stage object exists.
- Catalog MPN match normalizes punctuation (EEHD-754 ≡ EEHD754).

## 2026-12-05 — Calibration root-cause fixes (same bar as GPT)

- MPN extraction: support `Part Number` / `P/N` / `Mfr Part No`; stop capturing the word `Number`; promote title/body bare PNs (e.g. PV90-4, KRSC325MPBO); reject solicitation-shaped tokens.
- Wire extracted MPN onto `raw.mpn` and re-run supplier + value after doc capture; feed live supplier API prices into valuation; use doc_capture line items / firm qty+MPN as priced lines.
- SAM `type=link` resources (FedConnect etc.): stop downloading as files (was HTTP 400); persist external portal URLs; mark `researched_external_portal` instead of spinning.

## 2026-12-05 — GPT-10 calibration: extraction + pipeline methodology fixes

- Baseline + independent pipeline run for the Dec 3 SAM calibration set (10 sols). None reached Worth Reviewing; evidence-backed gaps documented.
- Fixed bare `NTE` matching inside brand names (e.g. Interacoustics → false $8.6M ceiling on a product number).
- Reject SF-1449 form header `QUANTITY 22. UNIT` as an ordered quantity.
- Doc-capture now stores the scalar quantity (not the boolean `quantity_extracted` flag) and does not write `"True"` onto `opportunity.quantity`.
- Dual-pass no longer spins when OpenAI page budget is paused with 0 pages analyzed.

## 2026-12-05 — Site freeze from DB lock pile-up

- Root cause: idle-in-transaction on `users` plus concurrent `ALTER TABLE` from bootstrap/`railway run` blocked every login SELECT. Cleared stuck backends; bootstrap now uses an advisory lock and skips existing columns; DB connections set `idle_in_transaction_session_timeout=30s`.

## 2026-12-05 — TD SYNNEX Partner OpenAPI wired

- Owner-exported `openapi.json` kept as `m3/research/vendor/td_synnex_partner_openapi.json`. Client payloads match GetPriceAvailability version `3.0` (`skuList` + `lineNumber` + `priceType`).

## 2026-12-05 — TD SYNNEX Price & Availability live

- Correct Partner path is `POST /api/v1/webservice/json/GetPriceAvailability` with `skuList` (`synnexSKU` / `mfgPN`). Live probe returns real reseller prices (e.g. SKU 5500012 → $2190). Supplier API status flips to `ready`.

## 2026-12-05 — Catalog uploads always visible

- Upload failures (too large / wrong type / parse error) now flash a clear message instead of silently bouncing. Upload rows are saved even when parsing finds 0 products. Size limit 50MB; more column aliases for distributor CSVs/Excel. Catalogs hub includes API-wired suppliers and “catalog available” marks so Global Industrial / TD SYNNEX / Wynn Depot all show.

## 2026-12-05 — TD SYNNEX live API check

- Client ID/Secret now authenticate against `sso.us.tdsynnex.com/oauth2/token`. Saving API access runs a live probe (Stellr reachability + hardware Price & Availability). Status stored on the supplier (`api_last_check`) and shown in Catalog on file. Current owner credentials: login OK / Stellr OK; hardware GetPriceAvailability still needs enabling on the Developer Portal app before live MPN prices flow.

## 2026-12-05 — Supplier API key entry (TD SYNNEX)

- Sam can paste a distributor API key (and optional secret / base URL / account ID) on the supplier page — starting with TD SYNNEX. Stored on the supplier record, shown as “API key on file,” and listed as an API pricing source in supplier research. Live price-call client comes next once the key is in.

## 2026-12-05 — Catalogs wired for existing + future pricing

- Sam’s role lacked `catalogs.write` (file uploads bounced). Catalogs hub and supplier lists now show every saved URL (starting with Wynn Depot) plus upload/product counts; supplier research prefers catalog-wired suppliers and records online catalog sources for pricing; saves/uploads write activity history.

## 2026-12-05 — Catalog save confirmation + browse view

- After Sam saved Wynn Depot’s catalog URL there was no success signal and no in-app place to review it. Supplier pages now show a “Catalog on file” status (open link, login state, uploads, imported products), flash after save/upload, and `/suppliers/{id}/catalog` to browse that supplier’s imported rows.

## 2026-12-05 — Supplier catalog URL + file upload on both pages

- `/suppliers/{id}` (Sam’s screen) only had file upload; `/ops/suppliers/{id}` Products tab only had catalog URL/login. Both surfaces now show catalog URL + optional login credentials and price-list file upload. File upload returns to the supplier page instead of dumping to the catalogs list.

## 2026-12-05 — SAM doc path unstick (empty package fake-complete)

- Funnel audit: ~6.1k SAM rows stuck on `queued_retrieval_pending` / empty packages while PDF budget still had headroom. Root cause: `_step_package` returned ok with 0 downloads and doc_capture marked `researched_no_extractable_text`, burning drain slots without keeping bytes. Empty/failed SAM downloads now stay queued (with persisted failure reasons); confirmed no-attachment notices get a terminal `researched_no_attachments` and are not bulk-reopened.

## 2026-12-05 — Worth Reviewing requires $10k+ value proof (owner audit)

- Owner review of Worth rows (trailer, hose, seals, Contrails, badges, uniforms): complete buying profiles were promoting Worth with unknown value, and USAspending MARKET_CONTEXT awards were treated as pricing evidence. Worth now requires value ≥ $10k (or usable historical unit prices); market-context awards no longer count; custom print/embroidery/fitter/manufacturer-auth/first-article shapes are blocked.

## 2026-12-05 — Unstick exhausted dual-pass retries (OpenAI overnight freeze)

- ~90 dual_pass rows with docs were stuck at profile_retry≥2: free worth-path treated them as movable no-ops, and OpenAI rounds skipped them — spend froze ~$0.60/$1.00 while PDF downloads stalled. Exhausted retries are no longer free-movable; reserved OpenAI gets one paid profile retry, then the row parks so focus moves on.

## 2026-12-05 — Reserve OpenAI window inside funnel drain

- Overnight audits: PDF worth-path used the full 210s wall-clock, so OpenAI dual-pass never ran and daily spend stuck ~$0.60/$1.00 while ~220 dual_pass rows already had docs. Free passes now stop 75s early so a reserved OpenAI round can spend remaining budget each cycle.

## 2026-12-05 — Funnel cycle speed (30–40 Worth/day path)

- Drains were monopolizing the worker 30+ minutes (12k-row scans + value churn), so PDF/dual work barely cycled. Cycle interval 5m→90s with a 210s wall-clock cap; each drain bulk-reopens empty dual_pass→doc_capture, runs a worth-path-only free pass first, then a short general free pass and bounded OpenAI.

## 2026-12-04 — Funnel throughput toward 30–40 Worth/day

- Free drain was skipping dual-pass rows that still had local docs (or empty packages that should reopen to PDF capture), so incomplete buying profiles went idle instead of converting to Worth. Free rounds now prioritize doc reopen + deterministic profile recovery ahead of value_research churn, keep blank profiles outstanding, and enlarge the free focus batch; OpenAI rounds stay bounded under the $1/day cap.

## 2026-12-04 — Worth Reviewing bid-fit audit (can bid + would bid)

- Sticky Worth rows that were services, software licenses, construction/mobilization, rentals, aviation fuel, milk, or service contracts had entered via complete buying profiles while only the short display title was classified. Pursuit gate now classifies display title + dual-pass line text (not stale listing titles or FAR summary boilerplate), expands service/software/rental/construction kills, and commits scrubbed sticky flags on list load.

## 2026-12-04 — Opportunity detail 500 + Worth list scrub

- Opening any opportunity crashed with Internal Server Error: detail view overwrote the commercial benchmark dict with a bool. Restored the dict for the template. Fume-hood alarm installation and similar service/chemical titles are scrubbed from Worth; kosher/seafood perishable patterns tightened.

## 2026-12-04 — Worth Reviewing re-checks chemicals / perishables / licenses

- Discovery already screened chemicals and perishables before doc spend. Worth Reviewing now re-applies those scope kills (plus contractor/DEA/hazmat/clearance license language) so a complete buying profile cannot promote an out-of-scope buy. Milk/subsistence title patterns tightened; sticky Worth flags scrub on list load.

## 2026-12-04 — UI list/dashboard speed (owner: app insanely slow)

- Home / Worth / Hunt were scanning up to 5,000 opportunities and re-running research-complete + catalog MPN lookups on every page load. List views now filter on persisted Worth JSONB flags, trust the funnel gate for display, drop per-row catalog N+1s, and the DB pool is larger so drain + UI do not queue each other.

## 2026-12-04 — Free drain reopens empty packages + title service gate (no-slip)

- Free rounds still logged `focused=0` because earliest-deadline dual_pass filled the 5k window; free candidate window widened to 12k and empty-package dual_pass now reopens into doc_capture on free rounds too (PDF budget permitting). Title classifier blocks janitorial/lodging/etc. mislabeled `product_supply` from Worth Reviewing.

## 2026-12-04 — Empty-package dual_pass no longer starves the drain (no-slip)

- Free drain had fallen to `focused=0` / ~40 steps/cycle: sticky `no_extracted_text_yet` dual_pass rows filled the candidate window and OpenAI rounds advanced without spend. Empty packages now reopen doc capture while SAM PDF budget remains; free rounds deprioritize OpenAI-only dual_pass so value/historical work moves again.

## 2026-12-04 — Deadline-only listing diffs are not material (no-slip)

- 248/254 sticky `material_change_detected` flags were only `deadline_changed` — that was hard-blocking research-complete / Worth Reviewing. Deadline updates now refresh the listing fingerprint without owner-review locks; real amendment/doc URL changes still block. OpenAI dual-pass focus raised 12→20 so the remaining daily budget is used. Catalog rematch still waits on Sam’s supplier catalog loads.

## 2026-12-04 — No-slip drain guards (owner workday)

- Drain writes a running heartbeat to `/healthz` at cycle start so long passes do not look dead. Product-supply rows outrank services/construction in the focus batch so custodial/reno noise cannot starve quoteable product work. Startup stays non-blocking; 2.5h audit loop continues through the workday. Supplier catalog entries Sam adds today feed `supplier_research` matches into the same commercial gate.

## 2026-12-04 — Worth Reviewing from complete buying profiles + faster free drain

- Complete solicitation buying profile (usable line items + award basis + shipping) now counts as commercial evidence for Worth Reviewing — Sam quotes do not require historical unit prices first. Late refresh after dual-pass re-checks that gate so early “insufficient commercial” does not permanently idle the row.
- Free drain rounds take a much larger focus batch; OpenAI rounds stay small so dual-pass cannot stall the 5-minute cycle. OpenAI prompts reinforced: agencies rarely omit FOB/award — never invent, never miss taught phrases.

## 2026-12-04 — Funnel drain was spinning on OpenAI-gated dual-pass (owner)

- Overnight drain *was* alive, but free cycles burned the 25-contract focus on dual-pass rows that cannot move without OpenAI, then broke — ~14k free `value_research` rows never got a turn. Free rounds now skip OpenAI-only dual-pass without consuming focus; budget-paused dual-pass no longer outranks free work. Drain progress logs + `/healthz.auto_pipeline` status added.

## 2026-12-04 — Mobile top nav collapses on scroll down

- Sticky header hides while scrolling down on phone (half-screen menu was blocking content) and returns on scroll up / near top of page.

## 2026-12-04 — Audit ≥5 errors/type: teach extractors, free backfill, re-funnel

- Owner audit: ≥5 shipping blanks and ≥5 award blanks vs real attachments. Root causes taught: FREE ON BOARD (FOB) DESTINATION, FOB DESTINA- wraps, F.O.B. delivered / point of destination / named cities, all-or-none / item-by-item / lump-sum phrases. Expanded `buying_profile_extract` + dual-pass PROFILE_RULES.
- Legacy bug: every dual-pass requirement was stored `not_yet_reviewed`, so unresolved==identified on nearly every row and looked like 65 Sam questions — requirements now mark `identified_in_source`; research-complete no longer hard-blocks on that ledger artifact.
- Dual-pass step applies free deterministic recovery **before** any OpenAI retry. New job `buying-profile-backfill` / `buying-profile-requeue` + overnight funnel re-entry. Prefer full local PDF (100k) over truncated ~8k excerpts. FOB token no longer matches “of obtaining”.

## 2026-12-04 — Teach FOB/award extraction from real attachments (owner)

- Audited packages where dual-pass left shipping/award blank: Tennessee Tech RFQ already said **F.O.B. Cookeville, TN 38505** and **will not be awarded by individual item**; SAM text had **All or None / ONLY ONE AWARD**. Failures were extraction, not missing government language.
- Added deterministic buying-profile extractor (`buying_profile_extract.py`) for F.O.B./freight-included, all-or-none phrases, and quantity bullets; merges over AI `unknown`. Hardened dual-pass prompts with those real phrases. Dual-pass PDF read limit raised (12k→100k) so later-page FOB/award clauses are visible. Bounded profile retry remains for failed blanks.

## 2026-12-04 — Dual-pass blanks = extraction failure (retry), not Sam outreach

- Owner correction: blank shipping / award basis / line items after dual-pass means the AI failed to extract answers that are probably in the documents — not 56 outreach tasks. N/N “requirements unresolved” is verification failure, not a clarification list. Research stays incomplete; funnel retries buying-profile extraction up to 2 times; research package says SOFTWARE RETRY REQUIRED instead of inventing buyer calls.

## 2026-12-04 — P0: research-complete ≠ documents-read; Worth Reviewing package

- Canonical evaluator `m3/research/research_complete.py`: Documents Read (dual-pass coverage) is separate from Research Complete (value, historical, competitive, supplier, prelim financial, package, line items, award basis, shipping, no unresolved mandatory requirements/amendments). Exhausted channels with no findings are recorded, not faked as successes.
- Worth Reviewing requires research-complete + commercial promise + open deadline; unresolved requirements no longer pass. Persists `research_package` (summary, historical, suppliers, financials, remaining manual actions, evidence/gaps).
- Hunt list metrics split: documents read / research-complete / Worth Reviewing. Opportunity detail shows progress banner + package summary. Owner pursuit queue uses the same gate (no advanced-stage bypass for incomplete research).

## 2026-12-04 — Strategy directive adopted; production gap audit (owner)

- Saved governing strategy as `docs/M3_PROCUREMENT_STRATEGY_AND_QUALIFICATION_DIRECTIVE.md` (owner `$10k and up / no top limit` override called out at top — supersedes GPT §8 `$100k` pursuit gate). Master directive now points at it and locks Documents Read ≠ Research Complete ≠ Worth Reviewing ≠ Bid Ready.
- Audit vs live code: Hunt currently labels `dual_pass.complete` as “research-complete” (wrong — that is documents read). Worth Reviewing uses a narrow seven-check proxy, not the full research package. Catalog import has no rematch/reassessment. NextBid acquisition path still does not promote into the shared Opportunity funnel (lock preserved). Financing prelim + bid-ready gates are fail-closed correctly. Weekend P0 = canonical research-complete evaluator + Hunt/Worth labels + package gate; then catalog rematch and Worth Reviewing package population.

## 2026-12-03 — Threshold corrected: $10k and up, no top limit (owner-directed)

- Owner correction: **the threshold is $10,000 and up — no top limit.** The committed-award gate is now inclusive (exactly $10,000 qualifies; previously strictly >$10k), the separate $100,000 preliminary pursuit target is removed (pursuit threshold = the same $10k floor), and no maximum exists anywhere: the Settings → Company policy page no longer offers an exclusive toggle or a maximum-award field, and stale saved settings are normalized on load so neither can come back. Updated canonical policy, OpenAI instructions, master directive, company goals, and the Opportunities header to match.

## 2026-12-03 — Supplier catalog URL + optional portal login (owner-directed)

- New supplier form gains a "Online catalog & pricing access" section: **Catalog URL** box (the supplier's product/pricing source, scraping TBD) plus a **"Catalog requires a login" checkbox** — username/password fields enable only when checked and are stored only then. Same fields editable later on the supplier's Products & catalog tab; password shown masked with a Show toggle, blank-on-edit keeps the saved one. New `suppliers` columns via bootstrap (catalog_url, catalog_login_required, catalog_username, catalog_password).

## 2026-12-03 — Automated SAM discovery OFF; completion-first funnel (owner-confirmed)

- Owner confirmed the GPT strategy note with corrections: **automated SAM.gov discovery is disabled** (`SAM_SCHEDULER_ENABLED=false` on Railway) — daily owner-uploaded files are the SAM discovery channel; SAM API calls serve attachment retrieval (900/day pool) and investigation (100/day reserve). Free state/local portals keep their weekday slots; NextBid remains emergency-locked; owner thresholds ($10k retention / $100k pursuit target) unchanged — GPT's $75k/$50k figures not adopted.
- Completion-first processing: drain passes now take a **focus batch (25 contracts)** and run each up to 12 steps to a gated/terminal state before spreading — finished research packages over thousands of partial ones. Hunt list (`/hunt`, both navs) is the centralized actionable view with completion metrics: research-complete vs awaiting-quote vs needs-supplier kept distinct; bid-ready still requires firm quote + financing + owner approval.

## 2026-12-03 — Funnel throughput: deadline-first, deep runs, 5-min cycle (owner-directed)

- Root cause of "hours per contract": passes picked contracts most-recently-updated first (deadline-blind), allowed only 4 steps per contract per visit, and cycled every 15 min — an 11-step funnel meant hours per contract and expirations mid-funnel with a 15k pool.
- Fixed in `run_auto_pipeline_pass`: candidate window and priority are now **deadline-ordered** (soonest deadline first within existing tiers); doc_capture waiting on an exhausted SAM attachment budget is skipped without burning pass slots (API exhaustion never stalls contracts with free steps left); drain now runs **rounds=3, limit=150, max_steps_per_opp=12** every **5 minutes** — a contract can run all its free steps in one visit until a genuinely gated step. Supplier step confirmed machine-only (matching/leads; firm quotes wait at the end via sourcing tasks, never mid-funnel). Politeness unchanged: serial processing, SAM/OpenAI daily hard caps untouched.

## 2026-12-03 — Funnel drain runs 7 days (owner-directed)

- Correction of an earlier misstatement: the funnel drain already ran overnight on weekdays (every ~15 min); only discovery pulls are daytime-slotted and the drain paused on weekends. Owner rule: deadlines don't pause on weekends, so `M3_FUNNEL_DRAIN_ALL_DAYS=1` (Railway) now lets `run_auto_pipeline_drain` advance the pool Sat/Sun too. Discovery pull slots remain weekday-only. Daily budgets (SAM 900/100, OpenAI caps) are hard ceilings regardless of hour — all-days draining shifts when budget is spent, never how much.

## 2026-12-03 — SAM.gov budget split 900 attachments / 100 reserve (owner-directed)

- Owner reallocation of the same 1,000/day total (not an increase): `SAM_PDF_DOWNLOAD_BUDGET` 250 → **900**, `SAM_DAILY_API_BUDGET` 1000 → **100**. Spend counters untouched (no reset).
- Attachment *listing* (`list_resources`) now draws from the attachment pool instead of the search pool — listing is part of retrieving attachments; otherwise the 100-call search reserve would have throttled attachment throughput below the old 250/day pace. Searches, description fetches, and manual/night work draw from the 100 reserve.

## 2026-12-03 — SAM.gov spreadsheet import (owner-directed)

- New `m3/research/sam_sheet.py`: owner uploads the full SAM.gov active-notices export (.xlsx/.csv) under Settings → Research spending. Discovery from the file costs **0 SAM search calls**; rows are normalized to the standard SAM item shape and enter the existing shared steps in metadata-only mode (deterministic screen, no OpenAI, no PDF credits), then the normal funnel investigates shortlisted contracts by Notice ID. Also fixes the >90-day-posted still-open blind spot of the sweep.
- Column mapping is deterministic: header alias dictionary + content-based detection (Notice ID/NAICS/dates) as backup, a preview screen with sample values and per-column correction dropdowns, and a saved mapping profile so daily re-uploads need no re-teaching. Notices ranked soonest-deadline-first with a per-import cap (default 500) so the queue stays usable; deferred rows resurface on the next daily file. Slim API sweeps unchanged for same-day postings.
- Validated first with synthetic files, then **calibrated against the owner's real export** (`12-03-26.csv`, 74,808 rows × 47 cols, ~235 MB): all key columns auto-detected with high confidence (NoticeId 32-hex kept verbatim, Sol#, PostedDate, ResponseDeadLine ISO, NaicsCode, SetASide, Description on ~85% of rows — free body text, no description call). File is streamed in two passes (235 MB never loads into memory; dedicated 350 MB cap for this route vs the global 15 MB). Real file exposed and fixed a ranking bug: tens of thousands of past-deadline rows still flagged Active ranked first and would have consumed the shortlist — open notices now rank soonest-deadline-first, expired last.

## 2026-12-03 — Sam Operations Phase 1 (owner decisions & clarifications)

- Restored 26 researched financing companies (King Trade Capital, SMB Compass, Sigma Funding, Elint, Mission Driven Finance, Hatch, 1776 Capital, Beacon, Capital Business Finance, GB GovCon, Perennial, United Fundings, ROK, Republic Capital Access, VendorPayment, Lily Pad, The Funding Guy, Factor & Fund, Govbanc, Setscale, Mitsubishi HC Capital, ANGLE, Ingram Micro PS Financing, D&H ACE, ScanSource Flex, DLL) as clearly-marked **unverified research leads** (owner-directed exception to the earlier cleanup); TradeCap, Riviera, SouthStar and all of Sam's existing records untouched. Financing list now shows a confirmed-capability panel; leads never count as available financing.
- TD SYNNEX: dated owner-confirmed activity note added (working on Warren Township / Kirksville Chromebook pricing; pricing not yet received; Net-30 confirmed, no extension; credit limit/catalog/authorization unknown). Those two contracts do not exist in the system yet (discovery gap), so no contract link was fabricated.
- Financing program terms form now captures the mandatory structured requirements separately: minimum/maximum **contract** value vs minimum/maximum **funding** amount, max combined exposure, % of fulfillment costs covered, financing fees, max duration, simultaneous-contract capacity, supplier payment requirements, supplier-credit compatibility, eligible buyer/product categories, plus verification source + confirmation date per program.
- Evaluator fix (owner Scenario F): funding minimums/maximums now compare against the **required funding amount (fulfillment cost)**, never contract revenue; contract minimums/maximums compare against contract value. Unknown funding amount reports "additional information required" instead of passing. Results now also report the owner's six compatibility states (potential match / confirmed requirements appear satisfied / additional information required / preliminary approval / transaction-specific approval / incompatible).
- New `build_financing_capability_profile` + `evaluate_opportunity_financing` in `financing_services`: per-program states from confirmed facts only; capacities never summed across lenders; no universal threshold; no upper contract limit.
- New outreach guides page (`/ops/guides`): supplier account/credit, purchase-order financing, government contract financing, and invoice factoring — each question with why it matters and copyable opening/close. No quotas, nothing auto-sent.
- Scenario tests added (`tests/test_ops_owner_scenarios.py`, 7 tests incl. Scenario F math, C future option, J PG incompatibility). Full suite 405 passed. Not yet validated with real files: catalog import preview/mapping step and real supplier catalog files (no real catalogs received yet); catalog preview step remains a known gap — existing direct ingest unchanged.
- Sam's account confirmed: `sammyjustine17@gmail.com`, role `supplier_manager`, active; ops-focused permissions, no admin/budget access. Notifications remain in-app only.

## 2026-12-02 — Evidence acquisition repair (owner-directed, GPT-plan review)

- Conflicts resolved: $10,000 stays the discovery/retention threshold; a separate configurable preliminary pursuit target of $100,000 (`M3_PRELIMINARY_PURSUIT_TARGET_USD`, no upper limit) now rides on every value record. Smaller contracts are retained, never discarded. Chemical exclusion retained; all other tangible categories open.
- Document acquisition decoupled from valuation: new funnel stage `doc_capture` (after the worth gate, before any commercial-promise judgment) downloads the package through the existing engine and runs deterministic extraction only — quantities, MPN/NSN, submission, set-aside, delivery, buyer-published estimates — with evidence, then re-values. Expensive OpenAI dual-pass remains gated downstream. SAM PDF budget exhaustion queues to the next day instead of failing the contract. Out-of-scope/non-product rows skip without spend.
- Fixed a root cause: `requirements.txt` lacked the PDF/DOCX libraries the code imports (`pdfminer` errors on ~112 documents); `pypdf` fallback added (+ `python-docx`, `beautifulsoup4` declared). Doc capture reads stored extracted excerpts first, matching dual-pass.
- Purchasing-type classification (`firm_purchase` / `estimated_demand` / `open_ended_agreement` / `unknown`) with guaranteed-minimum capture; open-ended ceilings are never presented as expected revenue.
- Valuation filter UI: distinct Known ≥ threshold / Known < threshold / Partial / Value-unknown states with population counts; unknown contracts visible by default.
- TD SYNNEX supplier record created from owner-confirmed facts only: established relationship, Net-30 approved (no extended terms), credit limit/catalog/authorizations unconfirmed.
- Benchmark validation: none of the manually discovered school-district benchmarks (Warren Township, Kirksville, Withlacoochee, Macomb, Omaha, El Dorado, Columbia County, Conejo, Timberlane, North Wasco, Mountain Education) exist in production — failure at the discovery stage (school/co-op/E-Rate sources not yet integrated), not extraction or valuation. Non-technology categories are present in the pool (industrial, electrical, fleet, plumbing, medical, furniture).

## 2026-12-02 — Supplier directory separation + full-pool valuation pass

- Financing-only organizations (TradeCap, Riviera, SouthStar) no longer appear in supplier lists/counts on the top-nav Suppliers page, follow-ups, or Home widgets — supplier directory semantics everywhere (Sam Operations already filtered correctly). They remain under Financing, where they belong.
- Every active funnel contract (1,252) was run through the new multi-source valuation using stored evidence + free portal text only (zero SAM.gov API calls, per owner instruction). Sourced ballparks resulted for 5 contracts; the rest are honestly value-unknown with the checked sources recorded. Going forward the funnel applies the same valuation continuously as evidence arrives (documents read, catalogs added, historical research), and SAM descriptions are only fetched through the existing budgeted triage flow.

## 2026-12-02 — Multi-source ballpark valuation (owner expansion)

- Owner rule: historical award pricing must not be the sole source of a contract's estimated value. New canonical `m3/research/valuation.py` assembles labeled signals — committed value, buyer-published estimate/budget/ceiling (deterministically extracted from solicitation text with quoted evidence; ranges use the low end; ceilings labeled), line items × sourced unit price (historical awarded → catalog published → recorded commercial/manufacturer), whole quantity × sourced unit price — and picks the headline ballpark by specificity. Quantities are classified firm vs estimated (IDIQ/up-to/option volumes) and labeled; no source means no number, and "value unknown" now records which sources were checked (exhaustion is auditable). The funnel's single value step consumes this; the dual-pass deterministically captures buyer-published estimates from document text; listing enrichment scans body text for published budgets. Detail page shows the ballpark, its source, evidence quote, alternate signals, and per-line price sources. Historical research (winners, bidder counts, trends) continues independently.

## 2026-12-02 — One-time historical refresh queue

- Owner-approved one-time refresh: a `historical_refresh` flag on an opportunity makes the existing funnel drain re-run its historical step (free USAspending + source quantity lookup + derived pricing) even though the step was previously completed, and the drain prioritizes flagged contracts. The flag clears itself when the step re-runs; expired solicitations still get no spend.
- Outcome (same night): 162 of 737 flagged contracts re-researched, then the remaining flags were cleared. Verified live: SAM's solicitation-number search works for active notices but cannot reach archived solicitations (2019–2025 originals all return not-found), and only ~1 in 5 exact-match awards even carries a solicitation number — so no derived prices resulted. The derivation code stays live for future research (record-carried quantities + still-active notices); the queue was stopped rather than spend SAM search budget and funnel priority re-checking sources that cannot answer.

## 2026-12-02 — Not a warehouse: source-on-demand + no-note record cleanup

- Owner correction: M3 does not stockpile solicitations (expired solicitations follow the existing close+30-day soft-retention path) and does not seed starter company lists. Historical quantities are found at the source when needed — USAspending's solicitation number → SAM/source lookup — not from captured solicitations kept in M3; the stored-solicitation lookup channel and the extra SAM "originals" stockpile cache were removed.
- Startup no longer seeds starter financing companies; Sam creates suppliers/financing companies from templates. Supplier/financing records with no user-added notes were deleted from production (41 records); records with Sam's notes stayed (6).

## 2026-12-02 — Derived per-unit prices from original contracts + create-from-template setup

- **Per-unit prices (owner model):** USAspending returns award totals, never quantities (verified against its award detail/transaction payloads), so the funnel now locates the ORIGINAL contract behind each exact-match award and pulls its verified quantity: (1) quantity carried on the award record with its source named, (2) the original solicitation already captured in M3 by solicitation number (single-line buys only), (3) SAM.gov notice lookup by solicitation number (budgeted, persisted, durably cached — SAM's API only returns active notices, so this covers recent awards). Per-unit price = award total ÷ verified quantity, labeled `derived` with its source on the opportunity page; multi-product totals are never divided, and unverified quantities still yield no price. Derived prices feed the existing age-adjusted averaging, ballpark, and slider.
- **Finance & supplier setup:** Sam now creates suppliers and financing companies from full templates (company info + primary contact + all credit/program terms + categories) instead of thin name-only forms; records are stored in the software and remain fully editable on their detail pages (financing orgs gained the company-info edit form they were missing; program names are editable too). Applied in Sam Operations and the top-nav supplier pages, sharing the same services/records.

## 2026-12-02 — Age-adjusted averaging for historical ballparks

- Multiple historical prices are averaged only after escalating each to today's dollars (+4%/yr default, `M3_HISTORICAL_PRICE_ESCALATION_PCT`, age capped at 10y) — old prices no longer drag the ballpark down raw. Applies to the pricing profile's representative price (also fixing a dead `representative_unit_price`/`median_unit_price` lookup), whole-contract estimates, and per-line estimates.
- Scope confirmed by owner: historical pricing ballparks value only; profitability math waits for catalogs; until then Sam sources quotes by phone.

## 2026-12-02 — $10k threshold, per-line ballpark valuation, value slider

- Committed-award threshold lowered $350,000 → **$10,000** (still strictly-greater) across qualification policy, settings defaults, fulfillment, and historical pricing.
- Valuation is now per line item (owner ballpark model): each line's quantity × the historical government unit price for that product, summed; labeled a floor, never a verified value. Each priced line carries a max buy price per unit at the 20% margin floor — Sam's sourcing target — shown on the opportunity page.
- Opportunities list gains a minimum-ballpark slider ($10,000–$5,000,000, log scale, instant client-side filter, value-unknown toggle) fed by those estimates; Worth rows show the ballpark badge.

## 2026-12-02 — Titles show NUMBER + PRODUCT; audit pass

- One UI title everywhere (`ui_list_title`): quantity + product, line-item based after the document read ("30 EA — Chromebooks + 3 more lines"); stored display titles refresh when quantities/line items land.
- Audit fixes: Worth gate now requires a known, still-open deadline (expired can never be Worth Reviewing, and the funnel stops spending/advancing at expiry); Home and Ops "Manual next steps" / Worth counts no longer capped by display limits; free-portal listing screen aligned to the separable-product rule (titles never kill mixes on any source).

## 2026-12-02 — Full buying knowledge: line items, award basis, shipping

- Dual-pass now extracts and KEEPS every priced line item (previously asked, then discarded), the award basis (per-line-item / all-or-none / lot / single price, with quoted evidence), and shipping terms (FOB, freight payer, destination, delivery days). Both passes hunt for them; conflicts become discrepancies; unstated terms become clarifications.
- Already-reviewed documents get a one-time line-item profile extraction (new questions, never a re-buy of the stored review; one attempt per package version).
- Worth Reviewing gate now also requires line items accounted + award basis known + shipping terms known. Detail page shows the full "What they want" table; Worth rows carry award/line-count/FOB badges.
- Coverage: funnel pass/backfill scan caps raised (800/1000 → 5000) so nothing unexpired is skipped; SAM discovery window widened to 90 posted days.

## 2026-12-02 — Worth Reviewing list was hiding every flagged contract

- The Opportunities "Worth reviewing" view scanned only the 300 newest-posted active contracts before filtering; all gate-passed contracts were older postings, so the view rendered empty. The pursuit view now scans the full active pool (newest-updated first) and applies the same strict gate (docs downloaded + OpenAI doc-read + historical pricing) as the Home/Ops lists.
- Home tile count now reflects the true Worth Reviewing total instead of the 12-row display cap.

## 2026-12-02 — Product+service mixes: OpenAI decides, titles don't

- Removed title/wording kills for maintenance, installation, repair, and service terms at the SAM listing screen, the pre-OpenAI deterministic step, and the post-model override. Mixed solicitations now reach OpenAI body triage (and the document dual-pass).
- Checklist prompt: separately priced/awarded product CLINs that M3 can supply without performing the service portion classify as PRODUCT (bid the product only); inseparable bundles stay SKIP.
- Perishables, chemicals, and non-competitive notices remain pre-OpenAI hard kills.

## 2026-12-02 — Strict Worth Reviewing gate + owner scope exclusions

- Worth Reviewing now requires historical pricing searched + documents downloaded + documents pushed through OpenAI (dual-pass) + commercial promise. The old gate set the flag before package/dual-pass; now the promise check only authorizes that spend, and the flag is set after dual-pass.
- Owner queues (Home/Ops Worth reviewing + Manual next steps) hide rows missing those prerequisites.
- NAICS list audited to products only (removed utility service, pharma/chemical, cleaning-chemical, chemical-wholesale, ready-mix codes; env lists are stripped of them too).
- Perishables, chemicals, maintenance, installation, and service-work titles are hard-excluded at the SAM listing screen before any OpenAI call.

## 2026-12-02 — SAM broad sweep (no NAICS gate, no per-slot cap)

- SAM discovery now sweeps **all** active notices in the posted window (no NAICS filter), bounded only by the daily SAM search budget. SAM serves only the first 1,000 records per query, so the sweep goes one posted-day at a time (notice-type split if a day overflows).
- Removed the 15-calls/slot throttle from scheduled SAM slots; NAICS is a post-listing classification signal, not a discovery allowlist.

## 2026-12-02 — Ongoing auto funnel for new keeps

- Weekday ~15‑minute auto-pipeline drain on Railway advances new UI-ready contracts between discovery slots.
- Free/SAM acquisition slots run multi-round funnel passes so keeps reach Worth reviewing / Manual next steps without a manual backfill.

## 2026-12-02 — Funnel backfill + manual next-steps UI

- `funnel-backfill` / `backfill_existing_through_funnel` enqueues all Active opportunities and advances them through the auto funnel.
- Home + Ops show **Manual next steps** (sourcing quotes, bid approval, gov updates, clarifications).

## 2026-12-02 — Integrated auto research pipeline

- Added `m3/research/auto_pipeline.py`: after UI-ready promote, opportunities enqueue automatic progression (value → historical USAspending → competitive crumbs → supplier match → prelim financial → commercial Worth Reviewing gate → package → dual-pass → quote-worthy → Sam sourcing task).
- Wired into free + SAM scheduled slots after discovery; SAM scheduled discovery uses `read_docs=False` (packages pulled later for promising rows).
- **Worth Reviewing** now requires commercial evidence (threshold / substantial value signal + supporting hist/supplier intel) — OpenAI product-fit alone is insufficient (`openai_product_fit` preserved separately).
- Auto-pipeline prioritizes `researching` / budget-paused dual-pass resumes over new noise; saving a supplier_quoted/confirmed cost estimate auto-reevaluates readiness.
- OpenAI remains enabled; ceilings unchanged ($1 / $0.50 / $1). No new folders or dump reports.

## 2026-12-02 — OpenAI keeps visible in-app (Worth reviewing)

- UI-ready OpenAI product keeps are saved as Opportunities and enqueue auto research (commercial Worth Reviewing is a later gate).
- Surfaces: Home + Ops “Worth reviewing”, Opportunities filter, fulfillment filter `pursuit`, detail banner with dismiss.

## 2026-12-02 — SAM/listing updates visible in-app

- Acquisition now fingerprints live listing fields on promote and writes material changes into the opportunity (`owner_change_log` / `listing_change_watch`), `audit_events`, and readiness invalidation — no separate dump file.
- Owner surfaces: Ops dashboard “Government updates”, fulfillment filter `gov_changes`, opportunity detail change watch + acknowledge, saved-list badge.

## 2026-12-02 — Restore automatic OpenAI on scheduled acquisition

- Owner correction: scheduled free + SAM workflows keep **automatic OpenAI** (classify / analyze / prioritize) after deterministic screening.
- Budget ceilings unchanged ($1 / $0.50 / $1); paid web search off; NextBid locked. Daily exhaustion checkpoints remaining work into the research queue for resume.
- Acquisition schedules unchanged (free 08:00/15:00; SAM 05:00/12:00/17:00 America/Denver, weekdays). Manual owner approval still required for bidding.

## 2026-12-02 — Production scheduler separation and spending protection

- Separated weekday acquisition schedules (America/Denver): free state/local **08:00 / 15:00**; SAM.gov **05:00 / 12:00 / 17:00**; weekends remain off.
- Removed bundled SAM from free scheduled jobs; SAM runs independently with `read_docs=false`, ≤15 search calls/slot (≤45/weekday), NAICS rotation.
- Durable slot claims + overlap run locks; `M3_DISABLE_STARTUP_DISCOVERY=1` unambiguously skips startup harvest/resume.
- OpenAI ceilings unchanged ($1 / $0.50 / $1); NextBid locked; DLA/PIEE unchanged; spend counters not reset.

## 2026-12-02 — OpenAI competitive intelligence directive

- Updated `docs/OPENAI_OPERATING_INSTRUCTIONS.md` and runtime `operating_instructions()` for reseller-focused competitor / supplier-accessibility research priorities.
- Command center refreshes system instructions each turn; `show_policy` returns the same text.
- Spending ceilings and qualification/financing safeguards unchanged. Production deploy required to activate on Railway.

## 2026-12-02 — Controlled Railway production deployment

- Deployed accepted baseline to https://app.m3supplyllc.com (`2e81fda` + hotfix `eb7802e`).
- Production env: product NAICS, OpenAI **$1/$0.50/$1**, NextBid locked, PIEE fetch off, startup discovery disabled.
- Backed up production Postgres before cutover; spend ledger preserved.
- Fixed production `/ops/fulfillment` Jinja `dict.items` shadowing.
- Bounded SAM metadata discovery (2 calls, `read_docs=false`, $0 OpenAI).

## 2026-12-02 — Cleanup and configuration corrections

- Restored OpenAI operating ceilings to **$1/day**, **$0.50/job**, **$1/user-day** after one-time $5 acceptance-test allowance.
- Paid OpenAI web_search remains disabled; NextBid remains locked.
- Corrected quote-worthy vs bid-ready: firm supplier quote is **not** required for quote-worthy / Sam sourcing; it remains required for bid-ready.
- Dual-pass OpenAI spend now reserves/commits into the research budget ledger.
- Consolidated obsolete acceptance/build reports into an off-repo archive; retained one canonical owner acceptance report.
- Added permanent documentation policy (update canonical docs; one changelog; one current acceptance report).

## 2026-12-01 — Live operational acceptance

- Product NAICS discovery defaults; staged SAM discovery; live USAspending exact-product extended price for MARC350A.
- Dual-pass amendment demo, bid package draft (submission blocked), command-center tools, NextBid offline value audit.
- Permanent suite advanced to 329 passed / 0 failed (accepted baseline before cleanup).


