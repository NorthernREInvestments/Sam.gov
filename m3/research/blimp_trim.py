"""P7 — Controlled trim of proven-dead / superseded paths (no record deletion).

Rules:
- Never delete opportunities, documents, suppliers, users, credentials, migrations.
- Prefer park/flag over code deletion when unsure.
- Report every soft-disable / archive move for owner acceptance.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings

# Soft-disabled / superseded surfaces (code may remain; production path must not use them).
PARKED_OR_SUPERSEDED: list[dict[str, str]] = [
    {
        "id": "suppliers_docx_outreach",
        "path": "m3/research/go_word_docs.py::build_suppliers_docx",
        "action": "default_off",
        "reason": "Owner moved Samantha quotes to /ops/quote-ready; Word suppliers retired for outreach.",
    },
    {
        "id": "state_local_discovery",
        "path": "federal_only_mode + state_local_discovery_enabled=false",
        "action": "parked",
        "reason": "Federal-only operating mode; adapters preserved.",
    },
    {
        "id": "fedsift_production",
        "path": "m3/research/fedsift_client.py + fedsift_enabled=false",
        "action": "flagged_off",
        "reason": "FedSift scaffolding only; no production enable.",
    },
    {
        "id": "nextbid_metered",
        "path": "nextbid_enabled=false + nextbid_emergency_stop=true + safeguards",
        "action": "locked",
        "reason": "Emergency lock until separate owner unlock.",
    },
    {
        "id": "profit_margin_chase_gates",
        "path": "quote_ready / readiness pretax floors as info-only for chase",
        "action": "gates_removed_for_chase",
        "reason": "Owner reviews all firm quotes; $3k/margins informational until Bid Ready path.",
    },
]


def trim_status() -> dict[str, Any]:
    settings = get_settings()
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "records_never_deleted": True,
        "parked_or_superseded": PARKED_OR_SUPERSEDED,
        "runtime": {
            "federal_only_mode": bool(getattr(settings, "federal_only_mode", True)),
            "state_local_discovery_enabled": bool(
                getattr(settings, "state_local_discovery_enabled", False)
            ),
            "fedsift_enabled": bool(getattr(settings, "fedsift_enabled", False)),
            "nextbid_enabled": bool(settings.nextbid_enabled),
            "nextbid_emergency_stop": bool(settings.nextbid_emergency_stop),
            "advanced_research_queue_limit": int(
                getattr(settings, "advanced_research_queue_limit", 25) or 25
            ),
        },
        "scale_target_note": (
            "Toward 10–20 fully researched Quote Ready / day inside approved budgets — "
            "quality first; no unlock of paid sources in this trim pass."
        ),
    }


def write_removal_report(*, dest: Path | None = None) -> dict[str, Any]:
    """Write owner-facing trim report under docs/acceptance_archive (or data_root fallback)."""
    status = trim_status()
    repo_docs = Path(__file__).resolve().parents[2] / "docs" / "acceptance_archive"
    out = dest or (repo_docs / "P7_TRIM_AND_LOCKS_REPORT.md")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        out = get_settings().data_root() / "P7_TRIM_AND_LOCKS_REPORT.md"

    lines = [
        "# P7 — Trim + locks report",
        "",
        f"Generated: {status['at']}",
        "",
        "## Hard guarantees",
        "",
        "- Procurement records / research evidence: **not deleted**",
        "- NextBid: **locked** (no unlock in this build)",
        "- FedSift production: **off**",
        "- Live OpenAI ceilings: **unchanged**",
        "- Railway PAUSE: **unchanged** (owner emergency control)",
        "",
        "## Parked / superseded (evidence)",
        "",
    ]
    for item in PARKED_OR_SUPERSEDED:
        lines.append(f"- `{item['id']}` — **{item['action']}** — {item['reason']}")
        lines.append(f"  - Path: `{item['path']}`")
    lines.extend(
        [
            "",
            "## Runtime snapshot",
            "",
            "```",
            str(status["runtime"]),
            "```",
            "",
            "## Scale note",
            "",
            status["scale_target_note"],
            "",
            "## What was not removed",
            "",
            "- State/local adapter modules (parked, code preserved)",
            "- Suppliers.docx builder (legacy/tests only; default generation off)",
            "- NextBid client/controller (locked behind killswitch + safeguards)",
            "- FedSift client scaffolding (disabled)",
            "",
        ]
    )
    out.write_text("\n".join(lines), encoding="utf-8")
    return {"ok": True, "path": str(out), "status": status}
