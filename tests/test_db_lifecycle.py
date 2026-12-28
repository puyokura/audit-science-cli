from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db


def test_init_schema_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        assert app_id == config.APP_ID == 1095975753
        assert user_version == config.SCHEMA_VERSION == 1
        assert journal_mode.lower() == "wal"
        assert foreign_keys == 1
        assert busy_timeout == 5000

        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        assert {
            "papers",
            "findings",
            "findings_fts",
            "finding_details",
            "sync_state",
            "rate_limit_state",
        }.issubset(tables)
        state = db.get_sync_state(conn)
        assert state.coverage == "not_synced"
        rate_row = conn.execute(
            "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert rate_row is not None
        assert float(rate_row[0]) == 0.0
        assert float(rate_row[1]) == 0.0
    finally:
        conn.close()


def test_user_version_mismatch_backs_up_one_generation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker (value) VALUES ('old')")
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    conn = db.open_db(db_path)
    assert conn is not None
    backup_path = Path(f"{db_path}.bak")
    assert backup_path.exists()
    assert "Backed up" in capsys.readouterr().err
    assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
    assert db.get_sync_state(conn).coverage == "not_synced"
    conn.close()

    backup_conn = sqlite3.connect(str(backup_path))
    try:
        assert int(backup_conn.execute("PRAGMA user_version").fetchone()[0]) == 99
        assert backup_conn.execute("SELECT value FROM marker").fetchone()[0] == "old"
    finally:
        backup_conn.close()

    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA user_version = 98")
    conn.close()
    conn = db.open_db(db_path)
    assert conn is not None
    conn.close()
    backup_conn = sqlite3.connect(str(backup_path))
    try:
        assert int(backup_conn.execute("PRAGMA user_version").fetchone()[0]) == 98
    finally:
        backup_conn.close()


def test_foreign_database_is_untouched(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(str(foreign))
    conn.execute("PRAGMA application_id = 12345")
    conn.execute("CREATE TABLE other (value TEXT)")
    conn.execute("INSERT INTO other (value) VALUES ('keep')")
    conn.commit()
    conn.close()
    before = foreign.read_bytes()

    with pytest.raises(db.ForeignDatabaseError):
        db.open_db(foreign)
    assert foreign.read_bytes() == before
    assert not Path(f"{foreign}.bak").exists()

    not_sqlite = tmp_path / "not.sqlite"
    not_sqlite.write_bytes(b"this is not a sqlite database")
    not_before = not_sqlite.read_bytes()
    with pytest.raises(db.ForeignDatabaseError):
        db.open_db(not_sqlite)
    assert not_sqlite.read_bytes() == not_before
    assert not Path(f"{not_sqlite}.bak").exists()


def test_foreign_database_cli_exit_code_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(str(foreign))
    conn.execute("PRAGMA application_id = 777")
    conn.execute("CREATE TABLE other (value TEXT)")
    conn.commit()
    conn.close()
    before = foreign.read_bytes()
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(foreign))

    assert cli.main(["status"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"] == "foreign_database"
    assert foreign.read_bytes() == before
