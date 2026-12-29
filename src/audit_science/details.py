"""get implementation: finding detail cache, TTL invalidation, and safe output."""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from datetime import datetime
from typing import Any

from . import config, db
from .rate_limit import RateLimitedError
from .rpc import RpcClient, RpcHttpError, RpcNetworkError, SchemaChangedError

MAX_DETAIL_DEPTH = 32
MAX_DETAIL_COLLECTION_ITEMS = 1000
MAX_DETAIL_SERIALIZED_CHARS = 100_000
MAX_TRUNCATED_FIELDS = 100
MAX_TRUNCATED_PATH_CHARS = 200

_FIXED_METADATA_KEYS = frozenset(
    {
        "ok",
        "status",
        "safety_note",
        "untrusted_external_data",
        "finding_id",
        "source",
        "fetched_at",
        "stale",
        "stale_reason",
        "verification_sha256",
        "truncated",
        "truncated_fields",
    }
)


def _truncate(value: str | None, max_chars: int) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    if len(value) > max_chars:
        return value[:max_chars], True
    return value, False


def _normalize_sha256(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) != 64:
        return None
    if any(char not in "0123456789abcdefABCDEF" for char in value):
        return None
    return value


class _TruncatedFields:
    def __init__(self) -> None:
        self.fields: list[str] = []
        self._seen: set[str] = set()
        self._limit_reached = False

    def add(self, path: str) -> None:
        clipped = path[:MAX_TRUNCATED_PATH_CHARS]
        if clipped in self._seen:
            return
        if len(self.fields) >= MAX_TRUNCATED_FIELDS:
            if not self._limit_reached:
                self.fields.append(f"... ({MAX_TRUNCATED_FIELDS} field limit reached)")
                self._limit_reached = True
            return
        self._seen.add(clipped)
        self.fields.append(clipped)


def _sanitize_value(
    value: Any,
    max_chars: int,
    path: str,
    truncated_fields: _TruncatedFields,
    *,
    depth: int = 0,
    item_limit: int = MAX_DETAIL_COLLECTION_ITEMS,
) -> Any:
    if isinstance(value, str):
        if len(value) > max_chars:
            truncated_fields.add(path)
            return value[:max_chars]
        return value
    if depth >= MAX_DETAIL_DEPTH:
        truncated_fields.add(path)
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= item_limit:
                truncated_fields.add(path)
                break
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            result[key_text] = _sanitize_value(
                item,
                max_chars,
                child_path,
                truncated_fields,
                depth=depth + 1,
                item_limit=item_limit,
            )
        return result
    if isinstance(value, list):
        items: list[Any] = []
        for index, item in enumerate(value):
            if index >= item_limit:
                truncated_fields.add(path)
                break
            items.append(
                _sanitize_value(
                    item,
                    max_chars,
                    f"{path}[{index}]",
                    truncated_fields,
                    depth=depth + 1,
                    item_limit=item_limit,
                )
            )
        return items
    return value


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {value}")


def _valid_utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_json_value(value: Any) -> bool:
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, float):
            if not math.isfinite(current):
                return False
        elif isinstance(current, str):
            if not _valid_utf8(current):
                return False
        elif isinstance(current, dict):
            for key, item in current.items():
                if not isinstance(key, str) or not _valid_utf8(key):
                    return False
                stack.append(item)
        elif isinstance(current, list):
            stack.extend(current)
    return True


def _loads_strict(text: str) -> Any:
    try:
        try:
            parsed = json.loads(text, parse_constant=_reject_json_constant)
        except RecursionError:
            old_limit = sys.getrecursionlimit()
            try:
                sys.setrecursionlimit(max(old_limit, 10_000))
                parsed = json.loads(text, parse_constant=_reject_json_constant)
            finally:
                sys.setrecursionlimit(old_limit)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not _validate_json_value(parsed):
        return None
    return parsed


def _dumps_json(value: Any, **kwargs: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, **kwargs)
    except RecursionError:
        old_limit = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(max(old_limit, 10_000))
            return json.dumps(value, ensure_ascii=False, **kwargs)
        finally:
            sys.setrecursionlimit(old_limit)


def _evidence_to_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return _dumps_json(value, sort_keys=True)


