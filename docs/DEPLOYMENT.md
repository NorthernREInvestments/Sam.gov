# Deployment and Rollback

**Current status:** Scheduler separation deploy **completed** 2026-12-01 evening (America/Denver).

| Field | Value |
|---|---|
| Production URL | https://app.m3supplyllc.com |
| Active deployment | `f8e2991a-f4ad-4d6e-90f4-8985b9263edf` |
| Deployed commit | `f4eeef5` |
| Health | `/healthz` → `{"ok":true,"build":"20261202-scheduler-separation"}` |
| Prior rollback target | `ca861824-c904-4725-b3a7-58b658bdcab2` / build `20261202-controlled-production-2e81fda` |
| Volume | `sam.gov-volume` mounted at `/data` (persists across deploys) |
| Postgres | Railway Postgres online (separate volume) |

## Active production acquisition schedule (America/Denver, DST-aware)

| Source | Weekday times | Notes |
|---|---|---|
| Free state/local | **08:00**, **15:00** | No bundled SAM; OpenAI on after deterministic screen (within budget) |
| SAM.gov federal | **05:00**, **12:00**, **17:00** | `read_docs=false`; ≤15 search calls/slot; OpenAI triage within budget |
| NextBid paid | 08:00 (locked) | Emergency stop ON; not started |
| Weekend | Disabled | |

Expected max SAM search usage: **45 calls/weekday** (3 × 15), still capped by remaining daily API allowance and NAICS rotation.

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
| `SAM_MAX_CALLS_PER_SLOT` | 15 |
| `SCHEDULER_TIMEZONE` | America/Denver |
| `NAICS_CODES` | Product NAICS (rotated across SAM slots) |

Spending ledger is **not** reset. Scheduled acquisition **does** use OpenAI within ceilings (deterministic screen first). When the daily budget is exhausted, analysis is checkpointed / queued for resume — not discarded.

## Scheduler protections

- Durable per-slot claim files under `/data/scheduler_locks` (survive restarts; block duplicate slot runs).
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
3. Do **not** delete `/data` paid stores, free_source_keep, scheduler_locks, or bid packages.
4. Re-confirm env ceilings after rollback.

## Related

- Current readiness report: `docs/acceptance_archive/FINAL_OWNER_ACCEPTANCE_AND_OPPORTUNITY_REPORT.md`
- Master rules: `docs/M3_PROCUREMENT_ENGINE_MASTER_DIRECTIVE.md`
- OpenAI: `docs/OPENAI_OPERATING_INSTRUCTIONS.md`
- Changelog: `docs/CHANGELOG.md`
