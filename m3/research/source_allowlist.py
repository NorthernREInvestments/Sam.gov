"""Owner-approved procurement source allowlist (Build 002Q controlled reset).

A discovered source is NOT an approved source.
No source may execute production acquisition without explicit owner approval.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


from m3.config import get_settings
from m3.models import SourceRegistry

# Seed allowlist: NextBid is the paid baseline inventory source.
# live_acquisition=False while emergency lock is engaged — offline recovery only.
# Free sources are added only when the owner provides verified acquisition details.
DEFAULT_ALLOWLIST: dict[str, Any] = {
    "version": 1,
    "updated_at": None,
    "discovery_auto_activation": False,
    "openai_source_discovery": False,
    "socrata_catalog_discover": False,
    "sources": {
        "sam_gov": {
            "approved": True,
            "live_acquisition": True,
            "role": "federal_opportunities_api",
            "purchasing_authority": "U.S. federal agencies via SAM.gov",
            "acquisition_url": "https://api.sam.gov/opportunities/v2/search",
            "acquisition_method": "sam_opportunities_v2_budgeted",
            "document_access": "sam_resources_download_budgeted",
            "pagination": "offset_limit_within_daily_budget",
            "access_cost": "sam_api_credits",
            "restrictions": (
                "Requires SAM_FEDERAL_DISCOVERY_ENABLED + SAM_GOV_API_KEY; "
                "search budget SAM_DAILY_API_BUDGET; PDF budget SAM_PDF_DOWNLOAD_BUDGET"
            ),
            "approved_by": "owner_cage_unlock_2026-12-01",
            "approved_at": "2026-12-01",
        },
        "nextbid_state_local": {
            "approved": True,
            "live_acquisition": False,
            "role": "paid_baseline_inventory",
            "purchasing_authority": "NextBid aggregated state/local (paid)",
            "acquisition_url": "https://api.nextbid.us/v1",
            "acquisition_method": "paid_api_offline_inventory_reuse",
            "document_access": "stored_packages_and_checkpoint",
            "pagination": "api_search_when_owner_unlocks",
            "access_cost": "paid_nextbid",
            "restrictions": "NEXTBID_ENABLED=false; emergency stop; zero metered calls until owner unlock",
            "approved_by": "owner_directive_002q_controlled_reset",
            "approved_at": "2026-11-22",
        },
        "dla_dibbs_public_rfq": {
            "approved": True,
            "live_acquisition": False,
            "role": "dla_public_rfq_index",
            "purchasing_authority": "Defense Logistics Agency (public RFQ index files)",
            "acquisition_url": "https://www.dibbs.bsm.dla.mil/Downloads/RFQ/Archive/",
            "acquisition_method": "public_fixed_width_daily_index_after_dod_consent",
            "document_access": "public_rfq_pdf_links",
            "pagination": "one_file_per_post_date",
            "access_cost": "free_public",
            "restrictions": (
                "DoD consent banner only — no vendor login. "
                "live_acquisition=false until owner activates. "
                "No automated bidding. Authenticated DIBBS/PIEE deferred."
            ),
            "approved_by": "owner_federal_expansion_2026-12-01",
            "approved_at": "2026-12-01",
        },
    },
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def allowlist_path() -> Path:
    p = get_settings().data_root() / "config" / "owner_source_allowlist.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_allowlist() -> dict[str, Any]:
    path = allowlist_path()
    if not path.exists():
        data = deepcopy(DEFAULT_ALLOWLIST)
        data["updated_at"] = _utc()
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = deepcopy(DEFAULT_ALLOWLIST)
        data["updated_at"] = _utc()
    # Ensure required policy flags exist
    data.setdefault("discovery_auto_activation", False)
    data.setdefault("openai_source_discovery", False)
    data.setdefault("socrata_catalog_discover", False)
    data.setdefault("sources", {})
    # Merge newly approved defaults (e.g. sam_gov) without wiping owner edits
    for key, entry in (DEFAULT_ALLOWLIST.get("sources") or {}).items():
        if key not in data["sources"]:
            data["sources"][key] = deepcopy(entry)
    return data


def save_allowlist(data: dict[str, Any]) -> Path:
    path = allowlist_path()
    data = dict(data)
    data["updated_at"] = _utc()
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return path


def owner_approved_entry(source_key: str) -> dict[str, Any] | None:
    key = (source_key or "").strip()
    if not key:
        return None
    entry = (load_allowlist().get("sources") or {}).get(key)
    if not entry or not entry.get("approved"):
        return None
    return dict(entry)


def is_owner_approved(source_key: str) -> bool:
    return owner_approved_entry(source_key) is not None


def can_execute_live_acquisition(source_key: str) -> bool:
    """True only when owner approved AND live_acquisition explicitly true."""
    entry = owner_approved_entry(source_key)
    if not entry:
        return False
    if not bool(entry.get("live_acquisition")):
        return False
    # SAM still requires runtime env unlock (key + discovery flag)
    if (source_key or "").strip() == "sam_gov":
        from m3.research.sam_budget import sam_live_authorized

        return sam_live_authorized()
    return True


def discovery_auto_activation_allowed() -> bool:
    return bool(load_allowlist().get("discovery_auto_activation"))


def openai_source_discovery_allowed() -> bool:
    return bool(load_allowlist().get("openai_source_discovery"))


def socrata_catalog_discover_allowed() -> bool:
    return bool(load_allowlist().get("socrata_catalog_discover"))


def is_discovered_source_key(source_key: str) -> bool:
    return str(source_key or "").startswith("discovered_")


def filter_sources_for_acquisition(rows: list[SourceRegistry]) -> list[SourceRegistry]:
    """Production acquisition may only use owner-approved live sources."""
    return [r for r in rows if can_execute_live_acquisition(r.source_key or "")]


