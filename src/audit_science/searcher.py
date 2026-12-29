"""search implementation: local FTS5 search with safe query escaping and filters."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from . import config, db
from .checker import IndexNotReadyError, freshness_fields

VALID_SORTS = ("relevance", "newest", "citations")


def build_fts_query(query: str) -> str | None:
    """Escape whitespace-delimited tokens into an FTS5 AND query."""
    # SQLite FTS5 parses MATCH expressions as C strings; strip NUL bytes so
    # embedded "\x00" cannot truncate a quoted token into an unterminated string.
    tokens = query.replace("\x00", " ").split()
    if not tokens:
        return None
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    return " AND ".join(quoted)


def _escape_like(value: str) -> str:
    """Escape SQLite LIKE metacharacters for use with ESCAPE '\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_findings(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    severity: str | None = None,
    field: str | None = None,
    journal: str | None = None,
    year: int | None = None,
    sort: str = "relevance",
    limit: int = config.DEFAULT_SEARCH_LIMIT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Search active findings using local FTS5 and structured filters."""
    if query is not None and query.replace("\x00", "").strip() == "":
        raise ValueError("query must not be empty or whitespace-only")
    state, fields = freshness_fields(conn, now=now)
    if not db.is_index_ready(state):
        raise IndexNotReadyError("Local index has not been synced yet.")
    if sort not in VALID_SORTS:
        raise ValueError(f"Unsupported sort order: {sort}")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    effective_limit = min(limit, config.MAX_SEARCH_LIMIT)

    fts_query = build_fts_query(query) if query is not None else None
    sql_parts = [
        """
        SELECT f.id, f.title, f.summary, f.severity, f.issue_type,
               f.conclusion_impact, f.impact_grade, f.impact_score, f.finding_url,
               f.created_at, f.pmcid, f.doi_normalized, p.title, p.journal, p.field,
               p.year, p.citations, p.has_correction, p.has_expression_of_concern,
               p.is_retracted, p.pubpeer_url
        FROM findings f
        JOIN papers p ON p.paper_key = f.paper_key
        """
    ]
    params: list[Any] = []
    where_clauses = ["f.tombstoned_at IS NULL"]
    if fts_query is not None:
        sql_parts.append("JOIN findings_fts ON findings_fts.rowid = f.id")
        where_clauses.append("findings_fts MATCH ?")
        params.append(fts_query)
    if severity is not None and severity.strip() != "":
        where_clauses.append("LOWER(f.severity) = ?")
        params.append(severity.strip().lower())
    field_text = field.strip() if field is not None else ""
    if field_text:
        where_clauses.append("LOWER(p.field) LIKE '%' || LOWER(?) || '%' ESCAPE '\\'")
        params.append(_escape_like(field_text))
    journal_text = journal.strip() if journal is not None else ""
    if journal_text:
        where_clauses.append("LOWER(p.journal) LIKE '%' || LOWER(?) || '%' ESCAPE '\\'")
        params.append(_escape_like(journal_text))
    if year is not None:
        where_clauses.append("p.year = ?")
        params.append(year)

    sql_parts.append("WHERE " + " AND ".join(where_clauses))

    if sort == "citations":
        order_by = "ORDER BY (p.citations IS NULL) ASC, p.citations DESC, f.id DESC"
    elif sort == "newest":
        order_by = "ORDER BY (f.created_at IS NULL) ASC, f.created_at DESC, f.id DESC"
    else:
        if fts_query is not None:
            order_by = "ORDER BY bm25(findings_fts), f.id"
        else:
            order_by = "ORDER BY (f.created_at IS NULL) ASC, f.created_at DESC, f.id DESC"

    sql_parts.append(order_by)
    sql_parts.append("LIMIT ?")
    params.append(effective_limit)

    rows = conn.execute(" ".join(sql_parts), params).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        results.append(
            {
                "id": int(row[0]),
                "title": row[1],
                "summary": row[2],
                "severity": row[3],
                "issue_type": row[4],
                "conclusion_impact": row[5],
                "impact_grade": row[6],
                "impact_score": row[7],
                "finding_url": row[8],
                "created_at": row[9],
                "pmcid": row[10],
                "doi": row[11],
                "paper_title": row[12],
                "journal": row[13],
                "field": row[14],
                "year": row[15],
                "citations": row[16],
                "has_correction": bool(row[17]),
                "has_expression_of_concern": bool(row[18]),
                "is_retracted": bool(row[19]),
                "pubpeer_url": row[20],
            }
        )

    return {
        "ok": True,
        **fields,
        "untrusted_external_data": True,
        "safety_note": config.SAFETY_NOTE,
        "query": query,
        "filters": {
            "severity": severity,
            "field": field,
            "journal": journal,
            "year": year,
        },
        "sort": sort,
        "limit": effective_limit,
        "count": len(results),
        "results": results,
    }
