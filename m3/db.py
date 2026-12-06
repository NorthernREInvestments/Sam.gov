"""SQLAlchemy engine and session helpers."""

from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from m3.config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal = None


def get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        url = get_settings().resolved_database_url()
        if not url:
            raise RuntimeError("DATABASE_URL is required")
        # Drain + UI share one process. Doc/free workers fan out heavily, so the
        # pool must cover concurrent sessions (not starve at ~30 and SSL-kill).
        # idle_in_transaction_session_timeout must exceed STEP_TIMEOUT_DOC_SEC
        # (~75s): holding a txn open across SAM/portal HTTP used to hit the old
        # 30s kill → OperationalError/PendingRollbackError storm (365/366 "errors").
        # Still capped (5m) so a truly stuck UI txn cannot freeze the site again.
        _engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=25,
            max_overflow=55,
            pool_recycle=300,
            connect_args={
                "options": "-c idle_in_transaction_session_timeout=300000 -c statement_timeout=120000"
            },
        )
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return _engine


def SessionLocal() -> Session:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        # close() returns the connection to the pool after rollback of any
        # open transaction — critical so idle-in-transaction cannot linger.
        db.close()


def ping_db() -> bool:
    eng = get_engine()
    with eng.connect() as conn:
        conn.execute(text("SELECT 1"))
    return True
