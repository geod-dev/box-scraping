from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(database_url: str, **kwargs: object) -> Engine:
    """Connection pool sized for the API (sync endpoints run in a thread pool) and the worker
    (one session per job thread): DB_POOL_SIZE (10) + DB_MAX_OVERFLOW (20) connections,
    recycled after DB_POOL_RECYCLE_SECONDS (1800), DB_POOL_TIMEOUT_SECONDS (30) to get one."""
    if not database_url.startswith("sqlite"):
        kwargs.setdefault("pool_size", int(os.environ.get("DB_POOL_SIZE", "10")))
        kwargs.setdefault("max_overflow", int(os.environ.get("DB_MAX_OVERFLOW", "20")))
        kwargs.setdefault("pool_recycle", int(os.environ.get("DB_POOL_RECYCLE_SECONDS", "1800")))
        kwargs.setdefault("pool_timeout", float(os.environ.get("DB_POOL_TIMEOUT_SECONDS", "30")))
    return create_engine(database_url, pool_pre_ping=True, future=True, **kwargs)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@contextmanager
def transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """One unit of work: commit on success, rollback on any exception."""
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
