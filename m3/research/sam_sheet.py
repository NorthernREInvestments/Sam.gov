"""SAM.gov spreadsheet import — bulk discovery without search-API spend.

The owner downloads the full active-notices file from SAM.gov (Excel/CSV)
and uploads it here. Discovery then costs **zero** SAM search calls: the
file is parsed locally, screened by the existing deterministic Stage-2
rules, and only the ranked shortlist enters the shared free-source steps
(``continue_free_source_steps_after_list``, metadata-only mode — no OpenAI,
no PDF credits). All later investigation (descriptions, documents,
valuation) happens in the normal funnel, keyed by Notice ID.

Calibrated 2026-12-03 against the owner's real file (``12-03-26.csv``,
74,808 rows × 47 columns, ~235 MB): headers ``NoticeId`` (32-hex),
``Sol#``, ``Department/Ind.Agency``, ``PostedDate``, ``ResponseDeadLine``
(ISO w/ timezone), ``NaicsCode``, ``SetASide``, ``BaseType``, ``Active``
(all rows Yes in the active export), ``Description`` (present on ~85% of
rows — free body text, no description API call needed), ``Link``.

Column mapping is deterministic, never ML: a header alias dictionary,
content-based detection as backup, and a human-confirmed saved profile.
The preview screen is where the mapping is taught — once, against the
real file — and corrected mappings are remembered for daily re-uploads.

Large files are streamed in two passes (skeleton rank pass, then a
description-attach pass for the shortlist only) so a 235 MB CSV never
materializes in memory.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from m3.models import Opportunity

from m3.config import get_settings

SOURCE_KEY = "sam_gov"

TARGET_FIELDS: list[tuple[str, str, bool]] = [
    # (field, label, required_for_investigation)
    ("notice_id", "Notice ID", True),
    ("solicitation_number", "Solicitation number", False),
    ("title", "Title", True),
    ("buyer_name", "Department / agency", False),
    ("posted_date", "Posted date", False),
    ("deadline", "Response deadline", True),
    ("naics", "NAICS code", False),
    ("set_aside", "Set-aside", False),
    ("set_aside_code", "Set-aside code", False),
    ("notice_type", "Opportunity type", False),
    ("classification_code", "Classification (PSC/FSC)", False),
    ("place", "Place of performance (city)", False),
    ("geo_state", "Place of performance (state)", False),
    ("pop_street", "Place of performance (street address)", False),
    ("pop_zip", "Place of performance (ZIP)", False),
    ("contact_name", "Buyer contact (name)", False),
    ("contact_email", "Buyer contact (email)", False),
    ("contact_phone", "Buyer contact (phone)", False),
    ("award_number", "Award number", False),
    ("award_date", "Award date", False),
    ("award_amount", "Award amount ($)", False),
    ("awardee", "Awardee (winner)", False),
    ("description_text", "Description", False),
    ("detail_link", "SAM.gov link", False),
    ("notice_link", "Direct notice link (Link column)", False),
    ("active_flag", "Active", False),
]

FIELD_KEYS = [f for f, _, _ in TARGET_FIELDS]


def _norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").strip().lower()).strip()


HEADER_ALIASES: dict[str, str] = {}


def _alias(field: str, *headers: str) -> None:
    for h in headers:
        HEADER_ALIASES[_norm_header(h)] = field
        HEADER_ALIASES[_norm_header(h).replace(" ", "")] = field


_alias("notice_id", "notice id", "noticeid", "notice id number", "opportunity id")
_alias("solicitation_number", "solicitation number", "solicitation no", "sol number", "sol no", "solicitation", "solnum", "sol")
_alias("title", "title", "opportunity title", "notice title", "description title")
_alias(
    "buyer_name",
    "department ind agency",
    "department agency",
    "department",
    "agency",
    "full parent path name",
    "sub tier",
    "sub tier name",
    "office",
    "organization",
    "contracting office",
)
_alias("posted_date", "posted date", "posteddate", "posted", "publish date", "date posted", "created date", "last published date", "last updated date")
_alias("deadline", "current response date", "response date", "response deadline", "responsedeadline", "deadline", "offers due date", "due date", "close date", "closing date", "inactive date")
_alias("naics", "naics code", "naicscode", "naics code s", "naics", "naics codes")
_alias("set_aside", "set aside", "set aside type", "type of set aside", "type of set aside description", "setaside", "current set aside")
_alias("set_aside_code", "set aside code", "setasidecode", "set aside type code")
_alias("notice_type", "contract opportunity type", "opportunity type", "notice type", "type", "base type", "basetype")
_alias("classification_code", "classification code", "classificationcode", "psc code", "fsc code", "psc", "classification")
_alias("place", "place of performance", "place of performance city", "pop city", "popcity", "place of performance - city")
_alias("geo_state", "place of performance state", "pop state", "popstate", "place of performance - state")
_alias("pop_street", "pop street address", "popstreetaddress", "place of performance street", "place of performance street address", "street address")
_alias("pop_zip", "pop zip", "popzip", "place of performance zip", "place of performance zipcode", "place of performance - zip")
_alias("contact_name", "primary contact fullname", "primarycontactfullname", "contact name", "primary contact name", "poc name")
_alias("contact_email", "primary contact email", "primarycontactemail", "contact email", "poc email")
_alias("contact_phone", "primary contact phone", "primarycontactphone", "contact phone")
_alias("award_number", "award number", "awardnumber", "award no")
_alias("award_date", "award date", "awarddate")
_alias("award_amount", "award", "award amount", "award value", "awardamount")
_alias("awardee", "awardee", "awardee name", "winner", "legal business name")
_alias("description_text", "description")
_alias("detail_link", "additional info link", "additionalinfolink", "ui link", "uilink")
_alias("notice_link", "link")
_alias("active_flag", "active", "status")
_alias("attachment_count", "package attachment count public", "package attachment count (public)", "attachment count")

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_NAICS_RE = re.compile(r"^\d{6}$")
_DESCRIPTION_CAP = 12_000


def sheet_store_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet"
    (p / "inbox").mkdir(parents=True, exist_ok=True)
    return p


def sheet_max_bytes() -> int:
    try:
        return int(os.getenv("M3_SAM_SHEET_MAX_BYTES", "") or 350 * 1024 * 1024)
    except ValueError:
        return 350 * 1024 * 1024


def save_upload(content: bytes, filename: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(filename or "upload.xlsx").name)[:80]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = sheet_store_dir() / "inbox" / f"{stamp}_{safe}"
    path.write_bytes(content)
    return path


def save_upload_stream(fileobj, filename: str) -> Path:
    """Stream a large upload to disk in chunks (never whole-file in RAM)."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(filename or "upload.csv").name)[:80]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = sheet_store_dir() / "inbox" / f"{stamp}_{safe}"
    total = 0
    with path.open("wb") as out:
        while True:
            chunk = fileobj.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > sheet_max_bytes():
                out.close()
                path.unlink(missing_ok=True)
                raise ValueError("sheet_too_large")
            out.write(chunk)
    return path


def mapping_profile_path() -> Path:
    return sheet_store_dir() / "mapping_profile.json"


def load_mapping_profile() -> dict[str, str]:
    p = mapping_profile_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in (data.get("mapping") or {}).items() if v in FIELD_KEYS}
    except Exception:
        return {}


def save_mapping_profile(mapping: dict[str, str]) -> None:
    mapping_profile_path().write_text(
        json.dumps({"saved_at": datetime.now(timezone.utc).isoformat(), "mapping": mapping}, indent=2),
        encoding="utf-8",
    )


def last_import_path() -> Path:
    return sheet_store_dir() / "last_import.json"


