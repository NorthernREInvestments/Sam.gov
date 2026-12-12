"""P3: blind CSV Stage A+B audit; benchmark compare only after screen."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from m3.research.csv_blind_audit import (
    compare_to_benchmark,
    example_benchmark_template,
    run_blind_audit_and_compare,
    run_blind_csv_audit,
)
from m3.research.disposition import RESULT_HOLD, RESULT_REJECT, RESULT_RETAIN


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    fields = [
        "Notice ID",
        "Opportunity Title",
        "Current Response Date",
        "Current Set Aside",
        "Type of Set Aside",
        "Description",
        "Status",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def test_blind_audit_does_not_need_benchmark(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    # Reset settings cache if any
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    csv_path = tmp_path / "sample.csv"
    _write_csv(
        csv_path,
        [
            {
                "Notice ID": "SPE4AK27Q0001",
                "Opportunity Title": "16--PARTS KIT,GEARBOX",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "NSN 1234 10 EA",
                "Status": "active",
            },
            {
                "Notice ID": "W912CN27QA099",
                "Opportunity Title": "Building Roof Replacement Construction",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "construction services",
                "Status": "active",
            },
            {
                "Notice ID": "SPE7M127T9999",
                "Opportunity Title": "Valve — First Article Testing Required",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "First Article Test (FAT) mandatory before production",
                "Status": "active",
            },
        ],
    )

    report = run_blind_csv_audit(csv_path)
    assert report["ok"] is True
    assert report["benchmark_used_during_screen"] is False
    assert report["rows_in_file"] == 3
    counts = report["counts"]
    assert counts["retain"] >= 1
    assert counts["hold"] >= 1
    assert counts["reject"] >= 1

    results = {r["solicitation_number"] or r["notice_id"]: r["result"] for r in _disp(report)}
    # Map by notice — disposition uses solicitation/notice from items
    by_title = {r["title"][:20]: r["result"] for r in _disp(report) if r.get("title")}
    assert any(r.get("result") == RESULT_HOLD for r in _disp(report))
    assert any(r.get("result") == RESULT_REJECT for r in _disp(report))
    assert any(r.get("result") == RESULT_RETAIN for r in _disp(report))


def _disp(report: dict) -> list[dict]:
    from m3.research.csv_blind_audit import load_disposition_rows

    return load_disposition_rows(Path(report["disposition_path"]))


def test_compare_after_blind_with_benchmark(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    csv_path = tmp_path / "sample.csv"
    _write_csv(
        csv_path,
        [
            {
                "Notice ID": "KEEP001",
                "Opportunity Title": "16--PARTS KIT,GEARBOX",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "supply parts",
                "Status": "active",
            },
            {
                "Notice ID": "HOLD001",
                "Opportunity Title": "Widget First Article Testing",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "First Article Testing required",
                "Status": "active",
            },
            {
                "Notice ID": "DROP001",
                "Opportunity Title": "Roof Replacement Construction",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Description": "construction",
                "Status": "active",
            },
        ],
    )

    bench = example_benchmark_template()
    bench["preliminary_candidates"] = [{"id": "KEEP001"}, {"id": "MISSED999"}]
    bench["go_list"] = [{"id": "KEEP001"}]
    bench["hold_list"] = [{"id": "HOLD001"}]
    bench_path = tmp_path / "chatgpt_benchmark.json"
    bench_path.write_text(json.dumps(bench), encoding="utf-8")

    result = run_blind_audit_and_compare(csv_path, benchmark_path=bench_path)
    assert result["ok"] is True
    assert result["audit"]["benchmark_used_during_screen"] is False
    cmp_ = result["comparison"]
    assert cmp_["benchmark_empty"] is False
    assert "KEEP001" in cmp_["diffs"]["chatgpt_landed_in_m3_retain"] or "KEEP001" in (
        cmp_["diffs"]["chatgpt_landed_in_m3_pending"]
    )
    assert "MISSED999" in cmp_["diffs"]["missed_by_m3"]
    assert "HOLD001" in cmp_["diffs"]["hold_agreement"]


def test_empty_benchmark_compare_is_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    csv_path = tmp_path / "one.csv"
    _write_csv(
        csv_path,
        [
            {
                "Notice ID": "X1",
                "Opportunity Title": "16--PARTS KIT",
                "Current Response Date": "2099-06-01",
                "Current Set Aside": "Total Small Business Set-Aside (FAR 19.5)",
                "Status": "active",
            }
        ],
    )
    audit = run_blind_csv_audit(csv_path)
    cmp_ = compare_to_benchmark(audit, example_benchmark_template())
    assert cmp_["benchmark_empty"] is True
    assert cmp_["coverage"]["coverage_pct"] is None
