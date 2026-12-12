"""Pre-ops readiness: durable docs gate + commercial benchmark policy."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from m3.research.commercial_market_pricing import (
    commercial_research_stamp,
    label_as_benchmark,
    load_cached_benchmarks,
    persist_benchmark_hit,
)
from m3.research.document_integrity import opportunity_has_durable_document_bytes
from m3.research.quote_ready import is_quote_ready
from m3.research.research_complete import evaluate_research_completion


def test_commercial_benchmark_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    hit = persist_benchmark_hit(
        mpn="ABC-123",
        unit_price=42.5,
        source="public_manufacturer_website",
        supplier="Acme",
        channel="public_manufacturer_website",
    )
    assert hit and hit["benchmark_only"] is True and hit["firm_quote"] is False
    reused = load_cached_benchmarks("ABC-123")
    assert reused and reused[0]["unit_price"] == 42.5
    assert reused[0]["not_acquisition_cost"] is True

    stamp = commercial_research_stamp(attempted=True, prices_found=0)
    assert stamp["commercial_pricing_unavailable"] is True
    assert stamp["do_not_auto_reject_when_unavailable"] is True
    assert stamp["acquisition_cost_requires_written_supplier_quote"] is True

    labeled = label_as_benchmark({"unit_price": 10, "firm_quote": True})
    assert labeled["firm_quote"] is False
    assert labeled["benchmark_only"] is True


def test_missing_docs_block_research_complete(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = SimpleNamespace(
        id=uuid4(),
        title="No Docs Widget",
        solicitation_number="T-1",
        status="saved",
        readiness_stage="discovered",
        set_aside=None,
        raw_evidence={
            "package_retrieval": {"ok": True, "downloaded_count": 3},  # phantom claim
            "package_text": "x" * 500,  # text alone must NOT pass
            "dual_pass": {"verified_local_schedule": True, "line_items": [{"description": "x", "quantity": 1}]},
            "auto_pipeline": {"completed": ["value", "historical", "competitive", "supplier"]},
        },
    )
    integrity = opportunity_has_durable_document_bytes(opp)
    assert integrity["ok"] is False
    assert integrity.get("phantom_claimed") is True

    result = evaluate_research_completion(opp)
    assert result["checks"]["documents_downloaded"]["status"] != "pass"
    assert "documents_not_downloaded" in (result.get("blockers") or [])


def test_real_bytes_pass_docs_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    doc = tmp_path / "sol.pdf"
    doc.write_bytes(b"%PDF-1.4 fake content for test")
    opp = SimpleNamespace(
        id=uuid4(),
        title="Has Docs",
        solicitation_number="T-2",
        status="saved",
        readiness_stage="discovered",
        set_aside=None,
        raw_evidence={
            "package_retrieval": {"ok": True, "downloaded_count": 1},
            "case": {
                "package_docs": [
                    {"name": "sol.pdf", "download_status": "downloaded", "storage_path": str(doc), "chars": 10}
                ]
            },
            "auto_pipeline": {"completed": []},
        },
    )
    assert opportunity_has_durable_document_bytes(opp)["ok"] is True
    result = evaluate_research_completion(opp)
    assert result["checks"]["documents_downloaded"]["status"] == "pass"


def test_sticky_quote_ready_blocked_without_docs(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = SimpleNamespace(
        id=uuid4(),
        title="Sticky",
        solicitation_number="T-3",
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={
            "quote_ready": True,
            "go_supplier_ready": True,
            "package_retrieval": {"ok": True, "downloaded_count": 2},
            "research_checklist": {"last_audit": {"go_ready": True}},
        },
    )
    assert is_quote_ready(opp) is False