def solicitation_fingerprint_path() -> Path:
    return sheet_store_dir() / "solicitation_fingerprints.json"


def load_last_import() -> dict[str, Any] | None:
    p = last_import_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def file_sha256(path: Path) -> str:
    """Content hash for identical-file short-circuit on daily re-uploads."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def solicitation_change_fingerprint(item: dict[str, Any]) -> str:
    """Stable hash of fields that mean the solicitation itself changed."""
    parts = [
        str(item.get("notice_id") or ""),
        str(item.get("solicitation_number") or ""),
        str(item.get("title") or ""),
        str(item.get("posted_at") or ""),
        str(item.get("deadline_at") or ""),
        str(item.get("naics") or item.get("naics_code") or ""),
        str(item.get("set_aside") or ""),
        str(item.get("notice_type") or item.get("base_type") or ""),
        str(item.get("department") or item.get("agency") or ""),
        str(item.get("official_url") or item.get("detail_url") or ""),
        str(item.get("award_number") or ""),
        str(item.get("award_date") or ""),
        str(item.get("award_amount") or ""),
        # Description can be large; hash a bounded prefix so amendments register.
        str(item.get("description_text") or item.get("body_text") or "")[:4000],
    ]
    blob = "\n".join(parts)
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()


def load_solicitation_fingerprints() -> dict[str, str]:
    path = solicitation_fingerprint_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    fps = data.get("fingerprints") if isinstance(data, dict) else None
    if not isinstance(fps, dict):
        return {}
    return {str(k): str(v) for k, v in fps.items() if k and v}


def save_solicitation_fingerprints(fingerprints: dict[str, str], *, file_sha: str | None = None) -> None:
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "file_sha256": file_sha,
        "count": len(fingerprints),
        "fingerprints": fingerprints,
    }
    solicitation_fingerprint_path().write_text(
        json.dumps(payload, indent=2, default=str),
        encoding="utf-8",
    )


def filter_changed_solicitations(
    items: list[dict[str, Any]],
    prior: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str], int, int]:
    """Keep only new or changed solicitations; return (delta, merged_fps, new_n, changed_n)."""
    merged = dict(prior)
    delta: list[dict[str, Any]] = []
    new_n = changed_n = 0
    for it in items:
        nid = str(it.get("notice_id") or it.get("external_key") or "")
        if not nid:
            continue
        fp = solicitation_change_fingerprint(it)
        prev = prior.get(nid)
        if prev is None:
            new_n += 1
            delta.append(it)
        elif prev != fp:
            changed_n += 1
            delta.append(it)
        merged[nid] = fp
    return delta, merged, new_n, changed_n


# ---------------------------------------------------------------- parsing

def _is_csv(filename: str) -> bool:
    return (filename or "").lower().endswith((".csv", ".txt"))


def parse_sheet_bytes(content: bytes, filename: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Return (headers, rows) for small .csv/.xlsx files (tests/preview fallback)."""
    if _is_csv(filename):
        text = content.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        all_rows = [r for r in reader if any(str(c).strip() for c in r)]
        if not all_rows:
            raise ValueError("empty_sheet")
        headers = [str(c).strip() for c in all_rows[0]]
        rows = [
            {headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers))}
            for r in all_rows[1:]
        ]
        return headers, rows
    if (filename or "").lower().endswith(".xls"):
        raise ValueError("legacy_xls_not_supported_save_as_xlsx_or_csv")
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        raise ValueError("empty_sheet")
    headers = [str(c).strip() if c is not None else "" for c in header_row]
    rows: list[dict[str, Any]] = []
    for raw in rows_iter:
        if raw is None or not any(c is not None and str(c).strip() for c in raw):
            continue
        rows.append({headers[i]: (raw[i] if i < len(raw) else None) for i in range(len(headers))})
    return headers, rows


def iter_file_rows(path: Path) -> Iterator[dict[str, Any]]:
    """Stream rows from a saved upload (CSV or XLSX) without full load."""
    if _is_csv(path.name):
        with path.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
            yield from csv.DictReader(fh)
        return
    if path.name.lower().endswith(".xls"):
        raise ValueError("legacy_xls_not_supported_save_as_xlsx_or_csv")
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        return
    headers = [str(c).strip() if c is not None else "" for c in header_row]
    for raw in rows_iter:
        if raw is None or not any(c is not None and str(c).strip() for c in raw):
            continue
        yield {headers[i]: (raw[i] if i < len(raw) else None) for i in range(len(headers))}


def preview_from_saved(path: Path, sample_count: int = 25) -> dict[str, Any]:
    headers: list[str] | None = None
    samples: list[dict[str, Any]] = []
    row_count = 0
    for row in iter_file_rows(path):
        if headers is None:
            headers = list(row.keys())
        row_count += 1
        if len(samples) < sample_count:
            samples.append(row)
    if headers is None:
        raise ValueError("empty_sheet")
    return {"headers": headers, "samples": samples, "row_count": row_count}


# ---------------------------------------------------------------- mapping

