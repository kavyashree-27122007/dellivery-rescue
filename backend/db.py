"""Database engine, session factory, and FastAPI dependency helpers.

Uses SQLite locally by default (`sqlite:///./dellivery_rescue.db`) and switches
cleanly to Postgres when `DATABASE_URL` points to a Postgres instance.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

DEFAULT_DATABASE_URL = "sqlite:///./dellivery_rescue.db"
DATABASE_URL: str = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL).strip() or DEFAULT_DATABASE_URL


class Base(DeclarativeBase):
    """Shared declarative base for all SQLAlchemy ORM models."""


def _build_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine tuned for SQLite locally or Postgres in prod."""
    is_sqlite = database_url.startswith("sqlite")
    connect_args: dict[str, Any] = {"check_same_thread": False} if is_sqlite else {}

    eng = create_engine(
        database_url,
        connect_args=connect_args,
        pool_pre_ping=not is_sqlite,
        future=True,
    )

    if is_sqlite:

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON;")
            # WAL improves concurrent reads while the Ops Console polls during writes.
            # Skip for in-memory SQLite where WAL is unsupported.
            if ":memory:" not in database_url:
                cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.close()

    return eng


engine: Engine = _build_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def init_db(target_engine: Engine | None = None) -> None:
    """Create all declared tables if they do not already exist."""
    # Import models so metadata is populated before create_all.
    from backend import models  # noqa: F401

    Base.metadata.create_all(bind=target_engine or engine)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
