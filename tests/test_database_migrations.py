"""Application sessions and upgrades of unversioned SQLite databases."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.core.database import get_engine, get_session, init_db
from app.core.db_models import Base, Itinerary, RunEvent, User

ROOT = Path(__file__).resolve().parents[1]


def test_fresh_database_matches_metadata(tmp_path):
    path = tmp_path / "nested" / "app.db"
    init_db(path)
    engine = get_engine(path)
    assert set(sa.inspect(engine).get_table_names()) == set(Base.metadata.tables) | {
        "alembic_version"
    }
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["engine"] = engine
    command.check(config)


def test_session_rollback_and_foreign_keys(tmp_path):
    path = tmp_path / "session.db"
    init_db(path)
    with pytest.raises(sa.exc.IntegrityError):
        with get_session(path, immediate=True) as session:
            session.add(User(id="a", username="a", password_hash="hash", created_at="now"))
            session.flush()
            session.add(
                Itinerary(id="i", user_id="missing", query="test", plan_json="{}", created_at="now")
            )
    with get_session(path) as session:
        assert session.get(User, "a") is None
        assert session.scalar(sa.text("PRAGMA foreign_keys")) == 1
        assert session.scalar(sa.text("PRAGMA journal_mode")) == "wal"


def test_legacy_check_upgrade_preserves_dependent_events(tmp_path):
    path = tmp_path / "runs.db"
    init_db(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE alembic_version")
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()[0]
        conn.execute("DROP TABLE runs")
        conn.execute(ddl.replace(", 'spot_tips'", ""))
        conn.execute("INSERT INTO users VALUES ('u','owner','hash','now')")
        conn.execute("""INSERT INTO runs(id,user_id,kind,status,concurrency_key,request_snapshot_json,
                     created_at,queued_at,updated_at)
                     VALUES ('r','u','chat','queued','key','{}','now','now','now')""")
        conn.execute("""INSERT INTO run_events(id,run_id,sequence,kind,payload_json,created_at)
                     VALUES ('e','r',1,'custom','{}','now')""")
    init_db(path)
    init_db(path)
    with get_session(path) as session:
        assert session.get(RunEvent, "e").run_id == "r"
        session.execute(sa.text("UPDATE runs SET kind='spot_tips' WHERE id='r'"))
        assert session.execute(sa.text("PRAGMA foreign_key_check")).first() is None


def test_failed_upgrade_does_not_stamp_or_partially_modify_database(tmp_path):
    path = tmp_path / "invalid.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE users(id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE orphans(owner TEXT REFERENCES users(id))")
        conn.execute("INSERT INTO orphans VALUES ('absent')")
    with pytest.raises(RuntimeError, match="foreign key check"):
        init_db(path)
    assert set(sa.inspect(get_engine(path)).get_table_names()) == {"users", "orphans"}