def _parse_date(value: Any) -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%m/%d/%Y %I:%M %p", "%Y-%m-%d", "%m-%d-%Y", "%b %d, %Y", "%B %d, %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:26], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    # SAM exports append times/zones ("Jan 05, 2027 04:30 PM EST") — extract date.
    for pattern, fmt in (
        (r"\d{1,2}/\d{1,2}/\d{4}", "%m/%d/%Y"),
        (r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"),
        (r"[A-Z][a-z]{2,8} \d{1,2}, \d{4}", "%b %d, %Y"),
    ):
        m = re.search(pattern, text)
        if m:
            for f2 in (fmt, "%B %d, %Y"):
                try:
                    return datetime.strptime(m.group(0), f2).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
    return None


def detect_mapping(headers: list[str], sample_rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map each header -> {field, confidence, via}. Deterministic only."""
    profile = load_mapping_profile()
    samples: dict[str, list[str]] = {
        h: [str(r.get(h) or "").strip() for r in sample_rows[:25] if str(r.get(h) or "").strip()][:8]
        for h in headers
    }
    taken: set[str] = set()
    result: dict[str, dict[str, Any]] = {}
    # Pass 1: saved profile, then header aliases.
    for h in headers:
        field = None
        via = None
        if profile.get(h) in FIELD_KEYS:
            field, via = profile[h], "saved_profile"
        else:
            norm = _norm_header(h)
            field = HEADER_ALIASES.get(norm) or HEADER_ALIASES.get(norm.replace(" ", ""))
            via = "header_name" if field else None
        if field and field not in taken:
            result[h] = {"field": field, "confidence": "high", "via": via, "samples": samples[h]}
            taken.add(field)
    # Pass 2: content-based detection for unmapped columns.
    for h in headers:
        if h in result:
            continue
        vals = samples[h]
        field = None
        if vals:
            uuidish = sum(1 for v in vals if _UUID_RE.match(v) or _HEX32_RE.match(v))
            naicsish = sum(1 for v in vals if _NAICS_RE.match(v.split(" ")[0]))
            dateish = sum(1 for v in vals if _parse_date(v) is not None)
            need = max(1, len(vals) // 2)
            if "notice_id" not in taken and uuidish >= need:
                field = "notice_id"
            elif "naics" not in taken and naicsish >= need:
                field = "naics"
            elif "deadline" not in taken and dateish >= need:
                field = "deadline"
            elif "posted_date" not in taken and dateish >= need:
                field = "posted_date"
        if field:
            result[h] = {"field": field, "confidence": "low", "via": "content_guess", "samples": vals}
            taken.add(field)
        else:
            result[h] = {"field": "", "confidence": "none", "via": "unmapped", "samples": vals}
    return result


def mapping_warnings(mapping: dict[str, dict[str, Any]]) -> list[str]:
    fields = {v.get("field") for v in mapping.values() if v.get("field")}
    warnings = []
    if "notice_id" not in fields:
        warnings.append(
            "No column is mapped to Notice ID. Investigation calls (description, documents) "
            "key off the Notice ID — rows without one can only be recorded, not researched."
        )
    if "title" not in fields:
        warnings.append("No column is mapped to Title — every notice needs a title to be screened.")
    if "deadline" not in fields:
        warnings.append("No column is mapped to Response deadline — undated notices cannot be promoted as active.")
    low = [h for h, v in mapping.items() if v.get("confidence") == "low"]
    if low:
        warnings.append(f"Low-confidence guesses need your confirmation: {', '.join(low)}")
    return warnings


# ---------------------------------------------------------------- items

def _cell(row: dict[str, Any], inv: dict[str, str], field: str) -> str:
    header = inv.get(field)
    if not header:
        return ""
    v = row.get(header)
    return "" if v is None else str(v).strip()


def _normalize_sheet_ids(notice_raw: str, sol_raw: str) -> tuple[str, str, str | None]:
    """Handle both 32-hex SAM notice IDs and Contract_Notice_Details sol-style Notice IDs.

    Returns (external_key_id, solicitation_number, hex_notice_id_or_none).
    Sol-style IDs are stored as solicitation_number; hex resolve happens later
    via SAM search before attachment download.
    """
    notice_id = (notice_raw or "").strip()
    sol = (sol_raw or "").strip() or notice_id
    hex_id: str | None = None
    if _HEX32_RE.match(notice_id) or _UUID_RE.match(notice_id):
        hex_id = notice_id.replace("-", "") if len(notice_id) == 36 else notice_id
        key_id = hex_id
    else:
        # e.g. SPE4AK27Q0002 — not a SAM resources notice id
        key_id = notice_id or sol
        if not sol:
            sol = notice_id
    return key_id, sol, hex_id


def row_to_item(row: dict[str, Any], inv: dict[str, str], *, include_description: bool = True) -> dict[str, Any]:
    notice_raw = _cell(row, inv, "notice_id")
    sol_raw = _cell(row, inv, "solicitation_number")
    key_id, sol, hex_id = _normalize_sheet_ids(notice_raw, sol_raw)
    notice_id = hex_id or notice_raw  # keep raw for sol-style; hex when known
    title = _cell(row, inv, "title") or "Untitled"
    buyer = _cell(row, inv, "buyer_name")
    deadline = _parse_date(_cell(row, inv, "deadline"))
    posted_raw = _cell(row, inv, "posted_date")
    posted = _parse_date(posted_raw)
    naics = _cell(row, inv, "naics").split(" ")[0]
    desc = _cell(row, inv, "description_text") if include_description else ""
    desc = desc[:_DESCRIPTION_CAP] if desc else ""
    street = _cell(row, inv, "pop_street")
    city = _cell(row, inv, "place")
    state = _cell(row, inv, "geo_state")
    zipc = _cell(row, inv, "pop_zip")
    place_bits = [p for p in (street, city, " ".join(p for p in (state, zipc) if p)) if p]
    contact_bits = [
        p
        for p in (
            _cell(row, inv, "contact_name"),
            _cell(row, inv, "contact_email"),
            _cell(row, inv, "contact_phone"),
        )
        if p
    ]
    body_parts = [
        title,
        f"Agency: {buyer}" if buyer else "",
        f"NAICS: {naics}" if naics else "",
        f"Type: {_cell(row, inv, 'notice_type')}" if _cell(row, inv, "notice_type") else "",
        f"Set-aside: {_cell(row, inv, 'set_aside')}" if _cell(row, inv, "set_aside") else "",
        f"Set-aside code: {_cell(row, inv, 'set_aside_code')}" if _cell(row, inv, "set_aside_code") else "",
        f"Classification: {_cell(row, inv, 'classification_code')}" if _cell(row, inv, "classification_code") else "",
        f"Place: {', '.join(place_bits)}" if place_bits else "",
        f"Posted: {posted_raw}" if posted_raw else "",
        f"Due: {_cell(row, inv, 'deadline')}" if _cell(row, inv, "deadline") else "",
        f"Contacts: {' / '.join(contact_bits)}" if contact_bits else "",
        f"Award: {_cell(row, inv, 'awardee')} {_cell(row, inv, 'award_amount')} {_cell(row, inv, 'award_date')}".strip()
        if (_cell(row, inv, "awardee") or _cell(row, inv, "award_amount"))
        else "",
        desc,
    ]
    link = _cell(row, inv, "detail_link")
    notice_link = _cell(row, inv, "notice_link")
    # SAM's bulk "Link" is the workspace variant; normalize to the public
    # opportunity URL so records link straight to the solicitation.
    public_link = notice_link.replace(
        "sam.gov/workspace/contract/opp/", "sam.gov/opp/"
    ) if notice_link else ""
    att_count_raw = _cell(row, inv, "attachment_count")
    try:
        att_count = int(float(att_count_raw)) if att_count_raw else None
    except ValueError:
        att_count = None
    return {
        "external_key": f"sam:{key_id}" if key_id else (f"sam:{sol}" if sol else None),
        "notice_id": notice_id or None,
        "sam_notice_id_hex": hex_id,
        "title": title,
        "solicitation_number": sol or None,
        "package_attachment_count": att_count,
        "buyer_name": buyer or None,
        "geo_state": (_cell(row, inv, "geo_state")[:8] or None),
        "geo_location": ", ".join(place_bits) or None,
        "pop_street": street or None,
        "pop_zip": zipc or None,
        "contact_name": _cell(row, inv, "contact_name") or None,
        "contact_email": _cell(row, inv, "contact_email") or None,
        "contact_phone": _cell(row, inv, "contact_phone") or None,
        "award_number": _cell(row, inv, "award_number") or None,
        "award_date": _cell(row, inv, "award_date") or None,
        "award_amount": _cell(row, inv, "award_amount") or None,
        "awardee": _cell(row, inv, "awardee") or None,
        "deadline_at": deadline.isoformat() if deadline else None,
        "posted_at": posted.isoformat() if posted else (posted_raw or None),
        "official_url": (
            public_link
            or (f"https://sam.gov/opp/{notice_id}/view" if notice_id else (link or None))
        ),
        "additional_info_url": link or None,
        "source_key": SOURCE_KEY,
        "set_aside": _cell(row, inv, "set_aside") or _cell(row, inv, "set_aside_code") or None,
        "set_aside_code": _cell(row, inv, "set_aside_code") or None,
        "product_category": naics or None,
        "procurement_type": _cell(row, inv, "notice_type") or None,
        "documents_available": "unknown",
        "document_urls": [],
        "description_url": None,
        "description_text": desc or None,
        "body_text": "\n".join(p for p in body_parts if p),
        "import_source": "sam_sheet",
    }


def _award_record(item: dict[str, Any]) -> dict[str, Any] | None:
    """Rows already awarded (winner/amount present) are intel, not bids."""
    if not (item.get("awardee") or item.get("award_amount")):
        return None
    amount_raw = str(item.get("award_amount") or "").replace("$", "").replace(",", "").strip()
    try:
        amount: float | None = float(amount_raw)
    except ValueError:
        amount = None
    return {
        "notice_id": item.get("notice_id"),
        "solicitation_number": item.get("solicitation_number"),
        "title": item.get("title"),
        "buyer_name": item.get("buyer_name"),
        "naics": item.get("product_category"),
        "award_number": item.get("award_number"),
        "award_date": item.get("award_date"),
        "award_amount": amount,
        "award_amount_raw": item.get("award_amount"),
        "awardee": item.get("awardee"),
    }


def award_ledger_path() -> Path:
    return sheet_store_dir() / "award_intel.jsonl"


def _append_award_ledger(records: list[dict[str, Any]]) -> int:
    """Dedupe by notice_id into the small award-evidence ledger (not a warehouse:
    key facts only, used for on-demand matching later)."""
    if not records:
        return 0
    path = award_ledger_path()
    by_id: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("notice_id"):
                    by_id[str(rec["notice_id"])] = rec
            except Exception:
                continue
    for rec in records:
        if rec.get("notice_id"):
            by_id[str(rec["notice_id"])] = rec
    path.write_text(
        "".join(json.dumps(r, default=str) + "\n" for r in by_id.values()),
        encoding="utf-8",
    )
    return len(by_id)


def _is_active(row: dict[str, Any], inv: dict[str, str]) -> bool:
    if "active_flag" not in inv:
        return True
    return _cell(row, inv, "active_flag").lower() in {"yes", "true", "1", "y", "active"}


def _exact_title_key(title: Any) -> str:
    """Owner rule: duplicate only when every word matches 100% (exact title).

    Normalize only surrounding/repeated whitespace so copy/paste padding does
    not create a false miss — never fuzzy, never case-fold, never stem.
    """
    return re.sub(r"\s+", " ", str(title or "").strip())


def dedupe_items(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """One record per Notice ID, then exact-title collapse (100% word match).

    Amendments/repeats keep the latest posting. Cross-import duplicates are
    handled downstream by the external_key upsert in promote (an existing
    record is updated, never duplicated).
    """
    by_key: dict[str, dict[str, Any]] = {}
    removed = 0
    for it in items:
        key = str(it.get("external_key") or "")
        if not key:
            continue
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = it
            continue
        removed += 1
        prev_posted = _parse_date(prev.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        new_posted = _parse_date(it.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        if new_posted >= prev_posted:
            by_key[key] = it

    # Second pass: identical titles (all words 100%) collapse only when the
    # solicitation number also matches (or one side lacks Sol#). Different
    # Sol# with the same short title (e.g. many "53--GASKET" RFQs) stay.
    by_title: dict[str, dict[str, Any]] = {}
    title_removed = 0
    for it in by_key.values():
        tkey = _exact_title_key(it.get("title"))
        sol = str(it.get("solicitation_number") or "").strip()
        if not tkey or tkey.lower() == "untitled":
            by_title[f"__noidx__:{it.get('external_key')}"] = it
            continue
        # Bucket by exact title + sol so distinct contracts are not merged.
        bucket = f"{tkey}||{sol}" if sol else tkey
        prev = by_title.get(bucket)
        if prev is None:
            by_title[bucket] = it
            continue
        title_removed += 1
        prev_posted = _parse_date(prev.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        new_posted = _parse_date(it.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        prev_nid = bool(prev.get("notice_id"))
        new_nid = bool(it.get("notice_id"))
        if (new_nid and not prev_nid) or (new_nid == prev_nid and new_posted >= prev_posted):
            by_title[bucket] = it
    return list(by_title.values()), removed + title_removed


def rank_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open notices first, soonest deadline first; expired/undated last.

    The real SAM.gov export carries tens of thousands of past-deadline
    rows still flagged Active — they must never consume shortlist slots
    (the Stage-2 screen trashes them anyway).
    """
    now = datetime.now(timezone.utc)

    def key(it: dict[str, Any]):
        dl = _parse_date(it.get("deadline_at"))
        if dl is None:
            return (2, 0)
        days = (dl - now).days
        return (0, days) if days >= 0 else (1, -days)

    return sorted(items, key=key)


# ---------------------------------------------------------------- import

def _resolve_mapping(path_or_headers, sample_rows, mapping_override):
    headers = path_or_headers
    detected = detect_mapping(headers, sample_rows)
    mapping = {h: (mapping_override or {}).get(h, detected[h]["field"]) for h in headers}
    mapping = {h: f for h, f in mapping.items() if f}
    inv = {f: h for h, f in mapping.items()}
    return mapping, inv


def run_sheet_import_file(
    path: Path,
    filename: str,
    *,
    mapping_override: dict[str, str] | None = None,
    max_new: int | None = None,
) -> dict[str, Any]:
    """Streaming two-pass import of a saved upload. Zero SAM API calls.

    Owner rule: identical file content is a no-op. Otherwise only new or
    changed solicitations enter the pipeline — unchanged notices are skipped.
    """
    content_sha = file_sha256(path)
    prior_import = load_last_import() or {}
    prior_fps = load_solicitation_fingerprints()
    prior_file_sha = str(prior_import.get("file_sha256") or "")
    try:
        fp_raw = json.loads(solicitation_fingerprint_path().read_text(encoding="utf-8"))
        if isinstance(fp_raw, dict) and fp_raw.get("file_sha256"):
            prior_file_sha = str(fp_raw.get("file_sha256") or prior_file_sha)
    except Exception:
        pass
    if prior_file_sha and prior_file_sha == content_sha and prior_fps:
        summary = {
            "ok": True,
            "identical_file_skipped": True,
            "file": filename,
            "file_sha256": content_sha,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "rows_in_file": prior_import.get("rows_in_file"),
            "shortlisted": 0,
            "unchanged_skipped": len(prior_fps),
            "new_solicitations": 0,
            "changed_solicitations": 0,
            "kept_count": 0,
            "trashed_count": 0,
            "sam_search_calls_used": 0,
            "note": "Identical to last import — no solicitation changes processed.",
        }
        last_import_path().write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        return summary

    preview = preview_from_saved(path)
    mapping, inv = _resolve_mapping(preview["headers"], preview["samples"], mapping_override)

    # Pass 1: skeletons only (no description bodies) -> rank -> shortlist.
    # Already-awarded rows are evidence, not bid candidates: ledger them.
    total = inactive = keyed = 0
    skeletons: list[dict[str, Any]] = []
    award_records: list[dict[str, Any]] = []
    for row in iter_file_rows(path):
        total += 1
        if not _is_active(row, inv):
            inactive += 1
            continue
        item = row_to_item(row, inv, include_description=False)
        award = _award_record(item)
        if award:
            award_records.append(award)
            continue
        if item.get("external_key"):
            keyed += 1
            skeletons.append(item)
    award_ledger_total = _append_award_ledger(award_records)
    skeletons, dup_removed = dedupe_items(skeletons)
    # Attach descriptions before fingerprinting so amendments in body text count.
    wanted_all = {str(it.get("notice_id")) for it in skeletons if it.get("notice_id")}
    if wanted_all and "description_text" in inv:
        by_notice_all: dict[str, dict[str, Any]] = {}
        for row in iter_file_rows(path):
            nid = _cell(row, inv, "notice_id")
            if nid in wanted_all and nid not in by_notice_all:
                by_notice_all[nid] = row
                if len(by_notice_all) >= len(wanted_all):
                    break
        for it in skeletons:
            row = by_notice_all.get(str(it.get("notice_id") or ""))
            if row:
                full = row_to_item(row, inv, include_description=True)
                it["description_text"] = full["description_text"]
                it["body_text"] = full["body_text"]

    delta, merged_fps, new_n, changed_n = filter_changed_solicitations(skeletons, prior_fps)
    unchanged_skipped = max(0, len(skeletons) - len(delta))
    # Row-level disposition log for full-file audit (cheap screen; unknown ≠ reject).
    disposition_path = None
    disposition_summary: dict[str, Any] = {}
    try:
        from m3.research.disposition import (
            RESULT_DUPLICATE,
            append_disposition,
            cheap_screen_item,
            new_disposition_path,
            summarize_disposition_file,
        )
        from m3.research.free_source_step_pipeline import min_lead_days

        disposition_path = new_disposition_path(content_sha[:16])
        seen_keys: set[str] = set()
        for it in skeletons:
            key = str(it.get("external_key") or "")
            if key and key in seen_keys:
                append_disposition(
                    disposition_path,
                    {
                        "result": RESULT_DUPLICATE,
                        "reason": "duplicate_external_key",
                        "external_key": key,
                        "solicitation_number": it.get("solicitation_number"),
                        "title": str(it.get("title") or "")[:160],
                    },
                )
                continue
            if key:
                seen_keys.add(key)
            disp = cheap_screen_item(it, min_lead_days=min_lead_days())
            append_disposition(disposition_path, disp)
            it["disposition"] = disp
        disposition_summary = summarize_disposition_file(disposition_path)
    except Exception as exc:  # noqa: BLE001
        disposition_summary = {"error": f"{type(exc).__name__}:{exc}"[:200]}
    try:
        delta, removed_stats = apply_removed_contract_policy(delta)
    except Exception as exc:  # noqa: BLE001
        removed_stats = {"removed_contract_policy_error": f"{type(exc).__name__}:{exc}"[:200]}
    ranked = rank_items(delta)
    if max_new:  # owner rule: no cap by default — take everything the file offers
        cap = max(1, int(max_new))
        shortlist, deferred = ranked[:cap], ranked[cap:]
    else:
        shortlist, deferred = ranked, []

    from m3.research.free_source_step_pipeline import continue_free_source_steps_after_list

    # Stamp which daily upload introduced each shortlisted row (retained on admit).
    for it in shortlist:
        if not isinstance(it, dict):
            continue
        it.setdefault("import_filename", filename)
        it.setdefault("import_file_sha256", content_sha)
        it.setdefault(
            "list_meta",
            {"file": filename, "file_sha256": content_sha, "strategy": "owner_uploaded_sam_sheet"},
        )

    pipeline = (
        continue_free_source_steps_after_list(
            shortlist,
            source_key=SOURCE_KEY,
            read_docs=False,
            allow_openai=False,
            list_meta={
                "strategy": "owner_uploaded_sam_sheet",
                "file": filename,
                "file_sha256": content_sha,
                "rows_in_file": total,
                "inactive_skipped": inactive,
                "award_records_kept": len(award_records),
                "rows_with_key": keyed,
                "duplicates_removed": dup_removed,
                "unchanged_skipped": unchanged_skipped,
                "new_solicitations": new_n,
                "changed_solicitations": changed_n,
                "shortlisted": len(shortlist),
                "deferred_low_priority": len(deferred),
                "sam_search_calls_used": 0,
            },
        )
        if shortlist
        else {"kept_count": 0, "trashed_count": 0, "steps": []}
    )
    # After promote: surface Notice IDs on raw_evidence + drop exact-title DB dupes.
    # Never fail the import if hygiene cannot reach the DB (unit tests / offline).
    try:
        hygiene = apply_post_import_hygiene(shortlist)
    except Exception as exc:  # noqa: BLE001
        hygiene = {
            "notice_ids_synced": 0,
            "exact_title_duplicates_archived": 0,
            "hygiene_error": f"{type(exc).__name__}:{exc}"[:200],
        }
    save_solicitation_fingerprints(merged_fps, file_sha=content_sha)
    summary = {
        "ok": True,
        "identical_file_skipped": False,
        "file": filename,
        "file_sha256": content_sha,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "rows_in_file": total,
        "inactive_skipped": inactive,
        "award_records_kept": len(award_records),
        "award_ledger_total": award_ledger_total,
        "rows_with_key": keyed,
        "duplicates_removed": dup_removed,
        "unchanged_skipped": unchanged_skipped,
        "new_solicitations": new_n,
        "changed_solicitations": changed_n,
        "shortlisted": len(shortlist),
        "deferred_low_priority": len(deferred),
        "kept_count": pipeline.get("kept_count"),
        "trashed_count": pipeline.get("trashed_count"),
        "steps": pipeline.get("steps"),
        "sam_search_calls_used": 0,
        "mapping": mapping,
        "notice_ids_synced": hygiene.get("notice_ids_synced"),
        "exact_title_duplicates_archived": hygiene.get("exact_title_duplicates_archived"),
        "disposition": disposition_summary,
        "disposition_path": str(disposition_path) if disposition_path else None,
        **removed_stats,
    }
    last_import_path().write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary


def run_sheet_import(
    content: bytes,
    filename: str,
    *,
    mapping_override: dict[str, str] | None = None,
    max_new: int | None = None,
) -> dict[str, Any]:
    """Bytes-based import for small files (kept for tests/callers)."""
    saved = save_upload(content, filename)
    return run_sheet_import_file(saved, filename, mapping_override=mapping_override, max_new=max_new)


# ---------------------------------------------------------------- background import (never-stop)
# Owner rule: sheet import must not depend on the browser tab, laptop, or a
# long-held HTTP request. File lands on the Railway volume; a daemon thread
# finishes screening even if the tab closes. Research lanes keep running.

_import_worker_lock = None  # lazy threading.Lock
_import_worker_started = False


def import_jobs_dir() -> Path:
    p = sheet_store_dir() / "jobs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def import_status_path() -> Path:
    return sheet_store_dir() / "import_status.json"


def load_import_status() -> dict[str, Any] | None:
    path = import_status_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_import_status(payload: dict[str, Any]) -> None:
    import_status_path().write_text(
        json.dumps(payload, indent=2, default=str),
        encoding="utf-8",
    )


def enqueue_sheet_import(
    stored_filename: str,
    *,
    mapping_override: dict[str, str] | None = None,
    max_new: int | None = None,
) -> dict[str, Any]:
    """Queue a durable import job on the volume and ensure the worker is up."""
    import uuid as _uuid

    inbox = sheet_store_dir() / "inbox"
    path = inbox / Path(stored_filename).name
    if not path.exists():
        raise FileNotFoundError(f"sheet_missing:{stored_filename}")
    job_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + _uuid.uuid4().hex[:8]
    job = {
        "id": job_id,
        "status": "queued",
        "queued_at": datetime.now(timezone.utc).isoformat(),
        "stored_file": path.name,
        "mapping_override": mapping_override or {},
        "max_new": max_new,
    }
    job_path = import_jobs_dir() / f"{job_id}.json"
    job_path.write_text(json.dumps(job, indent=2, default=str), encoding="utf-8")
    _write_import_status(
        {
            "status": "queued",
            "job_id": job_id,
            "file": path.name,
            "queued_at": job["queued_at"],
            "message": "Import queued on Railway — safe to close this tab.",
        }
    )
    start_sheet_import_worker()
    return {"ok": True, "job_id": job_id, "file": path.name, "status": "queued"}


def run_batch_sheet_import_file(
    path: Path,
    stored_file: str | None = None,
    *,
    auto_acquire_docs: bool = True,
    max_doc_items: int = 50,
    uploaded_by: Any = None,
) -> dict[str, Any]:
    """Option B Step 2: ingest web-uploaded SAM CSV into UploadBatch + bounded doc pass.

    Runs inside the single existing ``sam-sheet-import-worker`` — no competing
    schedulers and no legacy ``auto_pipeline`` dependencies.
    """
    import uuid as _uuid

    from m3.db import SessionLocal
    from m3.research.batch_documents import (
        batch_document_visibility,
        run_batch_document_acquisition,
    )
    from m3.research.batch_intake import ingest_upload_batch

    fname = stored_file or path.name
    db = SessionLocal()
    try:
        uid = None
        if uploaded_by:
            try:
                uid = uploaded_by if isinstance(uploaded_by, _uuid.UUID) else _uuid.UUID(str(uploaded_by))
            except Exception:
                uid = None

        intake = ingest_upload_batch(
            db,
            path,
            filename=fname,
            persist_new_opportunities=True,
            uploaded_by=uid,
            commit=True,
        )
        batch_id = _uuid.UUID(str(intake["batch_id"]))
        counts = dict(intake.get("counts") or {})

        doc_run: dict[str, Any] | None = None
        if auto_acquire_docs and not intake.get("duplicate_file_skipped"):
            try:
                doc_run = run_batch_document_acquisition(
                    db,
                    batch_id,
                    max_items=int(max_doc_items),
                    use_public_daily_extract=True,
                    allow_keyed_fallback=False,
                    max_keyed_calls=0,
                    commit=True,
                )
            except Exception as exc:  # noqa: BLE001
                doc_run = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:240]}

        visibility = (
            doc_run.get("visibility")
            if isinstance(doc_run, dict) and isinstance(doc_run.get("visibility"), dict)
            else batch_document_visibility(db, batch_id)
        )
        actionable = int(counts.get("actionable_total") or 0)
        unique_total = int(counts.get("unique_solicitations") or 0)
        excluded = max(0, unique_total - actionable)
        summary = {
            "ok": True,
            "batch_id": str(batch_id),
            "file": fname,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "rows_in_file": int(counts.get("total_rows_in_file") or 0),
            "shortlisted": actionable,
            "kept_count": actionable,
            "trashed_count": excluded,
            "duplicates_removed": int(counts.get("duplicates_collapsed_in_file") or 0),
            "identical_file_skipped": bool(intake.get("duplicate_file_skipped")),
            "counts": counts,
            "doc_acquisition": (
                {k: v for k, v in doc_run.items() if k != "visibility"}
                if isinstance(doc_run, dict)
                else None
            ),
            "visibility": visibility,
        }
        try:
            _last_import_path().write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        except Exception:
            pass
        # Automatically wake the canonical in-app Batch Orchestrator so Stages 2 -> 3 -> 4
        # (attachment resumption -> prelim AI -> dual-pass comprehensive -> pricing/suppliers -> draft RFQs)
        # run automatically with ZERO manual endpoint invocation required!
        try:
            from m3.research.batch_comprehensive import (
                batch_orchestrator_enabled,
                start_batch_orchestrator_loop,
                wake_batch_orchestrator,
            )

            if batch_orchestrator_enabled():
                start_batch_orchestrator_loop()
                wake_batch_orchestrator(batch_id)
        except Exception:
            pass
        return summary
    finally:
        db.close()


