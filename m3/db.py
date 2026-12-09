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
        # Drain + UI share one process. Pool must cover parallel free/doc workers
        # (env-tunable). Kill idle-in-txn just above STEP_TIMEOUT_DOC_SEC (~75s):
        # 30s was too short (SSL storm); 5m starved /healthz + UI.
        import os

        def _pool_int(name: str, default: int, *, lo: int, hi: int) -> int:
            raw = (os.getenv(name) or "").strip()
            try:
                n = int(float(raw)) if raw else default
            except ValueError:
                n = default
            return max(lo, min(hi, n))

        pool_size = _pool_int("M3_DB_POOL_SIZE", 40, lo=5, hi=80)
        max_overflow = _pool_int("M3_DB_MAX_OVERFLOW", 40, lo=0, hi=80)
        _engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_recycle=180,
            pool_timeout=10,
            connect_args={
                "options": "-c idle_in_transaction_session_timeout=90000 -c statement_timeout=120000",
                # Railway proxy drops idle SSL sockets silently; without keepalives a
                # read on a dead socket blocks forever (wedged the budget lock).
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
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
