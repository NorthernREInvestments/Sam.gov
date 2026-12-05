"""Phase 1 Sam Operations — service + HTTP workflow tests (synthetic data only)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from m3.security import effective_permissions, has_perm


def test_supplier_manager_cannot_touch_owner_controls():
    perms = effective_permissions("supplier_manager")
    assert "ops.workspace" in perms or "suppliers.write" in perms
    assert "suppliers.write" in perms
    assert "tasks.write" in perms
    assert "financing.propose" in perms
    assert "financing.approve" not in perms
    assert "settings.manage" not in perms
    assert "research.run" not in perms
    assert "users.manage" not in perms
    assert "opportunities.write" not in perms
    assert not has_perm("supplier_manager", None, "settings.manage")
    assert not has_perm("supplier_manager", None, "research.run")
    assert not has_perm("supplier_manager", None, "financing.approve")


def test_owner_has_ops_and_settings():
    assert has_perm("owner", None, "ops.workspace")
    assert has_perm("owner", None, "settings.manage")
    assert has_perm("owner", None, "research.run")


@pytest.fixture(scope="module")
def db_ready():
    try:
        from m3.bootstrap import init_database
        from m3.db import SessionLocal

        init_database()
        db = SessionLocal()
        db.execute(__import__("sqlalchemy").text("SELECT 1"))
        db.close()
        return True
    except Exception as exc:
        pytest.skip(f"database unavailable for Phase 1 ops tests: {exc}")


def _cleanup_harness_users(db):
    """Archive disposable harness accounts so re-runs do not litter Settings."""
    from m3.models import User

    rows = (
        db.query(User)
        .filter(
            User.is_primary_owner.is_(False),
            User.email.ilike("%@example.invalid"),
        )
        .all()
    )
    for u in rows:
        u.is_active = False
        u.team_status = "archived"
        u.pending_email = None
        db.add(u)
    if rows:
        db.commit()


def _cleanup_synthetic(db):
    from m3.models import (
        Supplier,
        SupplierActivity,
        SupplierApplication,
        SupplierApplicationEvent,
        SupplierCategoryLink,
        SupplierContact,
        Task,
    )

    syn = (
        db.query(Supplier)
        .filter(Supplier.data_origin == "phase1_synthetic")
        .all()
    )
    ids = [s.id for s in syn]
    if ids:
        apps = db.query(SupplierApplication).filter(SupplierApplication.supplier_id.in_(ids)).all()
        app_ids = [a.id for a in apps]
        if app_ids:
            db.query(SupplierApplicationEvent).filter(
                SupplierApplicationEvent.application_id.in_(app_ids)
            ).delete(synchronize_session=False)
        db.query(SupplierApplication).filter(SupplierApplication.supplier_id.in_(ids)).delete(
            synchronize_session=False
        )
        db.query(SupplierActivity).filter(SupplierActivity.supplier_id.in_(ids)).delete(
            synchronize_session=False
        )
        db.query(Task).filter(Task.supplier_id.in_(ids)).delete(synchronize_session=False)
        db.query(SupplierContact).filter(SupplierContact.supplier_id.in_(ids)).delete(
            synchronize_session=False
        )
        db.query(SupplierCategoryLink).filter(SupplierCategoryLink.supplier_id.in_(ids)).delete(
            synchronize_session=False
        )
        db.query(Supplier).filter(Supplier.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
    _cleanup_harness_users(db)


def test_ops_service_workflow(db_ready):
    from m3.db import SessionLocal
    from m3.models import SupplierActivity, SupplierApplication, Task, User
    from m3.ops import services as ops
    from m3.services import create_user, find_user_by_email

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        email = f"sam.ops.phase1.{uuid.uuid4().hex[:8]}@example.invalid"
        existing = find_user_by_email(db, email)
        if existing:
            sam = existing
        else:
            sam = create_user(
                db,
                email=email,
                full_name="Sam Ops Test",
                password="Phase1-Test-Password-OK",
                role="supplier_manager",
                actor=None,
            )
        owner = db.query(User).filter(User.role == "owner", User.is_active.is_(True)).first()

        cats = ops.list_active_categories(db)
        assert cats, "default categories should be seeded"

        unique = uuid.uuid4().hex[:8]
        name = f"PHASE1 SYNTHETIC Supply Co {unique}"
        sup, dups = ops.create_supplier(
            db,
            actor=sam,
            name=name,
            website=f"https://phase1-synth-{unique}.example.invalid",
            general_phone="555-0100",
            general_email=f"info-{unique}@phase1-synth.example.invalid",
            category_ids=[cats[0].id],
            data_origin="phase1_synthetic",
            force=True,
        )
        assert not dups
        assert str(sup.data_origin) == "phase1_synthetic"

        # Duplicate detection offers reuse (no silent merge)
        again, dups2 = ops.create_supplier(
            db,
            actor=sam,
            name=name,
            website=f"https://phase1-synth-{unique}.example.invalid",
            data_origin="phase1_synthetic",
            force=False,
        )
        assert dups2
        assert again.id == sup.id

        c1 = ops.add_contact(
            db, supplier=sup, actor=sam, name="Alex Sales", role="Sales", phone="555-0101", is_primary=True
        )
        c2 = ops.add_contact(
            db, supplier=sup, actor=sam, name="Casey Credit", role="Credit", email="credit@phase1-synth.example.invalid"
        )
        assert c1.is_primary and not c2.is_primary

        ops.log_activity(
            db,
            supplier=sup,
            actor=sam,
            activity_type="call",
            summary="Initial outreach — ask for credit application",
            outcome="Spoke with sales",
            next_action="Submit application",
            contact_id=c1.id,
            commit=True,
        )

        ops.update_supplier_terms(
            db,
            supplier=sup,
            actor=sam,
            fields={
                "net30_available": "unknown",
                "personal_guarantee_required": "unknown",
                "personal_credit_required": "no",
                "dropship_capability": "yes",
            },
        )
        db.refresh(sup)
        assert sup.personal_guarantee_required == "unknown"
        assert sup.personal_credit_required == "no"
        assert sup.net30_available == "unknown"

        app = ops.ensure_current_application(db, supplier=sup, actor=sam)
        ops.update_application_status(
            db,
            application=app,
            to_status="application_submitted",
            actor=sam,
            note="Submitted online",
            submitted_on=date.today(),
        )
        follow_due = date.today() + timedelta(days=3)
        task = ops.create_task(
            db,
            actor=sam,
            title="Call back for credit decision",
            due_on=follow_due,
            priority="high",
            category="follow_up",
            supplier_id=sup.id,
            contact_id=c1.id,
            assigned_to=sam.id,
        )
        stats = ops.dashboard_stats(db, user=sam)
        assert stats["pending_applications"] >= 1
        pri = ops.priority_tasks(db, user=sam, limit=50)
        assert any(t.id == task.id for t in pri)

        ops.complete_task(db, task=task, actor=sam)
        db.refresh(task)
        assert task.status == "completed"
        assert task.completed_at is not None
        # Completed task remains in history
        hist = db.query(Task).filter(Task.id == task.id).one()
        assert hist.status == "completed"
        acts = (
            db.query(SupplierActivity)
            .filter(SupplierActivity.supplier_id == sup.id, SupplierActivity.activity_type == "follow_up")
            .all()
        )
        assert any("completed" in (a.summary or "").lower() for a in acts)

        ops.update_application_status(
            db,
            application=app,
            to_status="approved",
            actor=sam,
            approved_credit_terms="Net 30",
            approved_limit=5000.0,
            last_response_on=date.today(),
        )
        db.refresh(app)
        assert app.status == "approved"
        stats2 = ops.dashboard_stats(db, user=sam)
        assert stats2["approved_accounts"] >= 1

        # Owner can see the same supplier activity
        if owner:
            seen = ops.search_suppliers(db, q=name, exclude_synthetic=False)
            assert any(s.id == sup.id for s in seen)
            # Owner dashboard includes the approved count
            ostats = ops.dashboard_stats(db, user=owner)
            assert ostats["approved_accounts"] >= 1

        # Denied suppliers are not deleted
        ops.update_application_status(
            db, application=app, to_status="denied", actor=sam, note="Need PG — declined for now"
        )
        still = db.get(__import__("m3.models", fromlist=["Supplier"]).Supplier, sup.id)
        assert still is not None
        assert still.record_status == "active"

    finally:
        try:
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()


def test_ops_http_workflow(db_ready):
    from m3.db import SessionLocal
    from m3.models import User
    from m3.ops import services as ops
    from m3.security import issue_session_token
    from m3.services import create_user, find_user_by_email
    from m3.config import get_settings

    from app import app

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        email = f"sam.http.phase1.{uuid.uuid4().hex[:8]}@example.invalid"
        sam = find_user_by_email(db, email) or create_user(
            db,
            email=email,
            full_name="Sam HTTP Test",
            password="Phase1-Test-Password-OK",
            role="supplier_manager",
            actor=None,
        )
        owner = db.query(User).filter(User.role == "owner", User.is_active.is_(True)).first()
        settings = get_settings()
        client = TestClient(app)

        # Unauthenticated → login
        r = client.get("/ops", follow_redirects=False)
        assert r.status_code in {303, 307}

        # Sam session
        client.cookies.set(
            settings.session_cookie,
            issue_session_token(str(sam.id), getattr(sam, "session_version", 1) or 1),
        )
        dash = client.get("/ops")
        assert dash.status_code == 200
        assert b"Sam" in dash.content or b"Operations" in dash.content

        # Sam cannot open research settings
        rs = client.get("/settings/research", follow_redirects=False)
        assert rs.status_code in {303, 307, 401, 403} or (
            rs.status_code == 200 and b"permission" in rs.content.lower()
        )
        # If redirected, must not land on editable research page with save for Sam
        if rs.status_code in {303, 307}:
            assert "/login" in rs.headers.get("location", "") or "/" in rs.headers.get("location", "")

        # Opportunities write path blocked
        opp = client.get("/opportunities", follow_redirects=False)
        assert opp.status_code in {303, 307}

        unique = uuid.uuid4().hex[:8]
        create = client.post(
            "/ops/suppliers/new",
            data={
                "name": f"PHASE1 HTTP SYNTH {unique}",
                "website": f"https://http-synth-{unique}.example.invalid",
                "general_phone": "555-0200",
                "general_email": f"http-{unique}@phase1.example.invalid",
                "force": "1",
            },
            follow_redirects=False,
        )
        assert create.status_code == 303
        loc = create.headers.get("location", "")
        assert "/ops/suppliers/" in loc
        supplier_id = loc.split("/ops/suppliers/")[1].split("?")[0]

        # Mark synthetic so cleanup finds it
        from m3.models import Supplier

        row = db.get(Supplier, uuid.UUID(supplier_id))
        assert row is not None
        row.data_origin = "phase1_synthetic"
        db.add(row)
        db.commit()

        cadd = client.post(
            f"/ops/suppliers/{supplier_id}/contacts",
            data={"name": "Pat Buyer", "role": "Purchasing", "phone": "555-0201", "is_primary": "1"},
            follow_redirects=False,
        )
        assert cadd.status_code == 303

        call = client.post(
            f"/ops/suppliers/{supplier_id}/activity",
            data={
                "activity_type": "call",
                "summary": "Monday call — call back Thursday",
                "outcome": "Will decide on terms",
                "schedule_followup": "1",
                "followup_due": (date.today() + timedelta(days=3)).isoformat(),
                "followup_title": "Thursday callback",
            },
            follow_redirects=False,
        )
        assert call.status_code == 303

        terms = client.post(
            f"/ops/suppliers/{supplier_id}/terms",
            data={
                "personal_guarantee_required": "no",
                "personal_credit_required": "unknown",
                "net30_available": "yes",
                "dropship_capability": "unknown",
            },
            follow_redirects=False,
        )
        assert terms.status_code == 303

        app_upd = client.post(
            f"/ops/suppliers/{supplier_id}/application",
            data={
                "status": "application_submitted",
                "submitted_on": date.today().isoformat(),
                "note": "Sent packet",
            },
            follow_redirects=False,
        )
        assert app_upd.status_code == 303

        dash2 = client.get("/ops")
        assert dash2.status_code == 200
        assert b"Thursday callback" in dash2.content or b"pending" in dash2.content.lower() or b"Tasks" in dash2.content

        # Complete follow-up from dashboard path
        from m3.models import Task

        task = (
            db.query(Task)
            .filter(Task.supplier_id == uuid.UUID(supplier_id), Task.status == "open")
            .order_by(Task.created_at.desc())
            .first()
        )
        assert task is not None
        done = client.post(
            f"/ops/tasks/{task.id}/done",
            data={"next": "/ops"},
            follow_redirects=False,
        )
        assert done.status_code == 303
        db.refresh(task)
        assert task.status == "completed"

        app_ok = client.post(
            f"/ops/suppliers/{supplier_id}/application",
            data={"status": "approved", "approved_credit_terms": "Net 30", "approved_limit": "2500"},
            follow_redirects=False,
        )
        assert app_ok.status_code == 303

        detail = client.get(f"/ops/suppliers/{supplier_id}")
        assert detail.status_code == 200
        assert b"approved" in detail.content.lower() or b"Approved" in detail.content

        # Owner can open the same record
        if owner:
            client.cookies.set(
                settings.session_cookie,
                issue_session_token(str(owner.id), getattr(owner, "session_version", 1) or 1),
            )
            od = client.get(f"/ops/suppliers/{supplier_id}")
            assert od.status_code == 200
            assert f"PHASE1 HTTP SYNTH {unique}".encode() in od.content

        # Empty / invalid
        client.cookies.set(
            settings.session_cookie,
            issue_session_token(str(sam.id), getattr(sam, "session_version", 1) or 1),
        )
        bad = client.post("/ops/suppliers/new", data={"name": ""}, follow_redirects=False)
        assert bad.status_code in {303, 400, 422}

    finally:
        try:
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()


def test_ops_routes_registered():
    from app import app

    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/ops" in paths or any(p and p.startswith("/ops") for p in paths)
    assert any(p == "/ops/suppliers" or (p or "").startswith("/ops/suppliers") for p in paths)
    assert any("/ops/tasks" in (p or "") for p in paths)


def _sam_client(db):
    """TestClient logged in as a fresh supplier_manager (Sam's role)."""
    from app import app
    from m3.config import get_settings
    from m3.security import issue_session_token
    from m3.services import create_user, find_user_by_email

    email = f"sam.template.{uuid.uuid4().hex[:8]}@example.invalid"
    sam = find_user_by_email(db, email) or create_user(
        db,
        email=email,
        full_name="Sam Template Test",
        password="Phase1-Test-Password-OK",
        role="supplier_manager",
        actor=None,
    )
    client = TestClient(app)
    client.cookies.set(
        get_settings().session_cookie,
        issue_session_token(str(sam.id), getattr(sam, "session_version", 1) or 1),
    )
    return client


def test_supplier_template_create_stores_all_sections(db_ready):
    from m3.db import SessionLocal
    from m3.models import Supplier, SupplierContact

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        client = _sam_client(db)
        unique = uuid.uuid4().hex[:8]
        create = client.post(
            "/ops/suppliers/new",
            data={
                "name": f"TEMPLATE SYNTH Supply {unique}",
                "website": f"https://template-{unique}.example.invalid",
                "general_phone": "555-0300",
                "general_email": f"hi-{unique}@example.invalid",
                "geo_coverage": "Nationwide",
                "brands": "Acme, Globex",
                "force": "1",
                # Primary contact section
                "contact_name": "Pat Buyer",
                "contact_role": "Purchasing",
                "contact_phone": "555-0301",
                "contact_email": f"pat-{unique}@example.invalid",
                "contact_preferred_method": "email",
                # Credit & payment terms section
                "net30_available": "yes",
                "net45_available": "unknown",
                "personal_guarantee_required": "no",
                "personal_credit_required": "no",
                "accepts_lender_direct_pay": "yes",
                "payment_terms": "Net 30",
                "approved_credit_limit": "2500",
                "minimum_order": "$100",
                "freight_arrangements": "Prepaid over $500",
            },
            follow_redirects=False,
        )
        assert create.status_code == 303
        supplier_id = create.headers["location"].split("/ops/suppliers/")[1].split("?")[0]
        row = db.get(Supplier, uuid.UUID(supplier_id))
        assert row is not None
        row.data_origin = "phase1_synthetic"
        db.add(row)
        db.commit()
        db.refresh(row)
        # Every template section landed on the stored record
        assert row.geo_coverage == "Nationwide"
        assert row.brands == ["Acme", "Globex"]
        assert row.net30_available == "yes"
        assert row.personal_guarantee_required == "no"
        assert row.accepts_lender_direct_pay == "yes"
        assert row.payment_terms == "Net 30"
        assert row.approved_credit_limit == 2500.0
        assert row.minimum_order == "$100"
        assert row.freight_arrangements == "Prepaid over $500"
        contact = (
            db.query(SupplierContact)
            .filter_by(supplier_id=row.id, is_primary=True)
            .one_or_none()
        )
        assert contact is not None
        assert contact.name == "Pat Buyer"
        assert contact.email == f"pat-{unique}@example.invalid"
        # ...and the record opens/edits on its detail page as before
        detail = client.get(f"/ops/suppliers/{supplier_id}")
        assert detail.status_code == 200
        assert b"Pat Buyer" in detail.content
        assert b"Net 30" in detail.content
    finally:
        try:
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()


def test_main_supplier_page_has_catalog_url_and_file_upload(db_ready):
    """Both catalog URL/login and price-list upload must appear on /suppliers/{id}."""
    from m3.db import SessionLocal
    from m3.models import Supplier

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        client = _sam_client(db)
        unique = uuid.uuid4().hex[:8]
        create = client.post(
            "/ops/suppliers/new",
            data={"name": f"CATALOG UI SYNTH {unique}", "force": "1"},
            follow_redirects=False,
        )
        assert create.status_code == 303
        sid = create.headers["location"].split("/ops/suppliers/")[1].split("?")[0]
        row = db.get(Supplier, uuid.UUID(sid))
        row.data_origin = "phase1_synthetic"
        db.add(row)
        db.commit()

        page = client.get(f"/suppliers/{sid}")
        assert page.status_code == 200
        body = page.text
        assert 'name="catalog_url"' in body
        assert 'name="catalog_login_required"' in body
        assert 'action="/suppliers/' in body and "/catalog-access" in body
        assert 'name="file"' in body
        assert 'enctype="multipart/form-data"' in body
        assert "Catalog on file" in body

        save = client.post(
            f"/suppliers/{sid}/catalog-access",
            data={
                "catalog_url": f"https://ui-{unique}.example.invalid/cat",
                "catalog_login_required": "1",
                "catalog_username": "sam-ui",
                "catalog_password": "ui-secret",
            },
            follow_redirects=False,
        )
        assert save.status_code == 303
        assert "flash=" in (save.headers.get("location") or "")
        db.refresh(row)
        assert row.catalog_url.endswith("/cat")
        assert row.catalog_login_required is True
        assert row.catalog_username == "sam-ui"
        assert row.catalog_password == "ui-secret"

        after = client.get(f"/suppliers/{sid}?flash=Catalog%20access%20saved.&flash_kind=ok")
        assert after.status_code == 200
        assert "Online catalog saved" in after.text
        assert f"https://ui-{unique}.example.invalid/cat" in after.text
        assert "Open catalog site" in after.text

        browse = client.get(f"/suppliers/{sid}/catalog")
        assert browse.status_code == 200
        assert "Online catalog:" in browse.text

        ops = client.get(f"/ops/suppliers/{sid}?tab=products")
        assert ops.status_code == 200
        assert 'name="catalog_url"' in ops.text
        assert 'name="file"' in ops.text
        assert f'action="/suppliers/{sid}/catalogs"' in ops.text
        assert "Catalog on file" in ops.text
        assert "Open catalog site" in ops.text

        hub = client.get("/suppliers/catalogs")
        assert hub.status_code == 200
        assert "Suppliers with catalogs" in hub.text
        assert row.name in hub.text
        assert "Open site" in hub.text
        # Sam (supplier_manager) must be able to upload price-list files.
        assert has_perm("supplier_manager", None, "catalogs.write")
        assert has_perm("supplier_manager", None, "catalogs.read")

        api = client.post(
            f"/suppliers/{sid}/api-access",
            data={
                "api_enabled": "1",
                "api_key": f"test-key-{unique}",
                "api_secret": f"test-secret-{unique}",
                "api_base_url": "https://api.example.invalid",
                "api_account_id": "acct-1",
                "api_notes": "generic distributor test",
            },
            follow_redirects=False,
        )
        assert api.status_code == 303
        db.refresh(row)
        assert row.api_enabled is True
        assert row.api_key == f"test-key-{unique}"
        assert row.api_secret == f"test-secret-{unique}"
        assert row.api_base_url.startswith("https://")
        assert row.api_configured_at is not None
        assert row.api_last_check is not None
        detail = client.get(f"/suppliers/{sid}")
        assert "Supplier API configured" in detail.text or "API key on file" in detail.text
    finally:
        try:
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()


def test_supplier_catalog_url_and_optional_login(db_ready):
    """Catalog section: URL always stored; credentials only when checkbox on."""
    from m3.db import SessionLocal
    from m3.models import Supplier

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        client = _sam_client(db)
        unique = uuid.uuid4().hex[:8]
        create = client.post(
            "/ops/suppliers/new",
            data={
                "name": f"CATALOG SYNTH Supply {unique}",
                "force": "1",
                "catalog_url": f"https://catalog-{unique}.example.invalid/pricing",
                "catalog_login_required": "1",
                "catalog_username": "sam@m3supply.example",
                "catalog_password": "synthetic-secret",
            },
            follow_redirects=False,
        )
        assert create.status_code == 303
        sid = create.headers["location"].split("/ops/suppliers/")[1].split("?")[0]
        row = db.get(Supplier, uuid.UUID(sid))
        row.data_origin = "phase1_synthetic"
        db.add(row)
        db.commit()
        db.refresh(row)
        assert row.catalog_url.endswith("/pricing")
        assert row.catalog_login_required is True
        assert row.catalog_username == "sam@m3supply.example"
        assert row.catalog_password == "synthetic-secret"

        unique2 = uuid.uuid4().hex[:8]
        create2 = client.post(
            "/ops/suppliers/new",
            data={
                "name": f"CATALOG SYNTH NOLOGIN {unique2}",
                "force": "1",
                "catalog_url": f"https://open-{unique2}.example.invalid/cat",
                # checkbox off: stray credential values must not be stored
                "catalog_username": "should-not-save",
                "catalog_password": "should-not-save",
            },
            follow_redirects=False,
        )
        assert create2.status_code == 303
        sid2 = create2.headers["location"].split("/ops/suppliers/")[1].split("?")[0]
        row2 = db.get(Supplier, uuid.UUID(sid2))
        row2.data_origin = "phase1_synthetic"
        db.add(row2)
        db.commit()
        db.refresh(row2)
        assert row2.catalog_url.endswith("/cat")
        assert row2.catalog_login_required is False
        assert row2.catalog_username is None and row2.catalog_password is None
    finally:
        try:
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()


def test_financing_template_create_and_profile_edit(db_ready):
    from m3.db import SessionLocal
    from m3.models import FinancingProgram, Supplier, SupplierContact

    db = SessionLocal()
    try:
        _cleanup_synthetic(db)
        client = _sam_client(db)
        unique = uuid.uuid4().hex[:8]
        create = client.post(
            "/ops/financing/new",
            data={
                "name": f"TEMPLATE SYNTH Capital {unique}",
                "website": f"https://fin-{unique}.example.invalid",
                "organization_kind": "financing",
                "general_phone": "555-0400",
                "general_email": f"loans-{unique}@example.invalid",
                "company_description": "PO financing for resellers",
                "business_address": "1 Main St",
                "force": "1",
                # First program + terms section
                "program_name": "PO financing for resellers",
                "financing_type": "po_financing",
                "personal_guarantee_required": "no",
                "personal_credit_check_required": "unknown",
                "startup_companies_accepted": "yes",
                "direct_supplier_payment_supported": "yes",
                "minimum_financing_amount": "5000",
                "maximum_financing_amount": "250000",
                "minimum_gross_margin_pct": "20",
                # Primary contact
                "contact_name": "Lee Lender",
                "contact_phone": "555-0401",
            },
            follow_redirects=False,
        )
        assert create.status_code == 303
        org_id = create.headers["location"].split("/ops/financing/")[1].split("?")[0]
        org = db.get(Supplier, uuid.UUID(org_id))
        assert org is not None
        org.data_origin = "phase1_synthetic"
        db.add(org)
        db.commit()
        db.refresh(org)
        assert org.business_address == "1 Main St"
        assert org.company_description == "PO financing for resellers"
        prog = db.query(FinancingProgram).filter_by(provider_id=org.id).one_or_none()
        assert prog is not None
        assert prog.name == "PO financing for resellers"
        assert prog.financing_type == "po_financing"
        assert prog.terms["personal_guarantee_required"] == "no"
        assert prog.terms["startup_companies_accepted"] == "yes"
        assert prog.terms["direct_supplier_payment_supported"] == "yes"
        assert prog.terms["minimum_financing_amount"] == 5000.0
        contact = (
            db.query(SupplierContact).filter_by(supplier_id=org.id, is_primary=True).one_or_none()
        )
        assert contact is not None and contact.name == "Lee Lender"

        # Editable afterward: company info + program name/terms saves
        upd = client.post(
            f"/ops/financing/{org_id}/profile",
            data={
                "name": org.name,
                "website": org.website or "",
                "organization_kind": "financing",
                "company_description": "Updated description",
                "general_phone": "555-0499",
                "general_email": org.general_email or "",
                "business_address": "2 Oak Ave",
                "relationship_status": "contacted",
            },
            follow_redirects=False,
        )
        assert upd.status_code == 303
        db.refresh(org)
        assert org.general_phone == "555-0499"
        assert org.company_description == "Updated description"
        assert org.business_address == "2 Oak Ave"
        assert org.relationship_status == "contacted"

        terms = client.post(
            f"/ops/financing/{org_id}/programs/{prog.id}/terms",
            data={
                "program_name": "PO financing (renamed)",
                "personal_guarantee_required": "no",
                "personal_credit_check_required": "no",
                "startup_companies_accepted": "yes",
            },
            follow_redirects=False,
        )
        assert terms.status_code == 303
        db.refresh(prog)
        assert prog.name == "PO financing (renamed)"

        detail = client.get(f"/ops/financing/{org_id}")
        assert detail.status_code == 200
        assert b"555-0499" in detail.content
        assert b"Lee Lender" in detail.content
    finally:
        try:
            from m3.models import FinancingProgram as _FP

            db.query(_FP).filter(
                _FP.provider_id.in_(
                    db.query(Supplier.id).filter(Supplier.data_origin == "phase1_synthetic")
                )
            ).delete(synchronize_session=False)
            db.commit()
            _cleanup_synthetic(db)
        except Exception:
            pass
        db.close()
