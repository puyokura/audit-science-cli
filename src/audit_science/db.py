"""SQLite connection lifecycle, schema initialization, and shared state helpers."""

from __future__ import annotations

import contextlib
import errno
import math
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config, output
from .models import SyncState

INIT_LOCK_TIMEOUT_SEC = 60.0

_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_LOCK_CONTENTION_WINERRORS = frozenset({33, 36})

DDL = """
CREATE TABLE IF NOT EXISTS papers (
    paper_key TEXT PRIMARY KEY,
    pmcid TEXT,
    doi_normalized TEXT,
    title TEXT NOT NULL,
    journal TEXT NOT NULL DEFAULT '',
    field TEXT NOT NULL DEFAULT '',
    year INTEGER,
    citations INTEGER,
    has_correction INTEGER NOT NULL DEFAULT 0,
    has_expression_of_concern INTEGER NOT NULL DEFAULT 0,
    is_retracted INTEGER NOT NULL DEFAULT 0,
    pubpeer_url TEXT,
    fetched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi_normalized);
CREATE INDEX IF NOT EXISTS idx_papers_pmcid ON papers(pmcid);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY,
    paper_key TEXT NOT NULL REFERENCES papers(paper_key),
    pmcid TEXT,
    doi_normalized TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    issue_type TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    conclusion_impact TEXT NOT NULL DEFAULT '',
    impact_grade TEXT NOT NULL DEFAULT '',
    impact_score REAL,
    finding_url TEXT NOT NULL,
    created_at TEXT,
    fetched_at TEXT NOT NULL,
    tombstoned_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_findings_doi ON findings(doi_normalized);
CREATE INDEX IF NOT EXISTS idx_findings_pmcid ON findings(pmcid);
CREATE INDEX IF NOT EXISTS idx_findings_paper_key ON findings(paper_key);
CREATE INDEX IF NOT EXISTS idx_findings_active ON findings(tombstoned_at, severity);

CREATE VIRTUAL TABLE IF NOT EXISTS findings_fts USING fts5(
    finding_id UNINDEXED,
    paper_title,
    finding_title,
    summary,
    journal,
    field,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS finding_details (
    finding_id INTEGER PRIMARY KEY,
    evidence_json TEXT,
    verification_script TEXT,
    verification_output TEXT,
    verification_sha256 TEXT,
    reviews_json TEXT,
    raw_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    coverage TEXT NOT NULL DEFAULT 'not_synced',
    snapshot_as_of TEXT,
    last_sync_started_at TEXT,
    last_sync_finished_at TEXT,
    upstream_confirmed_total INTEGER,
    upstream_public_list_total INTEGER,
    local_active_total INTEGER NOT NULL DEFAULT 0,
    local_tombstoned_total INTEGER NOT NULL DEFAULT 0
);

INSERT OR IGNORE INTO sync_state (singleton) VALUES (1);

CREATE TABLE IF NOT EXISTS rate_limit_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_allowed_at REAL NOT NULL DEFAULT 0.0,
    circuit_open_until REAL NOT NULL DEFAULT 0.0,
    last_status_code INTEGER,
    updated_at TEXT NOT NULL DEFAULT ''
);

INSERT OR IGNORE INTO rate_limit_state (singleton) VALUES (1);
"""


class ForeignDatabaseError(Exception):
    """Raised when a database file belongs to another application."""


class SchemaVersionError(Exception):
    """Raised when the index DB schema version differs in read-only mode."""

    def __init__(self, current_version: int, expected_version: int) -> None:
        self.current_version = current_version
        self.expected_version = expected_version
        super().__init__(
            f"Index schema version mismatch (current_version={current_version}, "
            f"expected_version={expected_version})."
        )


class IndexSchemaError(Exception):
    """Raised when the index DB is missing required tables in read-only mode."""


class IndexAccessError(Exception):
    """Raised when the index DB cannot be opened due to I/O, permissions, or locks."""


