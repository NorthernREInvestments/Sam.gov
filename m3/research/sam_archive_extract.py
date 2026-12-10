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

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
