"""P5–P7 offline: FedSift/NextBid locked, finance review, trim report."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.blimp_trim import trim_status, write_removal_report
from m3.research.federal_intake import federal_intake_status, merge_normalized_into_canonical
from m3.research.fedsift_client import (
    discover_federal_matches,
    fedsift_enabled,
    fedsift_status,
    merge_fedsift_ref_onto_opportunity,
    normalize_fedsift_notice,
)
from m3.research.finance_review import (
    build_finance_review_package,
    build_underwriting_summary,
    owner_finance_decision,
)
from m3.research.nextbid_safeguards import (
    assert_locked_for_tests,
    nextbid_safeguard_snapshot,
    preflight_metered_call,
)
from m3.research.underwriting_report import write_underwriting_report
from m3.research.workflow import (
    STAGE_READY_FOR_FINANCING,
    STAGE_REJECTED,
)


def test_fedsift_disabled_without_token(monkeypatch, tmp_path):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FEDSIFT_ENABLED", "true")
    monkeypatch.setenv("FEDSIFT_API_TOKEN", "")
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    assert fedsift_enabled() is False
    st = fedsift_status()
    assert st["enabled"] is False
    assert st["token_configured"] is False
    disc = discover_federal_matches(query="cones", allow_network=True)
    assert disc["ok"] is False
    assert disc.get("skipped") == "fedsift_disabled"


def test_fedsift_enabled_with_flag_and_token(monkeypatch, tmp_path):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FEDSIFT_ENABLED", "true")
    monkeypatch.setenv("FEDSIFT_API_TOKEN", "test-token-not-real")
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    assert fedsift_enabled() is True
    st = fedsift_status()
    assert st["enabled"] is True
    assert st["production_authorized"] is True
    assert st["read_only"] is True
    assert st["nextbid_still_locked"] is True


def test_fedsift_normalize_and_merge_offline():
    notice = normalize_fedsift_notice(
        {
            "noticeId": "abc123",
            "solicitationNumber": "SPE4AK27Q0002",
            "title": "PARTS KIT",
            "agency": "DLA",
        }
    )
    assert notice["source_key"] == "fedsift"
    assert notice["solicitation_number"] == "SPE4AK27Q0002"
    opp = SimpleNamespace(raw_evidence={"source_refs": [{"source": "sam_csv"}]})
    merged = merge_fedsift_ref_onto_opportunity(opp, notice)
    assert merged["ok"]
    refs = opp.raw_evidence["source_refs"]
    assert any(r.get("source") == "fedsift" for r in refs)
    assert any(r.get("source") == "sam_csv" for r in refs)


def test_nextbid_safeguards_stay_locked():
    snap = nextbid_safeguard_snapshot()
    assert snap["unlocked"] is False
    assert snap["resume_requires_owner_authorization"] is True
    pre = preflight_metered_call(endpoint="opportunity_detail")
    assert pre["ok"] is False
    assert pre.get("blocked") == "nextbid_locked"
    locked = assert_locked_for_tests()
    assert locked["ok"] is True


def test_federal_intake_status_locks(monkeypatch, tmp_path):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FEDSIFT_ENABLED", "false")
    monkeypatch.setenv("FEDSIFT_API_TOKEN", "")
    monkeypatch.delenv("FEDSIFT_API_TOKEN", raising=False)
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    st = federal_intake_status()
    assert st["locks_preserved"]["nextbid_locked"] is True
    assert st["locks_preserved"]["fedsift_off"] is True
    assert st["unison"]["shared_quote_ready_underwriting_lender"] is True
    plan = merge_normalized_into_canonical({"source_key": "fedsift", "solicitation_number": "X"})
    assert "source_refs_merge" in plan["requires"]
    assert "stamp_canonical_pipeline" in plan["requires"]
    assert "bulk_mirror_external_db" in plan["forbidden"]


def test_owner_finance_decision_paths_no_margin_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    oid = uuid4()
    opp = SimpleNamespace(
        id=oid,
        title="Samsung Video Wall Monitors",
        display_title="Samsung Video Wall Monitors",
        solicitation_number="1333MJ27Q0012",
        deadline_at=None,
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={
            "workflow": {"stage": STAGE_READY_FOR_FINANCING},
            "supplier_quotes": {
                "received": True,
                "latest": {
                    "supplier_name": "TD SYNNEX",
                    "extended_product_total": 40000,
                    "freight_total": 1200,
                    "total_delivered": 41200,
                    "payment_terms": "Net 30",
                },
                "economics": {
                    "proposed_bid_value": 50000,
                    "projected_pre_tax_profit": 500,  # below $3k — still chaseable
                    "gross_margin_pct": 5.0,
                },
            },
        },
    )
    pkg = build_finance_review_package(opp)
    assert pkg["profit_margin_gates_enforced"] is False
    assert pkg["quote"]["total_delivered"] == 41200

    chase = owner_finance_decision(opp, decision="chase", note="worth it")
    assert chase["ok"] and chase["stage"] == STAGE_READY_FOR_FINANCING

    skip_opp = SimpleNamespace(
        id=uuid4(),
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={"workflow": {"stage": STAGE_READY_FOR_FINANCING}},
    )
    skipped = owner_finance_decision(skip_opp, decision="skip", note="no")
    assert skipped["ok"] and skipped["stage"] == STAGE_REJECTED

    # Legacy bid_ready_path alias now means approve_for_finance → awaiting lender
    # (covered in test_finance_lender_gate). Keep chase path here.
    summary = build_underwriting_summary(opp)
    assert summary["ok"] and any("pretax" in ln.lower() for ln in summary["lines"])
    report = write_underwriting_report(opp)
    assert report["ok"] and report["path"]


def test_p7_trim_report(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    st = trim_status()
    assert st["records_never_deleted"] is True
    assert st["runtime"]["fedsift_enabled"] is False
    assert st["runtime"]["nextbid_emergency_stop"] is True
    out = write_removal_report(dest=tmp_path / "P7_TRIM_AND_LOCKS_REPORT.md")
    assert out["ok"]
    text = (tmp_path / "P7_TRIM_AND_LOCKS_REPORT.md").read_text(encoding="utf-8")
    assert "NextBid" in text and "not deleted" in text.lower()
