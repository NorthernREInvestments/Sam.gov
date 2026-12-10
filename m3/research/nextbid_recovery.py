"""Full offline recovery of previously paid NextBid + free-source data (Build 002K).

ZERO metered NextBid calls.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research.nextbid_client import load_checkpoint

EXCLUDE_TITLE_RE = re.compile(
    r"(?i)\b(construction|consulting|professional\s+services|software|saas|"
    r"maintenance\s+and\s+repair|lease\s+of|rental\s+of|IT\s+services|"
    r"design[- ]build|architectural)\b"
)
IT_RE = re.compile(r"(?i)\b(software|saas|cyber|microsoft\s*365|license)\b")


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def collect_population() -> dict[str, Any]:
    """Gather all recoverable records from local artifacts.

    Includes durable inventory + paid search-cache listings so recovered IDs
    are not dropped when reprocessing (Build 002Q permanent repair).
    """
    from m3.research.nextbid_inventory import load_inventory

    root = Path(__file__).resolve().parents[2]
    docs = root / "docs"
    ck = load_checkpoint("nextbid_acquire_v1")
    state = ck.get("state") or {}
    enriched = list(state.get("enriched") or [])
    listings = list(state.get("listings") or [])
    seen = list(state.get("seen_nb_ids") or [])

    # Merge listings not in enriched
    by_id: dict[str, dict] = {}

    def _merge_row(row: dict) -> None:
        nb = str(row.get("nb_id") or "")
        if not nb:
            return
        prev = by_id.get(nb) or {}
        # Prefer longer description/document_text (never overwrite thick with thin)
        merged = {**prev}
        for k, v in row.items():
            if v is None:
                continue
            if k in {"description", "summary", "document_text"} and isinstance(v, str):
                old = str(merged.get(k) or "")
                if len(v) >= len(old):
                    merged[k] = v
            elif k not in merged or merged[k] in (None, "", [], {}):
                merged[k] = v
            else:
                merged[k] = v if v not in (None, "", [], {}) else merged[k]
        if merged.get("description") and not merged.get("document_text"):
            merged["document_text"] = merged["description"]
        elif merged.get("document_text") and not merged.get("description"):
            merged["description"] = merged["document_text"]
        # Normalize NextBid listing fields into canonical keys
        if not merged.get("deadline_at") and merged.get("response_deadline"):
            merged["deadline_at"] = merged["response_deadline"]
        if not merged.get("official_url"):
            merged["official_url"] = (
                merged.get("source_url")
                or merged.get("source_url_original")
                or merged.get("url")
            )
        if not merged.get("buyer_name"):
            merged["buyer_name"] = merged.get("agency") or merged.get("agency_department")
        life = str(merged.get("lifecycle_status") or "").lower()
        cur_st = str(merged.get("solicitation_status") or "").lower()
        if (not cur_st or cur_st in {"unknown", "null", "none"}) and life:
            if life in {"open", "active", "posted", "advertised"}:
                merged["solicitation_status"] = "open"
            elif life == "amended":
                merged["solicitation_status"] = "amended"
            elif life in {"closed", "expired", "inactive"}:
                merged["solicitation_status"] = "closed"
            elif life in {"cancelled", "canceled"}:
                merged["solicitation_status"] = "cancelled"
            elif life == "awarded":
                merged["solicitation_status"] = "historical_award"
        if not merged.get("package_status") and merged.get("document_set_status"):
            ds = str(merged["document_set_status"]).upper()
            if ds in {"COMPLETE", "PARTIAL"}:
                merged["package_status"] = ds
            elif ds == "AVAILABLE":
                merged["package_status"] = "COMPLETE"
        by_id[nb] = merged

    for row in listings + enriched:
        if isinstance(row, dict):
            _merge_row(row)

    # Durable inventory (includes IDs recovered from search cache)
    for nb, inv_row in load_inventory().items():
        _merge_row(
            {
                "nb_id": nb,
                "title": inv_row.get("title"),
                "solicitation_number": inv_row.get("solicitation_number"),
                "official_url": inv_row.get("official_url"),
                "source": inv_row.get("source"),
                "nextbid_source": inv_row.get("source"),
                "acquisition_status": inv_row.get("acquisition_status"),
                "processing_status": inv_row.get("processing_status"),
                "external_key": f"nextbid:{nb}",
            }
        )

    # Paid HTTP search-cache results (offline; no network)
    cache_http = get_settings().data_root() / "nextbid_cache" / "http"
    cache_listing_ids = 0
    if cache_http.exists():
        for p in cache_http.glob("*.json"):
            try:
                w = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            parts = w.get("parts") or []
            path = str(parts[0] if parts else "")
            if path.rstrip("/") != "/opportunities" and not path.endswith("/opportunities"):
                continue
            payload = w.get("payload") or {}
            for r in payload.get("results") or []:
                if isinstance(r, dict) and r.get("nb_id"):
                    _merge_row(r)
                    cache_listing_ids += 1

    archive = docs / "acceptance_archive"
    prior = (
        _load_json(archive / "BUILD_002I_VERIFIED_OPPORTUNITIES.json")
        or _load_json(docs / "BUILD_002I_VERIFIED_OPPORTUNITIES.json")
        or {}
    )
    prior_ops = list(prior.get("opportunities") or [])
    j_acc = _load_json(archive / "BUILD_002J_ACCEPTANCE.json") or _load_json(docs / "BUILD_002J_ACCEPTANCE.json") or {}
    i_acc = (
        _load_json(archive / "BUILD_002I_NEXTBID_ACCEPTANCE.json")
        or _load_json(docs / "BUILD_002I_NEXTBID_ACCEPTANCE.json")
        or {}
    )

    return {
        "by_id": by_id,
        "seen_count": len(seen),
        "enriched_count": len(enriched),
        "listings_count": len(listings),
        "unique_nextbid": len(by_id),
        "cache_listing_rows_merged": cache_listing_ids,
        "prior_free_source": prior_ops,
        "prior_free_count": len(prior_ops),
        "completed_queries": state.get("completed_queries") or [],
        "artifacts": {
            "checkpoint": True,
            "inventory": True,
            "http_search_cache": True,
            "build_002j_acceptance": bool(j_acc),
            "build_002i_nextbid_acceptance": bool(i_acc),
        },
        "collected_at": _utc(),
    }


def listing_prefilter(item: dict[str, Any]) -> str:
    """Return exclude|investigate|promote based on listing fields only.

    Build 002Q repair: do NOT hard-reject on isolated title words (IT, construction,
    maintenance, rental). Only exclude confirmed non-solicitations / awards / forecasts.
    Ambiguous titles stay in investigate for document-backed classification.
    """
    title = str(item.get("title") or "")
    url = str(item.get("official_url") or item.get("source_url_original") or "")
    blob = f"{title} {url}"
    # Confirmed non-solicitation / award / forecast only
    if re.search(r"(?i)notice[-_ ]of[-_ ]awards?|/awards?\b|award\s+results?\b", blob):
        return "exclude"
    if re.search(r"(?i)\b(procurement\s+forecast|buying\s+plan|purchasing\s+plan)\b", blob):
        return "exclude"
    if item.get("verified_individual_solicitation") is False and str(
        item.get("record_type") or ""
    ) in {
        "HISTORICAL_AWARD",
        "PROCUREMENT_FORECAST",
        "PURCHASING_PLAN",
        "NON_SOLICITATION",
        "PROCUREMENT_PORTAL",
    }:
        return "exclude"
    # Soft promote clear goods vocabulary — never a hard reject path
    if re.search(
        r"(?i)\b(suppl(y|ies)|equipment|furniture|pump|generator|trailer|ppe|"
        r"commodit|janitorial|tools?|appliances?|hardware|materials?|goods|"
        r"vehicles?|machinery|medical\s+equipment)\b",
        title,
    ):
        return "promote"
    # Title words that previously caused false excludes → investigate, don't exclude
    if IT_RE.search(title) or EXCLUDE_TITLE_RE.search(title):
        return "investigate"
    return "investigate"


