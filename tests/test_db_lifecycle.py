from __future__ import annotations

import errno
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable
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


def test_zero_byte_db_with_create_false_is_untouched(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    db_path.touch()
    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns

    assert db.open_db(db_path, create=False) is None
    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert db_path.stat().st_size == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["empty.db"]


def test_headerless_sqlite_db_with_create_false_returns_none(tmp_path: Path) -> None:
    db_path = tmp_path / "headerless.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE scratch (value TEXT)")
    conn.execute("DROP TABLE scratch")
    conn.commit()
    conn.close()
    assert db_path.stat().st_size > 0
    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns

    assert db.open_db(db_path, create=False) is None
    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert not Path(f"{db_path}.bak").exists()


def test_zero_byte_db_with_create_true_is_initialized(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    db_path.touch()

    conn = db.open_db(db_path, create=True)
    assert conn is not None
    try:
        assert int(conn.execute("PRAGMA application_id").fetchone()[0]) == config.APP_ID
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == config.SCHEMA_VERSION
        assert db.get_sync_state(conn).coverage == "not_synced"
    finally:
        conn.close()
    assert not Path(f"{db_path}.bak").exists()


def test_schema_version_mismatch_create_false_raises_and_preserves_files(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "versioned.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker (value) VALUES ('keep')")
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    backup_path = Path(f"{db_path}.bak")
    backup_path.write_bytes(b"previous backup")
    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns
    backup_mtime_before = backup_path.stat().st_mtime_ns

    with pytest.raises(db.SchemaVersionError) as exc_info:
        db.open_db(db_path, create=False)
    assert exc_info.value.current_version == 99
    assert exc_info.value.expected_version == config.SCHEMA_VERSION

    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert backup_path.read_bytes() == b"previous backup"
    assert backup_path.stat().st_mtime_ns == backup_mtime_before


def test_schema_version_mismatch_create_false_without_existing_bak(tmp_path: Path) -> None:
    db_path = tmp_path / "versioned-no-bak.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA user_version = 42")
    conn.close()
    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns
    entries_before = sorted(p.name for p in tmp_path.iterdir())

    with pytest.raises(db.SchemaVersionError):
        db.open_db(db_path, create=False)
    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert not Path(f"{db_path}.bak").exists()
    after = set(p.name for p in tmp_path.iterdir())
    allowed_sidecars = {f"{db_path.name}-wal", f"{db_path.name}-shm"}
    assert after - set(entries_before) <= allowed_sidecars


