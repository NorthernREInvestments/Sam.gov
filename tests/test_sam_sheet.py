"""SAM.gov spreadsheet import tests — SYNTHETIC fixture file only.

No real SAM.gov export has been processed yet; these tests validate the
parser/mapping/ranking machinery, not real-file compatibility.
"""

import io

from m3.research import sam_sheet


def _synthetic_xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Notice ID", "Title", "Solicitation Number", "Posted Date", "Current Response Date", "Department/Ind. Agency", "NAICS Code(s)", "Set Aside", "Contract Opportunity Type"])
    ws.append(["123e4567-e89b-12d3-a456-426614174000", "Chromebook laptops for schools", "SOL-001", "12/01/2026", "01/15/2027", "Some School District", "541519", "Total Small Business", "Solicitation"])
    ws.append(["123e4567-e89b-12d3-a456-426614174001", "Office paper supplies", "SOL-002", "12/01/2026", "12/20/2026", "City Agency", "322230", "", "Solicitation"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_and_detect_mapping():
    headers, rows = sam_sheet.parse_sheet_bytes(_synthetic_xlsx(), "synthetic.xlsx")
    assert "Notice ID" in headers and len(rows) == 2
    detected = sam_sheet.detect_mapping(headers, rows)
    assert detected["Notice ID"]["field"] == "notice_id"
    assert detected["Current Response Date"]["field"] == "deadline"
    assert detected["NAICS Code(s)"]["field"] == "naics"
    assert sam_sheet.mapping_warnings(detected) == []


def test_row_to_item_shape():
    headers, rows = sam_sheet.parse_sheet_bytes(_synthetic_xlsx(), "synthetic.xlsx")
    detected = sam_sheet.detect_mapping(headers, rows)
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    item = sam_sheet.row_to_item(rows[0], inv)
    assert item["external_key"] == "sam:123e4567-e89b-12d3-a456-426614174000"
    assert item["official_url"].endswith("/opp/123e4567-e89b-12d3-a456-426614174000/view")
    assert item["deadline_at"].startswith("2027-01-15")
    assert item["source_key"] == "sam_gov"


def test_ranking_soonest_deadline_first():
    headers, rows = sam_sheet.parse_sheet_bytes(_synthetic_xlsx(), "synthetic.xlsx")
    detected = sam_sheet.detect_mapping(headers, rows)
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    items = [sam_sheet.row_to_item(r, inv) for r in rows]
    ranked = sam_sheet.rank_items(items)
    assert ranked[0]["solicitation_number"] == "SOL-002"  # Dec 2026 before Jan 2027


def _noop_hygiene(monkeypatch) -> None:
    monkeypatch.setattr(
        sam_sheet,
        "apply_post_import_hygiene",
        lambda *_a, **_k: {"notice_ids_synced": 0, "exact_title_duplicates_archived": 0},
    )


def test_import_uses_zero_search_calls_and_caps_shortlist(tmp_path, monkeypatch):
    monkeypatch.setattr(sam_sheet, "sheet_store_dir", lambda: tmp_path)
    _noop_hygiene(monkeypatch)
    (tmp_path / "inbox").mkdir(parents=True, exist_ok=True)
    captured = {}

    def fake_pipeline(items, **kwargs):
        captured["items"] = items
        captured["kwargs"] = kwargs
        return {"kept_count": len(items), "trashed_count": 0, "steps": []}

    monkeypatch.setattr(
        "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
        fake_pipeline,
    )
    summary = sam_sheet.run_sheet_import(_synthetic_xlsx(), "synthetic.xlsx", max_new=1)
    assert summary["sam_search_calls_used"] == 0
    assert summary["rows_in_file"] == 2
    assert summary["shortlisted"] == 1 and summary["deferred_low_priority"] == 1
    assert captured["kwargs"]["allow_openai"] is False
    assert captured["kwargs"]["read_docs"] is False


def test_expired_rows_rank_last_and_real_format_headers():
    """Real SAM.gov bulk headers (squashed names) + expired must not eat slots."""
    csv_text = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,NaicsCode,Active,Description,SetASideCode,SetASide,PopStreetAddress,PopCity,PopState,PopZip,PrimaryContactFullname,PrimaryContactEmail\n"
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,Old expired thing,SOL-OLD,01/01/2020,01/01/2020,541519,Yes,,NONE,No Set aside used,,,,,,\n"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb,Open product buy,SOL-NEW,12/01/2026,12/30/2999,541519,Yes,Full description here,SBA,Total Small Business Set-Aside,1200 Main St,Omaha,NE,68102,Jane Buyer,jane@example.gov\n"
        "cccccccccccccccccccccccccccccccc,Inactive buy,SOL-OFF,12/01/2026,12/30/2999,541519,No,,NONE,No Set aside used,,,,,,\n"
    )
    headers, rows = sam_sheet.parse_sheet_bytes(csv_text.encode(), "sam_bulk.csv")
    detected = sam_sheet.detect_mapping(headers, rows)
    assert detected["NoticeId"]["field"] == "notice_id"
    assert detected["Sol#"]["field"] == "solicitation_number"
    assert detected["ResponseDeadLine"]["field"] == "deadline"
    # Both SAM set-aside columns captured separately — code vs description.
    assert detected["SetASideCode"]["field"] == "set_aside_code"
    assert detected["SetASide"]["field"] == "set_aside"
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    items = [sam_sheet.row_to_item(r, inv) for r in rows]
    ranked = sam_sheet.rank_items(items)
    assert ranked[0]["solicitation_number"] == "SOL-NEW"  # open first
    assert ranked[-1]["solicitation_number"] == "SOL-OLD"  # expired last
    assert ranked[0]["notice_id"] == "b" * 32  # SAM id kept verbatim, not dashed
    assert ranked[0]["description_text"] == "Full description here"
    assert ranked[0]["set_aside"] == "Total Small Business Set-Aside"  # description preferred
    assert ranked[0]["set_aside_code"] == "SBA"
    # Shipping address + buyer contact retained for fulfillment/clarifications.
    assert ranked[0]["geo_location"] == "1200 Main St, Omaha, NE 68102"
    assert ranked[0]["contact_email"] == "jane@example.gov"
    assert sam_sheet._is_active(rows[2], inv) is False


def test_link_column_normalized_to_public_url():
    csv_text = (
        "NoticeId,Title,ResponseDeadLine,Active,Link,AdditionalInfoLink\n"
        "ffffffffffffffffffffffffffffffff,Linked buy,12/30/2999,Yes,"
        "https://sam.gov/workspace/contract/opp/ffffffffffffffffffffffffffffffff/view,https://agency.example/info\n"
    )
    headers, rows = sam_sheet.parse_sheet_bytes(csv_text.encode(), "links.csv")
    detected = sam_sheet.detect_mapping(headers, rows)
    assert detected["Link"]["field"] == "notice_link"
    assert detected["AdditionalInfoLink"]["field"] == "detail_link"
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    item = sam_sheet.row_to_item(rows[0], inv)
    assert item["official_url"] == "https://sam.gov/opp/ffffffffffffffffffffffffffffffff/view"
    assert item["additional_info_url"] == "https://agency.example/info"


def test_awarded_rows_become_intel_not_bids(tmp_path, monkeypatch):
    """Awarded notices (winner/amount) are ledgered as intel, never shortlisted."""
    monkeypatch.setattr(sam_sheet, "sheet_store_dir", lambda: tmp_path)
    _noop_hygiene(monkeypatch)
    captured = {}

    def fake_pipeline(items, **kwargs):
        captured["items"] = items
        return {"kept_count": len(items), "trashed_count": 0, "steps": []}

    monkeypatch.setattr(
        "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
        fake_pipeline,
    )
    csv_text = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,NaicsCode,Active,Award$,Awardee,AwardDate\n"
        "dddddddddddddddddddddddddddddddd,Won contract,SOL-WON,12/01/2026,12/30/2999,541519,Yes,1760095.85,ACME INC,2026-12-01\n"
        "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee,Open buy,SOL-OPEN,12/01/2026,12/30/2999,541519,Yes,,,\n"
    )
    target = tmp_path / "synthetic_awards.csv"
    target.write_bytes(csv_text.encode())
    summary = sam_sheet.run_sheet_import_file(target, target.name, max_new=10)
    assert summary["award_records_kept"] == 1
    assert summary["award_ledger_total"] == 1
    assert [i["solicitation_number"] for i in captured["items"]] == ["SOL-OPEN"]
    ledger = (tmp_path / "award_intel.jsonl").read_text(encoding="utf-8")
    assert "ACME INC" in ledger and "1760095.85" in ledger


