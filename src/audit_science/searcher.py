"""search implementation: local FTS5 search with safe query escaping and filters."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import config, db
from .checker import IndexNotReadyError, freshness_fields

VALID_SORTS = ("relevance", "newest", "citations")
VALID_SEVERITIES = ("critical", "high", "medium", "low")


def build_fts_query(query: str) -> str | None:
    """Escape whitespace-delimited tokens into an FTS5 AND query."""
    # SQLite FTS5 parses MATCH expressions as C strings; strip NUL bytes so
    # embedded "\x00" cannot truncate a quoted token into an unterminated string.
    tokens = query.replace("\x00", " ").split()
    if not tokens:
        return None
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    return " AND ".join(quoted)


def _casefold(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


def _serialized_size(payload: dict[str, Any]) -> int:
    # ensure_ascii=True is never shorter in characters than ensure_ascii=False,
    # so fitting against it guarantees both stdout serialization forms fit.
    return len(json.dumps(payload, ensure_ascii=True, allow_nan=False))


def _build_results(rows: list[tuple[Any, ...]], cap: int) -> tuple[list[dict[str, Any]], set[str]]:
    results: list[dict[str, Any]] = []
    truncated_fields: set[str] = set()
    keys = (
        "id",
        "title",
        "summary",
        "severity",
        "issue_type",
        "conclusion_impact",
        "impact_grade",
        "impact_score",
        "finding_url",
        "created_at",
        "pmcid",
        "doi",
        "paper_title",
        "journal",
        "field",
        "year",
        "citations",
        "has_correction",
        "has_expression_of_concern",
        "is_retracted",
        "pubpeer_url",
    )
    for row in rows:
        item: dict[str, Any] = {}
        item_truncated = False
        for key, value in zip(keys, row, strict=True):
            if isinstance(value, str) and len(value) > cap:
                value = value[:cap]
                item_truncated = True
                truncated_fields.add(f"results[].{key}")
            item[key] = value
        if item_truncated:
            item["truncated"] = True
        results.append(item)
    return results, truncated_fields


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
    conn.create_function("unicode_casefold", 1, _casefold, deterministic=True)
    severity_text = severity.strip().casefold() if severity is not None else ""
    severity_norm = severity_text or None
    if severity_norm is not None and severity_norm not in VALID_SEVERITIES:
        raise ValueError(f"Unsupported severity: {severity}")
    field_text = field.strip() if field is not None else ""
    field_norm = field_text or None
    journal_text = journal.strip() if journal is not None else ""
    journal_norm = journal_text or None
    effective_limit = min(limit, config.MAX_SEARCH_LIMIT)

    fts_query = build_fts_query(query) if query is not None else None
    effective_sort = sort if (sort != "relevance" or fts_query is not None) else "newest"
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
    if severity_norm is not None:
        where_clauses.append("unicode_casefold(f.severity) = ?")
        params.append(severity_norm)
    if field_norm is not None:
        where_clauses.append("INSTR(unicode_casefold(p.field), ?) > 0")
        params.append(field_norm.casefold())
    if journal_norm is not None:
        where_clauses.append("INSTR(unicode_casefold(p.journal), ?) > 0")
        params.append(journal_norm.casefold())
    if year is not None:
        where_clauses.append("p.year = ?")
        params.append(year)

    sql_parts.append("WHERE " + " AND ".join(where_clauses))

    if sort == "citations":
        order_by = "ORDER BY (p.citations IS NULL) ASC, p.citations DESC, f.id DESC"
    elif sort == "newest" or fts_query is None:
        order_by = "ORDER BY (f.created_at IS NULL) ASC, f.created_at DESC, f.id DESC"
    else:
        order_by = "ORDER BY bm25(findings_fts), f.id"

    sql_parts.append(order_by)
    sql_parts.append("LIMIT ?")
    params.append(effective_limit)

    rows = conn.execute(" ".join(sql_parts), params).fetchall()

    def build_payload(cap: int) -> dict[str, Any]:
        results, truncated_fields = _build_results(rows, cap)

        def clip_meta(value: str | None, label: str) -> str | None:
            if value is not None and len(value) > cap:
                truncated_fields.add(label)
                return value[:cap]
            return value

        payload: dict[str, Any] = {
            "ok": True,
            **fields,
            "untrusted_external_data": True,
            "safety_note": config.SAFETY_NOTE,
            "query": clip_meta(query, "query"),
            "filters": {
                "severity": clip_meta(severity_norm, "filters.severity"),
                "field": clip_meta(field_norm, "filters.field"),
                "journal": clip_meta(journal_norm, "filters.journal"),
                "year": year,
            },
            "sort": effective_sort,
            "limit": effective_limit,
            "count": len(results),
            "results": results,
            "truncated": bool(truncated_fields),
        }
        if truncated_fields:
            payload["truncated_fields"] = sorted(truncated_fields)
        return payload

    payload = build_payload(config.MAX_DISPLAY_TEXT_CHARS)
    if _serialized_size(payload) > config.MAX_SEARCH_OUTPUT_CHARS:
        lo, hi = 0, config.MAX_DISPLAY_TEXT_CHARS
        best: dict[str, Any] | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = build_payload(mid)
            if _serialized_size(candidate) <= config.MAX_SEARCH_OUTPUT_CHARS:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        payload = best if best is not None else build_payload(0)
        payload["truncated"] = True
    return payload
