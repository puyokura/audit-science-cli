"""urllib-based RPC client with rate limiting, retries, and schema validation."""

from __future__ import annotations

import http.client
import json
import math
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from . import config
from .models import FindingRecord, FindingsPage, StatsOverview
from .normalize import normalize_doi, normalize_pmcid
from .rate_limit import RateLimitedError, http_request_lock, record_circuit_open, reserve_slot

_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1
_BODY_CHUNK_BYTES = 65536


class RpcError(Exception):
    """Base class for upstream RPC failures."""

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details: dict[str, Any] = details if details is not None else {}


class SchemaChangedError(RpcError):
    """Raised when an upstream response is not JSON or lacks required fields."""


class RpcNetworkError(RpcError):
    """Raised after retryable network errors are exhausted."""


class InvalidBaseUrlError(RpcError):
    """Raised when base_url is not a valid http(s) URL with a network location."""


class ResponseTooLargeError(RpcError):
    """Raised when an upstream response exceeds config.MAX_RESPONSE_BYTES."""


class RpcHttpError(RpcError):
    """Raised for non-retryable HTTP status errors or exhausted 5xx responses."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        body: str = "",
        hint: str | None = None,
    ) -> None:
        super().__init__(
            message,
            hint=hint,
            details={"status_code": status_code},
        )
        self.status_code = status_code
        self.body = body


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects instead of following them."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _validate_base_url(value: str) -> str:
    if not value.isascii():
        raise InvalidBaseUrlError("Invalid base_url: non-ASCII characters are not allowed")
    if any(char.isspace() or ord(char) <= 0x20 or 0x7F <= ord(char) <= 0x9F for char in value):
        raise InvalidBaseUrlError("Invalid base_url: contains whitespace or control characters")
    cleaned = value.rstrip("/")
    try:
        parts = urllib.parse.urlsplit(cleaned)
        port = parts.port
        hostname = parts.hostname
    except ValueError as exc:
        raise InvalidBaseUrlError("Invalid base_url: malformed URL") from exc
    if (
        parts.scheme.lower() not in ("http", "https")
        or not parts.netloc
        or not hostname
        or (port is not None and not 1 <= port <= 65535)
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
    ):
        raise InvalidBaseUrlError(
            "Invalid base_url: expected http/https URL with a host, "
            "and without credentials, query, or fragment"
        )
    return cleaned


def _set_response_socket_timeout(response: Any, timeout: float) -> None:
    current = response
    for _ in range(6):
        if current is None:
            return
        raw = getattr(current, "raw", None)
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is not None:
            with suppress(OSError):
                sock.settimeout(timeout)
            return
        current = getattr(current, "fp", None)


def _read_body_with_deadline(response: Any, deadline: float, max_bytes: int) -> bytes:
    """Read up to max_bytes (+1 probe byte) without letting a drip extend past deadline."""
    read1 = getattr(response, "read1", None)
    read_chunk = read1 if callable(read1) else response.read
    limit = max_bytes + 1
    buffer = bytearray()
    total = 0
    while total < limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise RpcNetworkError("Upstream response exceeded the total timeout")
        _set_response_socket_timeout(response, max(remaining, 0.001))
        try:
            chunk: bytes = read_chunk(min(_BODY_CHUNK_BYTES, limit - total))
        except (OSError, http.client.HTTPException) as exc:
            raise RpcNetworkError("Upstream response body read failed") from exc
        if not chunk:
            break
        buffer.extend(chunk)
        total += len(chunk)
    return bytes(buffer)


def _get_all_header_values(headers: Any, name: str) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
        if values:
            return [str(value) for value in values]
    get = getattr(headers, "get", None)
    if callable(get):
        value = get(name)
        return [str(value)] if value is not None else []
    return []


def _validate_content_length(headers: Any, actual_bytes: int) -> None:
    values = _get_all_header_values(headers, "Content-Length")
    if not values:
        return
    declared: list[int] = []
    for raw in values:
        for part in raw.split(","):
            text = part.strip()
            if not text or not text.isascii() or not text.isdigit():
                raise RpcNetworkError("Invalid Content-Length header from upstream")
            value = int(text)
            if value > _SQLITE_INT_MAX:
                raise RpcNetworkError("Content-Length header is out of range")
            declared.append(value)
    if not declared or len(set(declared)) != 1:
        raise RpcNetworkError("Conflicting Content-Length headers from upstream")
    expected = declared[0]
    if actual_bytes != expected:
        raise RpcNetworkError(
            f"Response body length {actual_bytes} does not match Content-Length {expected}"
        )


def _decompress_gzip(data: bytes, max_bytes: int) -> bytes:
    """Decompress a gzip payload with a strict cap on decompressed output size."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    output = bytearray()
    try:
        for offset in range(0, len(data), _BODY_CHUNK_BYTES):
            piece = data[offset : offset + _BODY_CHUNK_BYTES]
            while piece:
                budget = max_bytes + 1 - len(output)
                if budget <= 0:
                    raise ResponseTooLargeError(
                        f"Upstream decompressed response exceeds {max_bytes} bytes"
                    )
                output.extend(decompressor.decompress(piece, budget))
                piece = decompressor.unconsumed_tail
        budget = max_bytes + 1 - len(output)
        if budget <= 0:
            raise ResponseTooLargeError(f"Upstream decompressed response exceeds {max_bytes} bytes")
        output.extend(decompressor.flush(budget))
    except zlib.error as exc:
        raise SchemaChangedError("Upstream gzip response is invalid or corrupt") from exc
    if len(output) > max_bytes:
        raise ResponseTooLargeError(f"Upstream decompressed response exceeds {max_bytes} bytes")
    if not decompressor.eof:
        raise SchemaChangedError("Upstream gzip response is truncated")
    return bytes(output)


