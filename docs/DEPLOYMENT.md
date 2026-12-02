# Deployment and Rollback

**Current status:** Railway deployment is **not authorized** until the owner explicitly approves after reviewing operational acceptance.

## Preconditions

1. Backup production database and durable `data/` stores (paid responses, free_source_keep, bid_packages, owner_settings).
2. Confirm NextBid remains locked; no unapproved DLA / DIBBS / PIEE automation.
3. Set environment variables (do not apply without owner authorization):

| Variable | Intent |
|---|---|
| `NAICS_CODES` | Product NAICS from `m3.research.product_discovery_config` (not facilities-only) |
| `RESEARCH_DAILY_BUDGET_USD` | `1.0` |
| `RESEARCH_PER_JOB_BUDGET_USD` | `0.50` |
| `RESEARCH_PER_USER_DAILY_BUDGET_USD` | `1.0` |
| `PAID_OPENAI_WEB_SEARCH` | `false` |
| `SAM_FEDERAL_DISCOVERY_ENABLED` | Owner-controlled |
| `OPENAI_ENABLED` | Owner-controlled for AI ops |

4. Schema is additive (`Base.metadata.create_all` + existing ALTERs). No production data reset.

## Deploy steps (when authorized)

1. Deploy application image.
2. Start app; confirm `/healthz` (or equivalent) and import path.
3. Smoke: `/ops`, `/ops/command-center`, `/settings/company-policy`, budget snapshot shows $1 / $0.50.
4. Confirm product discovery NAICS at runtime; NextBid emergency lock still on.

## Rollback

1. Redeploy prior release image.
2. Restore DB backup if schema/data divergence requires it.
3. Do **not** delete paid-response stores, free_source_keep, or bid packages.

## Related

- Current readiness: `docs/acceptance_archive/FINAL_OWNER_ACCEPTANCE_AND_OPPORTUNITY_REPORT.md`
- Master rules: `docs/M3_PROCUREMENT_ENGINE_MASTER_DIRECTIVE.md`
