"""AI must authorize before SAM PDF spend; Federal vs State/Local classification."""

from m3.research.free_source_step_pipeline import step4_download_docs
from m3.research.sam_documents import download_docs_for_pipeline_item
from m3.web.display import enrich_discovery_item, opportunity_jurisdiction


def test_jurisdiction_federal_vs_state_local():
    assert opportunity_jurisdiction("sam_gov") == "federal"
    assert opportunity_jurisdiction("nebraska_spb") == "state_local"
    assert (
        opportunity_jurisdiction(
            None, item={"external_key": "sam:abc", "source_key": None}
        )
        == "federal"
    )


def test_enrich_shows_jurisdiction_label():
    row = enrich_discovery_item(
        {
            "title": "Office Chairs",
            "source_key": "sam_gov",
            "solicitation_number": "W1",
            "deadline_at": "2099-01-01T00:00:00+00:00",
        }
    )
    assert row["jurisdiction"] == "federal"
    assert row["display"]["jurisdiction"] == "Federal"
    row2 = enrich_discovery_item(
        {
            "title": "Desks",
            "source_key": "nebraska_spb",
            "solicitation_number": "NE-1",
            "deadline_at": "2099-01-01T00:00:00+00:00",
        }
    )
    assert row2["display"]["jurisdiction"] == "State & Local"


def test_sam_download_blocked_without_ai_gate():
    out = download_docs_for_pipeline_item(
        {
            "notice_id": "n1",
            "external_key": "sam:n1",
            "solicitation_number": "S1",
            "document_urls": [
                "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r1/download"
            ],
            "triage": {
                "ok": True,
                "want_type": "SERVICE",
                "decision": "SERVICE_OR_MIX",
                "next_step": "SKIP",
            },
            "docs_fetch_gate": {"authorized": False, "reason": "not_strict_product"},
        }
    )
    assert out.get("docs_fetch_blocked") is True
    assert out.get("saved_documents") == []
    assert any("ai_must_authorize" in str(f.get("error")) for f in out.get("failed_documents") or [])


def test_step4_blocks_unauthorized_before_sam_download(monkeypatch):
    called = {"n": 0}

    def _boom(_it):
        called["n"] += 1
        raise AssertionError("download must not run without AI authorization")

    monkeypatch.setattr(
        "m3.research.sam_documents.download_docs_for_pipeline_item",
        _boom,
    )
    result = step4_download_docs(
        [
            {
                "title": "Janitorial Services",
                "source_key": "sam_gov",
                "notice_id": "x",
                "triage": {
                    "ok": True,
                    "want_type": "SERVICE",
                    "decision": "SERVICE_OR_MIX",
                    "next_step": "SKIP",
                },
                "docs_fetch_gate": {"authorized": False, "reason": "not_strict_product"},
            }
        ],
        source_key="sam_gov",
        max_workers=1,
    )
    assert called["n"] == 0
    assert result.get("ai_gate_blocked_count") == 1
    assert result.get("items") == []
