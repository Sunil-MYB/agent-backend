"""Sync SQLAlchemy engine. The API and the voice agent share DATABASE_URL."""
import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

_engine = None
_Session: sessionmaker[Session] | None = None


def enabled() -> bool:
    return bool(os.getenv("DATABASE_URL", "").strip())


def database_url() -> str:
    url = os.environ["DATABASE_URL"].strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def engine():
    global _engine, _Session
    if _engine is None:
        _engine = create_engine(
            database_url(),
            pool_pre_ping=True,
            connect_args={"connect_timeout": 3},
        )
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope():
    if _Session is None:
        engine()
    assert _Session is not None
    db = _Session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
