"""SAM.gov public Contract Opportunities extracts — on-demand qty hunt.

GSA publishes keyless CSVs under s3://falextracts (Data Services, privacy=Public).
M3 uses them as a **targeted research source**, not as a local warehouse:

- Default: stream the extract, keep only matched solicitation rows (hits).
- Full-file durable download requires explicit owner authorization
  (`persist_full_extract=True` / one-time exception).
- After any authorized bulk process: verify opportunity-linked evidence, then
  delete raw CSVs under ``sam_archive_keep/files/``.

Contract-driven research rule: find what each opportunity needs; do not mirror
external procurement databases.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from m3.config import get_settings
from m3.research.historical_quantity import (
    extract_single_quantity_from_text,
    solicitation_id_of,
)

SOURCE_KEY = "sam_archive_extract"
UA = "M3SupplySamArchive/1.0 (+historical qty; public falextracts)"

SAM_DAILY_URL = (
    "https://s3.amazonaws.com/falextracts/Contract%20Opportunities/"
    "datagov/ContractOpportunitiesFullCSV.csv"
)
SAM_ARCHIVE_URL = (
    "https://s3.amazonaws.com/falextracts/Contract%20Opportunities/"
    "Archived%20Data/FY{fy}_archived_opportunities.csv"
)

_SOL_NORM = re.compile(r"[^A-Z0-9]+")


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _keep_root() -> Path:
    p = get_settings().data_root() / "sam_archive_keep"
    p.mkdir(parents=True, exist_ok=True)
    (p / "hits").mkdir(parents=True, exist_ok=True)
    (p / "index").mkdir(parents=True, exist_ok=True)
    return p


def normalize_sol(sol: str | None) -> str:
    return _SOL_NORM.sub("", str(sol or "").upper())


def fiscal_year_for_date(raw: Any) -> int | None:
    if not raw:
        return None
    s = str(raw).strip()
    try:
        y = int(s[:4])
        m = int(s[5:7]) if len(s) >= 7 and s[4] in "-/" else 6
        return y + 1 if m >= 10 else y
    except Exception:
        return None


def _persist_hit(sol_norm: str, row: dict[str, Any], *, source_url: str) -> Path:
    root = _keep_root()
    path = root / "hits" / f"{sol_norm[:80]}_{hashlib.sha256(source_url.encode()).hexdigest()[:10]}.json"
    payload = {
        "retrieved_at": _utc(),
        "source_url": source_url,
        "source_key": SOURCE_KEY,
        "sol_norm": sol_norm,
        "row": row,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def _load_cached_hits(sol_norm: str) -> list[dict[str, Any]]:
    root = _keep_root() / "hits"
    out: list[dict[str, Any]] = []
    for path in root.glob(f"{sol_norm[:80]}_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("row"):
                out.append(data)
        except Exception:
            continue
    return out


def cached_public_notice_links(solicitation_id: str) -> list[str]:
    """Public sam.gov notice URLs retained on opportunity-linked archive hits.

    Free path — no Opportunities API key / search credit. Used when extract
    Description text lacked a single qty but a notice link was cached.
    """
    sol_n = normalize_sol(solicitation_id)
    if not sol_n:
        return []
    links: list[str] = []
    seen: set[str] = set()
    for hit in _load_cached_hits(sol_n):
        row = hit.get("row") if isinstance(hit.get("row"), dict) else {}
        qty = hit.get("quantity") if isinstance(hit.get("quantity"), dict) else {}
        for cand in (
            qty.get("notice_link"),
            row.get("Link"),
            row.get("AdditionalInfoLink"),
            hit.get("notice_link"),
        ):
            url = str(cand or "").strip()
            if not url or url in seen:
                continue
            low = url.lower()
            if "sam.gov" not in low:
                continue
            seen.add(url)
            links.append(url)
        notice_id = str(
            qty.get("notice_id") or row.get("NoticeId") or row.get("noticeId") or ""
        ).strip()
        if notice_id:
            built = f"https://sam.gov/opp/{notice_id}/view"
            if built not in seen:
                seen.add(built)
                links.append(built)
    return links


def _row_sol(row: dict[str, Any]) -> str:
    return normalize_sol(row.get("Sol#") or row.get("SolicitationNumber") or row.get("sol#"))


def quantity_from_archive_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Pull a single unambiguous qty from extract Description / Title."""
    blobs = [
        row.get("Description"),
        row.get("Title"),
        row.get("description"),
        row.get("title"),
    ]
    text = " | ".join(str(b) for b in blobs if b and str(b).strip())
    if not text.strip():
        return None
    found = extract_single_quantity_from_text(text)
    if not found:
        return None
    return {
        **found,
        "quantity_source": "sam_archive_extract_description",
        "quantity_evidence": found.get("quantity_evidence") or text[:200],
        "notice_id": row.get("NoticeId") or row.get("noticeId"),
        "notice_type": row.get("Type") or row.get("NoticeType"),
        "notice_link": row.get("Link") or row.get("AdditionalInfoLink"),
        "award_amount_on_notice": row.get("Award$") or row.get("AwardAmount"),
        "single_product": True,
    }


