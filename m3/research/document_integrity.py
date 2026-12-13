"""Durable solicitation document integrity — bytes on volume, not status flags.

Missing documents must prevent research completion. Phantom packages
(downloaded_count > 0 without resolvable files) must not pass.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _path_has_bytes(path: Any) -> bool:
    if not path:
        return False
    try:
        p = Path(str(path).replace("\\", "/"))
        if p.is_file() and p.stat().st_size > 0:
            return True
    except Exception:
        return False
    return False


def resolve_package_doc_path(storage_path: Any) -> Path | None:
    try:
        from m3.research.package import _resolve_doc_storage_path

        resolved = _resolve_doc_storage_path(storage_path)
        if resolved is not None and resolved.is_file() and resolved.stat().st_size > 0:
            return resolved
    except Exception:
        pass
    if _path_has_bytes(storage_path):
        return Path(str(storage_path).replace("\\", "/"))
    return None


def package_has_durable_bytes(pkg: Any) -> dict[str, Any]:
    """Check SolicitationPackage / related PackageDocument rows for real files."""
    if pkg is None:
        return {"ok": False, "durable_files": 0, "reason": "no_package"}
    try:
        from m3.models import PackageDocument
        from sqlalchemy.orm import object_session

        session = object_session(pkg)
        if session is None:
            return {
                "ok": bool(int(getattr(pkg, "downloaded_count", 0) or 0) > 0),
                "durable_files": 0,
                "reason": "no_session_cannot_verify_blobs",
                "unverified": True,
            }
        docs = (
            session.query(PackageDocument)
            .filter(PackageDocument.package_id == pkg.id)
            .limit(80)
            .all()
        )
        durable = 0
        for d in docs:
            if resolve_package_doc_path(getattr(d, "storage_path", None)) is not None:
                durable += 1
            elif int(getattr(d, "file_size", 0) or 0) > 0 and _path_has_bytes(
                getattr(d, "storage_path", None)
            ):
                durable += 1
        return {
            "ok": durable > 0,
            "durable_files": durable,
            "listed_docs": len(docs),
            "downloaded_count": int(getattr(pkg, "downloaded_count", 0) or 0),
            "phantom": bool(int(getattr(pkg, "downloaded_count", 0) or 0) > 0 and durable <= 0),
        }
    except Exception as exc:
        return {
            "ok": False,
            "durable_files": 0,
            "reason": f"{type(exc).__name__}:{exc}"[:160],
        }


def opportunity_has_durable_document_bytes(opp: Any) -> dict[str, Any]:
    """True only when at least one solicitation attachment resolves to non-empty bytes."""
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    durable = 0
    checked: list[str] = []

    case = raw.get("case") if isinstance(raw.get("case"), dict) else {}
    for row in case.get("package_docs") or []:
        if not isinstance(row, dict):
            continue
        for key in ("storage_path", "path", "blob", "local_path"):
            p = resolve_package_doc_path(row.get(key))
            if p is not None:
                durable += 1
                checked.append(str(p)[:160])
                break

    # Content-hash blobs referenced on package_retrieval / doc_capture
    for blob in (
        raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    ).get("documents") or []:
        if not isinstance(blob, dict):
            continue
        for key in ("path", "blob", "storage_path", "sha256"):
            val = blob.get(key)
            if key == "sha256" and val:
                try:
                    from m3.research.package import blob_path_for_hash

                    p = blob_path_for_hash(str(val))
                    if p is not None and p.is_file() and p.stat().st_size > 0:
                        durable += 1
                        checked.append(str(p)[:160])
                        break
                except Exception:
                    pass
            else:
                p = resolve_package_doc_path(val)
                if p is not None:
                    durable += 1
                    checked.append(str(p)[:160])
                    break

    # SAM keep docs via hex notice id
    notice = str(
        raw.get("sam_hex_notice_id")
        or raw.get("hex_notice_id")
        or raw.get("notice_id")
        or raw.get("sam_notice_id")
        or ""
    ).strip()
    if notice and len(notice) >= 32:
        try:
            from m3.config import get_settings

            folder = get_settings().data_root() / "sam_keep" / "documents" / "".join(
                c for c in notice if c.isalnum() or c in {"-", "_"}
            )[:80]
            if folder.is_dir():
                for f in folder.iterdir():
                    if (
                        f.is_file()
                        and f.stat().st_size > 0
                        and not f.name.startswith("resources_")
                        and not f.name.startswith("fail_")
                        and not f.name.endswith(".json")
                    ):
                        durable += 1
                        checked.append(str(f)[:160])
                        if durable >= 3:
                            break
        except Exception:
            pass

    # Free-source keep by solicitation number (paid/saved SAM PDFs often land here).
    if durable <= 0:
        try:
            from m3.config import get_settings

            sn = str(
                getattr(opp, "solicitation_number", None)
                or raw.get("solicitation_number")
                or ""
            ).strip()
            if sn:
                free_dir = (
                    get_settings().data_root()
                    / "free_source_keep"
                    / "by_source"
                    / "sam_gov"
                    / sn
                )
                if free_dir.is_dir():
                    for f in free_dir.iterdir():
                        if f.is_file() and f.stat().st_size > 0 and f.suffix.lower() in {
                            ".pdf",
                            ".html",
                            ".htm",
                            ".docx",
                            ".zip",
                        }:
                            durable += 1
                            checked.append(str(f)[:160])
                            if durable >= 3:
                                break
        except Exception:
            pass

    # Filename / hash-prefix fallback: doc_capture names like 11805a7523d1_Solicitation….pdf
    # map to package_blobs or sam_keep files even when storage_path was never written back.
    if durable <= 0:
        try:
            from m3.config import get_settings

            root = get_settings().data_root()
            names: list[str] = []
            for blob in (
                raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            ).get("documents") or []:
                if isinstance(blob, dict) and blob.get("name"):
                    names.append(str(blob.get("name")))
            for row in case.get("package_docs") or []:
                if isinstance(row, dict) and row.get("name"):
                    names.append(str(row.get("name")))
            for name in names[:12]:
                prefix = name.split("_", 1)[0].strip()
                if len(prefix) >= 8 and all(c in "0123456789abcdef" for c in prefix.lower()):
                    # package_blobs/ab/cd/<fullhash>.pdf layout uses first 2+2 of hash
                    blob_dir = root / "package_blobs" / prefix[:2] / prefix[2:4]
                    if blob_dir.is_dir():
                        for f in blob_dir.iterdir():
                            if (
                                f.is_file()
                                and f.stat().st_size > 0
                                and f.name.lower().startswith(prefix.lower())
                            ):
                                durable += 1
                                checked.append(str(f)[:160])
                                break
                if durable >= 3:
                    break
        except Exception:
            pass

    pkg_meta = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    sam_docs = raw.get("sam_documents") if isinstance(raw.get("sam_documents"), dict) else {}
    claimed = int(pkg_meta.get("downloaded_count") or sam_docs.get("saved") or 0)
    return {
        "ok": durable > 0,
        "durable_files": durable,
        "claimed_downloaded_count": claimed,
        "phantom_claimed": bool(claimed > 0 and durable <= 0),
        "sample_paths": checked[:5],
        "at": _utc(),
        # Text excerpts / dual_pass alone do NOT count as documents.
        "text_excerpt_not_sufficient": True,
    }
