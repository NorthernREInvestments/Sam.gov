"""P6 — Consolidated underwriting working report after quotes (in-app + text file).

PDF is optional; text report is always written so finance review never depends on
extra packages. Finance.docx remains available via go_word_docs when audit passes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.models import Opportunity
from m3.research.quote_ready import product_title
from m3.research.underwriting import build_underwriting_summary


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def report_dir(opp: Opportunity) -> Path:
    p = get_settings().data_root() / "underwriting_reports" / str(opp.id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_underwriting_report(opp: Opportunity) -> dict[str, Any]:
    summary = build_underwriting_summary(opp)
    product = product_title(opp)
    lines = list(summary.get("lines") or [])
    body = "\n".join(
        [
            f"{product} — Underwriting working report",
            f"Generated: {_utc()}",
            "",
            *lines,
            "",
            "Profit and margin figures are informational only.",
            "Owner chase / skip / finance-ready / bid-path decisions are authoritative.",
            "This is not lender approval and not a bid submission package.",
        ]
    )
    dest = report_dir(opp) / f"{product} - Underwriting.txt"
    # Sanitize Windows-illegal filename chars lightly
    safe_name = "".join(c if c not in '<>:"/\\|?*' else "_" for c in dest.name)
    dest = dest.with_name(safe_name[:180] or "Underwriting.txt")
    dest.write_text(body, encoding="utf-8")

    raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
    raw["underwriting_report"] = {
        "at": _utc(),
        "path": str(dest),
        "product": product,
        "format": "text",
    }
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    return {
        "ok": True,
        "path": str(dest),
        "format": "text",
        "summary": summary,
        "product": product,
    }
