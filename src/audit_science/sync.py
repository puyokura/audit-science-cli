"""sync-index implementation: full public list snapshot with atomic replacement."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from . import config, db, output
from .models import FindingRecord
from .rpc import RpcClient, SchemaChangedError


class SyncCountDropError(Exception):
    """Raised when the fetched active count drops by more than the safety threshold."""

    def __init__(self, previous_count: int, fetched_count: int) -> None:
        self.previous_count = previous_count
        self.fetched_count = fetched_count
        super().__init__(
            f"Fetched {fetched_count} findings, down from {previous_count}; "
            "refusing to replace the local index"
        )


class SyncIncompleteError(Exception):
    """Raised when the fetched unique count falls short of the expected upstream count."""

    def __init__(self, expected_count: int, fetched_count: int) -> None:
        self.expected_count = expected_count
        self.fetched_count = fetched_count
        super().__init__(
            f"Fetched {fetched_count} unique findings, expected {expected_count}; "
            "refusing to replace the local index"
        )


class SyncStaleError(Exception):
    """Raised when a newer sync has already updated the index before this sync applies."""

    def __init__(self, existing_started_at: str, sync_started_at: str) -> None:
        self.existing_started_at = existing_started_at
        self.sync_started_at = sync_started_at
        super().__init__(
            f"Sync started at {sync_started_at} is older than the last applied sync "
            f"started at {existing_started_at}; refusing to overwrite newer index"
        )


def _first_non_empty(values: list[str]) -> str:
    return next((value for value in values if value != ""), "")


def _first_non_null_int(values: list[int | None]) -> int | None:
    return next((value for value in values if value is not None), None)


def _upsert_records(
    conn: sqlite3.Connection,
    records: list[FindingRecord],
    fetched_at: str,
) -> None:
    paper_sql = """
        INSERT INTO papers (
            paper_key, pmcid, doi_normalized, title, journal, field, year, citations,
            has_correction, has_expression_of_concern, is_retracted, pubpeer_url,
            fetched_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(paper_key) DO UPDATE SET
            pmcid = excluded.pmcid,
            doi_normalized = excluded.doi_normalized,
            title = excluded.title,
            journal = excluded.journal,
            field = excluded.field,
            year = excluded.year,
            citations = excluded.citations,
            has_correction = excluded.has_correction,
            has_expression_of_concern = excluded.has_expression_of_concern,
            is_retracted = excluded.is_retracted,
            pubpeer_url = excluded.pubpeer_url,
            fetched_at = excluded.fetched_at,
            updated_at = excluded.updated_at
    """
    finding_sql = """
        INSERT INTO findings (
            id, paper_key, pmcid, doi_normalized, title, summary, issue_type, severity,
            conclusion_impact, impact_grade, impact_score, finding_url, created_at,
            fetched_at, tombstoned_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT(id) DO UPDATE SET
            paper_key = excluded.paper_key,
            pmcid = excluded.pmcid,
            doi_normalized = excluded.doi_normalized,
            title = excluded.title,
            summary = excluded.summary,
            issue_type = excluded.issue_type,
            severity = excluded.severity,
            conclusion_impact = excluded.conclusion_impact,
            impact_grade = excluded.impact_grade,
            impact_score = excluded.impact_score,
            finding_url = excluded.finding_url,
            created_at = excluded.created_at,
            fetched_at = excluded.fetched_at,
            tombstoned_at = NULL
    """
    records_by_paper: dict[str, list[FindingRecord]] = {}
    for record in records:
        records_by_paper.setdefault(record.paper_key, []).append(record)

    # Aggregate metadata within this snapshot only, then overwrite papers rows so
    # values and flags cleared upstream do not survive from previous syncs.
    for paper_key, group in sorted(records_by_paper.items()):
        ordered_group = sorted(group, key=lambda r: r.id)
        conn.execute(
            paper_sql,
            (
                paper_key,
                _first_non_empty([r.pmcid for r in ordered_group if r.pmcid is not None]) or None,
                _first_non_empty(
                    [r.doi_normalized for r in ordered_group if r.doi_normalized is not None]
                )
                or None,
                _first_non_empty([r.paper_title for r in ordered_group]),
                _first_non_empty([r.journal for r in ordered_group]),
                _first_non_empty([r.field for r in ordered_group]),
                _first_non_null_int([r.year for r in ordered_group]),
                _first_non_null_int([r.citations for r in ordered_group]),
                int(any(r.has_correction for r in ordered_group)),
                int(any(r.has_expression_of_concern for r in ordered_group)),
                int(any(r.is_retracted for r in ordered_group)),
                _first_non_empty(
                    [r.pubpeer_url for r in ordered_group if r.pubpeer_url is not None]
                )
                or None,
                fetched_at,
                fetched_at,
            ),
        )

    for record in records:
        conn.execute(
            finding_sql,
            (
                record.id,
                record.paper_key,
                record.pmcid,
                record.doi_normalized,
                record.finding_title,
                record.summary,
                record.issue_type,
                record.severity,
                record.conclusion_impact,
                record.impact_grade,
                record.impact_score,
                record.finding_url,
                record.created_at,
                fetched_at,
            ),
        )


def sync_index(
    conn: sqlite3.Connection,
    *,
    client: RpcClient,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Fetch the complete public findings list and atomically replace the local index."""
    progress_func: Callable[[str], None]
    if progress is not None:
        progress_func = progress
    else:

        def _default_progress(message: str) -> None:
            with contextlib.suppress(Exception):
                output.safe_stderr_write(message + "\n")

        progress_func = _default_progress

    sync_started_at = config.utc_now_iso()
    stats = client.get_stats_overview()

    fetched_by_id: dict[int, FindingRecord] = {}
    page_number = 1
    total_pages = 1
    upstream_public_total = 0
    first_page = True

    while True:
        page = client.list_findings(page_number, 100)
        if first_page:
            upstream_public_total = page.total
            first_page = False
        total_pages = max(total_pages, page.total_pages)
        if total_pages > config.MAX_SYNC_PAGES:
            raise SchemaChangedError(
                f"findings.list total_pages {total_pages} exceeds safety limit "
                f"{config.MAX_SYNC_PAGES}"
            )
        display_total = max(total_pages, 1)
        progress_func(f"Syncing page {page_number}/{display_total}...")
        for item in page.items:
            fetched_by_id[item.id] = item
        if page_number >= total_pages or not page.items:
            break
        page_number += 1

    previous_state = db.get_sync_state(conn)
    previous_active = previous_state.local_active_total
    fetched_count = len(fetched_by_id)
    drop_threshold_percent = round(config.SYNC_DROP_THRESHOLD_RATIO * 100)
    if not force:
        if (
            upstream_public_total > 0
            and fetched_count * 100 < upstream_public_total * drop_threshold_percent
        ) or (upstream_public_total == 0 and fetched_count == 0):
            raise SyncIncompleteError(upstream_public_total, fetched_count)
        if previous_active > 0 and fetched_count * 100 < previous_active * drop_threshold_percent:
            raise SyncCountDropError(previous_active, fetched_count)

    sync_finished_at = config.utc_now_iso()
    records = list(fetched_by_id.values())
    fetched_ids = set(fetched_by_id)

    conn.execute("BEGIN IMMEDIATE")
    try:
        stale_row = conn.execute(
            "SELECT last_sync_started_at FROM sync_state WHERE singleton = 1"
        ).fetchone()
        existing_started_at = (
            str(stale_row[0]) if stale_row is not None and stale_row[0] is not None else None
        )
        if existing_started_at is not None:
            try:
                existing_started_dt = config.parse_utc_iso(existing_started_at)
            except ValueError as exc:
                raise db.IndexSchemaError(
                    "sync_state.last_sync_started_at is not a valid ISO-8601 timestamp"
                ) from exc
            sync_started_dt = config.parse_utc_iso(sync_started_at)
            future_limit = sync_started_dt + timedelta(seconds=config.SYNC_START_FUTURE_SKEW_SEC)
            is_anomalous_future = existing_started_dt > future_limit
            if not force and not is_anomalous_future and existing_started_dt > sync_started_dt:
                raise SyncStaleError(existing_started_at, sync_started_at)

        existing_ids = {int(row[0]) for row in conn.execute("SELECT id FROM findings").fetchall()}
        active_existing_ids = {
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM findings WHERE tombstoned_at IS NULL"
            ).fetchall()
        }
        added = len(fetched_ids - existing_ids)
        updated = len(fetched_ids & existing_ids)
        newly_tombstoned = len(active_existing_ids - fetched_ids)

        _upsert_records(conn, records, sync_finished_at)

        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _sync_fetched_ids (id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM _sync_fetched_ids")
        conn.executemany(
            "INSERT INTO _sync_fetched_ids (id) VALUES (?)",
            [(finding_id,) for finding_id in fetched_ids],
        )
        conn.execute(
            "UPDATE findings SET tombstoned_at = ? "
            "WHERE tombstoned_at IS NULL AND id NOT IN (SELECT id FROM _sync_fetched_ids)",
            (sync_finished_at,),
        )
        conn.execute(
            "DELETE FROM finding_details WHERE finding_id IN "
            "(SELECT id FROM findings WHERE tombstoned_at IS NOT NULL)"
        )
        conn.execute(
            "DELETE FROM papers WHERE paper_key NOT IN (SELECT DISTINCT paper_key FROM findings)"
        )

        conn.execute("DELETE FROM findings_fts")
        conn.execute(
            """
            INSERT INTO findings_fts (
                rowid, finding_id, paper_title, finding_title, summary, journal, field
            )
            SELECT f.id, CAST(f.id AS TEXT), p.title, f.title, f.summary, p.journal, p.field
            FROM findings f
            JOIN papers p ON p.paper_key = f.paper_key
            WHERE f.tombstoned_at IS NULL
            """
        )

        tombstoned_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NOT NULL"
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO sync_state (
                singleton,
                coverage,
                snapshot_as_of,
                last_sync_started_at,
                last_sync_finished_at,
                upstream_confirmed_total,
                upstream_public_list_total,
                local_active_total,
                local_tombstoned_total
            ) VALUES (1, 'public_list_snapshot_as_of', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET
                coverage = 'public_list_snapshot_as_of',
                snapshot_as_of = excluded.snapshot_as_of,
                last_sync_started_at = excluded.last_sync_started_at,
                last_sync_finished_at = excluded.last_sync_finished_at,
                upstream_confirmed_total = excluded.upstream_confirmed_total,
                upstream_public_list_total = excluded.upstream_public_list_total,
                local_active_total = excluded.local_active_total,
                local_tombstoned_total = excluded.local_tombstoned_total
            """,
            (
                sync_started_at,
                sync_started_at,
                sync_finished_at,
                stats.confirmed_findings,
                upstream_public_total,
                len(fetched_by_id),
                tombstoned_total,
            ),
        )
        conn.commit()
    except sqlite3.OperationalError as exc:
        if conn.in_transaction:
            conn.rollback()
        raise db.IndexAccessError(f"Cannot apply sync to index database: {exc}") from exc
    except sqlite3.DatabaseError as exc:
        if conn.in_transaction:
            conn.rollback()
        raise db.IndexSchemaError(f"Index database error during sync: {exc}") from exc
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise

    return {
        "ok": True,
        "coverage": "public_list_snapshot_as_of",
        "snapshot_as_of": sync_started_at,
        "finished_at": sync_finished_at,
        "counts": {
            "upstream_confirmed_total": stats.confirmed_findings,
            "upstream_public_list_total": upstream_public_total,
            "local_active_total": len(fetched_by_id),
            "added": added,
            "updated": updated,
            "newly_tombstoned": newly_tombstoned,
        },
    }