def _beat(label: str, detail: str = "") -> None:
    """Keep drain/job watchdog alive during multi-minute archive streams."""
    try:
        from m3.research.drain_watchdog import beat

        beat("sam_archive_extract", f"{label} {detail}".strip()[:160])
    except Exception:
        pass
    print(f"sam_archive_extract {label} {detail}".strip(), flush=True)


def stream_extract_for_sols(
    url: str,
    sol_norms: set[str],
    *,
    max_hits: int | None = None,
    label: str = "",
    max_wall_sec: float = 240.0,
    stop_when_all_matched: bool = True,
    progress_every_rows: int = 10_000,
) -> list[dict[str, Any]]:
    """Stream one public extract with heartbeats + hard wall-clock cap.

    Never silent-stall: progress every ``progress_every_rows`` and at least
    every ~10s. Stops at wall clock so a hung S3 stream cannot freeze the job.
    """
    if not sol_norms:
        return []
    hits: list[dict[str, Any]] = []
    matched_norms: set[str] = set()
    rows_seen = 0
    t0 = time.monotonic()
    last_beat = t0
    tag = label or url[-48:]
    timeout = httpx.Timeout(connect=20.0, read=45.0, write=20.0, pool=20.0)
    _beat(tag, "start")
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA}) as client:
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                # Decode incrementally; avoid loading the whole FY file in RAM.
                byte_iter = resp.iter_bytes()
                text_stream = io.TextIOWrapper(
                    _BytesIterReader(byte_iter),
                    encoding="utf-8",
                    errors="replace",
                    newline="",
                )
                reader = csv.DictReader(text_stream)
                for row in reader:
                    rows_seen += 1
                    now = time.monotonic()
                    if (now - t0) >= float(max_wall_sec):
                        _beat(
                            tag,
                            f"WALL_CAP rows={rows_seen} hits={len(hits)} "
                            f"sols={len(matched_norms)}/{len(sol_norms)} "
                            f"sec={int(now - t0)}",
                        )
                        break
                    if rows_seen % progress_every_rows == 0 or (now - last_beat) >= 10.0:
                        _beat(
                            tag,
                            f"rows={rows_seen} hits={len(hits)} "
                            f"sols={len(matched_norms)}/{len(sol_norms)} "
                            f"sec={int(now - t0)}",
                        )
                        last_beat = now
                    sol_n = _row_sol(row)
                    if not sol_n or sol_n not in sol_norms:
                        continue
                    path = _persist_hit(sol_n, row, source_url=url)
                    hits.append(
                        {
                            "sol_norm": sol_n,
                            "source_url": url,
                            "store_path": str(path),
                            "row": row,
                            "quantity": quantity_from_archive_row(row),
                        }
                    )
                    matched_norms.add(sol_n)
                    if max_hits and len(hits) >= max_hits:
                        break
                    if stop_when_all_matched and len(matched_norms) >= len(sol_norms):
                        _beat(
                            tag,
                            f"ALL_MATCHED rows={rows_seen} hits={len(hits)} "
                            f"sec={int(time.monotonic() - t0)}",
                        )
                        break
    except Exception as exc:  # noqa: BLE001
        _beat(tag, f"ERROR {type(exc).__name__}:{exc}")
        raise
    _beat(
        tag,
        f"done rows={rows_seen} hits={len(hits)} "
        f"sols={len(matched_norms)}/{len(sol_norms)} "
        f"sec={int(time.monotonic() - t0)}",
    )
    return hits


