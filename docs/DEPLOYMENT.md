# Deployment and Rollback

**Current status:** Scheduler separation deploy **completed** 2026-12-01 evening (America/Denver).

| Field | Value |
|---|---|
| Production URL | https://app.m3supplyllc.com |
| Active deployment | `c6b4fa5b-0066-4ed2-952f-66e670aa7f94` |
| Deployed commit | `31f8a0d` (OpenAI restore on scheduled acquisition) |
| Health | `/healthz` → `{"ok":true,"build":"20261202-scheduler-openai-restored"}` |
| Prior rollback target | `f8e2991a-…` / `20261202-scheduler-separation` or `ca861824-…` baseline |
| Volume | `sam.gov-volume` mounted at `/data` (persists across deploys) |
| Postgres | Railway Postgres online (separate volume) |

## Active production acquisition schedule (America/Denver, DST-aware)

| Source | Weekday times | Notes |
|---|---|---|
| Free state/local | **08:00**, **15:00** | No bundled SAM; OpenAI on after deterministic screen (within budget) |
| SAM.gov federal | **05:00**, **12:00**, **17:00** | `read_docs=false`; broad paged sweep (no NAICS gate, no per-slot cap); OpenAI triage within budget |
| NextBid paid | 08:00 (locked) | Emergency stop ON; not started |
| Weekend | **On** (7-day default) | Opt out only with `M3_ACQUISITION_WEEKDAYS_ONLY=true` |

SAM search usage is bounded **only** by the daily SAM API budget (`SAM_DAILY_API_BUDGET` / `SAM_API_CALL_LIMIT`); each slot pages through all active notices in the posted window (1,000/call) until SAM is exhausted or that budget runs out. Same-day pages re-read from the paid store — never re-bought.

## Operating ceilings (production — preserved)

| Setting | Value |
|---|---:|
| `RESEARCH_DAILY_BUDGET_USD` | 1.0 |
| `RESEARCH_PER_JOB_BUDGET_USD` | 0.50 |
| `RESEARCH_PER_USER_DAILY_BUDGET_USD` | 1.0 |
| `OPENAI_DAILY_USD_CAP` | 1.00 |
| `PAID_OPENAI_WEB_SEARCH` | false |
| `NEXTBID_ENABLED` | false |
| `NEXTBID_EMERGENCY_STOP` | true |
| `PIEE_FETCH_ENABLED` | false |
| `SAM_FEDERAL_DISCOVERY_ENABLED` | true |
| `M3_DISABLE_STARTUP_DISCOVERY` | 1 |
| `SCHEDULER_ENABLED` | true |
| `FREE_SCHEDULER_ENABLED` | true |
| `SAM_SCHEDULER_ENABLED` | true |
| `FREE_REFRESH_TIMES` | 08:00,15:00 |
| `SAM_REFRESH_TIMES` | 05:00,12:00,17:00 |
| `SAM_MAX_CALLS_PER_SLOT` | deprecated — no per-slot cap; daily SAM search budget is the only ceiling |
| `SCHEDULER_TIMEZONE` | America/Denver |
| `NAICS_CODES` | Legacy product-NAICS list (classification signal only; no longer gates SAM discovery) |

Spending ledger is **not** reset. Scheduled acquisition **does** use OpenAI within ceilings (deterministic screen first). When the daily budget is exhausted, analysis is checkpointed / queued for resume — not discarded.

## Scheduler protections

- Durable per-slot claim files under `/data/nextbid_checkpoints` (`sched_slot_*` / `sched_runlock_*`; survive restarts; block duplicate slot runs).
- In-process run locks prevent overlapping free or SAM pulls.
- `M3_DISABLE_STARTUP_DISCOVERY=1` skips resume/harvest of population acquisition jobs on app start (slot daemons only).

## Preconditions

1. Production Postgres logical backup under `Sam.Gov App/_archives/pre_deploy_20261202/` (manifest + SHA256).
2. Railway `/data` volume retained in place (no wipe).
3. NextBid locked; DLA public live acquisition not activated; authenticated PIEE fetch disabled.
4. Additive schema only. No DB reset. No spend-counter reset.

## Deploy steps

1. Confirm env vars above on Railway (scheduler split + ceilings).
2. Commit and push scheduler-separation changes to `origin/main`.
3. Railway auto-builds Dockerfile service; confirm `/healthz` build id.
4. Confirm `/api/m3/nextbid/status` shows free + SAM scheduler configs and next slots.
5. Do **not** force live acquisition or OpenAI spend for verification.

## Rollback

1. Railway → redeploy prior successful image / commit before scheduler separation (deployment `ca861824-…` / prior BUILD_ID).
2. Restore Postgres from `_archives/pre_deploy_20261202/` logical dump **only if** data integrity requires it.
3. Do **not** delete `/data` paid stores, free_source_keep, sam_keep, nextbid_checkpoints, or bid packages.
4. Re-confirm env ceilings after rollback.

## Related

- Current readiness report: `docs/acceptance_archive/FINAL_OWNER_ACCEPTANCE_AND_OPPORTUNITY_REPORT.md`
- Master rules: `docs/M3_PROCUREMENT_ENGINE_MASTER_DIRECTIVE.md`
- OpenAI: `docs/OPENAI_OPERATING_INSTRUCTIONS.md`
- Changelog: `docs/CHANGELOG.md`