def _run_one_import_job(job_path: Path) -> None:
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _write_import_status(
            {
                "status": "error",
                "error": f"job_unreadable:{type(exc).__name__}:{exc}"[:200],
                "at": datetime.now(timezone.utc).isoformat(),
            }
        )
        job_path.rename(job_path.with_suffix(".bad"))
        return
    job["status"] = "running"
    job["started_at"] = datetime.now(timezone.utc).isoformat()
    job_path.write_text(json.dumps(job, indent=2, default=str), encoding="utf-8")
    _write_import_status(
        {
            "status": "running",
            "job_id": job.get("id"),
            "file": job.get("stored_file"),
            "started_at": job["started_at"],
            "message": "Ingesting upload batch & checking public attachments (tab can be closed).",
        }
    )
    inbox = sheet_store_dir() / "inbox"
    path = inbox / Path(str(job.get("stored_file") or "")).name
    try:
        if not path.exists():
            raise FileNotFoundError(f"sheet_missing:{path.name}")
        summary = run_batch_sheet_import_file(
            path,
            path.name,
            auto_acquire_docs=bool(job.get("auto_acquire_docs", True)),
            max_doc_items=int(job.get("max_doc_items") or 50),
            uploaded_by=job.get("uploaded_by"),
        )
        job["status"] = "done"
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["summary"] = {
            k: summary.get(k)
            for k in (
                "ok",
                "batch_id",
                "rows_in_file",
                "shortlisted",
                "kept_count",
                "trashed_count",
                "duplicates_removed",
                "identical_file_skipped",
            )
        }
        job_path.write_text(json.dumps(job, indent=2, default=str), encoding="utf-8")
        done = job_path.with_suffix(".done.json")
        job_path.rename(done)
        _write_import_status(
            {
                "status": "done",
                "job_id": job.get("id"),
                "file": job.get("stored_file"),
                "finished_at": job["finished_at"],
                "summary": job["summary"],
                "message": "Import finished.",
            }
        )
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["error"] = f"{type(exc).__name__}:{exc}"[:400]
        job_path.write_text(json.dumps(job, indent=2, default=str), encoding="utf-8")
        err = job_path.with_suffix(".error.json")
        try:
            job_path.rename(err)
        except Exception:
            pass
        _write_import_status(
            {
                "status": "error",
                "job_id": job.get("id"),
                "file": job.get("stored_file"),
                "finished_at": job["finished_at"],
                "error": job["error"],
                "message": "Import failed — job left on volume for retry.",
            }
        )


