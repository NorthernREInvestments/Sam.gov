"""OpenAI dual-pass ROI: calibrated preflight, no silent omission, cache keys."""

from m3.research.document_coverage import segment_pages
from m3.research.dual_pass_analysis import (
    ANALYSIS_VERSION,
    PASS1_PROMPT,
    PASS2_PROMPT,
    _SEGMENT_MAX_CHARS,
    _dual_pass_cache_key,
    _estimate_job_usd,
    pass2_forced_for_package,
    pass2_mode,
    pass2_needed_after_pass1,
    preflight_budget,
)


def test_calibrated_estimate_allows_large_packages_under_per_job_ceiling():
    # Old planner: 65 pages * 0.012 * 2 + 0.08 ≈ $1.64 → blocked by $0.50/job.
    old_style = round(0.08 + 65 * 0.012 * 2, 4)
    assert old_style > 0.50
    new_est = _estimate_job_usd(pages=65, dual=True)
    assert new_est < 0.50
    assert new_est > 0


def test_preflight_uses_segment_gate_not_full_package():
    pre = preflight_budget(pages=80, dual=True, db=None, user_id=None)
    assert pre["ok"] is True
    assert pre["gate_estimated_usd"] < pre["estimated_usd"]
    assert pre["require_full_job"] is False


def test_pass2_prompt_is_leaner_than_pass1():
    # Pass2 must remain an independent miss-hunt without repeating the long
    # buying-profile teaching block (token ROI without dropping coverage duty).
    assert "INDEPENDENT SECOND PASS" in PASS2_PROMPT
    assert "will not be awarded by individual item" in PASS1_PROMPT
    assert "will not be awarded by individual item" not in PASS2_PROMPT
    assert len(PASS2_PROMPT) < len(PASS1_PROMPT) * 0.55


def test_larger_segments_cover_all_pages_with_fewer_calls():
    pages = {i: ("x" * 3000) for i in range(1, 31)}
    small = segment_pages(
        solicitation_id="s",
        document_id="d",
        document_version=None,
        total_pages=30,
        pages_text=pages,
        max_chars=12000,
    )
    large = segment_pages(
        solicitation_id="s",
        document_id="d",
        document_version=None,
        total_pages=30,
        pages_text=pages,
        max_chars=_SEGMENT_MAX_CHARS,
    )
    assert large
    assert len(large) < len(small)
    # Every page still appears in some segment.
    covered = set()
    for seg in large:
        covered.update(range(int(seg["page_start"]), int(seg["page_end"]) + 1))
    assert covered == set(range(1, 31))


def test_cache_key_versions_and_separates_passes():
    a = _dual_pass_cache_key(pass_name="pass1", model="gpt-4o-mini", content_hash="abc")
    b = _dual_pass_cache_key(pass_name="pass2", model="gpt-4o-mini", content_hash="abc")
    assert a != b
    assert ANALYSIS_VERSION in a


def test_pass2_mode_default_conditional(monkeypatch):
    monkeypatch.delenv("M3_OPENAI_PASS2_MODE", raising=False)
    assert pass2_mode() == "conditional"
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "never")
    assert pass2_mode() == "never"
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "always")
    assert pass2_mode() == "always"


def test_conditional_pass2_waives_when_pass1_sufficient(monkeypatch):
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "conditional")
    forced, reason = pass2_forced_for_package(pages_total=8)
    assert forced is False
    assert reason == "conditional_default"
    need, why = pass2_needed_after_pass1(
        forced=False,
        p1_data={"line_items_complete_here": True},
        line_items=[{"description": "widget", "quantity": "10"}],
        award_basis={"type": "all_or_none", "evidence": "All or None"},
        shipping_delivery={"fob": "destination", "freight_paid_by": "contractor_prices_include_delivery"},
        p1_unknowns=[],
    )
    assert need is False
    assert why == "pass1_sufficient"


def test_conditional_pass2_runs_on_thin_profile_or_large_package(monkeypatch):
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "conditional")
    forced, reason = pass2_forced_for_package(pages_total=30)
    assert forced is True
    assert "pages_ge_" in reason
    need, why = pass2_needed_after_pass1(
        forced=False,
        p1_data={},
        line_items=[],
        award_basis={"type": "unknown"},
        shipping_delivery={"fob": "unknown"},
        p1_unknowns=[],
    )
    assert need is True
    assert why in {"no_usable_line_items", "award_unknown", "shipping_unknown"}


def test_conditional_pass2_runs_on_risk_unknowns(monkeypatch):
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "conditional")
    need, why = pass2_needed_after_pass1(
        forced=False,
        p1_data={},
        line_items=[{"description": "server", "quantity": "2"}],
        award_basis={"type": "per_line_item"},
        shipping_delivery={"fob": "destination"},
        p1_unknowns=[{"what": "Is a performance bond required?"}],
    )
    assert need is True
    assert why == "risk_unknown"
