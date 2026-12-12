"""FedSift read-only intake (P5) — offline / flagged off by default.

Owner rules:
- Not production-enabled until separate approval.
- Read-only discovery + optional historical assists; no AI matrix auto-calls.
- No company-profile / NAICS gate as eligibility for what M3 may evaluate.
- Federal-only while ``federal_only_mode`` is on.
- Merge into canonical opportunities via ``source_refs`` (never overwrite provenance).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.policy.owner_settings import load_owner_settings

SOURCE_KEY = "fedsift"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def fedsift_enabled() -> bool:
    settings = get_settings()
    if not bool(getattr(settings, "fedsift_enabled", False)):
        return False
    prefs = (load_owner_settings().get("source_preferences") or {})
    return bool(prefs.get("fedsift"))


def fedsift_status() -> dict[str, Any]:
    settings = get_settings()
    return {
        "enabled": fedsift_enabled(),
        "config_flag": bool(getattr(settings, "fedsift_enabled", False)),
        "owner_preference": bool((load_owner_settings().get("source_preferences") or {}).get("fedsift")),
        "read_only": True,
        "production_authorized": False,
        "federal_only": bool(getattr(settings, "federal_only_mode", True)),
        "note": "FedSift stays off until owner enables config + source preference.",
        "metered_calls_forbidden": not fedsift_enabled(),
    }


def cache_dir() -> Path:
    p = get_settings().data_root() / "fedsift_cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def normalize_fedsift_notice(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a FedSift-shaped notice into M3 opportunity-ish fields (no network)."""
    notice_id = str(raw.get("notice_id") or raw.get("noticeId") or raw.get("id") or "").strip()
    sol = str(raw.get("solicitation_number") or raw.get("solicitationNumber") or notice_id).strip()
    title = str(raw.get("title") or raw.get("name") or "Untitled").strip()
    return {
        "external_key": f"fedsift:{notice_id or sol}",
        "source_key": SOURCE_KEY,
        "source_name": "FedSift",
        "solicitation_number": sol or None,
        "notice_id": notice_id or None,
        "title": title,
        "deadline_at": raw.get("deadline_at") or raw.get("responseDeadline"),
        "buyer_name": raw.get("agency") or raw.get("buyer_name"),
        "set_aside": raw.get("set_aside") or raw.get("setAside"),
        "official_url": raw.get("url") or raw.get("sam_url"),
        "jurisdiction": "federal",
        "source_refs": [
            {
                "source": SOURCE_KEY,
                "notice_id": notice_id or None,
                "solicitation_number": sol or None,
                "fetched_at": _utc(),
                "read_only": True,
            }
        ],
        "raw_fedsift": {k: raw.get(k) for k in list(raw)[:40]},
    }


def discover_federal_matches(
    *,
    query: str | None = None,
    limit: int = 25,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Discovery entrypoint. Hard-stops when disabled or network not allowed."""
    status = fedsift_status()
    if not status["enabled"]:
        return {
            "ok": False,
            "skipped": "fedsift_disabled",
            "status": status,
            "items": [],
        }
    if not allow_network:
        return {
            "ok": False,
            "skipped": "network_disabled_offline_build",
            "status": status,
            "items": [],
            "note": "Live FedSift HTTP is not wired until owner unlock; use import_normalized_batch for fixtures.",
        }
    # Placeholder for future HTTP client — never invent live calls here.
    return {
        "ok": False,
        "skipped": "http_client_not_authorized",
        "status": status,
        "items": [],
        "query": query,
        "limit": limit,
    }


def import_normalized_batch(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Offline merge helper: normalize fixture/API rows for save_opportunity later."""
    if not fedsift_enabled():
        return {"ok": False, "skipped": "fedsift_disabled", "items": []}
    items = [normalize_fedsift_notice(r) for r in rows if isinstance(r, dict)]
    path = cache_dir() / f"import_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({"at": _utc(), "count": len(items), "items": items}, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "count": len(items), "items": items, "cache_path": str(path)}


def merge_fedsift_ref_onto_opportunity(opp: Any, notice: dict[str, Any]) -> dict[str, Any]:
    """Attach FedSift provenance onto an existing opportunity without wiping other sources.

    Also stamps the shared federal pipeline so FedSift rows enter the same
    disposition → Quote Ready → underwriting → lender path as SAM/NextBid.
    Does not enable FedSift spend.
    """
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    raw["fedsift"] = {
        "last_seen_at": _utc(),
        "notice_id": notice.get("notice_id"),
        "title": notice.get("title"),
    }
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    from m3.research.federal_intake import stamp_canonical_pipeline

    stamped = stamp_canonical_pipeline(
        opp,
        source_key=SOURCE_KEY,
        notice=notice if isinstance(notice, dict) else {},
        actor="fedsift_merge",
    )
    refs = (
        list((opp.raw_evidence or {}).get("source_refs") or [])
        if isinstance(getattr(opp, "raw_evidence", None), dict)
        else []
    )
    return {
        "ok": True,
        "source_refs": len(refs),
        "pipeline": stamped,
        "downstream": stamped.get("downstream"),
    }
