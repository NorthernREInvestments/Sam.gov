"""Test-suite guard: never run tests against the production database.

The local ``.env`` points at Railway Postgres. DB-backed tests create harness
rows and run schema checks, so they must use a local database instead. Set
``M3_TEST_DATABASE_URL`` to a disposable local DB to run them; otherwise they
skip (their fixtures skip when the database is unreachable).
"""

from __future__ import annotations

import os

_REMOTE_MARKERS = ("rlwy.net", "railway.internal", "railway.app")


def _guard_database_url() -> None:
    test_url = (os.getenv("M3_TEST_DATABASE_URL") or "").strip()
    if test_url:
        os.environ["DATABASE_URL"] = test_url
        return
    from m3.config import Settings

    url = (Settings().resolved_database_url() or "").lower()
    if any(m in url for m in _REMOTE_MARKERS) or not url:
        os.environ["DATABASE_URL"] = "postgresql://m3_test_guard@127.0.0.1:1/m3_test_guard"


_guard_database_url()
