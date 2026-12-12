"""SAM + NextBid + FedSift share one canonical pipeline (locks stay off)."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.federal_intake import (
    CANONICAL_DOWNSTREAM,
    federal_intake_status,
    find_canonical_federal_opportunity,
    flag_source_field_conflicts,
    merge_normalized_into_canonical,
    normalize_nextbid_notice,
    prepare_save_item_from_notice,
    record_sam_attachment_fallback,
    record_sam_upload_intro,
    resolve_notice_id_for_sam_attachments,
    should_attempt_sam_attachment_fallback,
    stamp_canonical_pipeline,
)
from m3.research.fedsift_client import merge_fedsift_ref_onto_opportunity, normalize_fedsift_notice
from m3.research.nextbid_safeguards import nextbid_safeguard_snapshot, preflight_metered_call
from m3.research.workflow import STAGE_READY_FOR_FINANCING, STAGE_WORTH_INVESTIGATING


def test_normalize_paths_share_downstream():
    fs = normalize_fedsift_notice(
        {"noticeId": "fs1", "solicitationNumber": "SPE4AK27Q0001", "title": "Kit A"}
    )
    nb = normalize_nextbid_notice(
        {"nb_id": "nb99", "solicitation_number": "SPE4AK27Q0001", "title": "Kit A"}
    )
    plan_fs = merge_normalized_into_canonical(fs)
    plan_nb = merge_normalized_into_canonical(nb)
    assert plan_fs["downstream"] == plan_nb["downstream"] == CANONICAL_DOWNSTREAM
    assert "stamp_canonical_pipeline" in plan_fs["requires"]
    assert "parallel_workflow_fork" in plan_nb["forbidden"]
    assert "skip_to_ready_to_bid_without_lender" in plan_fs["forbidden"]


def test_stamp_seeds_worth_investigating_once():
    opp = SimpleNamespace(solicitation_number="SPE4AK27Q0001", raw_evidence={})
    first = stamp_canonical_pipeline(
        opp,
        source_key="nextbid",
        notice={"nb_id": "nb1", "solicitation_number": "SPE4AK27Q0001"},
        actor="test",
    )
    assert first["ok"] and first["workflow_seeded"] is True
    assert opp.raw_evidence["workflow"]["stage"] == STAGE_WORTH_INVESTIGATING
    assert "nextbid" in opp.raw_evidence["federal_pipeline"]["sources"]

    # Later stage must not regress when another source attaches.
    opp.raw_evidence["workflow"] = {"stage": STAGE_READY_FOR_FINANCING}
    second = stamp_canonical_pipeline(
        opp,
        source_key="fedsift",
        notice={"notice_id": "fs1", "solicitation_number": "SPE4AK27Q0001"},
        actor="test",
    )
    assert second["workflow_seeded"] is False
    assert opp.raw_evidence["workflow"]["stage"] == STAGE_READY_FOR_FINANCING
    sources = opp.raw_evidence["federal_pipeline"]["sources"]
    assert sources == ["nextbid", "fedsift"]
    refs = opp.raw_evidence["source_refs"]
    assert any(r.get("source") == "nextbid" for r in refs)
    assert any(r.get("source") == "fedsift" for r in refs)


def test_fedsift_merge_stamps_unison_with_sam_ref():
    opp = SimpleNamespace(
        solicitation_number="1333MJ27Q0012",
        raw_evidence={"source_refs": [{"source": "sam_csv", "solicitation_number": "1333MJ27Q0012"}]},
    )
    notice = normalize_fedsift_notice(
        {
            "noticeId": "abc",
            "solicitationNumber": "1333MJ27Q0012",
            "title": "Monitors",
        }
    )
    out = merge_fedsift_ref_onto_opportunity(opp, notice)
    assert out["ok"]
    assert out["pipeline"]["ok"]
    assert "Quote Ready" in (out.get("downstream") or "")
    refs = opp.raw_evidence["source_refs"]
    assert any(r.get("source") == "sam_csv" for r in refs)
    assert any(r.get("source") == "fedsift" for r in refs)
    assert "fedsift" in opp.raw_evidence["federal_pipeline"]["sources"]
    # Empty workflow → seed shared entry stage
    assert opp.raw_evidence["workflow"]["stage"] == STAGE_WORTH_INVESTIGATING


def test_prepare_save_item_nextbid_shape():
    nb = normalize_nextbid_notice(
        {"nb_id": "x1", "solicitation_number": "W9124D-25-Q-0001", "title": "Widgets"}
    )
    item = prepare_save_item_from_notice(nb)
    assert item["source_key"] == "nextbid"
    assert item["external_key"].startswith("nextbid:")
    assert item["evidence"]["federal_intake_admit"] is True
    assert item["evidence"]["jurisdiction"] == "federal"


def test_unison_status_and_locks_unchanged():
    st = federal_intake_status()
    assert st["unison"]["shared_quote_ready_underwriting_lender"] is True
    assert st["unison"]["nextbid_and_fedsift_use_stamp_canonical_pipeline"] is True
    assert st["unison"]["sam_api_attachment_fallback_when_source_lacks_docs"] is True
    assert st["unison"]["dedupe_before_paid_calls"] is True
    assert st["unison"]["fedsift_not_qualification_authority"] is True
    assert st["attachment_policy"]["if_nextbid_or_fedsift_lack_attachments"] == "use_sam_gov_api"
    assert st["locks_preserved"]["nextbid_locked"] is True
    assert st["sources"]["sam_csv_import"]["role"] == "primary_discovery"
    assert st["sources"]["nextbid"]["enters_canonical_via"] == "admit_or_merge_federal_notice"
    assert st["sources"]["fedsift"]["enters_canonical_via"] == "admit_or_merge_federal_notice"
    assert st["sources"]["fedsift"]["not_qualification_authority"] is True
    assert st["sources"]["nextbid"]["attachment_fallback"] == "sam_gov_api_when_missing"
    snap = nextbid_safeguard_snapshot()
    assert snap["unlocked"] is False
    pre = preflight_metered_call(endpoint="opportunity_detail")
    assert pre["ok"] is False


def test_fedsift_scores_are_advisory_only():
    n = normalize_fedsift_notice(
        {
            "noticeId": "abc",
            "solicitationNumber": "SPE4AK27Q0001",
            "title": "Kit",
            "score": 99,
            "naics_profile": ["334111"],
            "assessment": "auto-pass",
        }
    )
    assert n["not_qualification_authority"] is True
    assert n["fedsift_advisory"]["score"] == 99
    assert n["fedsift_advisory"]["not_qualification_authority"] is True
    plan = merge_normalized_into_canonical(n)
    assert "fedsift_score_as_qualification_gate" in plan["forbidden"]


def test_find_canonical_by_solicitation_and_conflicts(monkeypatch):
    class _Q:
        def __init__(self, rows):
            self._rows = rows

        def filter_by(self, **kwargs):
            ek = kwargs.get("external_key")
            self._rows = [r for r in self._rows if getattr(r, "external_key", None) == ek]
            return self

        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def limit(self, n):
            self._rows = self._rows[:n]
            return self

        def one_or_none(self):
            return self._rows[0] if len(self._rows) == 1 else (self._rows[0] if self._rows else None)

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    sam = SimpleNamespace(
        id="1",
        external_key="sam:SPE4AK27Q0001",
        solicitation_number="SPE4AK27Q0001",
        source_key="sam_csv",
        title="Official SAM Title",
        buyer_name="DLA",
        set_aside="None",
        official_url="https://sam.gov/opp/x",
        created_at="2026-01-01",
        raw_evidence={"notice_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "source_refs": [{"source": "sam_csv"}]},
    )

    class _DB:
        def query(self, model):
            return _Q([sam])

    found, reason = find_canonical_federal_opportunity(
        _DB(),
        {"external_key": "fedsift:other", "solicitation_number": "SPE4AK27Q0001", "notice_id": "z"},
    )
    assert found is sam
    assert reason in {"solicitation_number", "cross_source_external_key", "solicitation_norm"}

    conflicts = flag_source_field_conflicts(
        sam,
        {"title": "Different FedSift Title", "buyer_name": "DLA", "solicitation_number": "SPE4AK27Q0001"},
        source_key="fedsift",
    )
    assert any(c["field"] == "title" for c in conflicts)
    assert sam.raw_evidence["source_conflicts"]
    assert conflicts[0]["controlling"] == "official_government_solicitation"

    intro = record_sam_upload_intro(sam, filename="Contract_Notice_Details_2026-12-12.csv", file_sha256="abc")
    assert intro["filename"].startswith("Contract_Notice")
    assert sam.raw_evidence["sam_upload_intro"]["source"] == "sam_csv"
    # Second call must not overwrite intro filename
    record_sam_upload_intro(sam, filename="later.csv", file_sha256="def", only_if_absent=True)
    assert sam.raw_evidence["sam_upload_intro"]["filename"].startswith("Contract_Notice")


def test_sam_attachment_fallback_gate_for_nextbid_and_fedsift():
    nb = SimpleNamespace(
        source_key="nextbid",
        solicitation_number="SPE4AK27Q0001",
        raw_evidence={"source_refs": [{"source": "nextbid"}]},
    )
    assert should_attempt_sam_attachment_fallback(nb, has_real_package_bytes=False) is True
    assert should_attempt_sam_attachment_fallback(nb, has_real_package_bytes=True) is False

    fs = SimpleNamespace(
        source_key="fedsift",
        solicitation_number="SPE4AK27Q0001",
        raw_evidence={},
    )
    assert should_attempt_sam_attachment_fallback(fs, has_real_package_bytes=False) is True

    # Multi-source stamp: SAM listing with FedSift ref still eligible when empty
    sam = SimpleNamespace(
        source_key="sam_csv",
        solicitation_number="1333MJ27Q0012",
        raw_evidence={
            "federal_pipeline": {"sources": ["sam_csv", "fedsift"]},
            "source_refs": [{"source": "sam_csv"}, {"source": "fedsift"}],
        },
    )
    assert should_attempt_sam_attachment_fallback(sam, has_real_package_bytes=False) is True

    other = SimpleNamespace(source_key="state_portal", raw_evidence={})
    assert should_attempt_sam_attachment_fallback(other, has_real_package_bytes=False) is False


def test_resolve_and_record_sam_attachment_fallback_offline():
    hx = "a" * 32
    opp = SimpleNamespace(
        source_key="nextbid",
        solicitation_number="W9124D-25-Q-0001",
        raw_evidence={"sam_hex_notice_id": hx},
    )
    resolved = resolve_notice_id_for_sam_attachments(opp, allow_network=False)
    assert resolved["ok"] is True
    assert resolved["notice_id"] == hx

    pending = SimpleNamespace(
        source_key="fedsift",
        solicitation_number="SPE4AK27Q0099",
        raw_evidence={},
    )
    unresolved = resolve_notice_id_for_sam_attachments(pending, allow_network=False)
    assert unresolved["ok"] is False
    assert unresolved.get("pending") or unresolved.get("error")

    entry = record_sam_attachment_fallback(
        opp,
        primary_source="nextbid",
        notice_id=hx,
        result={"saved_documents": [{"name": "a.pdf"}], "failed_documents": []},
        reason="source_lacked_attachments",
    )
    assert entry["saved"] == 1
    assert opp.raw_evidence["sam_attachment_fallback"]["primary_source"] == "nextbid"
    assert opp.raw_evidence["federal_pipeline"]["attachment_fallback"] == "sam_gov_api"
