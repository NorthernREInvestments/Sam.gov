"""Federal SAM.gov discovery — max data from search, then the free-source path.

Flow (same as free portals after list):
  1) LIST          — broad paged SAM Opportunities search (no NAICS gate; every
                     active notice posted in the window, paged 1,000/call until
                     SAM says we're done or the daily SAM search budget runs out)
  2) REGEX_SCREEN  — shared cheap kills (conserve OpenAI budget)
  3) BODY_TRIAGE   — AI decides PRODUCT vs not (NO attachment downloads yet)
  4) DOCS          — ONLY if authorized → PDF-budgeted downloads
  5) DOC_READ      — AI every-word on downloaded attachments
  6) KEEP_OR_TRASH — shared promote / UI-ready gate

NAICS/PSC are classification signals after listing — never a discovery allowlist.
The only search ceiling is SAM's daily API-call budget (sam_budget).

Hard rule: AI is the gate before any SAM PDF/document credit is spent.
Scheduled SAM keeps allow_openai=True and may set read_docs=True so authorized
PRODUCT notices download PDFs after triage (still PDF-budget gated).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.config import get_settings
from m3.models import User
from m3.research import sam_budget as budget
from m3.research.sam_client import (
    SOURCE_KEY,
    SamBudgetExhausted,
    SamUnauthorized,
    default_naics_codes,
    search_opportunities,
)


def _naics_rotation_path() -> Path:
    # Reuse existing sam_keep tree — do not create a new top-level folder.
    p = get_settings().data_root() / "sam_keep"
    p.mkdir(parents=True, exist_ok=True)
    return p / "naics_rotation.json"


def load_naics_rotation_offset() -> int:
    path = _naics_rotation_path()
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(data.get("offset") or 0))
    except Exception:
        return 0


def save_naics_rotation_offset(offset: int, *, meta: dict[str, Any] | None = None) -> None:
    path = _naics_rotation_path()
    payload = {
        "offset": max(0, int(offset)),
        **(meta or {}),
    }
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def rotated_naics_codes(
    codes: list[str] | None = None,
    *,
    max_calls: int,
    advance: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """Rotate through the product NAICS list so each slot advances the scope.

    Returns the slice for this run (length ≤ max_calls) and rotation metadata.
    When ``advance`` is True, persists the next offset after the slice length.
    """
    all_codes = list(codes) if codes is not None else default_naics_codes()
    if not all_codes:
        all_codes = [""]
    offset = load_naics_rotation_offset() % len(all_codes)
    # Rotate so we start mid-list, then wrap
    rotated = all_codes[offset:] + all_codes[:offset]
    take = max(1, min(int(max_calls), len(rotated)))
    slice_codes = rotated[:take]
    next_offset = (offset + take) % len(all_codes)
    meta = {
        "naics_total": len(all_codes),
        "rotation_offset_before": offset,
        "rotation_offset_after": next_offset if advance else offset,
        "naics_this_run": [c or "ALL" for c in slice_codes],
        "calls_planned": take,
    }
    if advance:
        save_naics_rotation_offset(
            next_offset,
            meta={
                "last_run_naics": meta["naics_this_run"],
                "last_calls_planned": take,
            },
        )
    return slice_codes, meta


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


def _merge_broad_item(by_key: dict[str, dict[str, Any]], item: dict[str, Any]) -> None:
    key = str(item.get("external_key") or item.get("notice_id") or "").strip()
    if not key:
        return
    prev = by_key.get(key)
    if prev is None:
        by_key[key] = item
        return
    prev_docs = len(prev.get("document_urls") or [])
    new_docs = len(item.get("document_urls") or [])
    prev_body = len(str(prev.get("body_text") or ""))
    new_body = len(str(item.get("body_text") or ""))
    if new_docs > prev_docs or new_body > prev_body:
        by_key[key] = item


def _collect_broad_search_items(
    *,
    max_calls: int,
    limit_per_call: int,
    days_back: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collect ALL active SAM notices in the posted window (no NAICS filter).

    SAM serves only the first 1,000 records of any single query (deep offsets
    return empty), so the window is swept one posted-day at a time — a day
    holds well under 1,000 notices. A day that still overflows is split by
    notice type. The only stop before the window is covered is the daily SAM
    search budget. Same-day queries re-read from the durable paid store
    inside ``search_opportunities`` — never re-bought.
    """
    from datetime import datetime, timedelta, timezone

    by_key: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    calls = 0
    call_cap = max(1, int(max_calls))
    page_size = max(1, min(int(limit_per_call), 1000))
    window = int(days_back) if days_back is not None else budget.federal_days_back()
    posted_to = datetime.now(timezone.utc).date()
    posted_from = posted_to - timedelta(days=max(0, window))
    total_records = 0
    days_covered = 0

    def _collect_query(*, day_from, day_to, ptype=None) -> tuple[int | None, bool]:
        """Page one query until short page / total covered / SAM's 1,000 cap.

        Returns (total_records, capped_at_sam_limit).
        """
        nonlocal calls
        offset = 0
        query_total: int | None = None
        while calls < call_cap:
            try:
                result = search_opportunities(
                    naics_code=None,
                    limit=page_size,
                    offset=offset,
                    posted_from=day_from,
                    posted_to=day_to,
                    ptype=ptype,
                )
                calls += 1
            except SamBudgetExhausted as exc:
                errors.append(str(exc))
                break
            except SamUnauthorized:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"broad:{day_from}:{ptype or 'all'}:{offset}:{exc}")
                break
            if result.get("total_records") is not None:
                try:
                    query_total = int(result["total_records"])
                except Exception:
                    pass
            rows = result.get("items") or []
            for item in rows:
                _merge_broad_item(by_key, item)
            if not rows or len(rows) < page_size:
                break
            offset += page_size
            if query_total is not None and offset >= query_total:
                break
            if offset >= 1000:
                break  # SAM serves only the first 1,000 records per query
        capped = bool(query_total and query_total > 1000 and offset >= 1000)
        return query_total, capped

    day = posted_from
    while day <= posted_to and calls < call_cap:
        day_total, capped = _collect_query(day_from=day, day_to=day)
        if day_total:
            total_records += int(day_total)
        days_covered += 1
        if capped:
            # Rare spike day: split by notice type so each slice is < 1,000.
            for ptype in ("o", "k", "p", "r"):
                if calls >= call_cap:
                    break
                _, sub_capped = _collect_query(day_from=day, day_to=day, ptype=ptype)
                if sub_capped:
                    errors.append(f"broad_day_ptype_overflow:{day}:{ptype}")
        day += timedelta(days=1)

    meta = {
        "calls_used": calls,
        "notices_seen": len(by_key),
        "naics_attempted": ["ALL"],
        "strategy": "broad_daily_windows_no_naics",
        "total_records": total_records or None,
        "days_covered": days_covered,
        "posted_from": posted_from.isoformat(),
        "posted_to": posted_to.isoformat(),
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
    allow_openai: bool = True,
    rotate_naics: bool = True,
    broad_sweep: bool = True,
) -> dict[str, Any]:
    """Owner-unlocked SAM pull: max search payload, then free-source steps 2–6.

    Default discovery is a broad paged sweep (no NAICS gate) bounded only by the
    remaining daily SAM search budget — or by ``max_calls`` when a caller sets an
    explicit smaller cap. ``broad_sweep=False`` keeps the legacy NAICS-rotation
    path for targeted/manual use.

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

    ceiling = budget.search_daily_budget()
    remaining = budget.remaining_today(budget.KIND_SEARCH, ceiling=ceiling)
    if remaining <= 0:
        return {
            "ok": False,
            "skipped": "search_budget_exhausted",
            "budget": budget.search_snapshot(),
            "pdf_budget": budget.pdf_snapshot(),
        }

    from m3.research.sam_keyed_alloc import discovery_call_cap, snapshot as keyed_alloc_snapshot

    # Dynamic allocation: discovery must not consume the entire 100 keyed ceiling.
    call_cap = discovery_call_cap(
        max_calls=min(remaining, int(max_calls)) if max_calls is not None else remaining
    )
    page = max(1, min(int(limit_per_call), 1000))

    rotation_meta: dict[str, Any] = {}
    try:
        if broad_sweep and naics_codes is None:
            items, list_meta = _collect_broad_search_items(
                max_calls=call_cap,
                limit_per_call=page,
            )
            rotation_meta = {
                "strategy": "broad_daily_windows_no_naics",
                "total_records": list_meta.get("total_records"),
                "calls_planned": call_cap,
                "keyed_allocation": keyed_alloc_snapshot(),
            }
        else:
            if naics_codes is not None:
                codes = list(naics_codes) or [""]
            elif rotate_naics:
                codes, rotation_meta = rotated_naics_codes(max_calls=call_cap, advance=True)
            else:
                codes = default_naics_codes() or [""]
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
            "rotation": rotation_meta,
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
            "rotation": rotation_meta,
            "allow_openai": bool(allow_openai),
            "read_docs": bool(read_docs),
            "note": "search returned no notices",
        }

    from m3.research.free_source_step_pipeline import continue_free_source_steps_after_list

    pipeline = continue_free_source_steps_after_list(
        items,
        source_key=SOURCE_KEY,
        max_workers=max_workers,
        read_docs=read_docs,
        skip_unchanged_doc_read=True,
        allow_openai=allow_openai,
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
            "allow_openai": pipeline.get("allow_openai"),
        },
        "budget": budget.search_snapshot(),
        "pdf_budget": budget.pdf_snapshot(),
        "rotation": rotation_meta,
        "allow_openai": bool(allow_openai),
        "read_docs": bool(read_docs),
    }