def test_missing_required_table_raises_index_schema_error_for_create_false(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "incomplete.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("DROP TABLE sync_state")
    conn.close()
    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    assert not Path(f"{db_path}.bak").exists()

    # create=True treats missing required tables as corruption and rebuilds via .bak.
    recreated = db.open_db(db_path, create=True)
    assert recreated is not None
    try:
        assert db.get_sync_state(recreated).coverage == "not_synced"
    finally:
        recreated.close()
    assert Path(f"{db_path}.bak").exists()


def test_valid_db_create_false_reads_sync_state_without_modifying_files(
    tmp_path: Path,
) -> None:
    filename = "index #%日本語.db" if sys.platform == "win32" else "index ?#%日本語.db"
    db_path = tmp_path / "escaped dir" / filename
    rw_conn = db.open_db(db_path)
    assert rw_conn is not None
    rw_conn.execute(
        "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', snapshot_as_of = ? "
        "WHERE singleton = 1",
        ("2026-01-02T03:04:05+00:00",),
    )
    rw_conn.close()

    before = db_path.read_bytes()
    mtime_before = db_path.stat().st_mtime_ns
    dir_before = sorted(p.name for p in db_path.parent.iterdir())

    ro_conn = db.open_db(db_path, create=False)
    assert ro_conn is not None
    try:
        state = db.get_sync_state(ro_conn)
        assert state.coverage == "public_list_snapshot_as_of"
        assert state.snapshot_as_of == "2026-01-02T03:04:05+00:00"
        busy_timeout = int(ro_conn.execute("PRAGMA busy_timeout").fetchone()[0])
        foreign_keys = int(ro_conn.execute("PRAGMA foreign_keys").fetchone()[0])
        assert busy_timeout == 5000
        assert foreign_keys == 1
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute(
                "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
                "VALUES ('x', 'x', 'now', 'now')"
            )
    finally:
        ro_conn.close()

    assert db_path.read_bytes() == before
    assert db_path.stat().st_mtime_ns == mtime_before
    after = set(p.name for p in db_path.parent.iterdir())
    allowed_sidecars = {f"{db_path.name}-wal", f"{db_path.name}-shm"}
    assert after - set(dir_before) <= allowed_sidecars


def test_foreign_database_with_create_false_raises_and_is_untouched(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign-ro.db"
    conn = sqlite3.connect(str(foreign))
    conn.execute("PRAGMA application_id = 999")
    conn.execute("CREATE TABLE other (value TEXT)")
    conn.commit()
    conn.close()
    before = foreign.read_bytes()
    mtime_before = foreign.stat().st_mtime_ns

    with pytest.raises(db.ForeignDatabaseError):
        db.open_db(foreign, create=False)
    assert foreign.read_bytes() == before
    assert foreign.stat().st_mtime_ns == mtime_before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_readonly_file_and_directory_are_readable(tmp_path: Path) -> None:
    readonly_dir = tmp_path / "readonly"
    db_path = readonly_dir / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.close()
    os.chmod(db_path, 0o444)
    os.chmod(readonly_dir, 0o555)
    try:
        ro_conn = db.open_db(db_path, create=False)
        assert ro_conn is not None
        try:
            assert db.get_sync_state(ro_conn).coverage == "not_synced"
        finally:
            ro_conn.close()
    finally:
        os.chmod(readonly_dir, 0o755)
        os.chmod(db_path, 0o644)


def test_directory_path_is_reported_as_access_error(tmp_path: Path) -> None:
    with pytest.raises(db.IndexAccessError):
        db.open_db(tmp_path, create=False)
    with pytest.raises(db.IndexAccessError):
        db.open_db(tmp_path, create=True)


def test_readonly_connection_sees_concurrent_writer_updates(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.close()
    ro_conn = db.open_db(db_path, create=False)
    assert ro_conn is not None
    rw_conn = db.open_db(db_path, create=True)
    assert rw_conn is not None
    try:
        rw_conn.execute(
            "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', snapshot_as_of = ? "
            "WHERE singleton = 1",
            ("2026-01-02T03:04:05.000000Z",),
        )
        assert db.get_sync_state(ro_conn).coverage == "public_list_snapshot_as_of"
    finally:
        ro_conn.close()
        rw_conn.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_database_and_lock_permissions_ignore_umask(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        db_path = tmp_path / "private" / "index.db"
        conn = db.open_db(db_path)
        assert conn is not None
        conn.close()
        assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        init_lock = Path(f"{db_path}.init.lock")
        assert init_lock.exists()
        assert stat.S_IMODE(init_lock.stat().st_mode) == 0o600
        assert not Path(f"{db_path}.lock").exists()
    finally:
        os.umask(old_umask)


def test_concurrent_schema_mismatch_backup_preserves_old_database(tmp_path: Path) -> None:
    db_path = tmp_path / "versioned.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker (value) VALUES ('old')")
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            opened = db.open_db(db_path, create=True)
            assert opened is not None
            opened.close()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []
    backup = sqlite3.connect(str(Path(f"{db_path}.bak")))
    try:
        assert backup.execute("SELECT value FROM marker").fetchone()[0] == "old"
        assert int(backup.execute("PRAGMA user_version").fetchone()[0]) == 99
    finally:
        backup.close()


def test_concurrent_empty_database_initialization_is_serialized(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    empty = sqlite3.connect(str(db_path))
    empty.execute("PRAGMA application_id = 0")
    empty.close()
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            opened = db.open_db(db_path, create=True)
            assert opened is not None
            assert db.get_sync_state(opened).coverage == "not_synced"
            opened.close()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []
    assert not Path(f"{db_path}.bak").exists()


def _install_fake_msvcrt(monkeypatch: pytest.MonkeyPatch, locking: Callable[..., None]) -> None:
    fake_msvcrt = type(
        "_FakeMsvcrt", (), {"LK_NBLCK": 1, "LK_UNLCK": 0, "locking": staticmethod(locking)}
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(sys, "platform", "win32")


def test_win32_create_lock_raises_non_contention_immediately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[int] = []

    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        calls.append(mode)
        raise OSError(errno.EINVAL, "Invalid argument")

    _install_fake_msvcrt(monkeypatch, fake_locking)
    monkeypatch.setattr(db, "INIT_LOCK_TIMEOUT_SEC", 0.2)

    with pytest.raises(OSError) as exc_info:
        with db._create_lock(tmp_path / "index.db"):
            pytest.fail("lock body must not run when locking fails")
    assert exc_info.value.errno == errno.EINVAL
    assert calls == [1]


def test_win32_create_lock_retries_contention_and_unlocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    modes: list[int] = []

    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        modes.append(mode)
        if mode == 1 and len(modes) <= 2:

            class _ContendedError(OSError):
                def __init__(self) -> None:
                    super().__init__(errno.EACCES, "Permission denied")
                    self.winerror = 33

            exc = _ContendedError()
            raise exc

    _install_fake_msvcrt(monkeypatch, fake_locking)

    with db._create_lock(tmp_path / "index.db"):
        pass
    assert modes == [1, 1, 1, 0]


def test_win32_create_lock_times_out_on_persistent_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    _install_fake_msvcrt(monkeypatch, fake_locking)
    monkeypatch.setattr(db, "INIT_LOCK_TIMEOUT_SEC", 0.12)

    with pytest.raises(TimeoutError):
        with db._create_lock(tmp_path / "index.db"):
            pytest.fail("lock body must not run on timeout")


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions",
)
def test_readonly_directory_with_uncheckpointed_wal_raises_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_db = source_dir / "index.db"
    conn = db.open_db(source_db)
    assert conn is not None
    conn.execute(
        "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', "
        "snapshot_as_of = '2026-01-02T03:04:05+00:00' WHERE singleton = 1"
    )
    conn.close()

    reader = sqlite3.connect(str(source_db))
    reader.execute("BEGIN")
    reader.execute("SELECT local_active_total FROM sync_state").fetchone()
    writer = sqlite3.connect(str(source_db))
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute(
        "UPDATE sync_state SET coverage = 'not_synced', snapshot_as_of = NULL WHERE singleton = 1"
    )
    writer.commit()
    writer.close()

    wal_path = Path(f"{source_db}-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    ro_db = readonly_dir / "index.db"
    shutil.copy2(source_db, ro_db)
    shutil.copy2(wal_path, Path(f"{ro_db}-wal"))
    reader.close()

    os.chmod(ro_db, 0o444)
    os.chmod(readonly_dir, 0o555)
    try:
        with pytest.raises(db.IndexAccessError):
            db.open_db(ro_db, create=False)
        monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(ro_db))
        assert cli.main(["status"]) == 1
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"
    finally:
        os.chmod(readonly_dir, 0o755)
        os.chmod(ro_db, 0o644)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions",
)
def test_readonly_database_with_hot_journal_raises_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    journal_path = Path(f"{db_path}-journal")
    journal_path.write_bytes(b"hot journal bytes")
    os.chmod(db_path, 0o444)
    os.chmod(journal_path, 0o444)
    os.chmod(tmp_path, 0o555)
    try:
        with pytest.raises(db.IndexAccessError):
            db.open_db(db_path, create=False)
        monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
        assert cli.main(["status"]) == 1
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"
    finally:
        os.chmod(tmp_path, 0o755)
        os.chmod(db_path, 0o644)
        os.chmod(journal_path, 0o644)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions",
)
def test_zero_byte_readonly_database_returns_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "readonly.db"
    db_path.write_bytes(b"")
    os.chmod(db_path, 0o400)
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    try:
        assert cli.main(["sync-index"]) == 1
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"
    finally:
        os.chmod(db_path, 0o644)


def test_missing_column_database_returns_invalid_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "missing-column.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("ALTER TABLE findings DROP COLUMN title")
    conn.close()
    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["check", "--doi", "10.1038/s41586-020-00001"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"


def _insert_consistent_finding(conn: sqlite3.Connection, finding_id: int) -> None:
    now = "2026-01-02T03:04:05+00:00"
    paper_key = f"PMC{finding_id}"
    conn.execute(
        "INSERT INTO papers (paper_key, title, fetched_at, updated_at) VALUES (?, ?, ?, ?)",
        (paper_key, f"Paper {finding_id}", now, now),
    )
    conn.execute(
        "INSERT INTO findings (id, paper_key, title, finding_url, fetched_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (finding_id, paper_key, f"Finding {finding_id}", f"https://example.test/{finding_id}", now),
    )
    conn.execute(
        "INSERT INTO findings_fts (rowid, finding_id, paper_title, finding_title) "
        "VALUES (?, ?, ?, ?)",
        (finding_id, str(finding_id), f"Paper {finding_id}", f"Finding {finding_id}"),
    )
    conn.execute(
        "UPDATE sync_state SET local_active_total = ("
        "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
        "), local_tombstoned_total = ("
        "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NOT NULL"
        ") WHERE singleton = 1"
    )


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions and symlinks",
)
def test_symlink_readonly_wal_checks_resolved_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_db = source_dir / "index.db"
    conn = db.open_db(source_db)
    assert conn is not None
    conn.execute(
        "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', "
        "snapshot_as_of = '2026-01-02T03:04:05+00:00' WHERE singleton = 1"
    )
    conn.close()

    reader = sqlite3.connect(str(source_db))
    reader.execute("BEGIN")
    reader.execute("SELECT coverage FROM sync_state").fetchall()
    writer = sqlite3.connect(str(source_db))
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("UPDATE sync_state SET coverage = 'not_synced' WHERE singleton = 1")
    writer.commit()
    writer.close()

    real_dir = tmp_path / "real"
    link_dir = tmp_path / "links"
    real_dir.mkdir()
    link_dir.mkdir()
    real_db = real_dir / "index.db"
    shutil.copy2(source_db, real_db)
    shutil.copy2(Path(f"{source_db}-wal"), Path(f"{real_db}-wal"))
    reader.close()

    link_db = link_dir / "index.db"
    link_db.symlink_to(real_db)
    os.chmod(real_db, 0o444)
    os.chmod(Path(f"{real_db}-wal"), 0o444)
    os.chmod(real_dir, 0o555)
    try:
        with pytest.raises(db.IndexAccessError):
            db.open_db(link_db, create=False)
        monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(link_db))
        assert cli.main(["status"]) == 1
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"
    finally:
        os.chmod(real_dir, 0o755)
        os.chmod(real_db, 0o644)
        os.chmod(Path(f"{real_db}-wal"), 0o644)


def test_non_fts5_findings_fts_rejected_and_rebuilt(tmp_path: Path) -> None:
    db_path = tmp_path / "plain-fts.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("DROP TABLE findings_fts")
    conn.execute(
        "CREATE TABLE findings_fts ("
        "finding_id TEXT, paper_title TEXT, finding_title TEXT, "
        "summary TEXT, journal TEXT, field TEXT)"
    )
    conn.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    try:
        row = rebuilt.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'findings_fts'"
        ).fetchone()
        assert row is not None and "fts5" in str(row[0]).lower()
    finally:
        rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


