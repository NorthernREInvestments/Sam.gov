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
        # Drain + UI share one process; tiny pools made page loads wait on
        # long funnel transactions. Keep overflow bounded.
        # idle_in_transaction_session_timeout: a stuck open txn previously
        # held AccessShareLock on users for 10+ minutes and froze the site
        # behind stacked ALTER TABLE / login SELECTs.
        _engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            connect_args={
                "options": "-c idle_in_transaction_session_timeout=30000 -c statement_timeout=120000"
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
