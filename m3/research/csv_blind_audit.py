"""P3 — Blind full-CSV Stage A(+B) audit vs ChatGPT benchmark.

Owner rule: M3 screens the entire CSV independently first. The ChatGPT ~50
list is loaded only for comparison afterward — never as screening input.
Differences are investigated with evidence; the manual list is not infallible.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research.disposition import (
    RESULT_DUPLICATE,
    RESULT_HOLD,
    RESULT_PENDING,
    RESULT_REJECT,
    RESULT_RETAIN,
    append_disposition,
    new_disposition_path,
    summarize_disposition_file,
)
from m3.research.eligibility_rank import evaluate_eligibility, rank_opportunity
from m3.research.free_source_step_pipeline import min_lead_days
from m3.research.sam_sheet import (
    _resolve_mapping,
    dedupe_items,
    file_sha256,
    iter_file_rows,
    preview_from_saved,
    row_to_item,
)

BENCHMARK_SCHEMA_VERSION = 1


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def audit_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet" / "audits"
    p.mkdir(parents=True, exist_ok=True)
    return p


def benchmark_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet" / "benchmarks"
    p.mkdir(parents=True, exist_ok=True)
    return p


def default_benchmark_path() -> Path:
    return benchmark_dir() / "chatgpt_benchmark.json"


def example_benchmark_template() -> dict[str, Any]:
    """Schema for the owner/ChatGPT ~50 list. Empty lists until owner fills."""
    return {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "label": "chatgpt_manual_benchmark",
        "notes": (
            "Independent ChatGPT shortlist. Fill solicitation/notice IDs after "
            "M3 blind screen completes. Evolving: ~45 preliminary + ~5 GO + ~3 HOLD."
        ),
        "as_of": None,
        "source_csv_hint": "Contract_Notice_Details.csv (or original ~2601 export)",
        "preliminary_candidates": [],  # list of {id, title?, notes?}
        "go_list": [],  # active GO pursuits (not all supplier-qualified)
        "hold_list": [],  # specialized inspection/testing HOLD
        "rules_snapshot": {
            "min_lead_days": 5,
            "specialized_inspection": "hold_not_nogo",
            "value_bands": "rank_preference_only",
            "bid_ready_pretax_usd": 3000,
        },
    }


def ensure_benchmark_template(path: Path | None = None) -> Path:
    dest = path or default_benchmark_path()
    if not dest.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(example_benchmark_template(), indent=2),
            encoding="utf-8",
        )
    return dest


def _norm_id(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).upper()


def _entry_ids(entry: Any) -> set[str]:
    ids: set[str] = set()
    if isinstance(entry, str):
        n = _norm_id(entry)
        if n:
            ids.add(n)
        return ids
    if not isinstance(entry, dict):
        return ids
    for key in (
        "id",
        "solicitation_number",
        "notice_id",
        "Notice ID",
        "sol",
        "external_key",
    ):
        n = _norm_id(entry.get(key))
        if n:
            ids.add(n)
    return ids


def load_benchmark(path: Path | None = None) -> dict[str, Any]:
    """Load ChatGPT benchmark. Missing file → empty template (comparison still runs)."""
    dest = path or default_benchmark_path()
    if not dest.is_file():
        data = example_benchmark_template()
        data["path"] = str(dest)
        data["loaded"] = False
        return data
    try:
        raw = json.loads(dest.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            **example_benchmark_template(),
            "path": str(dest),
            "loaded": False,
            "error": f"{type(exc).__name__}:{exc}"[:200],
        }
    if not isinstance(raw, dict):
        return {**example_benchmark_template(), "path": str(dest), "loaded": False, "error": "not_object"}
    raw["path"] = str(dest)
    raw["loaded"] = True
    return raw


def benchmark_id_sets(benchmark: dict[str, Any]) -> dict[str, set[str]]:
    prelim: set[str] = set()
    go: set[str] = set()
    hold: set[str] = set()
    for e in benchmark.get("preliminary_candidates") or []:
        prelim |= _entry_ids(e)
    for e in benchmark.get("go_list") or []:
        go |= _entry_ids(e)
    for e in benchmark.get("hold_list") or []:
        hold |= _entry_ids(e)
    all_ids = set(prelim) | set(go) | set(hold)
    return {
        "preliminary": prelim,
        "go": go,
        "hold": hold,
        "all": all_ids,
    }


def run_blind_csv_audit(
    csv_path: Path,
    *,
    mapping_override: dict[str, str] | None = None,
    min_lead: int | None = None,
    include_inactive: bool = False,
    rank_top_n: int = 120,
) -> dict[str, Any]:
    """Stage A + Stage B on every row. Does not read the ChatGPT benchmark."""
    path = Path(csv_path)
    if not path.is_file():
        return {"ok": False, "error": "csv_not_found", "path": str(path)}

    lead = int(min_lead if min_lead is not None else min_lead_days())
    content_sha = file_sha256(path)
    preview = preview_from_saved(path)
    mapping, inv = _resolve_mapping(preview["headers"], preview["samples"], mapping_override)

    disposition_path = new_disposition_path(f"blind_{content_sha[:16]}")
    # Force path under audits/ for P3 artifacts
    disposition_path = audit_dir() / disposition_path.name

    total = 0
    inactive = 0
    skeletons: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    from m3.research.sam_sheet import _is_active

    for row in iter_file_rows(path):
        total += 1
        if not include_inactive and not _is_active(row, inv):
            inactive += 1
            append_disposition(
                disposition_path,
                {
                    "at": _utc(),
                    "result": RESULT_REJECT,
                    "reason": "inactive_row",
                    "row_index": total,
                    "blind_audit": True,
                },
            )
            continue
        item = row_to_item(row, inv, include_description=True)
        key = str(item.get("external_key") or "")
        if key and key in seen_keys:
            append_disposition(
                disposition_path,
                {
                    "at": _utc(),
                    "result": RESULT_DUPLICATE,
                    "reason": "duplicate_external_key",
                    "external_key": key,
                    "solicitation_number": item.get("solicitation_number"),
                    "notice_id": item.get("notice_id"),
                    "title": str(item.get("title") or "")[:160],
                    "blind_audit": True,
                },
            )
            continue
        if key:
            seen_keys.add(key)
        skeletons.append(item)

    skeletons, dup_removed = dedupe_items(skeletons)

    retain: list[dict[str, Any]] = []
    hold_rows: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    reject_n = 0

    for it in skeletons:
        elig = evaluate_eligibility(
            title=str(it.get("title") or ""),
            body=str(it.get("description_text") or it.get("body_text") or ""),
            set_aside=str(it.get("set_aside") or ""),
            notice_type=str(it.get("procurement_type") or it.get("notice_type") or ""),
            deadline_at=it.get("deadline_at"),
            min_lead_days=lead,
        )
        result = str(elig.get("result") or RESULT_PENDING)
        ranking = None
        if result in {RESULT_RETAIN, RESULT_PENDING, RESULT_HOLD}:
            ranking = rank_opportunity(
                eligibility=elig,
                nsn_qty_in_description=bool(
                    re.search(r"(?i)\bNSN\b", str(it.get("title") or ""))
                    and re.search(
                        r"(?i)\b\d+\s*(EA|EACH|KT|PG|BX)\b",
                        str(it.get("description_text") or it.get("title") or ""),
                    )
                ),
                specialized_inspection_hold=(result == RESULT_HOLD),
            )
        row_out = {
            "at": _utc(),
            "result": result,
            "reason": ";".join(str(r) for r in (elig.get("reasons") or [])[:4]),
            "reasons": elig.get("reasons"),
            "external_key": it.get("external_key"),
            "solicitation_number": it.get("solicitation_number"),
            "notice_id": it.get("notice_id"),
            "title": str(it.get("title") or "")[:160],
            "set_aside": it.get("set_aside"),
            "stop_spend": bool(elig.get("stop_spend")),
            "inspection_hold": elig.get("inspection_hold"),
            "ranking": ranking,
            "blind_audit": True,
            "stage": "A+B",
        }
        append_disposition(disposition_path, row_out)
        if result == RESULT_REJECT:
            reject_n += 1
        elif result == RESULT_HOLD:
            hold_rows.append(row_out)
        elif result == RESULT_PENDING:
            pending.append(row_out)
        else:
            retain.append(row_out)

    def _score(r: dict[str, Any]) -> float:
        rk = r.get("ranking") if isinstance(r.get("ranking"), dict) else {}
        try:
            return float(rk.get("score") or 0)
        except Exception:
            return 0.0

    retain_sorted = sorted(retain, key=_score, reverse=True)
    pending_sorted = sorted(pending, key=_score, reverse=True)
    shortlist = retain_sorted[: max(1, int(rank_top_n))]

    summary = summarize_disposition_file(disposition_path)
    report = {
        "ok": True,
        "blind": True,
        "benchmark_used_during_screen": False,
        "at": _utc(),
        "csv_path": str(path),
        "file_sha256": content_sha,
        "rows_in_file": total,
        "inactive_skipped": inactive,
        "unique_after_dedupe": len(skeletons),
        "exact_title_dupes_removed": dup_removed,
        "min_lead_days": lead,
        "disposition_path": str(disposition_path),
        "disposition_summary": summary,
        "counts": {
            "retain": len(retain),
            "hold": len(hold_rows),
            "pending_verification": len(pending),
            "reject": reject_n + inactive,
            "duplicate": int((summary.get("counts") or {}).get(RESULT_DUPLICATE) or 0),
        },
        "shortlist_top": [
            {
                "solicitation_number": r.get("solicitation_number"),
                "notice_id": r.get("notice_id"),
                "title": r.get("title"),
                "score": (r.get("ranking") or {}).get("score"),
                "result": r.get("result"),
            }
            for r in shortlist
        ],
        "hold_list": [
            {
                "solicitation_number": r.get("solicitation_number"),
                "notice_id": r.get("notice_id"),
                "title": r.get("title"),
                "reason": r.get("reason"),
                "matched": ((r.get("inspection_hold") or {}) or {}).get("matched"),
            }
            for r in hold_rows
        ],
        "pending_top": [
            {
                "solicitation_number": r.get("solicitation_number"),
                "notice_id": r.get("notice_id"),
                "title": r.get("title"),
                "reason": r.get("reason"),
                "score": (r.get("ranking") or {}).get("score"),
            }
            for r in pending_sorted[:50]
        ],
    }

    report_path = audit_dir() / f"blind_report_{content_sha[:16]}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    report["report_path"] = str(report_path)
    # Pointer for UI
    (audit_dir() / "last_blind_audit.json").write_text(
        json.dumps(
            {
                "at": report["at"],
                "report_path": str(report_path),
                "disposition_path": str(disposition_path),
                "file_sha256": content_sha,
                "counts": report["counts"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return report


def _ids_from_disposition_rows(rows: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for r in rows:
        for key in ("solicitation_number", "notice_id", "external_key"):
            n = _norm_id(r.get(key))
            if n:
                out.add(n)
    return out


def load_disposition_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def compare_to_benchmark(
    audit_report: dict[str, Any],
    benchmark: dict[str, Any] | None = None,
    *,
    disposition_path: Path | None = None,
) -> dict[str, Any]:
    """Compare blind audit output to ChatGPT benchmark. Investigate diffs with evidence."""
    bench = benchmark if isinstance(benchmark, dict) else load_benchmark()
    sets = benchmark_id_sets(bench)
    disp_path = Path(disposition_path or audit_report.get("disposition_path") or "")
    rows = load_disposition_rows(disp_path) if disp_path.is_file() else []

    by_result: dict[str, list[dict[str, Any]]] = {
        RESULT_RETAIN: [],
        RESULT_HOLD: [],
        RESULT_PENDING: [],
        RESULT_REJECT: [],
        RESULT_DUPLICATE: [],
    }
    for r in rows:
        res = str(r.get("result") or "")
        by_result.setdefault(res, []).append(r)

    m3_retain = _ids_from_disposition_rows(by_result.get(RESULT_RETAIN) or [])
    m3_hold = _ids_from_disposition_rows(by_result.get(RESULT_HOLD) or [])
    m3_pending = _ids_from_disposition_rows(by_result.get(RESULT_PENDING) or [])
    m3_keepish = m3_retain | m3_hold | m3_pending
    m3_reject = _ids_from_disposition_rows(by_result.get(RESULT_REJECT) or [])

    bench_all = sets["all"]
    bench_hold = sets["hold"]
    bench_go = sets["go"]
    bench_prelim = sets["preliminary"]

    # Coverage of benchmark IDs in M3 keep-ish set
    covered = bench_all & m3_keepish
    missed_by_m3 = bench_all - m3_keepish  # ChatGPT kept; M3 rejected/dup/missing
    extra_m3 = (m3_retain | m3_hold) - bench_all  # M3 strong keep not on ChatGPT list

    # HOLD agreement
    hold_both = bench_hold & m3_hold
    hold_chatgpt_only = bench_hold - m3_hold
    hold_m3_only = m3_hold - bench_hold

    # False drop: benchmark GO/prelim that M3 hard-rejected
    false_drops = sorted(missed_by_m3 & m3_reject)
    # Pending vs retain disagreements for investigation
    chatgpt_in_pending = sorted(bench_all & m3_pending)
    chatgpt_in_retain = sorted(bench_all & m3_retain)

    evidence: list[dict[str, Any]] = []
    index = {
        _norm_id(r.get("solicitation_number")): r
        for r in rows
        if _norm_id(r.get("solicitation_number"))
    }
    index.update(
        {
            _norm_id(r.get("notice_id")): r
            for r in rows
            if _norm_id(r.get("notice_id"))
        }
    )
    for sid in list(missed_by_m3)[:40]:
        row = index.get(sid) or {}
        evidence.append(
            {
                "id": sid,
                "kind": "benchmark_not_kept_by_m3",
                "m3_result": row.get("result"),
                "m3_reason": row.get("reason"),
                "title": row.get("title"),
            }
        )
    for sid in list(extra_m3)[:40]:
        row = index.get(sid) or {}
        evidence.append(
            {
                "id": sid,
                "kind": "m3_keep_not_in_benchmark",
                "m3_result": row.get("result"),
                "m3_reason": row.get("reason"),
                "score": ((row.get("ranking") or {}) or {}).get("score"),
                "title": row.get("title"),
            }
        )

    empty_bench = len(bench_all) == 0
    comparison = {
        "ok": True,
        "at": _utc(),
        "benchmark_path": bench.get("path"),
        "benchmark_loaded": bool(bench.get("loaded")),
        "benchmark_empty": empty_bench,
        "benchmark_counts": {
            "preliminary": len(bench_prelim),
            "go": len(bench_go),
            "hold": len(bench_hold),
            "all_unique": len(bench_all),
        },
        "m3_counts": {
            "retain": len(m3_retain),
            "hold": len(m3_hold),
            "pending": len(m3_pending),
            "reject": len(m3_reject),
            "keepish": len(m3_keepish),
        },
        "coverage": {
            "benchmark_ids_kept_by_m3": len(covered),
            "benchmark_ids_missed_by_m3": len(missed_by_m3),
            "coverage_pct": round(100.0 * len(covered) / len(bench_all), 1) if bench_all else None,
        },
        "diffs": {
            "missed_by_m3": sorted(missed_by_m3),
            "extra_m3_retain_or_hold": sorted(extra_m3)[:200],
            "false_drops_rejected": false_drops,
            "chatgpt_landed_in_m3_pending": chatgpt_in_pending,
            "chatgpt_landed_in_m3_retain": chatgpt_in_retain,
            "hold_agreement": sorted(hold_both),
            "hold_chatgpt_only": sorted(hold_chatgpt_only),
            "hold_m3_only": sorted(hold_m3_only)[:100],
        },
        "evidence_sample": evidence,
        "note": (
            "Benchmark empty — fill data_root/sam_sheet/benchmarks/chatgpt_benchmark.json "
            "with ChatGPT IDs, then re-run compare. Blind screen does not use that file."
            if empty_bench
            else "Manual list is a starting benchmark, not an answer key. Investigate diffs with evidence."
        ),
    }

    out_path = audit_dir() / f"benchmark_compare_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    out_path.write_text(json.dumps(comparison, indent=2, default=str), encoding="utf-8")
    comparison["report_path"] = str(out_path)
    (audit_dir() / "last_benchmark_compare.json").write_text(
        json.dumps(
            {
                "at": comparison["at"],
                "report_path": str(out_path),
                "coverage": comparison["coverage"],
                "benchmark_empty": empty_bench,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return comparison


def run_blind_audit_and_compare(
    csv_path: Path,
    *,
    benchmark_path: Path | None = None,
    **audit_kwargs: Any,
) -> dict[str, Any]:
    """Full P3 pipeline: blind screen first, then optional benchmark compare."""
    ensure_benchmark_template(benchmark_path or default_benchmark_path())
    audit = run_blind_csv_audit(csv_path, **audit_kwargs)
    if not audit.get("ok"):
        return {"ok": False, "audit": audit, "comparison": None}
    bench = load_benchmark(benchmark_path)
    comparison = compare_to_benchmark(audit, bench)
    return {"ok": True, "audit": audit, "comparison": comparison}


def load_last_blind_audit() -> dict[str, Any] | None:
    p = audit_dir() / "last_blind_audit.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_last_benchmark_compare() -> dict[str, Any] | None:
    p = audit_dir() / "last_benchmark_compare.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def resolve_default_csv() -> Path | None:
    """Prefer owner Contract_Notice_Details in inbox, else newest CSV."""
    inbox = get_settings().data_root() / "sam_sheet" / "inbox"
    preferred = inbox / "Contract_Notice_Details.csv"
    if preferred.is_file():
        return preferred
    if not inbox.is_dir():
        return None
    csvs = sorted(inbox.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    return csvs[0] if csvs else None