class _BytesIterReader(io.RawIOBase):
    """Adapt httpx byte iterator to a file-like object for TextIOWrapper."""

    def __init__(self, iterator):
        self._it = iterator
        self._buf = b""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # noqa: A003
        if size == 0:
            return b""
        if size < 0:
            chunks = [self._buf]
            self._buf = b""
            chunks.extend(self._it)
            return b"".join(chunks)
        while len(self._buf) < size:
            try:
                self._buf += next(self._it)
            except StopIteration:
                break
        out, self._buf = self._buf[:size], self._buf[size:]
        return out


def archive_urls_for_years(years: list[int]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = [("daily", SAM_DAILY_URL)]
    for fy in sorted(set(years)):
        if 1998 <= fy <= 2100:
            out.append((f"FY{fy}", SAM_ARCHIVE_URL.format(fy=fy)))
    return out


def local_extract_path(label: str) -> Path:
    return _keep_root() / "files" / f"{label}.csv"


def download_extract(
    url: str,
    *,
    label: str,
    max_wall_sec: float = 900.0,
    owner_authorized_bulk: bool = False,
) -> Path:
    """Download a full extract to disk — **owner-authorized bulk only**.

    Default path is streaming via ``stream_extract_for_sols`` (no permanent CSV).
    Reuses an already-present local file from a prior authorized pull.
    """
    dest = local_extract_path(label)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 1_000_000:
        _beat(label, f"local_reuse bytes={dest.stat().st_size}")
        return dest
    if not owner_authorized_bulk:
        raise RuntimeError(
            "Full SAM extract download blocked: contract-driven research policy. "
            "Stream with stream_extract_for_sols, or pass owner_authorized_bulk=True "
            "only after explicit owner approval for a one-time pull."
        )
    timeout = httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=30.0)
    t0 = time.monotonic()
    last_beat = t0
    tmp = dest.with_suffix(".tmp")
    _beat(label, "download_start_AUTHORIZED")
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA}) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(1024 * 256):
                    fh.write(chunk)
                    now = time.monotonic()
                    if (now - t0) >= max_wall_sec:
                        _beat(label, f"download_WALL_CAP bytes={fh.tell()}")
                        break
                    if (now - last_beat) >= 10.0:
                        _beat(label, f"download_bytes={fh.tell()} sec={int(now - t0)}")
                        last_beat = now
    tmp.replace(dest)
    _beat(label, f"download_done bytes={dest.stat().st_size} sec={int(time.monotonic() - t0)}")
    return dest


def cleanup_raw_extract_files(*, require_hits: bool = True) -> dict[str, Any]:
    """Delete raw bulk CSVs after opportunity-linked hits are retained.

    Keeps ``hits/`` and ``index/``; removes ``files/*.csv`` and ``*.tmp``.
    """
    root = _keep_root()
    hits_dir = root / "hits"
    files_dir = root / "files"
    hit_count = len(list(hits_dir.glob("*.json"))) if hits_dir.exists() else 0
    if require_hits and hit_count < 1:
        return {
            "ok": False,
            "error": "no_hits_cached_refusing_cleanup",
            "hit_count": hit_count,
        }
    removed: list[dict[str, Any]] = []
    if files_dir.exists():
        for path in files_dir.iterdir():
            if path.is_file() and (
                path.suffix.lower() in {".csv", ".tmp"} or path.name.endswith(".csv.tmp")
            ):
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                removed.append({"path": str(path), "bytes": size})
    return {
        "ok": True,
        "hit_count_retained": hit_count,
        "removed": removed,
        "removed_bytes": sum(r["bytes"] for r in removed),
        "at": _utc(),
        "note": "Raw bulk extracts deleted; opportunity-linked hits retained.",
    }