def test_non_fts5_findings_fts_returns_invalid_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "plain-fts-cli.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("DROP TABLE findings_fts")
    conn.execute("CREATE TABLE findings_fts (finding_id TEXT, title TEXT)")
    conn.close()

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["search", "foo"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"


def test_foreign_key_violation_rejected_on_read_and_rebuilt_on_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "orphan-finding.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_consistent_finding(conn, 1)
    conn.close()

    raw = sqlite3.connect(str(db_path))
    raw.execute("DELETE FROM papers WHERE paper_key = 'PMC1'")
    raw.commit()
    raw.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["status"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


@pytest.mark.parametrize(
    "corruption",
    [
        "active_count",
        "tombstoned_count",
        "missing_fts",
        "wrong_fts_row",
        "tombstoned_in_fts",
    ],
)
def test_findings_and_fts_count_mismatches_rejected(tmp_path: Path, corruption: str) -> None:
    db_path = tmp_path / f"{corruption}.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_consistent_finding(conn, 1)
    if corruption == "active_count":
        conn.execute("UPDATE sync_state SET local_active_total = 99 WHERE singleton = 1")
    elif corruption == "tombstoned_count":
        conn.execute("UPDATE sync_state SET local_tombstoned_total = 5 WHERE singleton = 1")
    elif corruption == "missing_fts":
        conn.execute("DELETE FROM findings_fts")
    elif corruption == "wrong_fts_row":
        # Row count still matches active findings, but no row belongs to finding 1.
        conn.execute("DELETE FROM findings_fts")
        conn.execute(
            "INSERT INTO findings_fts (rowid, finding_id, paper_title, finding_title) "
            "VALUES (999, '999', 'Other', 'Other')"
        )
    elif corruption == "tombstoned_in_fts":
        conn.execute("UPDATE findings SET tombstoned_at = '2026-01-03T00:00:00+00:00' WHERE id = 1")
        conn.execute(
            "UPDATE sync_state SET local_active_total = 0, local_tombstoned_total = 1 "
            "WHERE singleton = 1"
        )
    conn.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


@pytest.mark.parametrize("table", ["sync_state", "rate_limit_state", "both"])
def test_missing_singleton_rows_detected_and_recovered(tmp_path: Path, table: str) -> None:
    db_path = tmp_path / f"singleton-{table}.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker (value) VALUES ('keep')")
    if table in ("sync_state", "both"):
        conn.execute("DELETE FROM sync_state")
    if table in ("rate_limit_state", "both"):
        conn.execute("DELETE FROM rate_limit_state")
    conn.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    reopened = db.open_db(db_path, create=True)
    assert reopened is not None
    try:
        for name in ("sync_state", "rate_limit_state"):
            row = reopened.execute(f"SELECT COUNT(*) FROM {name} WHERE singleton = 1").fetchone()
            assert row is not None and int(row[0]) == 1
        assert reopened.execute("SELECT value FROM marker").fetchone()[0] == "keep"
    finally:
        reopened.close()
    assert not Path(f"{db_path}.bak").exists()


def test_missing_singleton_row_with_existing_findings_is_not_recovered_inconsistent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "singleton-with-findings.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_consistent_finding(conn, 7)
    conn.execute("DELETE FROM sync_state")
    conn.close()

    # Missing singleton row defaults to coverage='not_synced', which must not be
    # combined with surviving findings (local_active_total > 0) via partial recovery.
    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    reopened = db.open_db(db_path, create=True)
    assert reopened is not None
    try:
        state = db.get_sync_state(reopened)
        assert state.coverage == "not_synced"
        assert state.local_active_total == 0
        assert reopened.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 0
    finally:
        reopened.close()
    assert Path(f"{db_path}.bak").exists()


def test_missing_singleton_row_without_findings_is_recovered(tmp_path: Path) -> None:
    db_path = tmp_path / "singleton-empty.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("UPDATE rate_limit_state SET updated_at = 'keep-me' WHERE singleton = 1")
    conn.execute("DELETE FROM sync_state WHERE singleton = 1")
    conn.close()

    reopened = db.open_db(db_path, create=True)
    assert reopened is not None
    try:
        assert db.get_sync_state(reopened).coverage == "not_synced"
        assert db.get_sync_state(reopened).local_active_total == 0
        row = reopened.execute(
            "SELECT updated_at FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None and row[0] == "keep-me"
    finally:
        reopened.close()
    assert not Path(f"{db_path}.bak").exists()


def test_unresolvable_home_in_db_path_raises_index_access_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", "~audit_science_nosuchuser_8f31c2/index.db")
    with pytest.raises(db.IndexAccessError):
        db.open_db(create=False)
    with pytest.raises(db.IndexAccessError):
        db.open_db(create=True)

    assert cli.main(["status"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "index_access_error"


def test_db_parent_regular_file_raises_index_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "regular-file"
    blocker.write_text("not a directory", encoding="utf-8")
    db_path = blocker / "index.db"

    with pytest.raises(db.IndexAccessError):
        db.open_db(db_path, create=True)
    with pytest.raises(db.IndexAccessError):
        db.open_db(db_path, create=False)

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["status"]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_db_and_sidecar_permissions_fixed_under_umask(tmp_path: Path) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(mode=0o777)
    os.chmod(shared_dir, 0o777)
    db_path = shared_dir / "index.db"

    old_umask = os.umask(0o022)
    first: sqlite3.Connection | None = None
    second: sqlite3.Connection | None = None
    try:
        first = db.open_db(db_path)
        assert first is not None
        targets = [
            db_path,
            Path(f"{db_path}-wal"),
            Path(f"{db_path}-shm"),
        ]
        for target in targets:
            assert target.exists()
            assert stat.S_IMODE(target.stat().st_mode) == 0o600

        # Loosen modes externally, then verify reopening tightens them again.
        for target in targets:
            os.chmod(target, 0o644)
        second = db.open_db(db_path)
        assert second is not None
        for target in targets:
            assert stat.S_IMODE(target.stat().st_mode) == 0o600
    finally:
        if second is not None:
            second.close()
        if first is not None:
            first.close()
        os.umask(old_umask)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions",
)
def test_unreachable_parent_dir_raises_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    db_path = locked_dir / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.close()

    os.chmod(locked_dir, 0o000)
    try:
        with pytest.raises(db.IndexAccessError):
            db.open_db(db_path, create=False)
        with pytest.raises(db.IndexAccessError):
            db.open_db(db_path, create=True)

        monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
        assert cli.main(["status"]) == 1
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"
    finally:
        os.chmod(locked_dir, 0o755)


# ---------------------------------------------------------------------------
# #73: extra schema objects (triggers, views, non-required indexes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TRIGGER evil AFTER INSERT ON findings BEGIN DELETE FROM papers; END",
        "CREATE TRIGGER evil_noop AFTER INSERT ON findings BEGIN SELECT 1; END",
        "CREATE VIEW extra_view AS SELECT id FROM findings",
        "CREATE INDEX idx_extra_findings_title ON findings(title)",
    ],
)
def test_extra_triggers_views_and_indexes_are_rejected_or_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ddl: str
) -> None:
    db_path = tmp_path / "extra-schema.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi_normalized)")
    conn.execute(ddl)
    conn.close()
    before = db_path.read_bytes()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    assert db_path.read_bytes() == before
    assert not Path(f"{db_path}.bak").exists()

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["search", "foo"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    try:
        remaining = rebuilt.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('trigger', 'view') OR (type = 'index' AND name LIKE 'idx_extra%')"
        ).fetchall()
        assert remaining == []
        assert (
            rebuilt.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'idx_papers_doi'"
            ).fetchone()[0]
            == 1
        )
    finally:
        rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


