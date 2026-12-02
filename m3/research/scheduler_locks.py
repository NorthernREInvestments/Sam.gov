"""Durable scheduler slot claims — prevent duplicate / overlapping acquisition runs.

Uses exclusive file create under data_root so restarts and multi-instance
hosts cannot re-run the same weekday slot once claimed.
"""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings


def locks_root() -> Path:
    p = get_settings().data_root() / "scheduler_locks"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _claim_path(kind: str, slot: str) -> Path:
    # Windows forbids ':' in filenames — normalize to hyphens; original slot is in JSON.
    safe_kind = "".join(c if c.isalnum() or c in "-_" else "_" for c in (kind or "job"))
    safe_slot = (
        "".join(c if c.isalnum() or c in "-_T" else "-" for c in (slot or "unknown"))
        .replace(":", "-")
    )
    return locks_root() / f"{safe_kind}_{safe_slot}.json"


def claim_slot(kind: str, slot: str, *, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Atomically claim a scheduled slot. Returns claimed=True only for the first winner."""
    path = _claim_path(kind, slot)
    payload = {
        "kind": kind,
        "slot": slot,
        "claimed_at": datetime.now(timezone.utc).isoformat(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "meta": meta or {},
    }
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        existing: dict[str, Any] = {}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {
            "claimed": False,
            "already_claimed": True,
            "path": str(path),
            "existing": existing,
        }
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, default=str))
    except Exception:
        try:
            path.unlink(missing_ok=True)  # type: ignore[call-arg]
        except TypeError:
            if path.exists():
                path.unlink()
        except Exception:
            pass
        raise
    return {"claimed": True, "path": str(path), "claim": payload}


def slot_already_claimed(kind: str, slot: str) -> bool:
    return _claim_path(kind, slot).exists()


def load_claimed_slots(kind: str, *, day_prefix: str | None = None) -> set[str]:
    """Return slot keys already claimed for ``kind`` (optionally filtered by day ISO prefix)."""
    root = locks_root()
    prefix = f"{kind}_"
    out: set[str] = set()
    for path in root.glob(f"{kind}_*.json"):
        name = path.name
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        slot = name[len(prefix) : -5]
        # Restore colons that were sanitized? We keep T and : in safe_slot.
        if day_prefix and not slot.startswith(day_prefix):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            slot = str(data.get("slot") or slot)
        except Exception:
            pass
        if day_prefix and not slot.startswith(day_prefix):
            continue
        out.add(slot)
    return out


def mark_slot_finished(kind: str, slot: str, *, result: dict[str, Any] | None = None) -> None:
    path = _claim_path(kind, slot)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {"kind": kind, "slot": slot}
    data["finished_at"] = datetime.now(timezone.utc).isoformat()
    data["result_ok"] = bool((result or {}).get("ok", True))
    if result:
        data["result_summary"] = {
            k: result.get(k)
            for k in ("ok", "skipped", "kept_total", "calls_used", "error")
            if k in result
        }
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def try_acquire_run_lock(kind: str, *, stale_seconds: int = 7200) -> dict[str, Any]:
    """Exclusive overlap lock for an in-flight acquisition of ``kind``.

    Prevents two free (or SAM) pulls from overlapping. Stale locks older than
    ``stale_seconds`` may be stolen after a crash.
    """
    path = locks_root() / f"runlock_{kind}.json"
    now = time.time()
    payload = {
        "kind": kind,
        "acquired_at": datetime.now(timezone.utc).isoformat(),
        "acquired_epoch": now,
        "host": socket.gethostname(),
        "pid": os.getpid(),
    }
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2))
        return {"acquired": True, "path": str(path)}
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            epoch = float(existing.get("acquired_epoch") or 0)
            if epoch and (now - epoch) > stale_seconds:
                # Crash recovery: replace stale lock
                path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                return {"acquired": True, "path": str(path), "stale_replaced": True}
            return {"acquired": False, "existing": existing, "path": str(path)}
        except Exception as exc:
            return {"acquired": False, "error": f"{type(exc).__name__}:{exc}"[:160]}


def release_run_lock(kind: str) -> None:
    path = locks_root() / f"runlock_{kind}.json"
    try:
        path.unlink(missing_ok=True)  # type: ignore[call-arg]
    except TypeError:
        if path.exists():
            path.unlink()
    except Exception:
        pass
