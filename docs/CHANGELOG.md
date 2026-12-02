# M3 Development Changelog

Concise running log of material product changes. Prefer updating this file over creating numbered build reports.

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
