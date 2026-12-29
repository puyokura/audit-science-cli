"""check implementation: local-only identifier lookup with three-layer output."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from . import config, db
from .models import IdentifierInput, SyncState

HAD_PREVIOUS_NOTE = (
    "Previously listed in the public snapshot but no longer active; "
    "may have been retracted as a false positive or reclassified."
)
STALE_FINDING_NOTE = "Local index is stale (older than 168 hours); finding status is unverified."


class IndexNotReadyError(Exception):
    """Raised when the local index has never completed a sync."""


def freshness_fields(
    conn: sqlite3.Connection, *, now: datetime | None = None
) -> tuple[SyncState, dict[str, Any]]:
    state = db.get_sync_state(conn)
    age_hours, freshness, stale = db.compute_freshness(state.snapshot_as_of, now=now)
    fields: dict[str, Any] = {
        "coverage": state.coverage,
        "snapshot_as_of": state.snapshot_as_of,
        "index_age_hours": round(age_hours, 4) if age_hours is not None else None,
        "freshness": freshness,
        "stale_index": stale,
        "scope_note": config.SCOPE_NOTE,
    }
    return state, fields


def _merge_inputs(inputs: list[IdentifierInput]) -> list[IdentifierInput]:
    merged: list[IdentifierInput] = []
    by_key: dict[tuple[str, str], IdentifierInput] = {}
    for item in inputs:
        if item.normalized is None:
            capped = item.locations[: config.MAX_LOCATIONS_PER_IDENTIFIER]
            merged.append(
                IdentifierInput(
                    identifier_type=item.identifier_type,
                    raw=item.raw,
                    normalized=None,
                    locations=list(capped),
                    locations_truncated=(
                        item.locations_truncated or len(item.locations) > len(capped)
                    ),
                )
            )
            continue
        key = (item.identifier_type, item.normalized)
        existing = by_key.get(key)
        if existing is None:
            capped = item.locations[: config.MAX_LOCATIONS_PER_IDENTIFIER]
            entry = IdentifierInput(
                identifier_type=item.identifier_type,
                raw=item.raw,
                normalized=item.normalized,
                locations=list(capped),
                locations_truncated=(item.locations_truncated or len(item.locations) > len(capped)),
            )
            by_key[key] = entry
            merged.append(entry)
        else:
            remaining = config.MAX_LOCATIONS_PER_IDENTIFIER - len(existing.locations)
            if len(item.locations) > remaining:
                existing.locations.extend(item.locations[: max(0, remaining)])
                existing.locations_truncated = True
            else:
                existing.locations.extend(item.locations)
            if item.locations_truncated:
                existing.locations_truncated = True
    return merged


def _paper_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "pmcid": row[9],
        "doi": row[10],
        "title": row[11],
        "journal": row[12],
        "year": row[13],
        "has_correction": bool(row[14]),
        "has_expression_of_concern": bool(row[15]),
        "is_retracted": bool(row[16]),
        "pubpeer_url": row[17],
    }


def _finding_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": int(row[0]),
        "title": row[1],
        "summary": row[2],
        "severity": row[3],
        "issue_type": row[4],
        "conclusion_impact": row[5],
        "impact_grade": row[6],
        "finding_url": row[7],
    }


def check_identifiers(
    conn: sqlite3.Connection,
    inputs: list[IdentifierInput],
    *,
    verbose: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check DOI/PMCID inputs against the local snapshot without any web access."""
    state, fields = freshness_fields(conn, now=now)
    if not db.is_index_ready(state):
        raise IndexNotReadyError("Local index has not been synced yet.")

    merged_all = _merge_inputs(inputs)
    identifiers_truncated = len(merged_all) > config.MAX_CHECK_IDENTIFIERS
    merged = merged_all[: config.MAX_CHECK_IDENTIFIERS]
    locations_truncated = any(item.locations_truncated for item in merged)
    hits: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    no_public_finding_count = 0
    stale_index = bool(fields["stale_index"])

    for item in merged:
        locations = [dict(location) for location in item.locations]
        if item.normalized is None:
            note = "Not a valid DOI." if item.identifier_type == "doi" else "Not a valid PMCID."
            entry: dict[str, Any] = {
                "identifier": item.raw,
                "identifier_type": item.identifier_type,
                "status": "invalid_identifier",
                "note": note,
                "locations": locations,
            }
            if item.locations_truncated:
                entry["locations_truncated"] = True
            attention.append(entry)
            results.append(entry)
            continue

        if item.identifier_type == "doi":
            rows = conn.execute(
                """
                SELECT f.id, f.title, f.summary, f.severity, f.issue_type,
                       f.conclusion_impact, f.impact_grade, f.finding_url,
                       f.paper_key, p.pmcid, p.doi_normalized, p.title, p.journal,
                       p.year, p.has_correction, p.has_expression_of_concern,
                       p.is_retracted, p.pubpeer_url
                FROM findings f
                JOIN papers p ON p.paper_key = f.paper_key
                WHERE f.tombstoned_at IS NULL AND f.doi_normalized = ?
                ORDER BY f.id
                """,
                (item.normalized,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT f.id, f.title, f.summary, f.severity, f.issue_type,
                       f.conclusion_impact, f.impact_grade, f.finding_url,
                       f.paper_key, p.pmcid, p.doi_normalized, p.title, p.journal,
                       p.year, p.has_correction, p.has_expression_of_concern,
                       p.is_retracted, p.pubpeer_url
                FROM findings f
                JOIN papers p ON p.paper_key = f.paper_key
                WHERE f.tombstoned_at IS NULL AND f.pmcid = ?
                ORDER BY f.id
                """,
                (item.normalized,),
            ).fetchall()

        if rows:
            groups: dict[str, list[tuple[Any, ...]]] = {}
            for row in rows:
                groups.setdefault(str(row[8]), []).append(row)
            for group_rows in groups.values():
                paper = _paper_dict(group_rows[0])
                findings = [_finding_dict(row) for row in group_rows]
                if stale_index:
                    entry = {
                        "identifier": item.normalized,
                        "identifier_type": item.identifier_type,
                        "status": "stale_finding_unverified",
                        "locations": locations,
                        "paper": paper,
                        "findings": findings,
                        "note": STALE_FINDING_NOTE,
                    }
                    if item.locations_truncated:
                        entry["locations_truncated"] = True
                    attention.append(entry)
                    results.append(entry)
                else:
                    entry = {
                        "identifier": item.normalized,
                        "identifier_type": item.identifier_type,
                        "status": "finding_present",
                        "locations": locations,
                        "paper": paper,
                        "findings": findings,
                    }
                    if item.locations_truncated:
                        entry["locations_truncated"] = True
                    hits.append(entry)
                    results.append(entry)
            continue

        if item.identifier_type == "doi":
            tombstoned_row = conn.execute(
                """
                SELECT 1 FROM findings f
                WHERE f.tombstoned_at IS NOT NULL AND f.doi_normalized = ?
                LIMIT 1
                """,
                (item.normalized,),
            ).fetchone()
        else:
            tombstoned_row = conn.execute(
                """
                SELECT 1 FROM findings f
                WHERE f.tombstoned_at IS NOT NULL AND f.pmcid = ?
                LIMIT 1
                """,
                (item.normalized,),
            ).fetchone()
        if tombstoned_row is not None:
            entry = {
                "identifier": item.normalized,
                "identifier_type": item.identifier_type,
                "status": "no_public_finding_as_of",
                "had_previous_record": True,
                "note": HAD_PREVIOUS_NOTE,
                "locations": locations,
            }
            if item.locations_truncated:
                entry["locations_truncated"] = True
            attention.append(entry)
            results.append(entry)
            continue

        no_public_finding_count += 1
        no_public_entry: dict[str, Any] = {
            "identifier": item.normalized,
            "identifier_type": item.identifier_type,
            "status": "no_public_finding_as_of",
            "locations": locations,
        }
        if item.locations_truncated:
            no_public_entry["locations_truncated"] = True
        results.append(no_public_entry)

    payload: dict[str, Any] = {
        "ok": True,
        **fields,
        "untrusted_external_data": True,
        "safety_note": config.SAFETY_NOTE,
        "truncated": identifiers_truncated or locations_truncated,
        "identifiers_truncated": identifiers_truncated,
        "locations_truncated": locations_truncated,
        "summary": {
            "total_checked": len(merged),
            "hits_count": len(hits),
            "attention_count": len(attention),
            "no_public_finding_count": no_public_finding_count,
        },
        "hits": hits,
        "attention": attention,
    }
    if verbose:
        payload["results"] = results
    return payload
