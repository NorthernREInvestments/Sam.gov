"""Permanent procurement record registry (Build 002L).

Preserves every discovered solicitation identity and change history.
Never deletes underlying records — archive/soft-delete only.
No metered NextBid calls.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timezone
from pathlib import Path

from m3.config import get_settings

_LOCK = threading.RLock()
REGISTRY_VERSION = 1


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def registry_root() -> Path:
    p = get_settings().data_root() / "procurement_registry"
    p.mkdir(parents=True, exist_ok=True)
    return p


def canonical_key(*, solicitation_number: str | None, official_url: str | None, title: str | None) -> str:
    sol = (solicitation_number or "").strip().upper()
    if sol:
        return f"sol:{sol}"
    url = (official_url or "").strip().lower().split("?")[0].rstrip("/")
    if url:
        return "url:" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    t = (title or "").strip().lower()
    return "title:" + hashlib.sha256(t.encode("utf-8")).hexdigest()[:20]


