# Deployment and Rollback

**Current status:** Controlled Railway production deployment **completed** 2026-12-02.

| Field | Value |
|---|---|
| Production URL | https://app.m3supplyllc.com |
| Active deployment | `9ad2243c-2203-4705-8977-b76c5ed57761` |
| Deployed commits | `2e81fda` (baseline) → `eb7802e` (fulfillment Jinja hotfix + BUILD_ID) |
| Health | `/healthz` → `{"ok":true,"build":"20261202-controlled-production-2e81fda"}` |
| Volume | `sam.gov-volume` mounted at `/data` (persists across deploys) |
| Postgres | Railway Postgres online (separate volume) |

## Operating ceilings (production)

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
| `NAICS_CODES` | Product NAICS (95 codes; not facilities-only) |

Spending ledger is **not** reset. Budget exhaustion pauses AI work.

## Preconditions (verified this deploy)

1. Production Postgres logical backup under `Sam.Gov App/_archives/pre_deploy_20261202/` (manifest + SHA256).
2. Railway `/data` volume retained in place (no wipe).
3. NextBid locked; DLA public live acquisition not activated; authenticated PIEE fetch disabled.
4. Additive schema only (`create_all` / ALTERs). No DB reset.

## Deploy steps used

1. Backup production database (logical dump + integrity hash).
2. Set Railway env vars (product NAICS + OpenAI $1/$0.50 + locks).
3. Commit and push accepted baseline to `origin/main`.
4. Railway auto-built Dockerfile service; confirm `/healthz`.
5. Hotfix Jinja `workspace.items` shadowing on `/ops/fulfillment`; redeploy.
6. Smoke authenticated UI paths; bounded SAM metadata discovery (`read_docs=false`, 2 search calls).

## Smoke results (production)

| Path | Result |
|---|---|
| `/healthz` | OK |
| `/ops` | OK |
| `/ops/fulfillment` | OK (after hotfix) |
| `/ops/command-center` | OK |
| `/settings/company-policy` | OK ($1 / $0.50 / 6% / $350k / 20%) |
| `/ops/suppliers` | OK |
| Opportunity fulfillment + bid-package | OK (existing + new SAM rows) |

## Bounded SAM discovery (production)

- 2 SAM search calls; `read_docs=false` (no new PDF spend this run).
- OpenAI triage spend for that run: **$0.00**.
- Pipeline kept 7 / trashed 28 from listed notices; opportunity inventory grew (deduped promote into shared DB).
- Sources-sought-like notices kept out of actionable bidding treatment via classifiers; values largely unstated → value research.

## Rollback

1. Railway → redeploy prior successful image / commit `e3b06b5253eebf9f03872d8a53556fd1fef0096d` (deployment `33e0bbdc-…`) or `2e81fda` if only hotfix must revert.
2. Restore Postgres from `_archives/pre_deploy_20261202/` logical dump **only if** data integrity requires it.
3. Do **not** delete `/data` paid stores, free_source_keep, or bid packages.
4. Re-confirm env ceilings after rollback.

## Related

- Current readiness report: `docs/acceptance_archive/FINAL_OWNER_ACCEPTANCE_AND_OPPORTUNITY_REPORT.md`
- Master rules: `docs/M3_PROCUREMENT_ENGINE_MASTER_DIRECTIVE.md`
- OpenAI: `docs/OPENAI_OPERATING_INSTRUCTIONS.md`
