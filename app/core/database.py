"""SQLAlchemy units of work and Alembic startup for the application database."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Iterator

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

_ROOT = Path(__file__).resolve().parents[2]
_DB_PATH = Path(os.environ.get("FLOATTRIP_DB_PATH") or _ROOT / "data" / "app.db")
_migration_lock = RLock()


def get_db_path() -> Path:
    return _DB_PATH


def configure_database(path: str | Path) -> None:
    global _DB_PATH
    _DB_PATH = Path(path)


@lru_cache(maxsize=16)
def _engine(path: Path) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Do not retain handles to temporary databases on Windows.
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
        poolclass=NullPool,
        connect_args={"timeout": 30, "check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")
        dbapi_connection.execute("PRAGMA busy_timeout=30000")

    return engine


def get_engine(path: str | Path | None = None) -> Engine:
    return _engine(Path(path or get_db_path()).resolve())


def init_db(path: str | Path | None = None) -> None:
    # Alembic's EnvironmentContext proxy is process-global.
    with _migration_lock:
        config = Config()
        config.set_main_option("script_location", "app:migrations")
        config.attributes["engine"] = get_engine(path)
        command.upgrade(config, "head")


@contextmanager
def get_session(path: str | Path | None = None, *, immediate: bool = False) -> Iterator[Session]:
    """Commit on success. Reserve SQLite's writer before read-modify-write operations."""
    with Session(get_engine(path), expire_on_commit=False) as session, session.begin():
        if immediate:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield session


class _LegacySession(Session):
    """Keep positional SQL and sqlite3.Row for older scripts and test fixtures."""

    def executemany(self, statement, parameters):
        return self.connection().exec_driver_sql(statement, list(parameters))

    def execute(self, statement, params=None, **kwargs):
        if isinstance(statement, str):
            cursor = self.connection().connection.driver_connection.cursor()
            cursor.row_factory = sqlite3.Row
            return cursor.execute(statement, () if params is None else params)
        return super().execute(statement, params, **kwargs)


@contextmanager
def get_conn(path: str | Path | None = None) -> Iterator[Session]:
    """Compatibility entry point. Application code uses get_session()."""
    with _LegacySession(get_engine(path), expire_on_commit=False) as session, session.begin():
        yield session