def start_sheet_import_worker() -> bool:
    """Idempotent in-process worker — survives browser close; dies only with the app."""
    import threading
    import time as _time

    global _import_worker_lock, _import_worker_started
    if _import_worker_lock is None:
        _import_worker_lock = threading.Lock()
    with _import_worker_lock:
        if _import_worker_started:
            return False
        _import_worker_started = True

    def _loop() -> None:
        while True:
            try:
                jobs = sorted(
                    j
                    for j in import_jobs_dir().iterdir()
                    if j.is_file()
                    and j.suffix == ".json"
                    and not j.name.endswith((".done.json", ".error.json", ".bad.json"))
                )
                for job_path in jobs:
                    _run_one_import_job(job_path)
            except Exception as exc:  # noqa: BLE001
                try:
                    _write_import_status(
                        {
                            "status": "worker_error",
                            "error": f"{type(exc).__name__}:{exc}"[:200],
                            "at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                except Exception:
                    pass
            _time.sleep(3)

    threading.Thread(target=_loop, name="sam-sheet-import-worker", daemon=True).start()
    return True


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif hasattr(value, "year") and hasattr(value, "month"):
        dt = datetime(value.year, value.month, value.day)
    else:
        dt = _parse_date(value)
        if dt is None:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _posting_version(o: Any) -> tuple[datetime, datetime]:
    """(posted, deadline) — a later posting of the same title + solicitation is an amendment."""
    get = o.get if isinstance(o, dict) else (lambda k: getattr(o, k, None))
    return (_as_utc(get("posted_at")) or _EPOCH, _as_utc(get("deadline_at")) or _EPOCH)


_AMENDMENT_WORD_RE = re.compile(r"(?i)\b(amend(?:ment|ed)?|modification|revised|extension)\b")


def is_amendment_of(item: dict[str, Any], prior: Any) -> bool:
    """True when ``item`` is a newer version of ``prior`` (never trash these)."""
    new_posted, new_deadline = _posting_version(item)
    old_posted, old_deadline = _posting_version(prior)
    if new_posted.date() > old_posted.date():
        return True
    if new_deadline != _EPOCH and old_deadline != _EPOCH and new_deadline != old_deadline:
        return True
    blob = f"{item.get('title') or ''} {item.get('procurement_type') or ''}"
    return bool(_AMENDMENT_WORD_RE.search(blob))


def _is_removed(o: Opportunity) -> bool:
    """We already judged this contract out (not merely expired)."""
    raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
    if raw.get("owner_worth_hold") or raw.get("funnel_eliminated"):
        return True
    doc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if str(doc.get("status") or "") == "skipped_not_product_or_out_of_scope":
        return True
    if (o.status or "") != "archived":
        return False
    notes = str(o.notes or "")
    if any(t in notes for t in ("past_deadline", "exact_title_duplicate", "superseded_by_newer_posting")):
        return False
    return raw.get("archived_reason") != "past_deadline_hide"


def apply_removed_contract_policy(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Drop uploaded listings we already removed; amendments come back for a re-check.

    Match = same Notice ID, or exact title + solicitation number. An amended
    listing (newer posting, changed deadline, or amendment wording) is kept and,
    when it lands on the removed row itself, that row is reopened once.
    """
    from m3.db import SessionLocal
    from m3.models import Opportunity

    stats = {"removed_contract_suppressed": 0, "amendment_rechecks": 0}
    if not items:
        return items, stats
    keys = {str(it.get("external_key")) for it in items if it.get("external_key")}
    sols = {str(it.get("solicitation_number")) for it in items if it.get("solicitation_number")}
    db = SessionLocal()
    try:
        candidates = (
            db.query(Opportunity)
            .filter(
                (Opportunity.external_key.in_(list(keys)))
                | (Opportunity.solicitation_number.in_(list(sols)))
            )
            .all()
        )
        by_key: dict[str, Opportunity] = {}
        by_title_sol: dict[tuple[str, str], Opportunity] = {}
        live_keys: set[str] = set()
        watched: dict[tuple[str, str], list[Opportunity]] = {}
        for o in candidates:
            if o.status != "archived" and _protected_from_dedupe(o):
                wkey = (_exact_title_key(o.title), str(o.solicitation_number or ""))
                watched.setdefault(wkey, []).append(o)
            if not _is_removed(o):
                live_keys.add(str(o.external_key or ""))
                continue
            by_key[str(o.external_key or "")] = o
            tkey = (_exact_title_key(o.title), str(o.solicitation_number or ""))
            prev = by_title_sol.get(tkey)
            if prev is None or _posting_version(o) > _posting_version(prev):
                by_title_sol[tkey] = o
        stats["amendment_alerts"] = 0
        kept: list[dict[str, Any]] = []
        for it in items:
            for o in watched.get(
                (_exact_title_key(it.get("title")), str(it.get("solicitation_number") or "")), []
            ):
                if is_amendment_of(it, o) and flag_amendment_alert(o, it):
                    db.add(o)
                    stats["amendment_alerts"] += 1
            if str(it.get("external_key") or "") in live_keys:
                kept.append(it)
                continue
            prior = by_key.get(str(it.get("external_key") or "")) or by_title_sol.get(
                (_exact_title_key(it.get("title")), str(it.get("solicitation_number") or ""))
            )
            if prior is None:
                kept.append(it)
                continue
            if not is_amendment_of(it, prior):
                stats["removed_contract_suppressed"] += 1
                continue
            stats["amendment_rechecks"] += 1
            kept.append(it)
            if str(prior.external_key or "") == str(it.get("external_key") or ""):
                raw = dict(prior.raw_evidence or {})
                raw.pop("funnel_eliminated", None)
                raw["amendment_recheck"] = {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "posted_at": it.get("posted_at"),
                    "deadline_at": it.get("deadline_at"),
                }
                raw["auto_pipeline"] = {"completed": [], "next_action": "doc_capture"}
                raw["doc_capture"] = {}
                prior.raw_evidence = raw
                if prior.status == "archived":
                    prior.status = "saved"
                db.add(prior)
        db.commit()
        return kept, stats
    finally:
        db.close()


def flag_amendment_alert(o: Opportunity, item: dict[str, Any]) -> bool:
    """Raise the owner change banner on a Worth/held/pursued row. False if already flagged."""
    posted, deadline = item.get("posted_at"), item.get("deadline_at")
    raw = dict(o.raw_evidence or {})
    prev = raw.get("amendment_alert") or {}
    if prev.get("posted_at") == str(posted) and prev.get("deadline_at") == str(deadline):
        return False
    now = datetime.now(timezone.utc).isoformat()
    raw["amendment_alert"] = {
        "at": now,
        "notice_key": item.get("external_key"),
        "posted_at": str(posted),
        "deadline_at": str(deadline),
        "previous_deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
    }
    reasons = ["amendment_posted"]
    if _as_utc(deadline) != _as_utc(o.deadline_at):
        reasons.append("deadline_changed")
    watch = dict(raw.get("listing_change_watch") or {})
    watch.update(
        change_detected=True,
        change_unresolved=True,
        last_change_at=now,
        last_change_reasons=reasons,
    )
    raw["listing_change_watch"] = watch
    raw["needs_owner_review"] = True
    log = list(raw.get("owner_change_log") or [])
    log.insert(0, {"at": now, "kind": "amendment", "reasons": reasons})
    raw["owner_change_log"] = log[:40]
    o.raw_evidence = raw
    return True


def _protected_from_dedupe(o: Opportunity) -> bool:
    raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
    return bool(
        raw.get("worth_reviewing_commercial")
        or raw.get("owner_pursuit_review")
        or raw.get("owner_worth_hold")
        or (o.status or "") == "pursuing"
    )


def apply_post_import_hygiene(items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Sync Notice IDs onto raw_evidence and archive exact-title duplicates.

    Owner rule: delete duplicates only when titles match ALL words 100%.
    Prefer keeping the row with a SAM notice id / worth flag / newest update.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.db import SessionLocal
    from m3.models import Opportunity
    from m3.provenance import ACTIVE_OPP_STATUSES

    synced = 0
    archived = 0
    amendment_linked = 0
    db = SessionLocal()
    try:
        # 1) Backfill notice_id/sam_notice_id from sam:{hex} external_key.
        for opp in (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
            .yield_per(400)
        ):
            ek = str(opp.external_key or "")
            if not ek.lower().startswith("sam:") or len(ek) <= 4:
                continue
            nid = ek.split(":", 1)[1].strip()
            if not nid or not _HEX32_RE.fullmatch(nid):
                continue
            raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
            raw = dict(raw)
            changed = False
            if str(raw.get("notice_id") or "").strip() != nid:
                raw["notice_id"] = nid
                changed = True
            if str(raw.get("sam_notice_id") or "").strip() != nid:
                raw["sam_notice_id"] = nid
                changed = True
            if changed:
                opp.raw_evidence = raw
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                synced += 1
        # One commit after the stream: committing mid-yield_per invalidates the
        # server-side cursor and aborted all dedupe below.
        db.commit()

        # 2) Exact-title duplicates (100% word match) — archive extras.
        # The newest posting (amendment) always stays; Worth / owner-held rows are
        # never archived. Older plain repeats are the only rows trashed.
        by_title: dict[str, list[Opportunity]] = {}
        for opp in (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
            .yield_per(400)
        ):
            tkey = _exact_title_key(opp.title)
            if not tkey or tkey.lower() == "untitled":
                continue
            by_title.setdefault(tkey, []).append(opp)

        def _keep_score(o: Opportunity) -> tuple:
            raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
            doc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            researched = 1 if str(doc.get("status") or "").startswith("researched") else 0
            updated = o.updated_at.timestamp() if o.updated_at else 0.0
            return (*_posting_version(o), researched, updated)

        for _title, group in by_title.items():
            if len(group) < 2:
                continue
            # Only collapse when rows share solicitation OR notice identity —
            # identical short titles on different contracts stay.
            buckets: dict[str, list[Opportunity]] = {}
            for o in group:
                raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
                nid = str(raw.get("notice_id") or raw.get("sam_notice_id") or "").strip()
                if not nid and str(o.external_key or "").lower().startswith("sam:"):
                    nid = str(o.external_key).split(":", 1)[1].strip()
                sol = str(o.solicitation_number or "").strip()
                ident = f"sol:{sol}" if sol else (f"nid:{nid}" if nid else "")
                if not ident:
                    continue
                buckets.setdefault(ident, []).append(o)
            for _ident, rows in buckets.items():
                if len(rows) < 2:
                    continue
                rows_sorted = sorted(rows, key=_keep_score, reverse=True)
                keeper = rows_sorted[0]
                for dup in rows_sorted[1:]:
                    if _protected_from_dedupe(dup):
                        continue
                    note = (dup.notes or "").strip()
                    tag = (
                        "SCRAPPED:superseded_by_newer_posting"
                        if _posting_version(keeper) > _posting_version(dup)
                        else "SCRAPPED:exact_title_duplicate"
                    )
                    if tag not in note:
                        dup.notes = (note + "\n" + tag).strip() if note else tag
                    dup.status = "archived"
                    db.add(dup)
                    archived += 1
        db.commit()

        # 3) Amendments posted as a separate notice (new notice id, same
        # solicitation #, title may differ): a Worth/held/pursued original is
        # never archived, so alert it and point it at the newer notice.
        by_sol: dict[str, list[Any]] = {}
        for row in db.query(
            Opportunity.id, Opportunity.solicitation_number, Opportunity.posted_at, Opportunity.deadline_at
        ).filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES))):
            sol = re.sub(r"[^A-Z0-9]", "", str(row.solicitation_number or "").upper())
            if len(sol) >= 6:
                by_sol.setdefault(sol, []).append(row)
        for rows in by_sol.values():
            if len(rows) < 2:
                continue
            newest_row = max(rows, key=_posting_version)
            newest = None
            for old_row in rows:
                if old_row.id == newest_row.id or not _posting_version(newest_row) > _posting_version(old_row):
                    continue
                old = db.get(Opportunity, old_row.id)
                if old is None or not _protected_from_dedupe(old):
                    continue
                newest = newest or db.get(Opportunity, newest_row.id)
                oraw = old.raw_evidence if isinstance(old.raw_evidence, dict) else {}
                if (oraw.get("superseded_by_notice") or {}).get("opportunity_id") == str(newest.id):
                    continue
                flag_amendment_alert(
                    old,
                    {
                        "external_key": newest.external_key,
                        "posted_at": newest.posted_at,
                        "deadline_at": newest.deadline_at,
                    },
                )
                oraw = dict(old.raw_evidence or {})
                oraw["superseded_by_notice"] = {
                    "opportunity_id": str(newest.id),
                    "external_key": newest.external_key,
                    "posted_at": str(newest.posted_at),
                    "at": datetime.now(timezone.utc).isoformat(),
                }
                old.raw_evidence = oraw
                try:
                    flag_modified(old, "raw_evidence")
                except Exception:
                    pass
                db.add(old)
                amendment_linked += 1
        db.commit()
    finally:
        db.close()
    return {
        "notice_ids_synced": synced,
        "exact_title_duplicates_archived": archived,
        "protected_rows_amendment_linked": amendment_linked,
    }


def backfill_sheet_fields_from_inbox(*, limit: int = 400) -> dict[str, Any]:
    """Stamp attachment counts + descriptions from the on-volume SAM CSV.

    Contract_Notice_Details rows were admitted without these sheet fields, so
    classify could not skip zero-attachment seats locally and spun on sol-style
    Notice IDs. This is free local I/O — no SAM API.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.db import SessionLocal
    from m3.models import Opportunity

    inbox = sheet_store_dir() / "inbox"
    paths = sorted(
        [p for p in inbox.glob("*.csv") if p.is_file()],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not paths:
        return {"ok": False, "error": "no_inbox_csv"}
    path = paths[0]

    # Build Notice ID → sheet fields (stream; cap memory).
    by_notice: dict[str, dict[str, Any]] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                if not isinstance(row, dict):
                    continue
                nid = str(row.get("Notice ID") or row.get("NoticeId") or "").strip()
                if not nid or nid in by_notice:
                    continue
                att_raw = (
                    row.get("Package Attachment Count (Public)")
                    or row.get("Package Attachment Count")
                    or row.get("Attachments")
                    or ""
                )
                try:
                    att = int(float(str(att_raw).strip())) if str(att_raw).strip() else None
                except ValueError:
                    att = None
                desc = str(row.get("Description") or "")[:_DESCRIPTION_CAP]
                by_notice[nid] = {
                    "package_attachment_count": att,
                    "description_text": desc or None,
                    "notice_type": str(row.get("Contract Opportunity Type") or "").strip() or None,
                }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}

    lim = max(1, min(int(limit or 400), 2000))
    db = SessionLocal()
    updated = stamped_empty = 0
    try:
        rows = (
            db.query(Opportunity)
            .filter(
                Opportunity.source_key == SOURCE_KEY,
                Opportunity.status.in_(["saved", "pursuing", "researching"]),
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(lim * 3)
            .all()
        )
        for opp in rows:
            if updated >= lim:
                break
            raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
            if raw.get("package_attachment_count") is not None and (
                raw.get("description_text") or raw.get("sheet_fields_backfilled_at")
            ):
                continue
            sol = str(opp.solicitation_number or "").strip()
            notice = str(raw.get("notice_id") or raw.get("notice_id_sol_style") or "").strip()
            sheet = by_notice.get(sol) or by_notice.get(notice)
            if not sheet:
                ek = str(opp.external_key or "")
                if ek.lower().startswith("sam:"):
                    sheet = by_notice.get(ek.split(":", 1)[1].strip())
            if not sheet:
                continue
            raw["package_attachment_count"] = sheet.get("package_attachment_count")
            if sheet.get("description_text") and not raw.get("description_text"):
                raw["description_text"] = sheet["description_text"]
                raw["body_text"] = sheet["description_text"]
            if sheet.get("notice_type") and not raw.get("notice_type"):
                raw["notice_type"] = sheet["notice_type"]
            raw["sheet_fields_backfilled_at"] = datetime.now(timezone.utc).isoformat()
            raw["sheet_fields_backfill_file"] = path.name

            # Zero public attachments → account empty immediately (no SAM API).
            att = sheet.get("package_attachment_count")
            cap = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
            if (
                att is not None
                and int(att) <= 0
                and not cap.get("classified_at")
            ):
                cap.update(
                    {
                        "classified_at": datetime.now(timezone.utc).isoformat(),
                        "resource_class": "empty",
                        "link_only": False,
                        "has_pending_files": False,
                        "no_downloadable_files": True,
                        "status": "classified_sheet_zero_attachments",
                        "failure_reason": "sheet_zero_attachments",
                        "package_attachment_count": int(att),
                    }
                )
                raw["doc_capture"] = cap
                stamped_empty += 1

            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
            updated += 1
        if updated:
            db.commit()
        return {
            "ok": True,
            "file": path.name,
            "sheet_rows_indexed": len(by_notice),
            "updated": updated,
            "stamped_empty": stamped_empty,
        }
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}
    finally:
        db.close()

