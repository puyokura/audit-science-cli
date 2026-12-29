"""SQLite connection lifecycle, schema initialization, and shared state helpers."""

from __future__ import annotations

import contextlib
import errno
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

from . import config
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

            fcntl.flock(fd, fcntl.LOCK_EX)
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
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'findings_fts'"
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise IndexSchemaError(f"Cannot inspect findings_fts definition: {exc}") from exc
        sql_text = "" if row is None or row[0] is None else str(row[0])
        if re.search(r"\bUSING\s+fts5\b", sql_text, re.IGNORECASE) is None:
            problems.append("findings_fts is not an FTS5 virtual table")
    return problems


def _recover_singletons(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sync_state WHERE singleton = 1").fetchone() is None:
        conn.execute("INSERT OR IGNORE INTO sync_state (singleton) VALUES (1)")
        conn.execute(
            "UPDATE sync_state SET "
            "local_active_total = ("
            "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
            "), local_tombstoned_total = ("
            "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NOT NULL"
            ") WHERE singleton = 1"
        )
    conn.execute("INSERT OR IGNORE INTO rate_limit_state (singleton) VALUES (1)")


def _integrity_problems(conn: sqlite3.Connection) -> list[str]:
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
            "SELECT local_active_total, local_tombstoned_total FROM sync_state WHERE singleton = 1"
        ).fetchone()
        if state_row is not None:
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
            if state_row[0] != active_count or state_row[1] != tombstoned_count:
                problems.append("sync_state local counts do not match findings counts")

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
    except sqlite3.OperationalError:
        raise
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
    print(
        f"Backed up database with incompatible schema version to {backup_path}",
        file=sys.stderr,
    )
    return backup_path


def open_db(db_path: Path | None = None, *, create: bool = True) -> sqlite3.Connection | None:
    """Open the index DB, validating application_id and migrating via .bak if needed.

    With ``create=False`` the database is opened read-only and never created,
    backed up, or modified. Missing, zero-byte, or uninitialized databases return
    ``None``; schema version or required-table mismatches raise dedicated errors.
    """
    try:
        path = db_path if db_path is not None else config.get_db_path()
    except (OSError, RuntimeError) as exc:
        raise IndexAccessError(f"Cannot resolve index database path: {exc}") from exc

    try:
        return _open_db(path, create=create)
    except OSError as exc:
        raise IndexAccessError(f"Cannot access index database {path}: {exc}") from exc


def _open_db(path: Path, *, create: bool) -> sqlite3.Connection | None:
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
        try:
            conn = _connect_readonly(resolved_path, immutable=False)
            try:
                app_id, user_version, tables = _probe_metadata(conn, path)
            except Exception:
                conn.close()
                raise
        except sqlite3.OperationalError:
            wal_path = Path(f"{resolved_path}-wal")
            try:
                wal_size = wal_path.stat().st_size
            except FileNotFoundError:
                wal_size = 0
            if wal_size > 0:
                raise IndexAccessError(
                    f"Cannot read index database {path} with uncheckpointed WAL in read-only mode"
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
                problems.extend(_integrity_problems(conn))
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
                    integrity_problems = _integrity_problems(probe)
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
                probe.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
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