def test_identical_file_and_unchanged_solicitation_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(sam_sheet, "sheet_store_dir", lambda: tmp_path)
    _noop_hygiene(monkeypatch)
    (tmp_path / "inbox").mkdir(parents=True, exist_ok=True)
    captured = {}

    def fake_pipeline(items, **kwargs):
        captured["items"] = list(items)
        return {"kept_count": len(items), "trashed_count": 0, "steps": []}

    monkeypatch.setattr(
        "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
        fake_pipeline,
    )
    csv_v1 = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,Active,Description\n"
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,Alpha,SOL-A,12/01/2026,12/30/2999,Yes,Body one\n"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb,Beta,SOL-B,12/01/2026,12/30/2999,Yes,Body two\n"
    )
    p1 = tmp_path / "inbox" / "day1.csv"
    p1.write_text(csv_v1, encoding="utf-8")
    first = sam_sheet.run_sheet_import_file(p1, p1.name)
    assert first["identical_file_skipped"] is False
    assert first["new_solicitations"] == 2
    assert first["shortlisted"] == 2

    # Bit-identical re-upload must not re-enter the pipeline.
    captured.clear()
    second = sam_sheet.run_sheet_import_file(p1, p1.name)
    assert second["identical_file_skipped"] is True
    assert second["shortlisted"] == 0
    assert "items" not in captured

    # Changed solicitation only — Beta title/body amended.
    csv_v2 = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,Active,Description\n"
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,Alpha,SOL-A,12/01/2026,12/30/2999,Yes,Body one\n"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb,Beta AMENDED,SOL-B,12/02/2026,12/30/2999,Yes,Body two changed\n"
    )
    p2 = tmp_path / "inbox" / "day2.csv"
    p2.write_text(csv_v2, encoding="utf-8")
    third = sam_sheet.run_sheet_import_file(p2, p2.name)
    assert third["identical_file_skipped"] is False
    assert third["changed_solicitations"] == 1
    assert third["new_solicitations"] == 0
    assert third["unchanged_skipped"] == 1
    assert len(captured["items"]) == 1
    assert captured["items"][0]["title"] == "Beta AMENDED"