def _extract_detail_fields(
    data: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None, list[Any], str]:
    finding = data.get("finding")
    finding_dict: dict[str, Any] = finding if isinstance(finding, dict) else {}
    evidence_text = _evidence_to_text(finding_dict.get("evidence_json"))
    script_value = finding_dict.get("verification_script")
    output_value = finding_dict.get("verification_output")
    sha_value = finding_dict.get("verification_sha256")
    script_text = script_value if isinstance(script_value, str) else None
    output_text = output_value if isinstance(output_value, str) else None
    sha_text = _normalize_sha256(sha_value)
    reviews_value = data.get("reviews")
    reviews: list[Any] = reviews_value if isinstance(reviews_value, list) else []
    raw_json = _dumps_json(data)
    return evidence_text, script_text, output_text, sha_text, reviews, raw_json


def _build_payload(
    raw_data: dict[str, Any],
    *,
    finding_id: int,
    source: str,
    fetched_at: str,
    evidence_text: str | None,
    verification_script: str | None,
    verification_output: str | None,
    verification_sha256: str | None,
    reviews: list[Any],
    include_script: bool,
    include_evidence: bool,
    max_chars: int,
    stale: bool = False,
    stale_reason: str | None = None,
) -> dict[str, Any]:
    finding_value = raw_data.get("finding")
    finding: dict[str, Any] = dict(finding_value) if isinstance(finding_value, dict) else {}
    raw_finding_sha = finding.get("verification_sha256")
    sha_rejected = (
        raw_finding_sha is not None
        and raw_finding_sha != ""
        and _normalize_sha256(raw_finding_sha) is None
    )
    for key in (
        "evidence_json",
        "verification_script",
        "verification_output",
        "verification_sha256",
    ):
        finding.pop(key, None)

    paper_value = raw_data.get("paper")
    linked_value = raw_data.get("linked_papers")
    sibling_value = raw_data.get("sibling_findings")
    paper: dict[str, Any] = paper_value if isinstance(paper_value, dict) else {}
    linked_papers: list[Any] = linked_value if isinstance(linked_value, list) else []
    sibling_findings: list[Any] = sibling_value if isinstance(sibling_value, list) else []
    reviews_list: list[Any] = reviews if isinstance(reviews, list) else []

    payload: dict[str, Any] = {
        "ok": True,
        "status": "active",
        "finding_id": finding_id,
        "source": source,
        "fetched_at": fetched_at,
        "stale": stale,
        "finding": finding,
        "paper": paper,
        "linked_papers": linked_papers,
        "reviews": reviews_list,
        "sibling_findings": sibling_findings,
        "verification_sha256": _normalize_sha256(verification_sha256),
        "untrusted_external_data": True,
        "safety_note": config.SAFETY_NOTE,
    }
    if stale and stale_reason is not None:
        payload["stale_reason"] = stale_reason

    reserved_keys = frozenset(payload) | {
        "stale_reason",
        "verification_script",
        "verification_output",
        "evidence_json",
        "truncated",
        "truncated_fields",
    }
    unknown_keys: list[str] = []
    for key, value in raw_data.items():
        if key not in reserved_keys:
            payload[key] = value
            unknown_keys.append(key)

    truncated_fields = _TruncatedFields()
    if sha_rejected:
        truncated_fields.add("verification_sha256")
    excluded_keys = _FIXED_METADATA_KEYS | {
        "verification_script",
        "verification_output",
        "evidence_json",
    }
    item_limit = min(MAX_DETAIL_COLLECTION_ITEMS, max(10, max_chars))
    for key in list(payload):
        if key in excluded_keys:
            continue
        payload[key] = _sanitize_value(
            payload[key],
            max_chars,
            key,
            truncated_fields,
            item_limit=item_limit,
        )

    truncated = bool(truncated_fields.fields)
    if include_script:
        script_value, script_truncated = _truncate(verification_script, max_chars)
        output_value, output_truncated = _truncate(verification_output, max_chars)
        payload["verification_script"] = script_value
        payload["verification_output"] = output_value
        if script_truncated:
            truncated = True
            truncated_fields.add("verification_script")
        if output_truncated:
            truncated = True
            truncated_fields.add("verification_output")
    if include_evidence:
        evidence_value, evidence_truncated = _truncate(evidence_text, max_chars)
        payload["evidence_json"] = evidence_value
        if evidence_truncated:
            truncated = True
            truncated_fields.add("evidence_json")

    payload["truncated"] = truncated
    if truncated_fields.fields:
        payload["truncated_fields"] = truncated_fields.fields

    def _serialized_size() -> int:
        return len(_dumps_json(payload, allow_nan=False))

    if _serialized_size() > MAX_DETAIL_SERIALIZED_CHARS:
        truncated = True
        for key in reversed(unknown_keys):
            payload.pop(key, None)
            truncated_fields.add(key)
        for key in ("verification_script", "verification_output", "evidence_json"):
            if _serialized_size() <= MAX_DETAIL_SERIALIZED_CHARS:
                break
            if isinstance(payload.get(key), str) and payload[key]:
                payload[key] = ""
                truncated_fields.add(key)
        for key in ("stale_reason", "fetched_at"):
            if _serialized_size() <= MAX_DETAIL_SERIALIZED_CHARS:
                break
            if isinstance(payload.get(key), str) and len(payload[key]) > 200:
                payload[key] = payload[key][:200]
                truncated_fields.add(key)
        array_keys = frozenset({"sibling_findings", "linked_papers", "reviews"})
        for key in ("sibling_findings", "linked_papers", "reviews", "paper", "finding"):
            if _serialized_size() <= MAX_DETAIL_SERIALIZED_CHARS:
                break
            if key in payload:
                payload[key] = [] if key in array_keys else {"truncated": True}
                truncated_fields.add(key)
    payload["truncated"] = truncated
    if truncated_fields.fields:
        payload["truncated_fields"] = truncated_fields.fields
    if _serialized_size() > MAX_DETAIL_SERIALIZED_CHARS:
        payload["truncated"] = True
        payload["truncated_fields"] = ["... (fields omitted)"]
    return payload


def _get_tombstone_row(conn: sqlite3.Connection, finding_id: int) -> tuple[Any, ...] | None:
    row: tuple[Any, ...] | None = conn.execute(
        "SELECT tombstoned_at, finding_url FROM findings "
        "WHERE id = ? AND tombstoned_at IS NOT NULL",
        (finding_id,),
    ).fetchone()
    return row


def _tombstoned_payload(finding_id: int, tombstone_row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "ok": True,
        "status": "tombstoned",
        "finding_id": finding_id,
        "tombstoned_at": tombstone_row[0],
        "finding_url": tombstone_row[1],
        "untrusted_external_data": True,
        "safety_note": config.SAFETY_NOTE,
    }


def _build_from_cache(
    cache_row: tuple[Any, ...],
    *,
    finding_id: int,
    include_script: bool,
    include_evidence: bool,
    max_chars: int,
    stale: bool = False,
    stale_reason: str | None = None,
) -> dict[str, Any] | None:
    raw_json = cache_row[5]
    if not isinstance(raw_json, str):
        return None
    raw_data = _loads_strict(raw_json)
    if not isinstance(raw_data, dict):
        return None
    stored_strings: list[str | None] = []
    for index in (0, 1, 2, 3, 4):
        value = cache_row[index]
        if value is not None and (not isinstance(value, str) or not _valid_utf8(value)):
            return None
        stored_strings.append(value if isinstance(value, str) else None)
    evidence_text, script_text, output_text, sha_text, reviews_json = stored_strings
    reviews: list[Any] = []
    if reviews_json is not None:
        parsed_reviews = _loads_strict(reviews_json)
        if not isinstance(parsed_reviews, list):
            return None
        reviews = parsed_reviews
    return _build_payload(
        raw_data,
        finding_id=finding_id,
        source="local_cache",
        fetched_at=str(cache_row[6]),
        evidence_text=evidence_text,
        verification_script=script_text,
        verification_output=output_text,
        verification_sha256=sha_text,
        reviews=reviews,
        include_script=include_script,
        include_evidence=include_evidence,
        max_chars=max_chars,
        stale=stale,
        stale_reason=stale_reason,
    )


def get_finding_detail(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    include_script: bool = False,
    include_evidence: bool = False,
    max_chars: int = config.DEFAULT_GET_MAX_CHARS,
    client: RpcClient | None = None,
    base_url: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return one finding detail, using local cache and upstream fetch as specified."""
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    current_time = now if now is not None else config.utc_now()

    local_row = conn.execute(
        "SELECT tombstoned_at, finding_url FROM findings WHERE id = ?",
        (finding_id,),
    ).fetchone()
    if local_row is not None and local_row[0] is not None:
        return _tombstoned_payload(finding_id, local_row)

    cache_row = conn.execute(
        """
        SELECT evidence_json, verification_script, verification_output,
               verification_sha256, reviews_json, raw_json, fetched_at
        FROM finding_details WHERE finding_id = ?
        """,
        (finding_id,),
    ).fetchone()

    cache_valid = False
    if cache_row is not None and isinstance(cache_row[6], str):
        try:
            fetched_dt = config.parse_utc_iso(cache_row[6])
            age_seconds = (current_time - fetched_dt).total_seconds()
            within_ttl = 0.0 <= age_seconds <= config.DETAIL_TTL_HOURS * 3600.0
            after_sync = True
            state = db.get_sync_state(conn)
            if state.last_sync_finished_at is not None:
                last_sync_dt = config.parse_utc_iso(state.last_sync_finished_at)
                after_sync = fetched_dt >= last_sync_dt
            cache_valid = within_ttl and after_sync
        except (ValueError, OverflowError):
            cache_valid = False

    if cache_valid and cache_row is not None:
        cached = _build_from_cache(
            cache_row,
            finding_id=finding_id,
            include_script=include_script,
            include_evidence=include_evidence,
            max_chars=max_chars,
        )
        if cached is not None:
            return cached

    rpc_client = client if client is not None else RpcClient(conn, base_url=base_url)
    try:
        data = rpc_client.get_finding(finding_id)
    except (RateLimitedError, RpcNetworkError, RpcHttpError) as exc:
        reason: str | None = None
        if isinstance(exc, RateLimitedError):
            reason = f"rate_limited (retry_after={exc.retry_after:.1f}s)"
        elif isinstance(exc, RpcNetworkError):
            reason = f"network_error ({exc.message})"
        elif isinstance(exc, RpcHttpError) and 500 <= exc.status_code <= 599:
            reason = f"upstream_http_error ({exc.status_code})"
        if reason is not None and cache_row is not None:
            tombstone_row = _get_tombstone_row(conn, finding_id)
            if tombstone_row is not None:
                return _tombstoned_payload(finding_id, tombstone_row)
            cached = _build_from_cache(
                cache_row,
                finding_id=finding_id,
                include_script=include_script,
                include_evidence=include_evidence,
                max_chars=max_chars,
                stale=True,
                stale_reason=reason,
            )
            if cached is not None:
                return cached
        raise

    if not _validate_json_value(data):
        raise SchemaChangedError(
            "findings.get response contains non-finite numbers or invalid text"
        )
    tombstone_row = _get_tombstone_row(conn, finding_id)
    if tombstone_row is not None:
        return _tombstoned_payload(finding_id, tombstone_row)
    evidence_text, script_text, output_text, sha_text, reviews, raw_json = _extract_detail_fields(
        data
    )
    fetched_time = now if now is not None else config.utc_now()
    fetched_at = config.iso_from_datetime(fetched_time)
    conn.execute(
        """
        INSERT INTO finding_details (
            finding_id, evidence_json, verification_script, verification_output,
            verification_sha256, reviews_json, raw_json, fetched_at
        ) SELECT ?, ?, ?, ?, ?, ?, ?, ?
        WHERE NOT EXISTS (
            SELECT 1 FROM findings WHERE id = ? AND tombstoned_at IS NOT NULL
        )
        ON CONFLICT(finding_id) DO UPDATE SET
            evidence_json = excluded.evidence_json,
            verification_script = excluded.verification_script,
            verification_output = excluded.verification_output,
            verification_sha256 = excluded.verification_sha256,
            reviews_json = excluded.reviews_json,
            raw_json = excluded.raw_json,
            fetched_at = excluded.fetched_at
        """,
        (
            finding_id,
            evidence_text,
            script_text,
            output_text,
            sha_text,
            _dumps_json(reviews),
            raw_json,
            fetched_at,
            finding_id,
        ),
    )
    tombstone_row = _get_tombstone_row(conn, finding_id)
    if tombstone_row is not None:
        return _tombstoned_payload(finding_id, tombstone_row)
    return _build_payload(
        data,
        finding_id=finding_id,
        source="upstream",
        fetched_at=fetched_at,
        evidence_text=evidence_text,
        verification_script=script_text,
        verification_output=output_text,
        verification_sha256=sha_text,
        reviews=reviews,
        include_script=include_script,
        include_evidence=include_evidence,
        max_chars=max_chars,
    )
