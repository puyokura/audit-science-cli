"""SQLite connection lifecycle, schema initialization, and shared state helpers."""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import config
from .models import SyncState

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


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")


def _initialize_new(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        _apply_pragmas(conn)
        conn.executescript(DDL)
        conn.execute(f"PRAGMA application_id = {config.APP_ID};")
        conn.execute(f"PRAGMA user_version = {config.SCHEMA_VERSION};")
    except Exception:
        conn.close()
        raise
    return conn


def _backup_database(path: Path) -> Path:
    backup_path = Path(f"{path}.bak")
    os.replace(path, backup_path)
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
    """Open the index DB, validating application_id and migrating via .bak if needed."""
    path = db_path if db_path is not None else config.get_db_path()
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        return _initialize_new(path)

    if path.stat().st_size == 0:
        path.parent.mkdir(parents=True, exist_ok=True)
        return _initialize_new(path)

    try:
        probe = sqlite3.connect(str(path))
    except sqlite3.DatabaseError as exc:
        raise ForeignDatabaseError(f"Not a SQLite database: {path}") from exc
    try:
        app_id = int(probe.execute("PRAGMA application_id").fetchone()[0])
        user_version = int(probe.execute("PRAGMA user_version").fetchone()[0])
        table_count = int(
            probe.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
        )
    except sqlite3.DatabaseError as exc:
        raise ForeignDatabaseError(f"Not a usable audit-science database: {path}") from exc
    finally:
        probe.close()

    if app_id == 0 and table_count == 0:
        return _initialize_new(path)

    if app_id != config.APP_ID:
        raise ForeignDatabaseError(
            f"Database at {path} is not an audit-science index (application_id={app_id})."
        )

    if user_version != config.SCHEMA_VERSION:
        _backup_database(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return _initialize_new(path)

    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        _apply_pragmas(conn)
    except Exception:
        conn.close()
        raise
    return conn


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
    snapshot = config.parse_utc_iso(snapshot_as_of)
    age_hours = max(0.0, (reference - snapshot).total_seconds() / 3600.0)
    if age_hours > config.INDEX_STALE_AGE_HOURS:
        return age_hours, "stale_index", True
    if age_hours > config.INDEX_WARN_AGE_HOURS:
        return age_hours, "warn", False
    return age_hours, "fresh", False
