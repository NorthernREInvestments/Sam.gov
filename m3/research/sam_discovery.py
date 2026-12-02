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


def _collect_broad_search_items(
    *,
    max_calls: int,
    limit_per_call: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Page through ALL active SAM notices in the posted window (no NAICS filter).

    One call = one page of up to ``limit_per_call`` records. Stops only when SAM
    returns a short/empty page, ``totalRecords`` is covered, or the call budget
    (daily SAM search ceiling) is exhausted. Same-day pages re-read from the
    durable paid store inside ``search_opportunities`` — never re-bought.
    """
    by_key: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    calls = 0
    offset = 0
    total_records: int | None = None
    while calls < max(1, int(max_calls)):
        try:
            result = search_opportunities(
                naics_code=None,
                limit=limit_per_call,
                offset=offset,
            )
            calls += 1
        except SamBudgetExhausted as exc:
            errors.append(str(exc))
            break
        except SamUnauthorized:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"broad_offset:{offset}:{exc}")
            break
        if result.get("total_records") is not None:
            try:
                total_records = int(result["total_records"])
            except Exception:
                pass
        rows = result.get("items") or []
        for item in rows:
            key = str(item.get("external_key") or item.get("notice_id") or "").strip()
            if not key:
                continue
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
        if not rows or len(rows) < max(1, int(limit_per_call)):
            break
        offset += int(limit_per_call)
        if total_records is not None and offset >= total_records:
            break
    meta = {
        "calls_used": calls,
        "notices_seen": len(by_key),
        "naics_attempted": ["ALL"],
        "strategy": "broad_paged_no_naics",
        "total_records": total_records,
        "pages": calls,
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

    call_cap = min(remaining, int(max_calls) if max_calls is not None else remaining)
    page = max(1, min(int(limit_per_call), 1000))

    rotation_meta: dict[str, Any] = {}
    try:
        if broad_sweep and naics_codes is None:
            items, list_meta = _collect_broad_search_items(
                max_calls=call_cap,
                limit_per_call=page,
            )
            rotation_meta = {
                "strategy": "broad_paged_no_naics",
                "total_records": list_meta.get("total_records"),
                "calls_planned": call_cap,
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
