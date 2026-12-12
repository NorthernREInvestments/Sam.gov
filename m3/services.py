"""Business operations helpers."""

from __future__ import annotations

import csv
import io
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.audit import record_audit
from m3.config import get_settings
from m3.models import CatalogProduct, CatalogUpload, Opportunity, Supplier, User
from m3.security import hash_password, verify_password


def normalize_supplier_key(name: str, website: str | None = None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    host = ""
    if website:
        host = re.sub(r"^https?://(www\.)?", "", website.lower()).split("/")[0]
    return f"{base}|{host}"[:500]


def find_user_by_email(db: Session, email: str) -> User | None:
    return db.query(User).filter(User.email == email.lower().strip()).one_or_none()


def create_user(
    db: Session,
    *,
    email: str,
    full_name: str,
    password: str,
    role: str,
    actor: User | None = None,
) -> User:
    user = User(
        email=email.lower().strip(),
        full_name=full_name.strip(),
        password_hash=hash_password(password),
        role=role,
        is_active=True,
        extra_permissions={},
    )
    db.add(user)
    db.flush()
    record_audit(
        db,
        action="user.create",
        entity_type="user",
        entity_id=str(user.id),
        actor_user_id=actor.id if actor else None,
        actor_label=actor.email if actor else "system:bootstrap",
        after={"email": user.email, "role": user.role},
        origin="manual" if actor else "automated",
    )
    db.commit()
    db.refresh(user)
    return user


def authenticate(db: Session, email: str, password: str) -> User | None:
    user = find_user_by_email(db, email)
    if not user or not user.is_active or (getattr(user, "team_status", None) or "active") != "active":
        return None
    if not verify_password(password, user.password_hash):
        return None
    user.last_login_at = datetime.utcnow()
    db.add(user)
    record_audit(
        db,
        action="user.login",
        entity_type="user",
        entity_id=str(user.id),
        actor_user_id=user.id,
        actor_label=user.email,
        origin="manual",
    )
    db.commit()
    return user


def save_opportunity(
    db: Session,
    item: dict[str, Any],
    user: User,
    *,
    data_origin: str = "operator",
) -> Opportunity:
    from m3.research.enrich import enrich_opportunity_fields
    from m3.web.titles import build_display_title

    enriched = enrich_opportunity_fields(item)
    key = str(enriched.get("external_key") or "")
    existing = db.query(Opportunity).filter_by(external_key=key).one_or_none() if key else None
    deadline = None
    if enriched.get("deadline_at"):
        # Prefer the shared parser (handles "12/17/2026 10:00:00 AM CT", etc.).
        try:
            from m3.research.opportunity_ui_ready import parse_deadline_value

            deadline = parse_deadline_value(enriched.get("deadline_at"))
        except Exception:
            deadline = None
        if deadline is None:
            try:
                raw = str(enriched["deadline_at"]).replace("Z", "+00:00")
                try:
                    deadline = datetime.fromisoformat(raw)
                except ValueError:
                    deadline = datetime.fromisoformat(raw[:19])
            except Exception:
                deadline = None
    titles = build_display_title(
        official_title=enriched.get("title"),
        buyer_name=enriched.get("buyer_name"),
        solicitation_number=enriched.get("solicitation_number"),
    )
    payload = {
        "title": enriched.get("title"),
        "display_title": titles["display_title"],
        "solicitation_number": enriched.get("solicitation_number"),
        "buyer_name": enriched.get("buyer_name"),
        "geo_state": enriched.get("geo_state"),
        "geo_location": enriched.get("geo_location"),
        "deadline_at": deadline,
        "procurement_type": enriched.get("procurement_type"),
        "product_category": enriched.get("product_category"),
        "set_aside": enriched.get("set_aside"),
        "set_aside_verified": bool(enriched.get("set_aside_verified")),
        "estimated_value_min": enriched.get("estimated_value_min"),
        "estimated_value_max": enriched.get("estimated_value_max"),
        "estimated_value_unknown": bool(enriched.get("estimated_value_unknown", True)),
        "value_estimate_method": enriched.get("value_estimate_method"),
        "value_evidence": enriched.get("value_evidence") or {},
        "official_url": enriched.get("official_url"),
        "documents_available": enriched.get("documents_available") or "unknown",
        "source_key": enriched.get("source_key"),
        "source_verified_at": datetime.utcnow(),
        "requirement_class": enriched.get("requirement_class"),
        "quantity": enriched.get("quantity"),
        "status": "saved",
        "data_origin": data_origin if data_origin in {"operator", "acceptance_harness", "ambiguous"} else "operator",
        "raw_evidence": {
            **(enriched.get("evidence") or {}),
            "classification_evidence": enriched.get("classification_evidence"),
            "value_evidence_class": enriched.get("value_evidence_class"),
            "value_evidence": enriched.get("value_evidence"),
            "deadline_timezone": enriched.get("deadline_timezone"),
            "geo_city": enriched.get("geo_city"),
            "field_status": enriched.get("field_status"),
            "unavailable_reasons": enriched.get("unavailable_reasons"),
            "official_title": enriched.get("title"),
            "display_title": titles["display_title"],
        },
    }
    if existing:
        before = {"title": existing.title, "status": existing.status}
        for k, v in payload.items():
            if k == "data_origin" and existing.data_origin == "operator":
                continue  # never downgrade operator provenance
            if k == "status":
                continue  # preserve lifecycle status on re-save
            if k == "raw_evidence":
                # Promote/re-save must never wipe research progress (doc/dual/
                # value/auto_pipeline). Merge listing evidence onto existing.
                prior = (
                    dict(existing.raw_evidence)
                    if isinstance(existing.raw_evidence, dict)
                    else {}
                )
                incoming = v if isinstance(v, dict) else {}
                merged = {**prior, **incoming}
                # Keep structured research blobs from prior when incoming omits them.
                for preserve_key in (
                    "auto_pipeline",
                    "doc_capture",
                    "package_retrieval",
                    "dual_pass",
                    "value_research",
                    "commercial_promise",
                    "historical_pricing",
                    "historical_research",
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "case",
                    "worth_reviewing_commercial",
                    "worth_reviewing_at",
                    "worth_reviewing_blockers",
                    "owner_pursuit_review",
                    "paid_nextbid_reuse",
                    "notice_id",
                    "sam_notice_id",
                    "research_checklist",
                    "advanced_research",
                    "workflow",
                    "disposition",
                    "source_refs",
                    "federal_pipeline",
                    "sam_attachment_fallback",
                ):
                    if preserve_key in prior and (
                        preserve_key not in incoming
                        or incoming.get(preserve_key) in (None, "", {}, [])
                    ):
                        merged[preserve_key] = prior[preserve_key]
                # Accumulate source provenance — never overwrite the list
                prior_refs = prior.get("source_refs") if isinstance(prior.get("source_refs"), list) else []
                inc_refs = incoming.get("source_refs") if isinstance(incoming.get("source_refs"), list) else []
                if prior_refs or inc_refs:
                    seen = set()
                    out_refs = []
                    for r in list(prior_refs) + list(inc_refs):
                        if not isinstance(r, dict):
                            continue
                        key = (str(r.get("source") or ""), str(r.get("id") or r.get("external_key") or ""))
                        if key in seen:
                            continue
                        seen.add(key)
                        out_refs.append(r)
                    if out_refs:
                        merged["source_refs"] = out_refs[:40]
                setattr(existing, k, merged)
                continue
            setattr(existing, k, v)
        db.add(existing)
        record_audit(
            db,
            action="opportunity.update",
            entity_type="opportunity",
            entity_id=str(existing.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"title": existing.title, "display_title": existing.display_title},
        )
        db.commit()
        return existing
    opp = Opportunity(external_key=key or str(uuid.uuid4()), saved_by=user.id, **payload)
    db.add(opp)
    db.flush()
    record_audit(
        db,
        action="opportunity.save",
        entity_type="opportunity",
        entity_id=str(opp.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"title": opp.title, "display_title": opp.display_title, "url": opp.official_url, "data_origin": opp.data_origin},
    )
    db.commit()
    db.refresh(opp)
    return opp


def save_supplier_from_discovery(db: Session, item: dict[str, Any], user: User) -> tuple[Supplier, bool]:
    # Do not invent Net-30 or application progress — leave statuses at Not Started / empty terms
    phone = item.get("phone") or item.get("general_phone")
    email = item.get("email") or item.get("general_email")
    address = item.get("business_address") or item.get("address")
    # Only store company contact when source provided it (never invent)
    origin = item.get("data_origin") or "operator"
    cats = list(item.get("product_categories") or item.get("categories") or [])
    evidence = list(item.get("source_urls") or item.get("evidence_urls") or [])
    reseller_url = item.get("reseller_application_url") or item.get("account_application_url")
    key = normalize_supplier_key(item.get("name") or item.get("company") or "", item.get("website"))
    existing = db.query(Supplier).filter_by(normalized_key=key).one_or_none()
    if existing:
        return existing, False
    sup = Supplier(
        name=item.get("name") or item.get("company") or "Unknown",
        website=item.get("website"),
        business_address=address,
        address_type=item.get("address_type"),
        general_phone=phone,
        general_email=email,
        normalized_key=key,
        supplier_type=item.get("supplier_type") or item.get("supplier_classification"),
        product_categories=cats,
        brands=list(item.get("brands") or []),
        geo_coverage=item.get("geo_coverage") or item.get("coverage"),
        reseller_application_url=reseller_url,
        credit_application_url=item.get("credit_application_url"),
        catalog_available=item.get("catalog_available") or ("yes" if item.get("catalog_url") else "unknown"),
        verification_status=item.get("verification_status") or "unverified",
        source_urls=evidence,
        next_action=item.get("next_action"),
        payment_terms=None,  # unknown until confirmed — never default Net-30
        created_by=user.id,
        assigned_to=user.id if user.role == "supplier_manager" else None,
        relationship_status="lead",
        data_origin=origin if origin in {"operator", "acceptance_harness", "ambiguous"} else "operator",
    )
    db.add(sup)
    db.flush()
    # Individual sales contacts stay empty until an operator adds them after communication.
    # Company-level phone/email already stored on Supplier when provided by the source.
    record_audit(
        db,
        action="supplier.create",
        entity_type="supplier",
        entity_id=str(sup.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"name": sup.name, "website": sup.website},
    )
    db.commit()
    db.refresh(sup)
    return sup, True


_CATALOG_EXT = (".csv", ".tsv", ".txt", ".xlsx", ".xls", ".xlsm", ".pdf")


def catalog_filename_allowed(filename: str) -> bool:
    name = (filename or "").lower().strip()
    return any(name.endswith(ext) for ext in _CATALOG_EXT)


def _normalize_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _header_fuzzy_match(header: str, needle: str) -> bool:
    """Header contains needle. Grainger's own part number is a SKU, not an MPN."""
    if not needle or needle not in header:
        return False
    if "grainger" in header and "grainger" not in needle:
        return False
    return True


def _map_catalog_row(lower: dict[str, str], *, row_index: int, raw: dict[str, Any]) -> dict[str, Any]:
    def pick(*names: str) -> str | None:
        for n in names:
            key = _normalize_header(n)
            if lower.get(key):
                return lower[key]
        # Fuzzy: header contains needle
        for needle in names:
            n = _normalize_header(needle)
            for hk, hv in lower.items():
                if not _header_fuzzy_match(hk, n) or not hv:
                    continue
                return hv
        return None

    price_raw = pick(
        "price",
        "published_price",
        "unit_price",
        "list_price",
        "your price",
        "reseller price",
        "net price",
        "web price",
        "contract price",
        "cost",
        "unit cost",
    )
    price = None
    uncertain = False
    if price_raw:
        m = re.search(r"([\d,.]+)", str(price_raw).replace("$", ""))
        if m:
            try:
                price = float(m.group(1).replace(",", ""))
            except ValueError:
                uncertain = True
        else:
            uncertain = True
    mpn = pick(
        "mpn",
        "manufacturer_part_number",
        "manufacturer part number",
        "mfr part number",
        "mfr part #",
        "mfg part",
        "part_number",
        "part number",
        "part #",
        "part no",
        "part no.",
        "model",
        "model number",
    )
    sku = pick(
        "sku",
        "supplier_sku",
        "grainger part number",
        "grainger #",
        "grainger item number",
        "grainger sku",
        "item",
        "item_number",
        "item number",
        "item #",
        "item no",
        "product number",
        "product #",
        "catalog number",
        "catalog #",
        "global industrial #",
        "gi item",
    )
    description = pick(
        "description",
        "product",
        "item_description",
        "product description",
        "title",
        "name",
        "product name",
    )
    return {
        "row_index": row_index,
        "manufacturer": pick("manufacturer", "mfr", "mfg", "vendor"),
        "brand": pick("brand"),
        "mpn": mpn,
        "supplier_sku": sku,
        "description": description,
        "unit_of_measure": pick("uom", "unit", "unit_of_measure", "unit of measure"),
        "package_qty": pick("package", "pkg_qty", "pack", "pkg"),
        "published_price": price,
        "price_basis": pick("price_basis", "per") or "each",
        "currency": pick("currency") or "USD",
        "availability": pick("availability", "stock", "qty available"),
        "extraction_uncertain": uncertain or not (mpn or sku or description),
        "raw": raw,
    }


def parse_catalog_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        if not row:
            continue
        lower = {_normalize_header(k): ("" if v is None else str(v).strip()) for k, v in row.items()}
        if not any(lower.values()):
            continue
        out.append(_map_catalog_row(lower, row_index=i, raw={str(k): v for k, v in row.items()}))
    return out


def parse_catalog_csv(content: bytes) -> list[dict[str, Any]]:
    # Strip UTF-8 BOM; try csv then tab-delimited.
    text = content.decode("utf-8-sig", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t|;")
    except Exception:
        dialect = csv.excel
        if sample.count("\t") > sample.count(","):
            dialect = csv.excel_tab
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    return parse_catalog_rows(list(reader))


def parse_catalog_excel(content: bytes) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    grid = list(ws.iter_rows(values_only=True))
    if not grid:
        return []
    # Prefer a header row that looks like catalog columns within the first 10 rows.
    header_idx = 0
    header_score = -1
    needles = ("sku", "mpn", "part", "item", "price", "description", "product")
    for i, row in enumerate(grid[:10]):
        cells = [_normalize_header(c) for c in (row or ()) if c is not None and str(c).strip()]
        if not cells:
            continue
        score = sum(1 for c in cells if any(n in c for n in needles))
        if score > header_score:
            header_score = score
            header_idx = i
    headers = [_normalize_header(c) for c in (grid[header_idx] or ())]
    mapped_rows: list[dict[str, Any]] = []
    for row in grid[header_idx + 1 :]:
        if not row:
            continue
        mapped = {
            headers[j]: row[j]
            for j in range(min(len(headers), len(row)))
            if headers[j]
        }
        mapped_rows.append(mapped)
    return parse_catalog_rows(mapped_rows)


# Files at or under this size are parsed in the request. Larger files are
# saved first and imported on a background thread so the browser is not left spinning.
CATALOG_SYNC_PARSE_BYTES = 8 * 1024 * 1024
# openpyxl on a multi-hundred-MB workbook can exhaust the web process.
CATALOG_EXCEL_PARSE_MAX_BYTES = 40 * 1024 * 1024
CATALOG_IMPORT_MAX_ROWS = 1_000_000
_CATALOG_IMPORT_LOCK = threading.Lock()
_CATALOG_IMPORTING: set[str] = set()


class CatalogTooLarge(Exception):
    def __init__(self, total: int):
        self.total = total
        super().__init__(f"catalog file is {total} bytes")


def catalog_max_bytes() -> int:
    """Ceiling for one price-list upload.

    Grainger-sized files report around 373,378 KB (~365 MB). 512 MB covers
    that file with room for the next export. Override with
    M3_CATALOG_UPLOAD_MAX_BYTES.
    """
    raw = os.getenv("M3_CATALOG_UPLOAD_MAX_BYTES", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return 512 * 1024 * 1024


def new_catalog_storage_path(filename: str) -> Path:
    root = get_settings().data_root() / "uploads" / "catalogs"
    root.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^a-zA-Z0-9._\-]+", "_", filename or "upload.bin")[:180]
    return root / f"{uuid.uuid4().hex}_{safe_name}"


def catalog_product_kwargs(mapped: dict[str, Any]) -> dict[str, Any]:
    """Fit a parsed row into CatalogProduct column limits."""

    def clip(value: Any, limit: int) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return text[:limit]

    raw = mapped.get("raw") or {}
    raw_out: dict[str, Any] = {}
    if isinstance(raw, dict):
        for i, (key, value) in enumerate(raw.items()):
            if i >= 40:
                break
            raw_out[str(key)[:80]] = None if value is None else str(value)[:500]
    return {
        "row_index": int(mapped["row_index"]),
        "manufacturer": clip(mapped.get("manufacturer"), 255),
        "brand": clip(mapped.get("brand"), 255),
        "mpn": clip(mapped.get("mpn"), 128),
        "supplier_sku": clip(mapped.get("supplier_sku"), 128),
        "description": clip(mapped.get("description"), 4000),
        "unit_of_measure": clip(mapped.get("unit_of_measure"), 64),
        "package_qty": clip(mapped.get("package_qty"), 64),
        "published_price": mapped.get("published_price"),
        "price_basis": clip(mapped.get("price_basis"), 64) or "each",
        "currency": clip(mapped.get("currency"), 8) or "USD",
        "availability": clip(mapped.get("availability"), 128),
        "extraction_uncertain": bool(mapped.get("extraction_uncertain")),
        "raw": raw_out,
    }


def _choose_header_index(grid_head: list[Any]) -> int:
    header_idx = 0
    header_score = -1
    needles = ("sku", "mpn", "part", "item", "price", "description", "product", "grainger")
    for i, row in enumerate(grid_head[:10]):
        cells = [_normalize_header(c) for c in (row or ()) if c is not None and str(c).strip()]
        if not cells:
            continue
        score = sum(1 for c in cells if any(n in c for n in needles))
        if score > header_score:
            header_score = score
            header_idx = i
    return header_idx


def _mapped_from_values(headers: list[str], row: Any, row_index: int) -> dict[str, Any] | None:
    if not row:
        return None
    mapped = {
        headers[j]: row[j]
        for j in range(min(len(headers), len(row)))
        if j < len(headers) and headers[j]
    }
    lower = {_normalize_header(k): ("" if v is None else str(v).strip()) for k, v in mapped.items()}
    if not any(lower.values()):
        return None
    raw = {str(k): v for k, v in mapped.items()}
    return _map_catalog_row(lower, row_index=row_index, raw=raw)


def _open_catalog_text(path: Path):
    raw = path.open("rb")
    head = raw.read(4096)
    raw.seek(0)
    if head.startswith((b"\xff\xfe", b"\xfe\xff")) or head.count(b"\x00") > 8:
        encoding = "utf-16"
    else:
        try:
            head.decode("utf-8")
            encoding = "utf-8-sig"
        except UnicodeDecodeError:
            encoding = "cp1252"
    return io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline="")


def iter_catalog_mapped_rows(path: Path, filename: str, content_type: str):
    """Yield parsed product rows from a file on disk. Does not load the file into memory."""
    name = (filename or path.name or "").lower()
    if name.endswith((".csv", ".tsv", ".txt")) or "csv" in (content_type or "").lower():
        yield from _iter_csv_mapped(path)
        return
    if name.endswith((".xlsx", ".xlsm")):
        yield from _iter_excel_mapped(path)


def _iter_csv_mapped(path: Path):
    text = _open_catalog_text(path)
    try:
        sample = text.read(4096)
        text.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t|;")
        except Exception:
            dialect = csv.excel
            if sample.count("\t") > sample.count(","):
                dialect = csv.excel_tab
        reader = csv.DictReader(text, dialect=dialect)
        for i, row in enumerate(reader):
            if not row:
                continue
            lower = {_normalize_header(k): ("" if v is None else str(v).strip()) for k, v in row.items()}
            if not any(lower.values()):
                continue
            yield _map_catalog_row(lower, row_index=i, raw={str(k): v for k, v in row.items()})
    finally:
        text.close()


def _iter_excel_mapped(path: Path):
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        if ws is None:
            return
        iterator = ws.iter_rows(values_only=True)
        head: list[Any] = []
        for i, row in enumerate(iterator):
            head.append(row)
            if i >= 9:
                break
        if not head:
            return
        header_idx = _choose_header_index(head)
        headers = [_normalize_header(c) for c in (head[header_idx] or ())]
        row_index = header_idx + 1
        pending = list(head[header_idx + 1 :])

        def _rows():
            yield from pending
            yield from iterator

        for row in _rows():
            mapped = _mapped_from_values(headers, row, row_index)
            row_index += 1
            if mapped:
                yield mapped
    finally:
        wb.close()


def catalog_import_mode(filename: str, nbytes: int) -> str:
    """'sync' parses before the response. 'background' imports after the file is saved. 'store' keeps the file only."""
    name = (filename or "").lower()
    if nbytes <= CATALOG_SYNC_PARSE_BYTES:
        return "sync"
    if name.endswith((".csv", ".tsv", ".txt")):
        return "background"
    if name.endswith((".xlsx", ".xlsm")) and nbytes <= CATALOG_EXCEL_PARSE_MAX_BYTES:
        return "background"
    return "store"


def stored_catalog_review_note(filename: str, nbytes: int) -> str:
    mb = max(1, nbytes // (1024 * 1024))
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return (
            f"PDF saved ({mb} MB). Structured product extraction is limited — "
            "convert to CSV for searchable part numbers."
        )
    if name.endswith((".xlsx", ".xls", ".xlsm")):
        return (
            f"Excel file saved ({mb} MB). Workbooks this large are kept but not parsed here. "
            "In Excel use Save As → CSV, then upload the CSV so part numbers and prices can be searched."
        )
    return f"File saved ({mb} MB) for review."


def register_stored_catalog(
    db: Session,
    *,
    supplier: Supplier,
    user: User,
    filename: str,
    stored_path: Path,
    content_type: str,
    nbytes: int,
    status: str,
    notes: str,
) -> CatalogUpload:
    from datetime import datetime, timezone

    upload = CatalogUpload(
        supplier_id=supplier.id,
        uploaded_by=user.id,
        original_filename=filename,
        stored_path=str(stored_path),
        content_type=content_type or "application/octet-stream",
        status=status,
        notes=notes,
        product_count=0,
    )
    supplier.catalog_available = "yes"
    supplier.updated_at = datetime.now(timezone.utc)
    db.add(upload)
    db.add(supplier)
    db.flush()
    record_audit(
        db,
        action="catalog.upload",
        entity_type="catalog_upload",
        entity_id=str(upload.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"filename": filename, "status": status, "bytes": nbytes},
    )
    db.commit()
    db.refresh(upload)
    return upload


def _commit_catalog_batch(
    db: Session,
    upload: CatalogUpload,
    batch: list[CatalogProduct],
    count: int,
    uncertain: int,
) -> None:
    if batch:
        db.add_all(batch)
    upload.product_count = count
    upload.uncertain_count = uncertain
    upload.notes = f"Importing… {count:,} products saved. Refresh this page to see progress."
    db.add(upload)
    db.commit()


def import_stored_catalog(db: Session, upload_id: uuid.UUID) -> None:
    """Stream a saved price list into catalog products. Safe to run off the request."""
    upload = db.get(CatalogUpload, upload_id)
    if upload is None or upload.status not in {"processing", "uploaded"}:
        return
    path = Path(upload.stored_path or "")
    if not path.is_file():
        upload.status = "needs_review"
        upload.notes = "Import failed — the saved file is missing on disk."
        db.add(upload)
        db.commit()
        return
    db.query(CatalogProduct).filter(CatalogProduct.catalog_upload_id == upload.id).delete(
        synchronize_session=False
    )
    upload.product_count = 0
    upload.uncertain_count = 0
    upload.notes = "Importing products…"
    db.add(upload)
    db.commit()

    count = 0
    uncertain = 0
    saved = 0
    truncated = False
    batch: list[CatalogProduct] = []
    try:
        for mapped in iter_catalog_mapped_rows(path, upload.original_filename, upload.content_type or ""):
            if count >= CATALOG_IMPORT_MAX_ROWS:
                truncated = True
                break
            fields = catalog_product_kwargs(mapped)
            if fields.get("extraction_uncertain"):
                uncertain += 1
            batch.append(
                CatalogProduct(
                    catalog_upload_id=upload.id,
                    supplier_id=upload.supplier_id,
                    **fields,
                )
            )
            count += 1
            if len(batch) >= 500:
                _commit_catalog_batch(db, upload, batch, count, uncertain)
                saved = count
                batch = []
        if batch:
            _commit_catalog_batch(db, upload, batch, count, uncertain)
            saved = count
        if count == 0:
            upload.status = "needs_review"
            upload.notes = (
                "File stored but no product rows were detected. Check that the first row has "
                "headers like SKU / MPN / Part Number / Price / Description."
            )
        else:
            upload.status = "imported"
            note = f"Imported {count:,} products."
            if truncated:
                note += (
                    f" Stopped after {CATALOG_IMPORT_MAX_ROWS:,} rows; the full file is still saved."
                )
            upload.notes = note
        upload.product_count = count
        upload.uncertain_count = uncertain
        db.add(upload)
        record_audit(
            db,
            action="catalog.import",
            entity_type="catalog_upload",
            entity_id=str(upload.id),
            actor_user_id=upload.uploaded_by,
            actor_label="",
            after={"products": count, "uncertain": uncertain, "truncated": truncated},
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        failed = db.get(CatalogUpload, upload_id)
        if failed is None:
            return
        failed.status = "needs_review"
        failed.product_count = saved
        failed.notes = (
            f"Import stopped ({type(exc).__name__}). "
            f"{saved:,} products were saved. The file is still on disk."
        )[:2000]
        db.add(failed)
        db.commit()


def schedule_catalog_import(upload_id: uuid.UUID) -> None:
    key = str(upload_id)
    with _CATALOG_IMPORT_LOCK:
        if key in _CATALOG_IMPORTING:
            return
        _CATALOG_IMPORTING.add(key)

    def _run() -> None:
        from m3.db import SessionLocal

        db = SessionLocal()
        try:
            import_stored_catalog(db, upload_id)
        except Exception:
            db.rollback()
            try:
                failed = db.get(CatalogUpload, upload_id)
                if failed is not None and failed.status == "processing":
                    failed.status = "needs_review"
                    failed.notes = (failed.notes or "") + " Import stopped unexpectedly. The file is still saved."
                    db.add(failed)
                    db.commit()
            except Exception:
                db.rollback()
        finally:
            db.close()
            with _CATALOG_IMPORT_LOCK:
                _CATALOG_IMPORTING.discard(key)

    threading.Thread(target=_run, name=f"catalog-import-{key[:8]}", daemon=True).start()


def ingest_catalog(
    db: Session,
    *,
    supplier: Supplier,
    user: User,
    filename: str,
    content: bytes,
    content_type: str,
    prestored_path: Path | None = None,
) -> CatalogUpload:
    """Persist the upload row first so Sam always sees it, then parse products."""
    safe_name = re.sub(r"[^a-zA-Z0-9._\-]+", "_", filename)[:180]
    storage_note = ""
    if prestored_path is not None:
        stored_path = str(prestored_path)
    else:
        stored = new_catalog_storage_path(filename)
        try:
            stored.write_bytes(content)
            stored_path = str(stored)
        except Exception as e:
            stored_path = f"unwritable:{safe_name}"
            storage_note = f"File bytes could not be written to disk ({type(e).__name__}); metadata kept."

    upload = CatalogUpload(
        supplier_id=supplier.id,
        uploaded_by=user.id,
        original_filename=filename,
        stored_path=stored_path,
        content_type=content_type or "application/octet-stream",
        status="processing",
        notes=storage_note,
    )
    db.add(upload)
    # Mark supplier catalog as present immediately so lists/hub show availability.
    supplier.catalog_available = "yes"
    from datetime import datetime, timezone

    supplier.updated_at = datetime.now(timezone.utc)
    db.add(supplier)
    db.flush()

    name_l = (filename or "").lower()
    products: list[dict] = []
    parse_error = ""
    try:
        if name_l.endswith((".csv", ".tsv", ".txt")) or "csv" in (content_type or ""):
            products = parse_catalog_csv(content)
        elif name_l.endswith((".xlsx", ".xls", ".xlsm")):
            products = parse_catalog_excel(content)
        elif name_l.endswith(".pdf"):
            upload.status = "needs_review"
            upload.notes = (upload.notes + " " if upload.notes else "") + (
                "PDF stored; structured product extraction is limited — convert to CSV/Excel for searchable MPNs."
            )
            db.add(upload)
            record_audit(
                db,
                action="catalog.upload",
                entity_type="catalog_upload",
                entity_id=str(upload.id),
                actor_user_id=user.id,
                actor_label=user.email,
                after={"filename": filename, "status": upload.status, "bytes": len(content)},
            )
            db.commit()
            db.refresh(upload)
            return upload
        else:
            upload.status = "needs_review"
            upload.notes = (upload.notes + " " if upload.notes else "") + (
                "Unsupported file type stored for review."
            )
            db.add(upload)
            db.commit()
            db.refresh(upload)
            return upload
    except Exception as e:
        parse_error = f"{type(e).__name__}: {e}"
        products = []

    if parse_error:
        upload.status = "needs_review"
        upload.notes = (upload.notes + " " if upload.notes else "") + (
            f"Parse failed — file kept for review ({parse_error[:240]})"
        )
        upload.product_count = 0
        db.add(upload)
        record_audit(
            db,
            action="catalog.upload",
            entity_type="catalog_upload",
            entity_id=str(upload.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"filename": filename, "status": upload.status, "error": parse_error[:240]},
        )
        db.commit()
        db.refresh(upload)
        return upload

    if not products:
        upload.status = "needs_review"
        upload.notes = (upload.notes + " " if upload.notes else "") + (
            "File stored but no product rows were detected. Check that the first sheet has "
            "headers like SKU / MPN / Part Number / Price / Description."
        )
        upload.product_count = 0
        db.add(upload)
        record_audit(
            db,
            action="catalog.upload",
            entity_type="catalog_upload",
            entity_id=str(upload.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"filename": filename, "status": upload.status, "products": 0},
        )
        db.commit()
        db.refresh(upload)
        return upload

    uncertain = 0
    # Cap extreme catalogs so one upload cannot blow the request timeout.
    max_rows = 50000
    truncated = False
    if len(products) > max_rows:
        products = products[:max_rows]
        truncated = True
    for p in products:
        fields = catalog_product_kwargs(p)
        if fields.get("extraction_uncertain"):
            uncertain += 1
        db.add(
            CatalogProduct(
                catalog_upload_id=upload.id,
                supplier_id=supplier.id,
                **fields,
            )
        )
    upload.product_count = len(products)
    upload.uncertain_count = uncertain
    upload.status = "imported"
    if truncated:
        upload.notes = (upload.notes + " " if upload.notes else "") + (
            f"Imported first {max_rows} rows (file was larger)."
        )
    db.add(upload)
    record_audit(
        db,
        action="catalog.import",
        entity_type="catalog_upload",
        entity_id=str(upload.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"products": len(products), "uncertain": uncertain, "truncated": truncated},
    )
    db.commit()
    db.refresh(upload)
    return upload


def _normalize_mpn_key(mpn: str) -> str:
    """Case/punctuation-insensitive key for catalog matching; evidence keeps original."""
    import re

    return re.sub(r"[^a-z0-9]", "", (mpn or "").strip().lower())


def exact_mpn_matches(db: Session, mpn: str) -> list[CatalogProduct]:
    q = (mpn or "").strip()
    if not q:
        return []
    # Prefer exact case-insensitive match first.
    hits = db.query(CatalogProduct).filter(CatalogProduct.mpn.ilike(q)).limit(50).all()
    if hits:
        return hits
    # Fall back to punctuation-normalized equality (EEHD-754 vs EEHD754).
    key = _normalize_mpn_key(q)
    if len(key) < 3:
        return []
    # Bounded scan of likely candidates sharing an alphanumeric prefix.
    prefix = key[:4]
    candidates = (
        db.query(CatalogProduct)
        .filter(CatalogProduct.mpn.isnot(None))
        .filter(CatalogProduct.mpn != "")
        .filter(CatalogProduct.mpn.ilike(f"%{prefix}%"))
        .limit(200)
        .all()
    )
    return [p for p in candidates if _normalize_mpn_key(p.mpn or "") == key][:50]