def scan_local_extract(
    path: Path,
    sol_norms: set[str],
    *,
    label: str = "",
    source_url: str = "",
    max_wall_sec: float = 600.0,
    stop_when_all_matched: bool = True,
) -> list[dict[str, Any]]:
    """Scan a locally kept extract CSV (fast, no network stall)."""
    if not sol_norms or not path.exists():
        return []
    hits: list[dict[str, Any]] = []
    matched: set[str] = set()
    rows_seen = 0
    t0 = time.monotonic()
    last_beat = t0
    tag = label or path.name
    url = source_url or str(path)
    _beat(tag, "local_scan_start")
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            rows_seen += 1
            now = time.monotonic()
            if (now - t0) >= max_wall_sec:
                _beat(tag, f"local_WALL_CAP rows={rows_seen} hits={len(hits)}")
                break
            if rows_seen % 50_000 == 0 or (now - last_beat) >= 10.0:
                _beat(
                    tag,
                    f"local_rows={rows_seen} hits={len(hits)} "
                    f"sols={len(matched)}/{len(sol_norms)}",
                )
                last_beat = now
            sol_n = _row_sol(row)
            if not sol_n or sol_n not in sol_norms:
                continue
            store = _persist_hit(sol_n, row, source_url=url)
            hits.append(
                {
                    "sol_norm": sol_n,
                    "source_url": url,
                    "store_path": str(store),
                    "row": row,
                    "quantity": quantity_from_archive_row(row),
                }
            )
            matched.add(sol_n)
            if stop_when_all_matched and len(matched) >= len(sol_norms):
                break
    _beat(tag, f"local_done rows={rows_seen} hits={len(hits)} sols={len(matched)}")
    return hits


def find_archive_rows_for_solicitation(
    solicitation_number: str,
    *,
    award_date: Any = None,
    use_cache: bool = True,
    scan_if_missing: bool = False,
    fiscal_years: list[int] | None = None,
) -> dict[str, Any]:
    """Locate public extract rows for one solicitation number."""
    sol = str(solicitation_number or "").strip()
    sol_n = normalize_sol(sol)
    if not sol_n:
        return {"ok": False, "found": False, "error": "missing_solicitation_number"}

    cached = _load_cached_hits(sol_n) if use_cache else []
    if cached and not scan_if_missing:
        rows = [c.get("row") or {} for c in cached]
        qtys = [quantity_from_archive_row(r) for r in rows]
        qtys = [q for q in qtys if q]
        return {
            "ok": True,
            "found": True,
            "cache_hit": True,
            "solicitation_number": sol,
            "rows": rows,
            "quantity_candidates": qtys,
            "best_quantity": qtys[0] if qtys else None,
            "source_key": SOURCE_KEY,
        }

    years = list(fiscal_years or [])
    fy = fiscal_year_for_date(award_date)
    if fy:
        years.extend([fy - 1, fy, fy + 1])
    if not years:
        # Recent default window when date unknown
        years = [2024, 2025, 2026]
    years = sorted({y for y in years if y})

    all_hits: list[dict[str, Any]] = []
    for label, url in archive_urls_for_years(years):
        try:
            all_hits.extend(stream_extract_for_sols(url, {sol_n}, label=label))
        except Exception as exc:  # noqa: BLE001
            all_hits.append({"error": f"{type(exc).__name__}:{exc}", "url": url, "label": label})

    rows = [h.get("row") or {} for h in all_hits if h.get("row")]
    qtys = [h.get("quantity") for h in all_hits if h.get("quantity")]
    return {
        "ok": True,
        "found": bool(rows),
        "cache_hit": False,
        "solicitation_number": sol,
        "rows": rows,
        "quantity_candidates": qtys,
        "best_quantity": qtys[0] if qtys else None,
        "hits": len(rows),
        "source_key": SOURCE_KEY,
        "years_scanned": years,
    }


