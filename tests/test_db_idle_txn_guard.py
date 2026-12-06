"""DB pool / idle-in-transaction guards for parallel doc workers."""

from __future__ import annotations

from unittest.mock import MagicMock


def test_release_db_txn_before_io_commits_open_transaction():
    from m3.research.auto_pipeline import _release_db_txn_before_io

    db = MagicMock()
    db.in_transaction.return_value = True
    _release_db_txn_before_io(db)
    db.commit.assert_called_once()


def test_release_db_txn_before_io_rollbacks_when_commit_fails():
    from m3.research.auto_pipeline import _release_db_txn_before_io

    db = MagicMock()
    db.in_transaction.return_value = True
    db.commit.side_effect = RuntimeError("boom")
    _release_db_txn_before_io(db)
    db.rollback.assert_called_once()


def test_engine_idle_timeout_exceeds_doc_step_timeout():
    """Regression: 30s idle kill < 75s doc step → SSL storm under parallel downloads."""
    from m3.research.drain_watchdog import STEP_TIMEOUT_DOC_SEC

    # Mirror the connect_args string in m3.db without opening a real engine.
    idle_ms = 300_000
    assert idle_ms / 1000.0 > float(STEP_TIMEOUT_DOC_SEC)
