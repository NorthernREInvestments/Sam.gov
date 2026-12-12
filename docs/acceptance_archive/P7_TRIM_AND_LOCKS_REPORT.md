# P7 — Trim + locks report

Generated: 2026-12-12T20:25:37.100046+00:00

## Hard guarantees

- Procurement records / research evidence: **not deleted**
- NextBid: **locked** (no unlock in this build)
- FedSift production: **off**
- Live OpenAI ceilings: **unchanged**
- Railway PAUSE: **unchanged** (owner emergency control)

## Parked / superseded (evidence)

- `suppliers_docx_outreach` — **default_off** — Owner moved Samantha quotes to /ops/quote-ready; Word suppliers retired for outreach.
  - Path: `m3/research/go_word_docs.py::build_suppliers_docx`
- `state_local_discovery` — **parked** — Federal-only operating mode; adapters preserved.
  - Path: `federal_only_mode + state_local_discovery_enabled=false`
- `fedsift_production` — **flagged_off** — FedSift scaffolding only; no production enable.
  - Path: `m3/research/fedsift_client.py + fedsift_enabled=false`
- `nextbid_metered` — **locked** — Emergency lock until separate owner unlock.
  - Path: `nextbid_enabled=false + nextbid_emergency_stop=true + safeguards`
- `profit_margin_chase_gates` — **gates_removed_for_chase** — Owner reviews all firm quotes; $3k/margins informational until Bid Ready path.
  - Path: `quote_ready / readiness pretax floors as info-only for chase`

## Runtime snapshot

```
{'federal_only_mode': True, 'state_local_discovery_enabled': False, 'fedsift_enabled': False, 'nextbid_enabled': False, 'nextbid_emergency_stop': True, 'advanced_research_queue_limit': 25}
```

## Scale note

Toward 10–20 fully researched Quote Ready / day inside approved budgets — quality first; no unlock of paid sources in this trim pass.

## What was not removed

- State/local adapter modules (parked, code preserved)
- Suppliers.docx builder (legacy/tests only; default generation off)
- NextBid client/controller (locked behind killswitch + safeguards)
- FedSift client scaffolding (disabled)