def test_missing_required_index_is_rejected_or_rebuilt(tmp_path: Path) -> None:
    db_path = tmp_path / "missing-index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("DROP INDEX idx_findings_active")
    conn.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


# ---------------------------------------------------------------------------
# #74: FTS5 structural integrity and content consistency
# ---------------------------------------------------------------------------


def _insert_synced_finding(conn: sqlite3.Connection, finding_id: int, word: str) -> None:
    now = "2026-01-02T03:04:05+00:00"
    paper_key = f"PMC{finding_id}"
    conn.execute(
        "INSERT INTO papers (paper_key, title, journal, field, fetched_at, updated_at) "
        "VALUES (?, ?, 'Nature', 'oncology', ?, ?)",
        (paper_key, f"{word} paper title", now, now),
    )
    conn.execute(
        "INSERT INTO findings (id, paper_key, title, summary, finding_url, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            finding_id,
            paper_key,
            f"{word} finding title",
            f"{word} summary",
            f"https://x/{finding_id}",
            now,
        ),
    )
    conn.execute(
        "INSERT INTO findings_fts "
        "(rowid, finding_id, paper_title, finding_title, summary, journal, field) "
        "VALUES (?, ?, ?, ?, ?, 'Nature', 'oncology')",
        (
            finding_id,
            str(finding_id),
            f"{word} paper title",
            f"{word} finding title",
            f"{word} summary",
        ),
    )
    conn.execute(
        "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', "
        "snapshot_as_of = ?, last_sync_started_at = ?, local_active_total = ("
        "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
        ") WHERE singleton = 1",
        (now, now),
    )


