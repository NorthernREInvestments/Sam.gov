"""Federal SAM.gov discovery — max data from search, then the free-source path.

Flow (same as free portals after list):
  1) LIST          — budgeted SAM Opportunities search (keep every field/doc URL)
  2) REGEX_SCREEN  — shared cheap kills
  3) BODY_TRIAGE   — AI decides PRODUCT vs not (NO attachment downloads yet)
  4) DOCS          — ONLY if AI authorizes FETCH_DOCUMENTS → PDF-budgeted downloads
  5) DOC_READ      — AI every-word on downloaded attachments
  6) KEEP_OR_TRASH — shared promote / UI-ready gate

Hard rule: AI is the gate before any SAM PDF/document credit is spent.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from m3.models import User
from m3.research import sam_budget as budget
from m3.research.sam_client import (
    SOURCE_KEY,
    SamBudgetExhausted,
    SamUnauthorized,
    default_naics_codes,
    search_opportunities,
)


def _collect_search_items(
    *,
    naics_codes: list[str],
    max_calls: int,
    limit_per_call: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Pull as many notices as search budget allows; dedupe by notice id."""
    by_key: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    calls = 0
    for code in naics_codes:
        if calls >= max_calls:
            break
        try:
            result = search_opportunities(
                naics_code=code or None,
                limit=limit_per_call,
                offset=0,
            )
            calls += 1
        except SamBudgetExhausted as exc:
            errors.append(str(exc))
            break
        except SamUnauthorized:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"naics:{code or 'all'}:{exc}")
            continue
        for item in result.get("items") or []:
            key = str(item.get("external_key") or item.get("notice_id") or "").strip()
            if not key:
                continue
            # Prefer the hit that already carries doc URLs / richer body
            prev = by_key.get(key)
            if prev is None:
                by_key[key] = item
                continue
            prev_docs = len(prev.get("document_urls") or [])
            new_docs = len(item.get("document_urls") or [])
            prev_body = len(str(prev.get("body_text") or ""))
            new_body = len(str(item.get("body_text") or ""))
            if new_docs > prev_docs or new_body > prev_body:
                by_key[key] = item
    meta = {
        "calls_used": calls,
        "notices_seen": len(by_key),
        "naics_attempted": [c or "ALL" for c in naics_codes[: calls + 1]],
        "errors": errors[:20],
    }
    return list(by_key.values()), meta


def run_federal_sam_discovery(
    db: Session | None = None,
    *,
    actor: User | None = None,
    naics_codes: list[str] | None = None,
    max_calls: int | None = None,
    limit_per_call: int = 1000,
    read_docs: bool = True,
    max_workers: int = 10,
) -> dict[str, Any]:
    """Owner-unlocked SAM pull: max search payload, then free-source steps 2–6.

    ``db`` / ``actor`` retained for API compatibility; promote opens its own session
    like the free pipeline.
    """
    _ = db, actor
    if not budget.sam_live_authorized():
        return {
            "ok": False,
            "skipped": "sam_not_authorized",
            "budget": budget.search_snapshot(),
            "pdf_budget": budget.pdf_snapshot(),
            "hint": "Set SAM_FEDERAL_DISCOVERY_ENABLED=1 and SAM_GOV_API_KEY on Railway.",
        }

    codes = naics_codes if naics_codes is not None else default_naics_codes()
    if not codes:
        codes = [""]

    ceiling = budget.search_daily_budget()
    remaining = budget.remaining_today(budget.KIND_SEARCH, ceiling=ceiling)
    if remaining <= 0:
        return {
            "ok": False,
            "skipped": "search_budget_exhausted",
            "budget": budget.search_snapshot(),
            "pdf_budget": budget.pdf_snapshot(),
        }

    call_cap = min(remaining, int(max_calls) if max_calls is not None else remaining)
    # Cap per-call page size but prefer max (1000) so one credit buys more notices
    page = max(1, min(int(limit_per_call), 1000))

    try:
        items, list_meta = _collect_search_items(
            naics_codes=codes,
            max_calls=call_cap,
            limit_per_call=page,
        )
    except SamUnauthorized as exc:
        return {
            "ok": False,
            "error": str(exc),
            "budget": budget.search_snapshot(),
            "pdf_budget": budget.pdf_snapshot(),
        }

    if not items:
        return {
            "ok": True,
            "source_key": SOURCE_KEY,
            "path": "free_source_steps",
            **list_meta,
            "kept_count": 0,
            "trashed_count": 0,
            "budget": budget.search_snapshot(),
            "pdf_budget": budget.pdf_snapshot(),
            "note": "search returned no notices",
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
        **list_meta,
        "kept_count": pipeline.get("kept_count"),
        "trashed_count": pipeline.get("trashed_count"),
        "pipeline": {
            "steps": pipeline.get("steps"),
            "kept": pipeline.get("kept"),
            "trashed_sample": pipeline.get("trashed_sample"),
        },
        "budget": budget.search_snapshot(),
        "pdf_budget": budget.pdf_snapshot(),
    }