REQUIRED_TABLES = frozenset(
    {
        "papers",
        "findings",
        "findings_fts",
        "finding_details",
        "sync_state",
        "rate_limit_state",
    }
)

REQUIRED_INDEXES = frozenset(
    {
        "idx_papers_doi",
        "idx_papers_pmcid",
        "idx_findings_doi",
        "idx_findings_pmcid",
        "idx_findings_paper_key",
        "idx_findings_active",
    }
)

VALID_COVERAGES = frozenset({"not_synced", "public_list_snapshot_as_of"})

FTS_SHADOW_TABLES = frozenset(
    {
        "findings_fts_data",
        "findings_fts_idx",
        "findings_fts_content",
        "findings_fts_docsize",
        "findings_fts_config",
    }
)

REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "papers": frozenset(
        {
            "paper_key",
            "pmcid",
            "doi_normalized",
            "title",
            "journal",
            "field",
            "year",
            "citations",
            "has_correction",
            "has_expression_of_concern",
            "is_retracted",
            "pubpeer_url",
            "fetched_at",
            "updated_at",
        }
    ),
    "findings": frozenset(
        {
            "id",
            "paper_key",
            "pmcid",
            "doi_normalized",
            "title",
            "summary",
            "issue_type",
            "severity",
            "conclusion_impact",
            "impact_grade",
            "impact_score",
            "finding_url",
            "created_at",
            "fetched_at",
            "tombstoned_at",
        }
    ),
    "findings_fts": frozenset(
        {"finding_id", "paper_title", "finding_title", "summary", "journal", "field"}
    ),
    "finding_details": frozenset(
        {
            "finding_id",
            "evidence_json",
            "verification_script",
            "verification_output",
            "verification_sha256",
            "reviews_json",
            "raw_json",
            "fetched_at",
        }
    ),
    "sync_state": frozenset(
        {
            "singleton",
            "coverage",
            "snapshot_as_of",
            "last_sync_started_at",
            "last_sync_finished_at",
            "upstream_confirmed_total",
            "upstream_public_list_total",
            "local_active_total",
            "local_tombstoned_total",
        }
    ),
    "rate_limit_state": frozenset(
        {
            "singleton",
            "next_allowed_at",
            "circuit_open_until",
            "last_status_code",
            "updated_at",
        }
    ),
}


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")


def _apply_readonly_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")


