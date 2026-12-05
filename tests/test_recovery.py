"""Controlled recovery proofs: interrupt, resume, no silent complete, PDF timeout."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from m3.research.auto_pipeline import ACTION_DUAL_PASS, advance_one, pipeline_state
from m3.research.documents import extract_pdf_text
from m3.research.scheduler_locks import claim_slot, mark_slot_finished, locks_root


def _opp(**kw):
    raw = kw.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-0000000000rc",
        title=kw.get("title", "Widgets"),
        display_title=kw.get("title", "Widgets"),
        solicitation_number=kw.get("solicitation_number", "REC-1"),
        status=kw.get("status", "saved"),
        requirement_class=kw.get("requirement_class", "product_supply"),
        readiness_stage=kw.get("readiness_stage", "product_verified"),
        deadline_at=kw.get("deadline_at", datetime.now(timezone.utc) + timedelta(days=20)),
        quantity=kw.get("quantity"),
        source_key="sam_gov",
        raw_evidence=raw,
        estimated_value_unknown=True,
    )


def test_pdf_extract_timeout_does_not_hang_forever():
    with patch(
        "m3.research.documents._pdf_text_any_timed",
        side_effect=TimeoutError("pdf_extract_timeout_1s"),
    ):
        out = extract_pdf_text(b"%PDF-1.4 fake", allow_ocr=False, max_chars=1000)
    assert out["ok"] is False
    assert "timeout" in str(out.get("reason") or "").lower()


def test_park_incomplete_does_not_mark_dual_pass_complete(monkeypatch):
    from m3 import research as research_pkg
    import m3.research.auto_pipeline as ap

    monkeypatch.setattr(
        ap,
        "_step_dual_pass",
        lambda *_a, **_k: {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "complete": False,
            "park_incomplete_profile": True,
            "needs_manual_doc_check": True,
        },
    )
    monkeypatch.setattr(ap, "decide_next_action", lambda _o: ACTION_DUAL_PASS)
    monkeypatch.setattr(
        "m3.config.get_settings",
        lambda: SimpleNamespace(four_phase_research_enabled=False),
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": ["value_research", "historical_pricing"],
                "outstanding": [ACTION_DUAL_PASS],
                "next_action": ACTION_DUAL_PASS,
            },
            "dual_pass": {"ok": True, "complete": False},
            "case": {},
        }
    )
    # Minimal db stub — advance_one only calls db.add / rollback.
    db = SimpleNamespace(add=lambda _o: None, rollback=lambda: None)
    result = advance_one(db, opp, allow_openai=True)
    assert result.get("parked") is True
    assert result.get("technical_blocker") is True
    state = pipeline_state(opp)
    assert ACTION_DUAL_PASS not in set(state.get("completed") or [])
    assert ACTION_DUAL_PASS in set(state.get("outstanding") or [])
    dual = opp.raw_evidence.get("dual_pass") or {}
    assert dual.get("parked_incomplete") is True
    assert dual.get("complete") is False
    assert dual.get("technical_blocker", {}).get("kind") == "technical"


def test_stale_unfinished_scheduler_slot_can_be_reclaimed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "m3.research.scheduler_locks.locks_root",
        lambda: tmp_path,
    )
    first = claim_slot("free", "2026-12-05T08:00:00-07:00")
    assert first.get("claimed") is True
    # Simulate crash: no finished_at, old epoch.
    path = tmp_path / first["path"].split("\\")[-1].split("/")[-1]
    # claim_slot wrote under locks_root path
    claim_files = list(tmp_path.glob("sched_slot_*.json"))
    assert claim_files
    data = __import__("json").loads(claim_files[0].read_text(encoding="utf-8"))
    data["claimed_epoch"] = __import__("time").time() - 10_000
    data.pop("finished_at", None)
    claim_files[0].write_text(__import__("json").dumps(data), encoding="utf-8")

    second = claim_slot("free", "2026-12-05T08:00:00-07:00", unfinished_stale_seconds=60)
    assert second.get("claimed") is True
    assert second.get("stale_unfinished_reclaimed") is True

    mark_slot_finished("free", "2026-12-05T08:00:00-07:00", result={"ok": True})
    third = claim_slot("free", "2026-12-05T08:00:00-07:00")
    assert third.get("claimed") is False
