"""Current-schema reads must not take a migration writer lock."""
import sqlite3

import pytest

from app.services import storage


def test_current_schema_read_does_not_migrate_or_need_writer_lock(tmp_path,monkeypatch):
    path=tmp_path/"current.db"
    monkeypatch.setenv("DATABASE_PATH",str(path))
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    with storage.connect():
        pass
    def unexpected(_):
        pytest.fail("Current schema should not take migration lock")
    monkeypatch.setattr(storage,"_migrate",unexpected)
    writer=sqlite3.connect(path,timeout=1)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with storage.connect() as db:
            assert db.execute("SELECT COUNT(*) AS n FROM routepilot_schema_migrations").fetchone()["n"]==storage.SCHEMA_VERSION
    finally:
        writer.rollback()
        writer.close()


def test_replaced_database_is_checked_again(tmp_path,monkeypatch):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    for name in ("first.db","second.db"):
        monkeypatch.setenv("DATABASE_PATH",str(tmp_path/name))
        with storage.connect() as db:
            assert db.execute("SELECT MAX(version) AS v FROM routepilot_schema_migrations").fetchone()["v"]==storage.SCHEMA_VERSION
    with sqlite3.connect(tmp_path/"second.db") as raw:
        raw.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)",(storage.SCHEMA_VERSION+1,))
    with pytest.raises(RuntimeError,match="Unsupported"):
        with storage.connect():
            pass
