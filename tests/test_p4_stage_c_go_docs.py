"""P4: hex resolve, Stage C gate, Suppliers/Finance Word after audit."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from m3.research.go_word_docs import (
    generate_go_word_docs,
    product_name_for_docs,
)
from m3.research.notice_resolve import (
    is_hex_notice_id,
    normalize_hex_notice_id,
    persist_hex_on_opportunity,
    resolve_hex_notice_id,
    resolve_for_opportunity,
)
from m3.research.stage_c_go import can_enter_stage_c, resolve_attachments_ids


def test_hex_detect_and_normalize():
    assert is_hex_notice_id("a" * 32)
    assert normalize_hex_notice_id("A" * 32) == "a" * 32
    assert normalize_hex_notice_id("SPE4AK27Q0002") is None
    assert not is_hex_notice_id("SPE4AK27Q0002")


def test_resolve_hex_offline_uses_provided_or_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    hx = "b" * 32
    got = resolve_hex_notice_id(existing_hex=hx, allow_network=False)
    assert got["ok"] and got["hex_notice_id"] == hx

    pending = resolve_hex_notice_id(solnum="SPE4AK27Q0002", allow_network=False)
    assert pending.get("pending") or not pending.get("ok")
    assert pending.get("hex_notice_id") is None

    # solnum that is already hex
    again = resolve_hex_notice_id(solnum=hx, allow_network=False)
    assert again["ok"] and again["source"] == "solnum_was_hex"


def test_persist_hex_keeps_sol_style():
    opp = SimpleNamespace(
        raw_evidence={"notice_id": "SPE4AK27Q0002"},
        solicitation_number="SPE4AK27Q0002",
    )
    persist_hex_on_opportunity(opp, "c" * 32, source="test")
    assert opp.raw_evidence["sam_hex_notice_id"] == "c" * 32
    assert opp.raw_evidence["notice_id_sol_style"] == "SPE4AK27Q0002"
    assert opp.raw_evidence["notice_id"] == "c" * 32


def test_hold_blocks_stage_c():
    opp = SimpleNamespace(
        status="saved",
        raw_evidence={"stage_b_hold": {"stop_spend": True, "reason": "specialized_inspection_or_testing"}},
    )
    gate = can_enter_stage_c(opp)
    assert gate["ok"] is False
    assert gate["blocked"] == "hold_stop_spend"


def test_resolve_for_opportunity_offline():
    opp = SimpleNamespace(
        status="saved",
        solicitation_number="W912CN27QA018",
        external_key="W912CN27QA018",
        notice_id=None,
        raw_evidence={"notice_id": "W912CN27QA018"},
    )
    # Already has no hex — offline pending
    r = resolve_for_opportunity(opp, allow_network=False)
    assert not r.get("ok")
    # Inject hex and resolve without network
    opp.raw_evidence["sam_hex_notice_id"] = "d" * 32
    r2 = resolve_for_opportunity(opp, allow_network=False)
    assert r2["ok"] is True
    assert r2["hex_notice_id"] == "d" * 32


def test_word_docs_require_audit_then_generate(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    oid = uuid4()
    opp = SimpleNamespace(
        id=oid,
        title="16--PARTS KIT,GEARBOX",
        display_title="Gearbox Parts Kit",
        solicitation_number="SPE4AK27Q0002",
        set_aside="Total Small Business Set-Aside (FAR 19.5)",
        deadline_at="2099-06-01T00:00:00+00:00",
        buyer_name="DLA",
        raw_evidence={
            "value_research": {"amount": 45000},
            "dual_pass": {
                "line_items": [
                    {"description": "Gearbox kit", "quantity": 10, "uom": "EA"},
                ]
            },
            "supplier_research": {
                "candidates": [{"name": "Acme Supply", "email": "sales@acme.example"}]
            },
            "historical_research": {"prior_winners": ["Old Winner Inc"]},
        },
    )
    blocked = generate_go_word_docs(opp, require_audit=True)
    assert blocked["ok"] is False
    assert blocked["error"] == "completion_audit_required"

    # Finance Word only by default (Suppliers Word retired → Quote Ready UI)
    out = generate_go_word_docs(opp, require_audit=False)
    assert out["ok"] is True
    assert out.get("suppliers") is None
    fp = Path(out["finance"]["path"])
    assert fp.is_file() and fp.name.endswith("Finance.docx")
    legacy = generate_go_word_docs(opp, require_audit=False, include_suppliers=True)
    assert legacy.get("suppliers") and Path(legacy["suppliers"]["path"]).is_file()
    assert "Gearbox" in product_name_for_docs(opp) or "Parts" in product_name_for_docs(opp)


def test_resolve_attachments_ids_step(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = SimpleNamespace(
        status="saved",
        solicitation_number="SPE4AK27Q0002",
        raw_evidence={"sam_hex_notice_id": "e" * 32, "notice_id": "e" * 32},
    )
    r = resolve_attachments_ids(opp, allow_network=False)
    assert r["ok"] is True
    assert r["hex_notice_id"] == "e" * 32
