"""Row-level disposition log for SAM CSV screening audits.

Every original CSV row gets a durable record: duplicate, amendment, reject,
retain, hold, or pending verification — with reasons. Cheap deterministic
rejects only for clear disqualifiers; unknown ≠ reject.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from m3.config import get_settings

RESULT_DUPLICATE = "duplicate"
RESULT_AMENDMENT = "amendment"
RESULT_REJECT = "reject"
RESULT_RETAIN = "retain"
RESULT_HOLD = "hold"
RESULT_PENDING = "pending_verification"

_SERVICES_RE = re.compile(
    r"(?i)\b(services?|construction|renovation|roof(?:ing)?|install(?:ation)?|"
    r"maintenance|training|consulting|overhaul(?!\s+parts))\b"
)
_NON_ACTIONABLE = re.compile(
    r"(?i)^(sources\s+sought|presolicitation|special\s+notice|award\s+notice|justification)$"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def disposition_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet" / "dispositions"
    p.mkdir(parents=True, exist_ok=True)
    return p


def new_disposition_path(import_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(import_id or "import"))[:80]
    return disposition_dir() / f"{safe}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl"


def append_disposition(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def cheap_screen_item(item: dict[str, Any], *, min_lead_days: int = 5) -> dict[str, Any]:
    """Deterministic preliminary disposition. Ambiguous → pending_verification."""
    title = str(item.get("title") or "")
    ntype = str(item.get("procurement_type") or item.get("notice_type") or "").strip()
    sol = str(item.get("solicitation_number") or item.get("notice_id") or "").strip()
    base = {
        "at": _utc(),
        "solicitation_number": sol or None,
        "notice_id": item.get("notice_id"),
        "external_key": item.get("external_key"),
        "title": title[:160],
    }
    if _NON_ACTIONABLE.match(ntype) or _NON_ACTIONABLE.search(ntype):
        return {
            **base,
            "result": RESULT_REJECT,
            "reason": f"non_actionable_notice_type:{ntype or 'unknown'}",
        }
    # Clear service/construction title — only when unambiguous
    if _SERVICES_RE.search(title) and not re.search(r"(?i)\b(parts?\s*kit|nsn|supply|equipment)\b", title):
        if re.search(r"(?i)\b(construction|renovation|roofing|install(?:ation)?\s+of)\b", title):
            return {**base, "result": RESULT_REJECT, "reason": "title_services_or_construction"}
        return {**base, "result": RESULT_PENDING, "reason": "title_may_be_services_needs_review"}

    # Deadline lead
    from datetime import datetime, timedelta

    dl_raw = item.get("deadline_at")
    if dl_raw:
        try:
            dl = datetime.fromisoformat(str(dl_raw).replace("Z", "+00:00"))
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            if dl < datetime.now(timezone.utc) + timedelta(days=int(min_lead_days)):
                return {
                    **base,
                    "result": RESULT_REJECT,
                    "reason": f"closes_within_{min_lead_days}_days",
                }
        except Exception:
            return {**base, "result": RESULT_PENDING, "reason": "deadline_unparseable"}

    set_aside = str(item.get("set_aside") or "").lower()
    if set_aside and "unrestricted" in set_aside:
        return {**base, "result": RESULT_REJECT, "reason": "unrestricted_competition"}
    if set_aside and "small business" not in set_aside and "sb" not in set_aside:
        # Ambiguous set-aside text — do not hard reject
        if set_aside not in {"", "none", "n/a"}:
            return {**base, "result": RESULT_PENDING, "reason": "set_aside_needs_review"}

    # Specialized inspection/testing → HOLD (not reject). Ordinary acceptance ≠ HOLD.
    try:
        from m3.research.eligibility_rank import detect_specialized_inspection

        insp = detect_specialized_inspection(
            title,
            item.get("description_text") or item.get("body_text") or "",
        )
        if insp.get("hold"):
            return {
                **base,
                "result": RESULT_HOLD,
                "reason": str(insp.get("reason") or "specialized_inspection_or_testing"),
                "matched": insp.get("matched"),
                "stop_spend": True,
            }
    except Exception:
        pass

    return {**base, "result": RESULT_RETAIN, "reason": "passed_cheap_screen"}


def summarize_disposition_file(path: Path) -> dict[str, Any]:
    counts: dict[str, int] = {}
    total = 0
    if not path.is_file():
        return {"total": 0, "counts": {}, "path": str(path)}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            total += 1
            r = str(row.get("result") or "unknown")
            counts[r] = counts.get(r, 0) + 1
    return {"total": total, "counts": counts, "path": str(path)}


def iter_dispositions(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue
