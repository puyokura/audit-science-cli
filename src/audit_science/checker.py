"""check implementation: local-only identifier lookup with three-layer output."""

from __future__ import annotations

import json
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
            key = (item.identifier_type, item.raw)
        else:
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


def _truncate_strings(
    value: Any,
    cap: int,
    path: str,
    truncated_fields: set[str],
) -> Any:
    if isinstance(value, str):
        if cap >= 0 and len(value) > cap:
            truncated_fields.add(path)
            return value[:cap]
        return value
    if isinstance(value, dict):
        return {
            key: _truncate_strings(child, cap, f"{path}.{key}", truncated_fields)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_truncate_strings(child, cap, f"{path}[]", truncated_fields) for child in value]
    return value


def _compact_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "identifier": entry["identifier"],
        "identifier_type": entry["identifier_type"],
        "status": entry["status"],
    }


def _serialized_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=True, allow_nan=False))


def check_identifiers(
    conn: sqlite3.Connection,
    inputs: list[IdentifierInput],
    *,
    verbose: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check DOI/PMCID inputs against the local snapshot without any web access."""
    for item in inputs:
        if item.identifier_type not in ("doi", "pmcid"):
            raise ValueError(f"Unsupported identifier_type: {item.identifier_type!r}")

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

    summary: dict[str, int] = {
        "total_checked": len(merged),
        "hits_count": len(hits),
        "attention_count": len(attention),
        "no_public_finding_count": no_public_finding_count,
    }
    skipped_count = len(merged_all) - len(merged)
    if skipped_count:
        summary["skipped_count"] = skipped_count
    base_truncated = identifiers_truncated or locations_truncated

    def build_payload(
        cap: int,
        results_mode: str,
        omit_identifiers: bool = False,
        compact_all: bool = False,
    ) -> dict[str, Any]:
        truncated_fields: set[str] = set()

        def clip_entries(entries: list[dict[str, Any]], root: str) -> list[dict[str, Any]]:
            clipped: list[dict[str, Any]] = []
            for entry in entries:
                local_fields: set[str] = set()
                item = _truncate_strings(entry, cap, f"{root}[]", local_fields)
                if local_fields:
                    truncated_fields.update(local_fields)
                    if isinstance(item, dict):
                        item["truncated"] = True
                clipped.append(item)
            if omit_identifiers:
                for item in clipped:
                    if isinstance(item, dict):
                        item.pop("identifier", None)
            return clipped

        def compact_entries(entries: list[dict[str, Any]], root: str) -> list[dict[str, Any]]:
            compacted: list[dict[str, Any]] = []
            for entry in entries:
                compact = _compact_entry(entry)
                if omit_identifiers:
                    compact.pop("identifier", None)
                local_fields: set[str] = set()
                item = _truncate_strings(compact, cap, f"{root}[]", local_fields)
                if local_fields:
                    truncated_fields.update(local_fields)
                if isinstance(item, dict):
                    item["truncated"] = True
                compacted.append(item)
            return compacted

        reduced = results_mode != "full" or omit_identifiers
        payload: dict[str, Any] = {
            "ok": True,
            **fields,
            "untrusted_external_data": True,
            "safety_note": config.SAFETY_NOTE,
            "identifiers_truncated": identifiers_truncated,
            "locations_truncated": locations_truncated,
            "summary": summary,
            "hits": (compact_entries(hits, "hits") if compact_all else clip_entries(hits, "hits")),
            "attention": (
                compact_entries(attention, "attention")
                if compact_all
                else clip_entries(attention, "attention")
            ),
        }
        if verbose:
            if results_mode == "full" and not compact_all:
                payload["results"] = clip_entries(results, "results")
            else:
                compacted_results: list[dict[str, Any]] = []
                for item in results:
                    compact = _compact_entry(item)
                    if omit_identifiers:
                        compact.pop("identifier", None)
                    local_fields: set[str] = set()
                    clipped_item = _truncate_strings(
                        compact,
                        cap,
                        "results[]",
                        local_fields,
                    )
                    if local_fields:
                        truncated_fields.update(local_fields)
                        if isinstance(clipped_item, dict):
                            clipped_item["truncated"] = True
                    compacted_results.append(clipped_item)
                payload["results"] = compacted_results
        if truncated_fields or reduced:
            fields_set = set(truncated_fields)
            if results_mode != "full":
                fields_set.add("results")
            if omit_identifiers:
                fields_set.add("identifier")
            if compact_all:
                fields_set.update({"hits", "attention", "locations"})
            payload["truncated_fields"] = sorted(fields_set)
        payload["truncated"] = base_truncated or bool(truncated_fields) or reduced
        return payload

    cap = config.MAX_DISPLAY_TEXT_CHARS
    payload = build_payload(cap, "full")
    if _serialized_size(payload) > config.MAX_CHECK_OUTPUT_CHARS:
        lo, hi = 0, cap
        best: dict[str, Any] | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = build_payload(mid, "compact")
            if _serialized_size(candidate) <= config.MAX_CHECK_OUTPUT_CHARS:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        payload = best if best is not None else build_payload(0, "compact", omit_identifiers=True)
    if _serialized_size(payload) > config.MAX_CHECK_OUTPUT_CHARS:
        lo, hi = 0, cap
        best = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = build_payload(mid, "compact", compact_all=True)
            if _serialized_size(candidate) <= config.MAX_CHECK_OUTPUT_CHARS:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            payload = best
        else:
            payload = build_payload(
                0,
                "compact",
                omit_identifiers=True,
                compact_all=True,
            )
    if _serialized_size(payload) > config.MAX_CHECK_OUTPUT_CHARS:
        payload["hits"] = []
        payload["attention"] = []
        if verbose:
            payload["results"] = []
        fields_set = set(payload.get("truncated_fields", []))
        fields_set.update({"hits", "attention", "locations"})
        if verbose:
            fields_set.add("results")
        payload["truncated_fields"] = sorted(fields_set)
        payload["truncated"] = True
    return payload
