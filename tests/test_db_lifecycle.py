from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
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


def test_missing_singleton_row_preserves_existing_findings(tmp_path: Path) -> None:
    db_path = tmp_path / "singleton-with-findings.db"
    conn = db.open_db(db_path)
    assert conn is not None
    _insert_consistent_finding(conn, 7)
    conn.execute("DELETE FROM sync_state")
    conn.close()

    reopened = db.open_db(db_path, create=True)
    assert reopened is not None
    try:
        assert reopened.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 1
        assert db.get_sync_state(reopened).local_active_total == 1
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