def _connect_readonly(path: Path, *, immutable: bool) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    if immutable:
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        _apply_readonly_pragmas(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _ensure_parent_dir(path: Path) -> None:
    parent = path.parent
    if parent.exists():
        return
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(parent, 0o700)


def _check_parent_chain(path: Path) -> None:
    parent = path.parent
    while True:
        try:
            parent_stat = parent.stat()
        except FileNotFoundError:
            next_parent = parent.parent
            if next_parent == parent:
                return
            parent = next_parent
            continue
        except OSError as exc:
            raise IndexAccessError(f"Cannot access index database parent {parent}: {exc}") from exc
        if not stat.S_ISDIR(parent_stat.st_mode):
            raise IndexAccessError(f"Index database parent is not a directory: {parent}")
        return


def _chmod_private(path: Path, mode: int = 0o600) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _chmod_db_files(path: Path) -> None:
    _chmod_private(path)
    for suffix in ("-wal", "-shm"):
        _chmod_private(Path(f"{path}{suffix}"))


def _sidecar_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


@contextmanager
def _create_lock(path: Path) -> Iterator[None]:
    _ensure_parent_dir(path)
    lock_path = Path(f"{path}.init.lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            with contextlib.suppress(OSError):
                fchmod(fd, 0o600)
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + INIT_LOCK_TIMEOUT_SEC
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    contended = exc.errno in _LOCK_CONTENTION_ERRNOS or (
                        getattr(exc, "winerror", None) in _LOCK_CONTENTION_WINERRORS
                    )
                    if not contended:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for init lock after {INIT_LOCK_TIMEOUT_SEC:.0f}s"
                        ) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            deadline = time.monotonic() + INIT_LOCK_TIMEOUT_SEC
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for init lock after {INIT_LOCK_TIMEOUT_SEC:.0f}s"
                        ) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _probe_metadata(conn: sqlite3.Connection, path: Path) -> tuple[int, int, set[str]]:
    row = conn.execute("PRAGMA application_id").fetchone()
    version_row = conn.execute("PRAGMA user_version").fetchone()
    tables = {
        str(table_row[0])
        for table_row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if row is None or version_row is None:
        raise ForeignDatabaseError(f"Not a usable audit-science database: {path}")
    return int(row[0]), int(version_row[0]), tables


def _schema_problems(conn: sqlite3.Connection, tables: set[str]) -> list[str]:
    problems = [f"missing table {table}" for table in sorted(REQUIRED_TABLES - tables)]
    for table, required_columns in REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        try:
            rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
        except sqlite3.DatabaseError as exc:
            raise IndexSchemaError(f"Cannot inspect schema for {table}: {exc}") from exc
        actual = {str(row[0]) for row in rows}
        missing = sorted(required_columns - actual)
        if missing:
            problems.append(f"{table} missing columns: {', '.join(missing)}")
    if "findings_fts" in tables:
        missing_shadow = sorted(FTS_SHADOW_TABLES - tables)
        for shadow in missing_shadow:
            problems.append(f"missing table {shadow}")
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'findings_fts'"
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise IndexSchemaError(f"Cannot inspect findings_fts definition: {exc}") from exc
        sql_text = "" if row is None or row[0] is None else str(row[0])
        if re.search(r"\bUSING\s+fts5\b", sql_text, re.IGNORECASE) is None:
            problems.append("findings_fts is not an FTS5 virtual table")
    try:
        object_rows = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view', 'index')"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise IndexSchemaError(f"Cannot inspect schema objects: {exc}") from exc
    index_names: set[str] = set()
    for obj_type, obj_name in object_rows:
        obj_type_str = str(obj_type)
        name = str(obj_name)
        if obj_type_str in ("trigger", "view"):
            problems.append(f"unexpected {obj_type_str} {name}")
        elif obj_type_str == "index":
            index_names.add(name)
            if name not in REQUIRED_INDEXES and not name.startswith("sqlite_autoindex_"):
                problems.append(f"unexpected index {name}")
    for missing_index in sorted(REQUIRED_INDEXES - index_names):
        problems.append(f"missing index {missing_index}")
    return problems


def _is_lock_busy_error(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    message = str(exc).lower()
    return "database is locked" in message or "database table is locked" in message


def _fts_structural_problems(conn: sqlite3.Connection, *, readonly: bool) -> list[str]:
    """Run FTS5 integrity-check without mutating the on-disk database in read-only mode."""
    target = conn
    mem: sqlite3.Connection | None = None
    try:
        if readonly:
            mem = sqlite3.connect(":memory:")
            conn.backup(mem)
            target = mem
        target.execute("INSERT INTO findings_fts(findings_fts) VALUES('integrity-check')")
        return []
    except sqlite3.OperationalError as exc:
        if _is_lock_busy_error(exc):
            raise
        return [f"findings_fts integrity-check failed: {exc}"]
    except (sqlite3.DatabaseError, MemoryError, OverflowError) as exc:
        return [f"findings_fts integrity-check failed: {exc}"]
    finally:
        if target is conn and conn.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
        if mem is not None:
            with contextlib.suppress(sqlite3.Error):
                mem.close()


def _recover_singletons(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sync_state WHERE singleton = 1").fetchone() is None:
        total_findings = int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0])
        # Recovering coverage='not_synced' alongside surviving findings would
        # produce a contradictory state; leave the row absent so integrity checks fail.
        if total_findings == 0:
            conn.execute("INSERT OR IGNORE INTO sync_state (singleton) VALUES (1)")
    conn.execute("INSERT OR IGNORE INTO rate_limit_state (singleton) VALUES (1)")


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _fts_content_problems(conn: sqlite3.Connection) -> list[str]:
    missing_sql = (
        "WITH expected(id, fid, pt, ft, sm, jr, fd) AS ("
        "SELECT f.id, CAST(f.id AS TEXT), p.title, f.title, f.summary, p.journal, p.field "
        "FROM findings f JOIN papers p ON p.paper_key = f.paper_key "
        "WHERE f.tombstoned_at IS NULL"
        "), actual(rid, fid, pt, ft, sm, jr, fd) AS ("
        "SELECT rowid, finding_id, paper_title, finding_title, summary, journal, field "
        "FROM findings_fts"
        ") SELECT COUNT(*) FROM ("
        "SELECT fid, pt, ft, sm, jr, fd FROM expected "
        "EXCEPT "
        "SELECT fid, pt, ft, sm, jr, fd FROM actual"
        ")"
    )
    extra_sql = (
        "WITH expected(id, fid, pt, ft, sm, jr, fd) AS ("
        "SELECT f.id, CAST(f.id AS TEXT), p.title, f.title, f.summary, p.journal, p.field "
        "FROM findings f JOIN papers p ON p.paper_key = f.paper_key "
        "WHERE f.tombstoned_at IS NULL"
        "), actual(rid, fid, pt, ft, sm, jr, fd) AS ("
        "SELECT rowid, finding_id, paper_title, finding_title, summary, journal, field "
        "FROM findings_fts"
        ") SELECT COUNT(*) FROM ("
        "SELECT fid, pt, ft, sm, jr, fd FROM actual "
        "EXCEPT "
        "SELECT fid, pt, ft, sm, jr, fd FROM expected"
        ")"
    )
    # Also verify rowid alignment (rowid must equal finding id, not just finding_id column).
    rowid_mismatch_sql = (
        "SELECT COUNT(*) FROM findings_fts fts WHERE NOT EXISTS ("
        "SELECT 1 FROM findings f JOIN papers p ON p.paper_key = f.paper_key "
        "WHERE f.id = fts.rowid AND f.tombstoned_at IS NULL AND fts.finding_id = CAST(f.id AS TEXT)"
        ")"
    )
    missing_or_diff = int(conn.execute(missing_sql).fetchone()[0])
    extra_or_diff = int(conn.execute(extra_sql).fetchone()[0])
    rowid_mismatches = int(conn.execute(rowid_mismatch_sql).fetchone()[0])
    if missing_or_diff or extra_or_diff or rowid_mismatches:
        return [
            "findings_fts content does not match active findings/papers "
            f"(expected_missing={missing_or_diff}, extra={extra_or_diff}, "
            f"rowid_mismatches={rowid_mismatches})"
        ]
    return []


def _integrity_problems(conn: sqlite3.Connection, *, readonly: bool = False) -> list[str]:
    problems: list[str] = []
    try:
        if conn.execute("SELECT 1 FROM sync_state WHERE singleton = 1").fetchone() is None:
            problems.append("sync_state is missing its singleton=1 row")
        if conn.execute("SELECT 1 FROM rate_limit_state WHERE singleton = 1").fetchone() is None:
            problems.append("rate_limit_state is missing its singleton=1 row")

        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchmany(1)
        if fk_violations:
            problems.append("foreign key constraint violations detected")

        state_row = conn.execute(
            "SELECT coverage, snapshot_as_of, local_active_total, local_tombstoned_total "
            "FROM sync_state WHERE singleton = 1"
        ).fetchone()
        if state_row is not None:
            coverage = state_row[0]
            snapshot_as_of = state_row[1]
            active_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
                ).fetchone()[0]
            )
            tombstoned_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NOT NULL"
                ).fetchone()[0]
            )
            local_active_total = state_row[2]
            local_tombstoned_total = state_row[3]
            if local_active_total != active_count or local_tombstoned_total != tombstoned_count:
                problems.append("sync_state local counts do not match findings counts")

            if not isinstance(coverage, str) or coverage not in VALID_COVERAGES:
                problems.append(f"sync_state has invalid coverage: {coverage!r}")
            elif coverage == "not_synced":
                if (
                    snapshot_as_of is not None
                    or local_active_total != 0
                    or local_tombstoned_total != 0
                    or active_count != 0
                    or tombstoned_count != 0
                ):
                    problems.append(
                        "sync_state not_synced coverage contradicts snapshot or local counts"
                    )
            elif coverage == "public_list_snapshot_as_of" and (
                not isinstance(snapshot_as_of, str) or not snapshot_as_of.strip()
            ):
                problems.append(
                    "sync_state public_list_snapshot_as_of coverage requires snapshot_as_of"
                )

            fts_count = int(conn.execute("SELECT COUNT(*) FROM findings_fts").fetchone()[0])
            if fts_count != active_count:
                problems.append("findings_fts row count does not match active findings")
            missing_fts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM findings f WHERE f.tombstoned_at IS NULL "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM findings_fts fts WHERE fts.rowid = f.id)"
                ).fetchone()[0]
            )
            if missing_fts:
                problems.append(f"{missing_fts} active findings lack matching FTS rows")
            problems.extend(_fts_structural_problems(conn, readonly=readonly))
            problems.extend(_fts_content_problems(conn))

        rate_row = conn.execute(
            "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        if rate_row is not None:
            if not _is_finite_number(rate_row[0]):
                problems.append("rate_limit_state next_allowed_at is not a finite number")
            if not _is_finite_number(rate_row[1]):
                problems.append("rate_limit_state circuit_open_until is not a finite number")
    except sqlite3.OperationalError as exc:
        if _is_lock_busy_error(exc):
            raise
        raise IndexSchemaError(f"Cannot validate index integrity: {exc}") from exc
    except sqlite3.DatabaseError as exc:
        raise IndexSchemaError(f"Cannot validate index integrity: {exc}") from exc
    return problems


def _initialize_new(path: Path) -> sqlite3.Connection:
    _ensure_parent_dir(path)
    try:
        conn = sqlite3.connect(str(path), isolation_level=None)
    except sqlite3.OperationalError as exc:
        raise IndexAccessError(f"Cannot open index database {path}: {exc}") from exc
    except sqlite3.DatabaseError as exc:
        raise ForeignDatabaseError(f"Not a SQLite database: {path}") from exc
    try:
        _apply_pragmas(conn)
        conn.executescript(DDL)
        conn.execute(f"PRAGMA application_id = {config.APP_ID};")
        conn.execute(f"PRAGMA user_version = {config.SCHEMA_VERSION};")
    except sqlite3.OperationalError as exc:
        conn.close()
        raise IndexAccessError(f"Cannot initialize index database {path}: {exc}") from exc
    except Exception:
        conn.close()
        raise
    _chmod_db_files(path)
    return conn


def _backup_database(path: Path) -> Path:
    backup_path = Path(f"{path}.bak")
    os.replace(path, backup_path)
    _chmod_private(backup_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    output.safe_stderr_write(
        f"Backed up database with incompatible schema version to {backup_path}\n"
    )
    return backup_path


def open_db(db_path: Path | None = None, *, create: bool = True) -> sqlite3.Connection | None:
    """Open the index DB, validating application_id and migrating via .bak if needed.

    With ``create=False`` the database is opened read-only and never created,
    backed up, or modified. Missing, zero-byte, or uninitialized databases return
    ``None``; schema version or required-table mismatches raise dedicated errors.
    """
    try:
        raw_path = db_path if db_path is not None else config.get_db_path()
        path = Path(raw_path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise IndexAccessError(f"Cannot resolve index database path: {exc}") from exc

    try:
        return _open_db(path, create=create)
    except ValueError as exc:
        raise IndexAccessError(f"Cannot access index database: {exc}") from exc
    except OSError as exc:
        raise IndexAccessError(f"Cannot access index database {path}: {exc}") from exc


def _open_db(path: Path, *, create: bool) -> sqlite3.Connection | None:
    try:
        path = Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise IndexAccessError(f"Cannot resolve index database path: {exc}") from exc
    _check_parent_chain(path)
    if path.is_dir():
        raise IndexAccessError(f"Index path is a directory: {path}")

    if not create:
        try:
            file_stat = path.stat()
        except FileNotFoundError:
            return None
        if stat.S_ISDIR(file_stat.st_mode):
            raise IndexAccessError(f"Index path is a directory: {path}")
        if file_stat.st_size == 0:
            return None
        resolved_path = path.resolve()
        if _sidecar_size(Path(f"{resolved_path}-journal")) > 0:
            raise IndexAccessError(
                f"Cannot read index database {path} with hot rollback journal in read-only mode"
            )
        try:
            conn = _connect_readonly(resolved_path, immutable=False)
            try:
                app_id, user_version, tables = _probe_metadata(conn, path)
            except Exception:
                conn.close()
                raise
        except sqlite3.OperationalError:
            wal_path = Path(f"{resolved_path}-wal")
            journal_path = Path(f"{resolved_path}-journal")
            if _sidecar_size(wal_path) > 0 or _sidecar_size(journal_path) > 0:
                raise IndexAccessError(
                    f"Cannot read index database {path} with uncheckpointed WAL or hot journal "
                    "in read-only mode"
                ) from None
            try:
                conn = _connect_readonly(resolved_path, immutable=True)
                try:
                    app_id, user_version, tables = _probe_metadata(conn, path)
                except Exception:
                    conn.close()
                    raise
            except sqlite3.OperationalError as exc:
                raise IndexAccessError(f"Cannot open index database {path}: {exc}") from exc
            except sqlite3.DatabaseError as exc:
                raise ForeignDatabaseError(f"Not a usable audit-science database: {path}") from exc
        except sqlite3.DatabaseError as exc:
            raise ForeignDatabaseError(f"Not a usable audit-science database: {path}") from exc
        try:
            if app_id == 0 and not tables:
                conn.close()
                return None
            if app_id != config.APP_ID:
                raise ForeignDatabaseError(
                    f"Database at {path} is not an audit-science index (application_id={app_id})."
                )
            if user_version != config.SCHEMA_VERSION:
                raise SchemaVersionError(user_version, config.SCHEMA_VERSION)
            problems = _schema_problems(conn, tables)
            if not problems:
                problems.extend(_integrity_problems(conn, readonly=True))
            if problems:
                raise IndexSchemaError(
                    f"Index database at {path} has incompatible schema: {'; '.join(problems)}"
                )
        except sqlite3.OperationalError as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            raise IndexAccessError(f"Cannot read index database {path}: {exc}") from exc
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            raise
        return conn

    _ensure_parent_dir(path)
    with _create_lock(path):
        if not path.exists() or path.stat().st_size == 0:
            return _initialize_new(path)

        try:
            probe = sqlite3.connect(str(path), isolation_level=None)
        except sqlite3.OperationalError as exc:
            raise IndexAccessError(f"Cannot open index database {path}: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise ForeignDatabaseError(f"Not a SQLite database: {path}") from exc
        keep_open = False
        try:
            try:
                app_id, user_version, tables = _probe_metadata(probe, path)
            except sqlite3.OperationalError as exc:
                raise IndexAccessError(f"Cannot read index database {path}: {exc}") from exc
            except sqlite3.DatabaseError as exc:
                raise ForeignDatabaseError(f"Not a usable audit-science database: {path}") from exc

            if app_id == 0 and not tables:
                probe.close()
                return _initialize_new(path)

            if app_id != config.APP_ID:
                raise ForeignDatabaseError(
                    f"Database at {path} is not an audit-science index (application_id={app_id})."
                )

            try:
                schema_problems = _schema_problems(probe, tables)
            except IndexSchemaError:
                schema_problems = ["uninspectable schema"]
            if user_version == config.SCHEMA_VERSION and not schema_problems:
                try:
                    _apply_pragmas(probe)
                    _recover_singletons(probe)
                    integrity_problems = _integrity_problems(probe, readonly=False)
                except sqlite3.OperationalError as exc:
                    raise IndexAccessError(f"Cannot access index database {path}: {exc}") from exc
                except IndexSchemaError:
                    integrity_problems = ["uninspectable integrity"]
                if not integrity_problems:
                    _chmod_db_files(path)
                    keep_open = True
                    return probe

            # Flush uncheckpointed WAL frames into the main DB file before renaming it.
            try:
                if probe.in_transaction:
                    probe.rollback()
                checkpoint_row = probe.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if checkpoint_row is not None and int(checkpoint_row[0]) != 0:
                    raise IndexAccessError(
                        f"Cannot checkpoint index database {path} before backup: database is busy"
                    )
            except sqlite3.OperationalError as exc:
                raise IndexAccessError(
                    f"Cannot checkpoint index database {path} before backup: {exc}"
                ) from exc
            finally:
                probe.close()
            _backup_database(path)
            return _initialize_new(path)
        finally:
            if not keep_open:
                with contextlib.suppress(sqlite3.Error):
                    probe.close()


def get_sync_state(conn: sqlite3.Connection) -> SyncState:
    row = conn.execute(
        """
        SELECT coverage, snapshot_as_of, last_sync_started_at, last_sync_finished_at,
               upstream_confirmed_total, upstream_public_list_total,
               local_active_total, local_tombstoned_total
        FROM sync_state WHERE singleton = 1
        """
    ).fetchone()
    if row is None:
        return SyncState(
            coverage="not_synced",
            snapshot_as_of=None,
            last_sync_started_at=None,
            last_sync_finished_at=None,
            upstream_confirmed_total=None,
            upstream_public_list_total=None,
            local_active_total=0,
            local_tombstoned_total=0,
        )
    return SyncState(
        coverage=str(row[0]),
        snapshot_as_of=row[1],
        last_sync_started_at=row[2],
        last_sync_finished_at=row[3],
        upstream_confirmed_total=int(row[4]) if row[4] is not None else None,
        upstream_public_list_total=int(row[5]) if row[5] is not None else None,
        local_active_total=int(row[6]),
        local_tombstoned_total=int(row[7]),
    )


def is_index_ready(state: SyncState) -> bool:
    return state.coverage == "public_list_snapshot_as_of" and state.snapshot_as_of is not None


def compute_freshness(
    snapshot_as_of: str | None, *, now: datetime | None = None
) -> tuple[float | None, str | None, bool]:
    """Return (age_hours, freshness, stale_index) for a snapshot timestamp."""
    if snapshot_as_of is None:
        return None, None, False
    if not isinstance(snapshot_as_of, str):
        raise IndexSchemaError("Invalid snapshot_as_of timestamp type")
    reference = now if now is not None else config.utc_now()
    try:
        snapshot = config.parse_utc_iso(snapshot_as_of)
    except ValueError as exc:
        raise IndexSchemaError(f"Invalid snapshot_as_of timestamp: {snapshot_as_of!r}") from exc
    delta_seconds = (reference - snapshot).total_seconds()
    if delta_seconds < 0:
        raise IndexSchemaError(f"snapshot_as_of is in the future: {snapshot_as_of!r}")
    age_hours = delta_seconds / 3600.0
    if age_hours > config.INDEX_STALE_AGE_HOURS:
        return age_hours, "stale_index", True
    if age_hours > config.INDEX_WARN_AGE_HOURS:
        return age_hours, "warn", False
    return age_hours, "fresh", False