def test_fts_text_replacement_is_invalid_index_for_search_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "fts-mismatch.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_synced_finding(conn, 1, "cancer")
    conn.close()

    # Replace only the FTS body with an unrelated term.
    raw = sqlite3.connect(str(db_path))
    raw.execute("DELETE FROM findings_fts")
    raw.execute(
        "INSERT INTO findings_fts "
        "(rowid, finding_id, paper_title, finding_title, summary, journal, field) "
        "VALUES (1, '1', 'banana', 'banana', 'banana', 'banana', 'banana')"
    )
    raw.commit()
    raw.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["search", "banana"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"
    assert cli.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_index"

    # create=True backs up and rebuilds cleanly.
    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


def test_fts_shadow_index_corruption_detected(tmp_path: Path) -> None:
    db_path = tmp_path / "fts-shadow.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_synced_finding(conn, 1, "cancer")
    # Force multi-segment index data then corrupt a block / docsize row.
    conn.execute("UPDATE findings_fts SET summary = summary || ' extra tokens here'")
    conn.close()

    raw = sqlite3.connect(str(db_path))
    raw.execute(
        "DELETE FROM findings_fts_docsize WHERE id = (SELECT min(id) FROM findings_fts_docsize)"
    )
    raw.commit()
    raw.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    assert not Path(f"{db_path}.bak").exists()

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


# ---------------------------------------------------------------------------
# #81: symlink resolution unified across lock, permissions, backup
# ---------------------------------------------------------------------------


def test_symlink_concurrent_initialization_uses_real_target_lock(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_db = real_dir / "index.db"
    link_db = tmp_path / "link.db"
    link_db.symlink_to(real_db)

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            conn = db.open_db(link_db, create=True)
            assert conn is not None
            conn.close()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    assert link_db.is_symlink()
    assert real_db.exists()
    assert Path(f"{real_db}.init.lock").exists()
    assert not Path(f"{link_db}.init.lock").exists()
    assert not Path(f"{link_db}.bak").exists()
    assert not Path(f"{real_db}.bak").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions and symlinks")
def test_symlink_db_permissions_and_backup_apply_to_real_target(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_db = real_dir / "index.db"
    link_db = tmp_path / "link.db"
    link_db.symlink_to(real_db)

    conn = db.open_db(link_db)
    assert conn is not None
    for target in (real_db, Path(f"{real_db}-wal"), Path(f"{real_db}-shm")):
        assert target.exists()
        os.chmod(target, 0o644)
    conn.close()

    conn = db.open_db(link_db)
    assert conn is not None
    conn.execute("PRAGMA user_version = 99")
    for target in (real_db, Path(f"{real_db}-wal"), Path(f"{real_db}-shm")):
        if target.exists():
            os.chmod(target, 0o644)
    conn.close()

    reopened = db.open_db(link_db)
    assert reopened is not None
    reopened.close()

    assert link_db.is_symlink()
    assert not Path(f"{link_db}.bak").exists()
    assert Path(f"{real_db}.bak").exists()
    assert stat.S_IMODE(Path(f"{real_db}.bak").stat().st_mode) == 0o600
    assert stat.S_IMODE(real_db.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# #83: POSIX flock timeout
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_posix_create_lock_times_out_when_held_by_other_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    target = tmp_path / "index.db"
    lock_path = Path(f"{target}.init.lock")
    holder = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        monkeypatch.setattr(db, "INIT_LOCK_TIMEOUT_SEC", 0.15)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with db._create_lock(target):
                pytest.fail("lock body must not run on timeout")
        elapsed = time.monotonic() - started
        assert 0.1 <= elapsed < 3.0
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_posix_create_lock_non_contention_error_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    calls: list[int] = []
    real_flock = fcntl.flock

    def fake_flock(fd: int, op: int) -> None:
        calls.append(op)
        if op & fcntl.LOCK_EX and op & fcntl.LOCK_NB:
            raise OSError(errno.EINVAL, "Invalid argument")
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", fake_flock)
    with pytest.raises(OSError) as exc_info:
        with db._create_lock(tmp_path / "index.db"):
            pytest.fail("lock body must not run")
    assert exc_info.value.errno == errno.EINVAL
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# #84: checkpoint busy classification, NUL paths, sync_state and rate_limit checks
# ---------------------------------------------------------------------------


def test_wal_checkpoint_busy_before_backup_raises_index_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "busy-checkpoint.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    # Simulate checkpoint failure via a sqlite3.Connection subclass or monkeypatched
    # connect wrapper so the real code path in _open_db executes.
    real_connect = sqlite3.connect

    class _CheckpointBusyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            if "wal_checkpoint" in sql.lower():
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, *args, **kwargs)

    def fake_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        inner = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri"):
            return _CheckpointBusyConn(inner)
        return inner

    monkeypatch.setattr(sqlite3, "connect", fake_connect)
    with pytest.raises(db.IndexAccessError):
        db.open_db(db_path, create=True)
    assert db_path.exists()
    assert not Path(f"{db_path}.bak").exists()


def test_wal_checkpoint_truncate_real_writer_contention_raises_index_access_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "real-busy.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    holder = sqlite3.connect(str(db_path), isolation_level=None, timeout=0.1)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute(
        "INSERT INTO papers (paper_key, title, fetched_at, updated_at) VALUES ('p', 't', 'n', 'n')"
    )
    try:
        with pytest.raises(db.IndexAccessError):
            db.open_db(db_path, create=True)
        assert db_path.exists()
    finally:
        holder.rollback()
        holder.close()


@pytest.mark.parametrize("create", [False, True])
def test_nul_in_db_path_raises_index_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    bad = tmp_path / "bad\x00name.db"
    with pytest.raises(db.IndexAccessError):
        db.open_db(bad, create=create)

    # OS env vars cannot hold NUL bytes; config.get_db_path rejects them as RuntimeError,
    # which open_db must classify as IndexAccessError. Also cover NUL coming from resolver.
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(tmp_path) + "/normal.db")
    with monkeypatch.context() as mp:
        mp.setattr(
            os, "environ", {**os.environ, "AUDIT_SCIENCE_DB_PATH": str(tmp_path) + "/env\x00bad.db"}
        )
        with pytest.raises(db.IndexAccessError):
            db.open_db(create=create)
    with monkeypatch.context() as mp:
        mp.setattr(config, "get_db_path", lambda: Path(str(tmp_path) + "/env\x00bad.db"))
        with pytest.raises(db.IndexAccessError):
            db.open_db(create=create)


@pytest.mark.parametrize(
    ("coverage", "snapshot", "active_total", "extra_sql"),
    [
        (
            "not_synced",
            None,
            1,
            "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
            "VALUES ('p', 't', 'n', 'n'); "
            "INSERT INTO findings (id, paper_key, title, finding_url, fetched_at) "
            "VALUES (1, 'p', 't', 'u', 'n')",
        ),
        ("not_synced", "2026-01-02T03:04:05+00:00", 0, None),
        ("public_list_snapshot_as_of", None, 0, None),
        ("bogus_coverage", "2026-01-02T03:04:05+00:00", 0, None),
        ("bogus_coverage", None, 0, None),
    ],
)
def test_sync_state_coverage_snapshot_count_contradictions_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    coverage: str,
    snapshot: str | None,
    active_total: int,
    extra_sql: str | None,
) -> None:
    db_path = tmp_path / "contradictory.db"
    conn = db.open_db(db_path)
    assert conn is not None
    if extra_sql:
        for stmt in extra_sql.split(";"):
            stmt = stmt.strip()
            if stmt:
                conn.execute(stmt)
    conn.execute(
        "UPDATE sync_state SET coverage = ?, snapshot_as_of = ?, local_active_total = ?, "
        "local_tombstoned_total = 0 WHERE singleton = 1",
        (coverage, snapshot, active_total),
    )
    conn.close()
    before = db_path.read_bytes()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    assert db_path.read_bytes() == before

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_index"

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


