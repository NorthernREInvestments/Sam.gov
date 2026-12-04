"""SAM.gov spreadsheet import — bulk discovery without search-API spend.

The owner downloads the full active-notices file from SAM.gov (Excel/CSV)
and uploads it here. Discovery then costs **zero** SAM search calls: the
file is parsed locally, screened by the existing deterministic Stage-2
rules, and only the ranked shortlist enters the shared free-source steps
(``continue_free_source_steps_after_list``, metadata-only mode — no OpenAI,
no PDF credits). All later investigation (descriptions, documents,
valuation) happens in the normal funnel, keyed by Notice ID.

Column mapping is deterministic, never ML: a header alias dictionary,
content-based detection as backup, and a human-confirmed saved profile.
The preview screen is where the mapping is taught — once, against the
real file — and corrected mappings are remembered for daily re-uploads.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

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
    ("notice_type", "Opportunity type", False),
    ("classification_code", "Classification (PSC/FSC)", False),
    ("place", "Place of performance", False),
]

FIELD_KEYS = [f for f, _, _ in TARGET_FIELDS]


def _norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").strip().lower()).strip()


HEADER_ALIASES: dict[str, str] = {}


def _alias(field: str, *headers: str) -> None:
    for h in headers:
        HEADER_ALIASES[_norm_header(h)] = field


_alias("notice_id", "notice id", "noticeid", "notice id number", "opportunity id")
_alias("solicitation_number", "solicitation number", "solicitation no", "sol number", "sol no", "solicitation", "solnum")
_alias("title", "title", "opportunity title", "notice title", "description title")
_alias("buyer_name", "department ind agency", "department agency", "department", "agency", "full parent path name", "sub tier", "office", "organization")
_alias("posted_date", "posted date", "posted", "publish date", "date posted", "original date offers due", "created date")
_alias("deadline", "current response date", "response date", "response deadline", "deadline", "offers due date", "due date", "close date", "closing date", "archive date")
_alias("naics", "naics code", "naics code s", "naics", "naics codes")
_alias("set_aside", "set aside", "set aside type", "type of set aside", "type of set aside description", "setaside")
_alias("notice_type", "contract opportunity type", "opportunity type", "notice type", "type", "base type")
_alias("classification_code", "classification code", "psc code", "fsc code", "psc", "classification")
_alias("place", "place of performance", "place of performance state", "place of performance city", "pop", "location")

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_NAICS_RE = re.compile(r"^\d{6}$")


def sheet_store_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet"
    (p / "inbox").mkdir(parents=True, exist_ok=True)
    return p


def save_upload(content: bytes, filename: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(filename or "upload.xlsx").name)[:80]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = sheet_store_dir() / "inbox" / f"{stamp}_{safe}"
    path.write_bytes(content)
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


def load_last_import() -> dict[str, Any] | None:
    p = last_import_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def parse_sheet_bytes(content: bytes, filename: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Return (headers, rows) for .csv/.xlsx. Legacy .xls is not supported."""
    name = (filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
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
    if name.endswith(".xls") and not name.endswith(".xlsx"):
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


def _parse_date(value: Any) -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value).strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%Y %I:%M %p", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m-%d-%Y", "%b %d, %Y", "%B %d, %Y", "%Y/%m/%d"):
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
            try:
                return datetime.strptime(m.group(0), fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                try:
                    return datetime.strptime(m.group(0), "%B %d, %Y").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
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
        elif _norm_header(h) in HEADER_ALIASES:
            field, via = HEADER_ALIASES[_norm_header(h)], "header_name"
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
            if "notice_id" not in taken and uuidish >= max(1, len(vals) // 2):
                field = "notice_id"
            elif "naics" not in taken and naicsish >= max(1, len(vals) // 2):
                field = "naics"
            elif "deadline" not in taken and dateish >= max(1, len(vals) // 2):
                field = "deadline"
            elif "posted_date" not in taken and dateish >= max(1, len(vals) // 2):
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


def _cell(row: dict[str, Any], inv: dict[str, str], field: str) -> str:
    header = inv.get(field)
    if not header:
        return ""
    v = row.get(header)
    return "" if v is None else str(v).strip()


def row_to_item(row: dict[str, Any], inv: dict[str, str]) -> dict[str, Any]:
    notice_id = _cell(row, inv, "notice_id")
    if notice_id and (_HEX32_RE.match(notice_id) and not _UUID_RE.match(notice_id)):
        notice_id = str(uuid.UUID(notice_id)) if len(notice_id) == 32 else notice_id
    sol = _cell(row, inv, "solicitation_number") or notice_id
    title = _cell(row, inv, "title") or "Untitled"
    buyer = _cell(row, inv, "buyer_name")
    deadline = _parse_date(_cell(row, inv, "deadline"))
    posted_raw = _cell(row, inv, "posted_date")
    posted = _parse_date(posted_raw)
    naics = _cell(row, inv, "naics").split(" ")[0]
    body_parts = [
        title,
        f"Agency: {buyer}" if buyer else "",
        f"NAICS: {naics}" if naics else "",
        f"Type: {_cell(row, inv, 'notice_type')}" if _cell(row, inv, "notice_type") else "",
        f"Set-aside: {_cell(row, inv, 'set_aside')}" if _cell(row, inv, "set_aside") else "",
        f"Classification: {_cell(row, inv, 'classification_code')}" if _cell(row, inv, "classification_code") else "",
        f"Place: {_cell(row, inv, 'place')}" if _cell(row, inv, "place") else "",
        f"Posted: {posted_raw}" if posted_raw else "",
        f"Due: {_cell(row, inv, 'deadline')}" if _cell(row, inv, "deadline") else "",
    ]
    return {
        "external_key": f"sam:{notice_id}" if notice_id else (f"sam:{sol}" if sol else None),
        "notice_id": notice_id or None,
        "title": title,
        "solicitation_number": sol or None,
        "buyer_name": buyer or None,
        "geo_state": None,
        "geo_location": _cell(row, inv, "place") or None,
        "deadline_at": deadline.isoformat() if deadline else None,
        "posted_at": posted.isoformat() if posted else (posted_raw or None),
        "official_url": f"https://sam.gov/opp/{notice_id}/view" if notice_id else None,
        "source_key": SOURCE_KEY,
        "set_aside": _cell(row, inv, "set_aside") or None,
        "product_category": naics or None,
        "procurement_type": _cell(row, inv, "notice_type") or None,
        "documents_available": "unknown",
        "document_urls": [],
        "description_url": None,
        "description_text": None,
        "body_text": "\n".join(p for p in body_parts if p),
        "import_source": "sam_sheet",
    }


def rank_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Soonest deadline first (urgency); undated last; newest posted wins ties."""
    now = datetime.now(timezone.utc)

    def key(it: dict[str, Any]):
        dl = _parse_date(it.get("deadline_at"))
        days = (dl - now).days if dl else 10_000
        return (days,)

    return sorted(items, key=key)


def run_sheet_import(
    content: bytes,
    filename: str,
    *,
    mapping_override: dict[str, str] | None = None,
    max_new: int = 500,
) -> dict[str, Any]:
    """Parse -> normalize -> rank -> shared steps (metadata-only, zero API)."""
    headers, rows = parse_sheet_bytes(content, filename)
    detected = detect_mapping(headers, rows[:25])
    mapping = {h: (mapping_override or {}).get(h, detected[h]["field"]) for h in headers}
    mapping = {h: f for h, f in mapping.items() if f}
    inv = {f: h for h, f in mapping.items()}
    items = [row_to_item(r, inv) for r in rows]
    items = [it for it in items if it.get("external_key")]
    ranked = rank_items(items)
    cap = max(1, int(max_new))
    shortlist, deferred = ranked[:cap], ranked[cap:]

    from m3.research.free_source_step_pipeline import continue_free_source_steps_after_list

    pipeline = continue_free_source_steps_after_list(
        shortlist,
        source_key=SOURCE_KEY,
        read_docs=False,
        allow_openai=False,
        list_meta={
            "strategy": "owner_uploaded_sam_sheet",
            "file": filename,
            "rows_in_file": len(rows),
            "rows_with_key": len(items),
            "shortlisted": len(shortlist),
            "deferred_low_priority": len(deferred),
            "sam_search_calls_used": 0,
        },
    )
    summary = {
        "ok": True,
        "file": filename,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "rows_in_file": len(rows),
        "rows_with_key": len(items),
        "shortlisted": len(shortlist),
        "deferred_low_priority": len(deferred),
        "kept_count": pipeline.get("kept_count"),
        "trashed_count": pipeline.get("trashed_count"),
        "ui_promote": (pipeline.get("steps") or [{}])[-1].get("ui_promote"),
        "steps": pipeline.get("steps"),
        "sam_search_calls_used": 0,
        "mapping": mapping,
    }
    last_import_path().write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary
