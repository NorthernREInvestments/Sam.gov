"""Ops navigation / UX structure tests (no browser)."""

from pathlib import Path

from m3.ops.financing_router import router as fin_router
from m3.ops.router import router as ops_router
from m3.security import has_perm

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "m3" / "web" / "templates" / "ops"


def _paths(router):
    out = set()
    for r in router.routes:
        p = getattr(r, "path", None)
        if p:
            out.add(p)
    return out


def test_route_paths_cover_workflows():
    ops_paths = {getattr(r, "path", "") for r in ops_router.routes}
    fin_paths = {getattr(r, "path", "") for r in fin_router.routes}
    all_paths = ops_paths | fin_paths
    for needed in (
        "/ops",
        "/ops/suppliers",
        "/ops/suppliers/{supplier_id}",
        "/ops/tasks",
        "/ops/applications",
        "/ops/financing",
        "/ops/financing/{org_id}",
        "/ops/fulfillment",
        "/ops/opportunities/{opportunity_id}/fulfillment",
        "/ops/suppliers/{supplier_id}/match",
        "/ops/financing/{org_id}/match",
    ):
        assert needed in all_paths, f"missing {needed} in {sorted(all_paths)}"


def test_subnav_labels():
    text = (TEMPLATES / "_subnav.html").read_text(encoding="utf-8")
    for label in ("Overview", "Suppliers", "Financing", "Opportunities", "Applications", "Follow-ups"):
        assert label in text


def test_supplier_profile_tabs():
    text = (TEMPLATES / "supplier_detail.html").read_text(encoding="utf-8")
    for tab in (
        'data-ops-tab="overview"',
        'data-ops-tab="contacts"',
        'data-ops-tab="products"',
        'data-ops-tab="credit"',
        'data-ops-tab="notes"',
        'data-ops-tab="applications"',
        'data-ops-tab="matching"',
    ):
        assert tab in text
    assert "Personal guarantee" in text or "personal_guarantee" in text
    assert "UNKNOWN" in text


def test_financing_profile_tabs():
    text = (TEMPLATES / "financing_detail.html").read_text(encoding="utf-8")
    for tab in (
        'data-ops-tab="overview"',
        'data-ops-tab="programs"',
        'data-ops-tab="requirements"',
        'data-ops-tab="contacts"',
        'data-ops-tab="notes"',
        'data-ops-tab="applications"',
        'data-ops-tab="connections"',
    ):
        assert tab in text
    assert "not</strong> M3 available credit" in text or "not M3 available credit" in text or "not</strong> M3" in text


def test_fulfillment_tabs():
    text = (TEMPLATES / "opportunity_fulfillment.html").read_text(encoding="utf-8")
    for tab in (
        'data-ops-tab="overview"',
        'data-ops-tab="suppliers"',
        'data-ops-tab="financing"',
        'data-ops-tab="profit"',
        'data-ops-tab="requirements"',
        'data-ops-tab="notes"',
    ):
        assert tab in text
    assert "PRELIMINARY" in text or "UNCONFIRMED" in text


def test_ops_js_and_css_present():
    assert (ROOT / "m3" / "web" / "static" / "ops.js").is_file()
    css = (ROOT / "m3" / "web" / "static" / "app.css").read_text(encoding="utf-8")
    assert ".ops-tabs" in css


def test_sam_permissions_unchanged_for_approvals():
    assert has_perm("supplier_manager", None, "ops.workspace")
    assert has_perm("supplier_manager", None, "financing.propose")
    assert not has_perm("supplier_manager", None, "financing.approve")
    assert not has_perm("supplier_manager", None, "company_finance.write")