def parse_retry_after(value: str | None) -> float:
    """Parse an HTTP Retry-After header, falling back to the default breaker window."""
    if value is None or not value.strip():
        return config.CIRCUIT_BREAKER_DEFAULT_SEC
    text = value.strip()
    seconds: float
    try:
        seconds = float(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            seconds = (parsed - config.utc_now()).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return config.CIRCUIT_BREAKER_DEFAULT_SEC
    if not math.isfinite(seconds):
        return config.CIRCUIT_BREAKER_DEFAULT_SEC
    if seconds <= 0.0:
        return 0.0
    return min(seconds, config.MAX_RETRY_AFTER_SEC)


def _reject_json_constant(value: str) -> Any:
    raise SchemaChangedError(f"Non-finite JSON constant is not allowed: {value}")


def _loads_json_strict(text: str) -> Any:
    max_depth = config.MAX_JSON_DEPTH
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise SchemaChangedError(
                    f"Upstream JSON exceeds maximum nesting depth of {max_depth}"
                )
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except RecursionError:
        raise SchemaChangedError("Upstream JSON nesting is too deep") from None


def _ensure_sqlite_int(value: int, label: str) -> int:
    if not _SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX:
        raise SchemaChangedError(f"{label} is outside the SQLite 64-bit integer range")
    return value


def _ensure_utf8(value: str, label: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SchemaChangedError(f"{label} is not valid UTF-8 text") from exc
    return value


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaChangedError(f"Required integer field is missing or invalid: {field}")
    return _ensure_sqlite_int(value, field)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SchemaChangedError(f"Required string field is missing or invalid: {field}")
    return _ensure_utf8(value, field)


def _optional_str(value: Any, default: str = "", field: str = "optional string") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise SchemaChangedError(f"{field} must be a string or null")
    return _ensure_utf8(value, field)


def _optional_str_or_none(value: Any) -> str | None:
    return _ensure_utf8(value, "optional string") if isinstance(value, str) else None


def _bounded_optional_str(value: Any, field: str, default: str = "") -> str:
    text = _optional_str(value, default, field)
    if len(text) > config.MAX_TEXT_FIELD_CHARS:
        raise SchemaChangedError(f"{field} exceeds maximum text length")
    return text


def _optional_int(value: Any, field: str = "optional integer") -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return _ensure_sqlite_int(value, field)


def _optional_float(value: Any, field: str = "optional number") -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaChangedError(f"{field} must be a number or null")
    try:
        result = float(value)
    except OverflowError as exc:
        raise SchemaChangedError(f"{field} is not finite") from exc
    if not math.isfinite(result):
        raise SchemaChangedError(f"{field} is not finite")
    return result


def _optional_created_at(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaChangedError("items[].created_at must be a string")
    _ensure_utf8(value, "items[].created_at")
    try:
        parsed = config.parse_utc_iso(value)
    except (ValueError, OverflowError) as exc:
        raise SchemaChangedError("items[].created_at is not a valid ISO-8601 timestamp") from exc
    future_limit = config.utc_now() + timedelta(seconds=config.CREATED_AT_FUTURE_SKEW_SEC)
    if parsed > future_limit:
        raise SchemaChangedError("items[].created_at must not be in the future")
    return config.iso_from_datetime(parsed)


def _optional_bounded_int(
    value: Any,
    field: str,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaChangedError(f"{field} must be an integer or null")
    _ensure_sqlite_int(value, field)
    if value < min_value or (max_value is not None and value > max_value):
        raise SchemaChangedError(f"{field} is outside the allowed range")
    return value


def _optional_pubpeer_url(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaChangedError("items[].pubpeer_url must be a string or null")
    _ensure_utf8(value, "items[].pubpeer_url")
    if len(value) > config.MAX_TEXT_FIELD_CHARS:
        raise SchemaChangedError("items[].pubpeer_url exceeds maximum text length")
    if not value:
        return None
    if any(char.isspace() or unicodedata.category(char) in ("Cc", "Cf") for char in value):
        raise SchemaChangedError("items[].pubpeer_url contains whitespace or control characters")
    try:
        parts = urllib.parse.urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise SchemaChangedError("items[].pubpeer_url is not a valid URL") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc or not parts.hostname:
        raise SchemaChangedError("items[].pubpeer_url must be an http/https URL")
    if parts.username is not None or parts.password is not None:
        raise SchemaChangedError("items[].pubpeer_url must not include userinfo")
    return value


def _optional_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
    elif isinstance(value, str):
        text = value.strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
    raise SchemaChangedError("Boolean field must be a boolean, 'true'/'false', or 0/1")


def _first_valid_identifier(
    candidates: tuple[Any, ...], normalizer: Callable[[str], str | None]
) -> str | None:
    for candidate in candidates:
        if candidate is not None and not isinstance(candidate, str):
            raise SchemaChangedError("identifier fields must be a string or null")
    for candidate in candidates:
        if candidate is None:
            continue
        _ensure_utf8(candidate, "identifier")
        if len(candidate) > config.MAX_TEXT_FIELD_CHARS:
            raise SchemaChangedError("identifier exceeds maximum text length")
        normalized = normalizer(candidate)
        if normalized is not None:
            return normalized
    return None


def _non_blank_optional_str(value: Any, field: str) -> str:
    text = _bounded_optional_str(value, field)
    return "" if not text.strip() else text


def parse_finding_item(item: Any) -> FindingRecord:
    """Validate and convert one findings.list item into a FindingRecord."""
    if not isinstance(item, dict):
        raise SchemaChangedError("findings.list item must be an object")
    finding_id = _require_int(item.get("id"), "items[].id")
    if finding_id < 1:
        raise SchemaChangedError("items[].id must be at least 1")
    title = _require_str(item.get("title"), "items[].title")
    paper_title = _require_str(item.get("paper_title"), "items[].paper_title")

    pmcid = _first_valid_identifier((item.get("paper_id"), item.get("pmcid")), normalize_pmcid)
    doi_normalized = _first_valid_identifier(
        (item.get("paper_doi"), item.get("doi"), item.get("doi_normalized")),
        normalize_doi,
    )
    if pmcid is None and doi_normalized is None:
        raise SchemaChangedError(
            "findings.list item is missing a usable paper identifier (paper_id/paper_doi)"
        )
    paper_key = pmcid if pmcid is not None else f"doi:{doi_normalized}"

    severity = _bounded_optional_str(item.get("effective_severity"), "items[].effective_severity")
    if not severity:
        severity = _bounded_optional_str(item.get("severity"), "items[].severity")
    severity = severity.strip().lower()
    if severity and severity not in config.VALID_SEVERITIES:
        raise SchemaChangedError("items[].severity is not a recognized severity")
    journal = _non_blank_optional_str(item.get("journal_canonical"), "items[].journal_canonical")
    if not journal:
        journal = _non_blank_optional_str(item.get("journal"), "items[].journal")
    field = _non_blank_optional_str(item.get("field_canonical"), "items[].field_canonical")
    if not field:
        field = _non_blank_optional_str(item.get("field"), "items[].field")

    impact_score = _optional_float(item.get("impact_score"), "items[].impact_score")
    if impact_score is not None and impact_score < 0:
        raise SchemaChangedError("items[].impact_score must not be negative")

    summary = _bounded_optional_str(item.get("summary"), "items[].summary")
    issue_type = _bounded_optional_str(item.get("issue_type"), "items[].issue_type")
    for label, text in (
        ("items[].title", title),
        ("items[].paper_title", paper_title),
    ):
        if len(text) > config.MAX_TEXT_FIELD_CHARS:
            raise SchemaChangedError(f"{label} exceeds maximum text length")

    return FindingRecord(
        id=finding_id,
        paper_key=paper_key,
        pmcid=pmcid,
        doi_normalized=doi_normalized,
        paper_title=paper_title,
        finding_title=title,
        summary=summary,
        issue_type=issue_type,
        severity=severity,
        conclusion_impact=_bounded_optional_str(
            item.get("conclusion_impact"), "items[].conclusion_impact"
        ),
        impact_grade=_bounded_optional_str(item.get("impact_grade"), "items[].impact_grade"),
        impact_score=impact_score,
        finding_url=f"{config.FINDING_URL_BASE}{finding_id}",
        created_at=_optional_created_at(item.get("created_at")),
        journal=journal,
        field=field,
        year=_optional_bounded_int(
            item.get("year"),
            "items[].year",
            min_value=config.MIN_VALID_YEAR,
            max_value=config.MAX_VALID_YEAR,
        ),
        citations=_optional_bounded_int(item.get("citations"), "items[].citations", min_value=0),
        has_correction=_optional_bool(item.get("has_correction")),
        has_expression_of_concern=_optional_bool(item.get("has_expression_of_concern")),
        is_retracted=_optional_bool(item.get("is_retracted")),
        pubpeer_url=_optional_pubpeer_url(item.get("pubpeer_url")),
    )


class RpcClient:
    """Client for the three audit.science RPC endpoints."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        base_url: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        self.conn = conn
        raw_base = base_url if base_url is not None else config.get_base_url()
        self.base_url = _validate_base_url(raw_base)
        self.user_agent = user_agent if user_agent is not None else config.USER_AGENT
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _build_url(self, path: str, params: dict[str, str] | None) -> str:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        return url

    def _retry_or_raise(self, error: RpcError, attempt_index: int) -> int:
        if attempt_index >= config.RETRY_MAX_ATTEMPTS:
            raise error
        backoffs = config.RETRY_BACKOFF_SECONDS
        if attempt_index < len(backoffs):
            delay = backoffs[attempt_index]
        else:
            delay = float(2 ** (attempt_index + 1))
        time.sleep(delay)
        return attempt_index + 1

    def _request_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        self.base_url = _validate_base_url(self.base_url)
        url = self._build_url(path, params)
        attempt_index = 0
        while True:
            status: int | None = None
            status_is_success = False
            retry_after_header: str | None = None
            error_body = ""
            raw_body = b""
            http_exc: urllib.error.HTTPError | None = None
            response_headers: Any = None
            try:
                with http_request_lock(self.conn):
                    reserve_slot(self.conn)
                    # base_url scheme is strictly validated as http/https in __init__.
                    request = urllib.request.Request(  # noqa: S310
                        url,
                        headers={
                            "User-Agent": self.user_agent,
                            "Accept": "application/json",
                            "Accept-Encoding": "identity",
                        },
                        method="GET",
                    )
                    deadline = time.monotonic() + config.HTTP_TIMEOUT_SEC
                    try:
                        open_timeout = max(deadline - time.monotonic(), 0.001)
                        with self._opener.open(request, timeout=open_timeout) as resp:
                            response_headers = getattr(resp, "headers", None)
                            status_value = getattr(resp, "status", None)
                            if status_value is None:
                                status_value = resp.getcode()
                            status = int(status_value)
                            status_is_success = 200 <= status < 300
                            raw_body = _read_body_with_deadline(
                                resp, deadline, config.MAX_RESPONSE_BYTES
                            )
                    except urllib.error.HTTPError as exc:
                        http_exc = exc
                        status = int(exc.code)
                        status_is_success = False
                        retry_after_header = exc.headers.get("Retry-After") if exc.headers else None
                        try:
                            if status != 429:
                                error_body = _read_body_with_deadline(
                                    exc, deadline, config.MAX_ERROR_BODY_BYTES
                                )[: config.MAX_ERROR_BODY_BYTES].decode("utf-8", errors="replace")
                        except (RpcNetworkError, OSError, http.client.HTTPException, ValueError):
                            error_body = ""
                        finally:
                            exc.close()
                        if status == 429:
                            retry_after = parse_retry_after(retry_after_header)
                            record_circuit_open(self.conn, retry_after)
                            raise RateLimitedError(
                                retry_after,
                                f"Upstream returned HTTP 429; pausing requests for "
                                f"{retry_after:.1f} seconds",
                            ) from exc
                    if len(raw_body) > config.MAX_RESPONSE_BYTES:
                        raise ResponseTooLargeError(
                            f"Upstream response exceeds maximum size of "
                            f"{config.MAX_RESPONSE_BYTES} bytes"
                        )
                    if status_is_success:
                        _validate_content_length(response_headers, len(raw_body))
            except (ResponseTooLargeError, RateLimitedError, InvalidBaseUrlError):
                raise
            except (
                urllib.error.URLError,
                OSError,
                http.client.HTTPException,
                RpcNetworkError,
            ) as exc:
                if isinstance(exc, RpcNetworkError):
                    network_error = exc
                else:
                    network_error = RpcNetworkError(
                        f"Network error while contacting upstream: {exc}"
                    )
                attempt_index = self._retry_or_raise(network_error, attempt_index)
                continue

            if status is None:
                attempt_index = self._retry_or_raise(
                    RpcNetworkError("Upstream did not return an HTTP status"), attempt_index
                )
                continue

            if not status_is_success:
                if 500 <= status <= 599:
                    server_error = RpcHttpError(
                        status,
                        f"Upstream returned HTTP {status}",
                        body=error_body,
                    )
                    attempt_index = self._retry_or_raise(server_error, attempt_index)
                    continue
                raise RpcHttpError(
                    status,
                    f"Upstream returned HTTP {status}",
                    body=error_body,
                ) from http_exc

            if status != 200:
                raise RpcHttpError(
                    status,
                    f"Upstream returned unexpected HTTP {status} (expected 200)",
                )

            body_bytes = self._maybe_decompress_gzip(response_headers, raw_body)
            try:
                text = body_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SchemaChangedError("Upstream response is not valid UTF-8") from exc
            try:
                return _loads_json_strict(text)
            except SchemaChangedError:
                raise
            except (json.JSONDecodeError, RecursionError, ValueError) as exc:
                raise SchemaChangedError("Upstream response is not valid JSON") from exc

    @staticmethod
    def _maybe_decompress_gzip(headers: Any, raw_body: bytes) -> bytes:
        encoding = ""
        if headers is not None and hasattr(headers, "get"):
            encoding = str(headers.get("Content-Encoding", "") or "").strip().lower()
        if encoding == "gzip" or "gzip" in encoding.split(","):
            return _decompress_gzip(raw_body, config.MAX_RESPONSE_BYTES)
        return raw_body

    def get_stats_overview(self) -> StatsOverview:
        data = self._request_json("/rpc/stats.overview")
        if not isinstance(data, dict):
            raise SchemaChangedError("stats.overview response must be an object")
        total_papers = _require_int(data.get("total_papers"), "total_papers")
        confirmed_findings = _require_int(data.get("confirmed_findings"), "confirmed_findings")
        if total_papers < 0 or confirmed_findings < 0:
            raise SchemaChangedError("stats.overview counts must be non-negative")
        return StatsOverview(
            total_papers=total_papers,
            confirmed_findings=confirmed_findings,
        )

    def list_findings(self, page: int, page_size: int = 100) -> FindingsPage:
        data = self._request_json(
            "/rpc/findings.list",
            {"sort": "newest", "page_size": str(page_size), "page": str(page)},
        )
        if not isinstance(data, dict):
            raise SchemaChangedError("findings.list response must be an object")
        items_raw = data.get("items")
        if not isinstance(items_raw, list):
            raise SchemaChangedError("findings.list response is missing items[]")
        total = _require_int(data.get("total"), "total")
        page_value = _require_int(data.get("page"), "page")
        page_size_value = _require_int(data.get("page_size"), "page_size")
        total_pages = _require_int(data.get("total_pages"), "total_pages")
        if total < 0 or total_pages < 0:
            raise SchemaChangedError("findings.list totals must be non-negative")
        if page_size_value < 1:
            raise SchemaChangedError("findings.list page_size must be at least 1")
        if page_value != page:
            raise SchemaChangedError(f"findings.list returned page {page_value}, expected {page}")
        if page_size_value != page_size:
            raise SchemaChangedError(
                f"findings.list returned page_size {page_size_value}, expected {page_size}"
            )
        if len(items_raw) > page_size_value:
            raise SchemaChangedError("findings.list returned more items than page_size")
        if len(items_raw) > total:
            raise SchemaChangedError("findings.list returned more items than total")
        if total == 0:
            if total_pages not in (0, 1):
                raise SchemaChangedError(
                    "findings.list returned total_pages greater than 1 for an empty result"
                )
        else:
            expected_total_pages = (total + page_size_value - 1) // page_size_value
            if total_pages != expected_total_pages:
                raise SchemaChangedError(
                    f"findings.list returned total_pages {total_pages}, "
                    f"expected {expected_total_pages}"
                )
        items = [parse_finding_item(item) for item in items_raw]
        return FindingsPage(
            items=items,
            total=total,
            page=page_value,
            page_size=page_size_value,
            total_pages=total_pages,
        )

    def get_finding(self, finding_id: int) -> dict[str, Any]:
        data = self._request_json("/rpc/findings.get", {"id": str(finding_id)})
        if not isinstance(data, dict):
            raise SchemaChangedError("findings.get response must be an object")
        finding = data.get("finding")
        if not isinstance(finding, dict):
            raise SchemaChangedError("findings.get response is missing finding object")
        returned_id = _require_int(finding.get("id"), "finding.id")
        if returned_id < 1:
            raise SchemaChangedError("finding.id must be at least 1")
        _require_str(finding.get("title"), "finding.title")
        if returned_id != finding_id:
            raise SchemaChangedError(
                f"findings.get returned id {returned_id}, expected {finding_id}"
            )
        return data