def bulk_index_solicitations(
    solicitation_numbers: list[str],
    *,
    fiscal_years: list[int] | None = None,
    include_daily: bool = True,
    max_wall_sec_per_file: float = 240.0,
    owner_authorized_bulk_download: bool = False,
) -> dict[str, Any]:
    """Scan public extracts for solicitation numbers — stream by default.

    Reuses an on-disk CSV only if a prior owner-authorized pull left one.
    New full-file downloads require ``owner_authorized_bulk_download=True``.
    Matched rows are persisted under ``hits/``; raw CSVs are not retained as
    the long-term store (see ``cleanup_raw_extract_files``).
    """
    norms = {normalize_sol(s) for s in solicitation_numbers if normalize_sol(s)}
    if not norms:
        return {"ok": False, "error": "no_solicitation_numbers", "matched_sols": 0}

    years = fiscal_years or [2023, 2024, 2025, 2026]
    urls: list[tuple[str, str]] = []
    if include_daily:
        urls.append(("daily", SAM_DAILY_URL))
    for fy in years:
        urls.append((f"FY{fy}", SAM_ARCHIVE_URL.format(fy=fy)))

    all_hits: list[dict[str, Any]] = []
    errors: list[str] = []
    remaining = set(norms)
    for label, url in urls:
        if not remaining:
            break
        try:
            local = local_extract_path(label)
            file_hits: list[dict[str, Any]] = []
            if local.exists() and local.stat().st_size > 1_000_000:
                # Finish/use one-time authorized local file; do not re-download.
                file_hits = scan_local_extract(
                    local,
                    remaining,
                    label=label,
                    source_url=url,
                    max_wall_sec=max(float(max_wall_sec_per_file), 600.0),
                    stop_when_all_matched=True,
                )
            elif owner_authorized_bulk_download:
                local = download_extract(
                    url,
                    label=label,
                    max_wall_sec=max(float(max_wall_sec_per_file), 600.0),
                    owner_authorized_bulk=True,
                )
                file_hits = scan_local_extract(
                    local,
                    remaining,
                    label=label,
                    source_url=url,
                    max_wall_sec=max(float(max_wall_sec_per_file), 600.0),
                    stop_when_all_matched=True,
                )
            else:
                # Contract-driven default: stream, keep hits only.
                file_hits = stream_extract_for_sols(
                    url,
                    remaining,
                    label=label,
                    max_wall_sec=float(max_wall_sec_per_file),
                    stop_when_all_matched=True,
                )
            all_hits.extend(file_hits)
            for h in file_hits:
                if h.get("sol_norm"):
                    remaining.discard(str(h["sol_norm"]))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}:{type(exc).__name__}:{exc}")

    by_sol: dict[str, list[dict[str, Any]]] = {}
    qty_resolved = 0
    for h in all_hits:
        sol_n = h.get("sol_norm") or ""
        by_sol.setdefault(sol_n, []).append(h)
        if h.get("quantity"):
            qty_resolved += 1

    # Durable index summary
    index_path = _keep_root() / "index" / f"bulk_{_utc()[:10].replace('-', '')}.json"
    summary = {
        "at": _utc(),
        "requested_sols": len(norms),
        "matched_sols": len(by_sol),
        "hit_rows": len(all_hits),
        "rows_with_qty": qty_resolved,
        "errors": errors,
        "years": years,
        "matched_sol_list": sorted(by_sol.keys()),
    }
    index_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    summary["index_path"] = str(index_path)
    summary["ok"] = True
    summary["by_sol_counts"] = {k: len(v) for k, v in by_sol.items()}
    return summary


def lookup_quantity_for_award(award: dict[str, Any]) -> dict[str, Any] | None:
    """QuantityLookup-compatible: use cached archive hits for this award's sol id."""
    sol = solicitation_id_of(award)
    if not sol:
        return None
    sol_n = normalize_sol(sol)
    cached = _load_cached_hits(sol_n)
    if not cached:
        return None
    # Prefer rows that yield a single qty; prefer Award notices then Solicitations.
    typed: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for c in cached:
        row = c.get("row") or {}
        qty = quantity_from_archive_row(row)
        if not qty:
            continue
        ntype = str(row.get("Type") or "").lower()
        rank = 0
        if "award" in ntype:
            rank = 2
        elif "solicitation" in ntype or "combine" in ntype:
            rank = 1
        typed.append((rank, qty, row))
    if not typed:
        return None
    typed.sort(key=lambda t: t[0], reverse=True)
    _rank, qty, row = typed[0]
    qty = dict(qty)
    qty["solicitation_id"] = sol
    qty["archive_notice_id"] = row.get("NoticeId")
    qty["archive_link"] = row.get("Link")
    qty["archive_source_url"] = cached[0].get("source_url")
    return qty
