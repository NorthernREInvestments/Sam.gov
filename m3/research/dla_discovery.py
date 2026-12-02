"""Public DLA RFQ discovery — index pull then free-source steps 2–6.

Live pulls require allowlist ``dla_dibbs_public_rfq`` with live_acquisition=True.
Fixture/offline path is always available for tests.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.models import User
from m3.research.dla_public import (
    SOURCE_KEY,
    fetch_recent_rfq_indexes,
    live_acquisition_allowed,
    load_index_fixture,
)


def run_dla_public_discovery(
    db: Session | None = None,
    *,
    actor: User | None = None,
    days_back: int = 5,
    read_docs: bool = True,
    max_workers: int = 10,
    fixture_path: Path | str | None = None,
) -> dict[str, Any]:
    """List DLA public RFQs then continue free-source triage/promote path.

    ``fixture_path`` forces offline parse (tests). Production schedule only runs
    when live acquisition is owner-activated.
    """
    _ = db, actor

    if fixture_path is not None:
        listed = load_index_fixture(Path(fixture_path))
    elif not live_acquisition_allowed():
        return {
            "ok": False,
            "skipped": "dla_not_activated",
            "source_key": SOURCE_KEY,
            "hint": "Set allowlist live_acquisition=true for dla_dibbs_public_rfq after owner activation.",
        }
    else:
        listed = fetch_recent_rfq_indexes(days_back=days_back, require_activation=True)

    if not listed.get("ok"):
        return {
            "ok": False,
            "source_key": SOURCE_KEY,
            "listed": listed,
        }

    items = list(listed.get("items") or [])
    if not items:
        return {
            "ok": True,
            "source_key": SOURCE_KEY,
            "path": "free_source_steps",
            "notices_seen": 0,
            "kept_count": 0,
            "trashed_count": 0,
            "listed": {k: listed.get(k) for k in ("days", "raw_rows", "count", "fixture") if k in listed},
            "note": "index returned no RFQ rows",
        }

    from m3.research.free_source_step_pipeline import continue_free_source_steps_after_list

    pipeline = continue_free_source_steps_after_list(
        items,
        source_key=SOURCE_KEY,
        max_workers=max_workers,
        read_docs=read_docs,
        skip_unchanged_doc_read=True,
    )

    return {
        "ok": True,
        "source_key": SOURCE_KEY,
        "path": "free_source_steps",
        "notices_seen": len(items),
        "kept_count": pipeline.get("kept_count"),
        "trashed_count": pipeline.get("trashed_count"),
        "listed": {k: listed.get(k) for k in ("days", "raw_rows", "count", "fixture") if k in listed},
        "pipeline": {
            "steps": pipeline.get("steps"),
            "kept": pipeline.get("kept"),
            "trashed_sample": pipeline.get("trashed_sample"),
        },
    }