def test_dedupe_merges_same_notice_keeping_latest():
    csv_text = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,Active\n"
        "99999999999999999999999999999999,Original notice,SOL-D,12/01/2026,12/30/2999,Yes\n"
        "99999999999999999999999999999999,Amended notice,SOL-D,12/02/2026,12/30/2999,Yes\n"
        "88888888888888888888888888888888,Other notice,SOL-E,12/01/2026,12/30/2999,Yes\n"
    )
    headers, rows = sam_sheet.parse_sheet_bytes(csv_text.encode(), "dupes.csv")
    detected = sam_sheet.detect_mapping(headers, rows)
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    items = [sam_sheet.row_to_item(r, inv) for r in rows]
    deduped, removed = sam_sheet.dedupe_items(items)
    assert removed == 1 and len(deduped) == 2
    kept = [i for i in deduped if i["solicitation_number"] == "SOL-D"][0]
    assert kept["title"] == "Amended notice"  # latest posting wins


def test_dedupe_exact_title_all_words():
    csv_text = (
        "NoticeId,Title,Sol#,PostedDate,ResponseDeadLine,Active\n"
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,Exact Same Title Words,SOL-1,12/01/2026,12/30/2999,Yes\n"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb,Exact Same Title Words,SOL-1,12/03/2026,12/30/2999,Yes\n"
        "cccccccccccccccccccccccccccccccc,Different Title Entirely,SOL-3,12/01/2026,12/30/2999,Yes\n"
        "dddddddddddddddddddddddddddddddd,Exact Same Title Words ,SOL-4,12/02/2026,12/30/2999,Yes\n"
    )
    headers, rows = sam_sheet.parse_sheet_bytes(csv_text.encode(), "title_dupes.csv")
    detected = sam_sheet.detect_mapping(headers, rows)
    inv = {v["field"]: h for h, v in detected.items() if v["field"]}
    items = [sam_sheet.row_to_item(r, inv) for r in rows]
    deduped, removed = sam_sheet.dedupe_items(items)
    # SOL-1 duplicate collapsed (exact title + same sol); SOL-4 kept (different sol).
    assert removed == 1 and len(deduped) == 3
    sols = sorted(i["solicitation_number"] for i in deduped)
    assert sols == ["SOL-1", "SOL-3", "SOL-4"]
    kept_same = [i for i in deduped if i["solicitation_number"] == "SOL-1"][0]
    assert kept_same["title"] == "Exact Same Title Words"
    assert kept_same["notice_id"] == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"  # newest posting


def test_uncapped_import_takes_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(sam_sheet, "sheet_store_dir", lambda: tmp_path)
    _noop_hygiene(monkeypatch)
    (tmp_path / "inbox").mkdir(parents=True, exist_ok=True)
    captured = {}

    def fake_pipeline(items, **kwargs):
        captured["items"] = items
        return {"kept_count": len(items), "trashed_count": 0, "steps": []}

    monkeypatch.setattr(
        "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
        fake_pipeline,
    )
    summary = sam_sheet.run_sheet_import(_synthetic_xlsx(), "synthetic.xlsx")
    assert summary["shortlisted"] == 2 and summary["deferred_low_priority"] == 0
    assert len(captured["items"]) == 2


def test_csv_fallback_and_legacy_xls_rejected():
    headers, rows = sam_sheet.parse_sheet_bytes(
        b"Notice ID,Title,Current Response Date\nabc-123,Test thing,01/01/2027\n", "synthetic.csv"
    )
    assert headers[0] == "Notice ID" and rows[0]["Title"] == "Test thing"
    try:
        sam_sheet.parse_sheet_bytes(b"junk", "old.xls")
        raise AssertionError("legacy xls must be rejected")
    except ValueError as exc:
        assert "legacy_xls" in str(exc)