def test_coverage_corrupted_garbage_rejected_and_rebuilt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "bad-coverage.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute(
        "UPDATE sync_state SET coverage = 'corrupted_garbage', "
        "snapshot_as_of = '2026-01-02T03:04:05+00:00' WHERE singleton = 1"
    )
    conn.close()
    before = db_path.read_bytes()
    backup_path = Path(f"{db_path}.bak")

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)
    assert db_path.read_bytes() == before
    assert not backup_path.exists()

    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    assert cli.main(["status"]) == 1
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["error"] == "invalid_index"
    assert db_path.read_bytes() == before
    assert not backup_path.exists()

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    try:
        state = db.get_sync_state(rebuilt)
        assert state.coverage == "not_synced"
        assert state.snapshot_as_of is None
    finally:
        rebuilt.close()
    assert backup_path.exists()
    bak_conn = sqlite3.connect(str(backup_path))
    try:
        row = bak_conn.execute("SELECT coverage FROM sync_state WHERE singleton = 1").fetchone()
        assert row is not None and row[0] == "corrupted_garbage"
    finally:
        bak_conn.close()


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("next_allowed_at", "not-a-number"),
        ("next_allowed_at", "nan"),
        ("next_allowed_at", float("inf")),
        ("next_allowed_at", float("-inf")),
        ("circuit_open_until", "broken"),
        ("circuit_open_until", float("inf")),
    ],
)
def test_rate_limit_state_non_finite_or_non_numeric_detected(
    tmp_path: Path, column: str, bad_value: Any
) -> None:
    db_path = tmp_path / "rate-bad.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute(f"UPDATE rate_limit_state SET {column} = ? WHERE singleton = 1", (bad_value,))
    conn.close()

    with pytest.raises(db.IndexSchemaError):
        db.open_db(db_path, create=False)

    rebuilt = db.open_db(db_path, create=True)
    assert rebuilt is not None
    try:
        row = rebuilt.execute(
            "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None and float(row[0]) == 0.0 and float(row[1]) == 0.0
    finally:
        rebuilt.close()
    assert Path(f"{db_path}.bak").exists()


# ---------------------------------------------------------------------------
# #89: DB backup stderr notification must never abort sync body
# ---------------------------------------------------------------------------


def test_backup_database_notification_survives_broken_or_cp932_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from audit_science import output

    # 1) Broken stderr pipe
    class _BrokenStderr:
        encoding = "utf-8"

        def write(self, text: str) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self) -> None:
            raise BrokenPipeError(32, "Broken pipe")

    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    monkeypatch.setattr(sys, "stderr", _BrokenStderr())
    rebuilt = db.open_db(db_path)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{db_path}.bak").exists()

    # 2) CP932 stderr with non-encodable characters in DB path
    emoji_dir = tmp_path / "絵文字🎉dir"
    emoji_dir.mkdir()
    emoji_db = emoji_dir / "index🎉.db"
    conn = db.open_db(emoji_db)
    assert conn is not None
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    cp932_buf = io.BytesIO()

    class _Cp932Stderr(io.TextIOWrapper):
        pass

    wrapper = _Cp932Stderr(cp932_buf, encoding="cp932", errors="strict")
    monkeypatch.setattr(sys, "stderr", wrapper)
    rebuilt = db.open_db(emoji_db)
    assert rebuilt is not None
    rebuilt.close()
    assert Path(f"{emoji_db}.bak").exists()
    assert b"Backed up" in cp932_buf.getvalue()
    assert output.safe_stderr_write is not None
