"""sync-index implementation: full public list snapshot with atomic replacement."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable
from typing import Any

from . import config, db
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
            pmcid = COALESCE(excluded.pmcid, papers.pmcid),
            doi_normalized = COALESCE(excluded.doi_normalized, papers.doi_normalized),
            title = COALESCE(NULLIF(excluded.title, ''), papers.title),
            journal = COALESCE(NULLIF(excluded.journal, ''), papers.journal),
            field = COALESCE(NULLIF(excluded.field, ''), papers.field),
            year = COALESCE(excluded.year, papers.year),
            citations = COALESCE(excluded.citations, papers.citations),
            has_correction = MAX(excluded.has_correction, papers.has_correction),
            has_expression_of_concern = MAX(
                excluded.has_expression_of_concern,
                papers.has_expression_of_concern
            ),
            is_retracted = MAX(excluded.is_retracted, papers.is_retracted),
            pubpeer_url = COALESCE(excluded.pubpeer_url, papers.pubpeer_url),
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
    for record in records:
        conn.execute(
            paper_sql,
            (
                record.paper_key,
                record.pmcid,
                record.doi_normalized,
                record.paper_title,
                record.journal,
                record.field,
                record.year,
                record.citations,
                int(record.has_correction),
                int(record.has_expression_of_concern),
                int(record.is_retracted),
                record.pubpeer_url,
                fetched_at,
                fetched_at,
            ),
        )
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
            print(message, file=sys.stderr)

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
    drop_threshold_percent = int(round(config.SYNC_DROP_THRESHOLD_RATIO * 100))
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
            UPDATE sync_state SET
                coverage = 'public_list_snapshot_as_of',
                snapshot_as_of = ?,
                last_sync_started_at = ?,
                last_sync_finished_at = ?,
                upstream_confirmed_total = ?,
                upstream_public_list_total = ?,
                local_active_total = ?,
                local_tombstoned_total = ?
            WHERE singleton = 1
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
    except Exception:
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
