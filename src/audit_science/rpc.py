"""urllib-based RPC client with rate limiting, retries, and schema validation."""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

from . import config
from .models import FindingRecord, FindingsPage, StatsOverview
from .normalize import normalize_doi, normalize_pmcid
from .rate_limit import RateLimitedError, record_circuit_open, reserve_slot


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


def parse_retry_after(value: str | None) -> float:
    """Parse an HTTP Retry-After header, falling back to the default breaker window."""
    if value is None or not value.strip():
        return config.CIRCUIT_BREAKER_DEFAULT_SEC
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return config.CIRCUIT_BREAKER_DEFAULT_SEC
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        seconds = (parsed - config.utc_now()).total_seconds()
    if seconds < 0:
        return 0.0
    return seconds


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaChangedError(f"Required integer field is missing or invalid: {field}")
    return value


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SchemaChangedError(f"Required string field is missing or invalid: {field}")
    return value


def _optional_str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _optional_str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _optional_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return default


def parse_finding_item(item: Any) -> FindingRecord:
    """Validate and convert one findings.list item into a FindingRecord."""
    if not isinstance(item, dict):
        raise SchemaChangedError("findings.list item must be an object")
    finding_id = _require_int(item.get("id"), "items[].id")
    title = _require_str(item.get("title"), "items[].title")
    paper_title = _require_str(item.get("paper_title"), "items[].paper_title")

    paper_id = item.get("paper_id")
    if paper_id is None:
        paper_id = item.get("pmcid")
    paper_doi = item.get("paper_doi")
    if paper_doi is None:
        paper_doi = item.get("doi")
    if paper_doi is None:
        paper_doi = item.get("doi_normalized")
    pmcid = normalize_pmcid(paper_id) if isinstance(paper_id, str) else None
    doi_normalized = normalize_doi(paper_doi) if isinstance(paper_doi, str) else None
    if pmcid is None and doi_normalized is None:
        raise SchemaChangedError(
            "findings.list item is missing a usable paper identifier (paper_id/paper_doi)"
        )
    paper_key = pmcid if pmcid is not None else f"doi:{doi_normalized}"

    severity = _optional_str(item.get("effective_severity"))
    if not severity:
        severity = _optional_str(item.get("severity"))
    journal = _optional_str(item.get("journal_canonical"))
    if not journal:
        journal = _optional_str(item.get("journal"))
    field = _optional_str(item.get("field_canonical"))
    if not field:
        field = _optional_str(item.get("field"))

    return FindingRecord(
        id=finding_id,
        paper_key=paper_key,
        pmcid=pmcid,
        doi_normalized=doi_normalized,
        paper_title=paper_title,
        finding_title=title,
        summary=_optional_str(item.get("summary")),
        issue_type=_optional_str(item.get("issue_type")),
        severity=severity,
        conclusion_impact=_optional_str(item.get("conclusion_impact")),
        impact_grade=_optional_str(item.get("impact_grade")),
        impact_score=_optional_float(item.get("impact_score")),
        finding_url=f"{config.FINDING_URL_BASE}{finding_id}",
        created_at=_optional_str_or_none(item.get("created_at")),
        journal=journal,
        field=field,
        year=_optional_int(item.get("year")),
        citations=_optional_int(item.get("citations")),
        has_correction=_optional_bool(item.get("has_correction")),
        has_expression_of_concern=_optional_bool(item.get("has_expression_of_concern")),
        is_retracted=_optional_bool(item.get("is_retracted")),
        pubpeer_url=_optional_str_or_none(item.get("pubpeer_url")),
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
        self.base_url = (base_url if base_url is not None else config.get_base_url()).rstrip("/")
        self.user_agent = user_agent if user_agent is not None else config.USER_AGENT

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
        url = self._build_url(path, params)
        attempt_index = 0
        while True:
            reserve_slot(self.conn)
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "application/json",
                },
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=config.HTTP_TIMEOUT_SEC) as resp:
                    raw_body = resp.read()
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                retry_after_header = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    error_body = exc.read().decode("utf-8", errors="replace")
                except Exception:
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
                if 500 <= status <= 599:
                    http_error = RpcHttpError(
                        status,
                        f"Upstream returned HTTP {status}",
                        body=error_body,
                    )
                    attempt_index = self._retry_or_raise(http_error, attempt_index)
                    continue
                raise RpcHttpError(
                    status,
                    f"Upstream returned HTTP {status}",
                    body=error_body,
                ) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionResetError) as exc:
                network_error = RpcNetworkError(f"Network error while contacting upstream: {exc}")
                attempt_index = self._retry_or_raise(network_error, attempt_index)
                continue

            try:
                text = raw_body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SchemaChangedError("Upstream response is not valid UTF-8") from exc
            try:
                return json.loads(text)
            except json.JSONDecodeError as exc:
                raise SchemaChangedError("Upstream response is not valid JSON") from exc

    def get_stats_overview(self) -> StatsOverview:
        data = self._request_json("/rpc/stats.overview")
        if not isinstance(data, dict):
            raise SchemaChangedError("stats.overview response must be an object")
        total_papers = _require_int(data.get("total_papers"), "total_papers")
        confirmed_findings = _require_int(data.get("confirmed_findings"), "confirmed_findings")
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
        _require_str(finding.get("title"), "finding.title")
        if returned_id != finding_id:
            raise SchemaChangedError(
                f"findings.get returned id {returned_id}, expected {finding_id}"
            )
        return data
