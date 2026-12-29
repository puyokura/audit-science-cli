from __future__ import annotations

import gzip
import http.client
import io
import json
import math
import ssl
import sys
import threading
import time
import tracemalloc
import urllib.error
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import timedelta
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptedServer

from audit_science import config, db, rpc
from audit_science.rate_limit import (
    RateLimitedError,
    http_request_lock,
    record_circuit_open,
)
from audit_science.rpc import (
    InvalidBaseUrlError,
    ResponseTooLargeError,
    RpcClient,
    RpcError,
    RpcHttpError,
    RpcNetworkError,
    SchemaChangedError,
    _optional_float,
    _read_body_with_deadline,
    parse_finding_item,
    parse_retry_after,
)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "file://localhost/tmp/index.db",
        "ftp://example.com/rpc",
        "ws://example.com/rpc",
        "http://",
        "https://",
        "not-a-url",
        "/relative/path",
        "",
        "https://audit.science/?foo=bar",
        "https://audit.science/#frag",
        "https://user:pass@audit.science",
        "https://user@audit.science",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:99999",
        "https://audit.science:0",
        "https://audit.science/a\r\nb",
        "https://audit.science/a b",
        "https://audit.science/\n",
    ],
)
def test_invalid_base_url_rejected(tmp_path: Path, bad_url: str) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(InvalidBaseUrlError) as exc_info:
            RpcClient(conn, base_url=bad_url)
        assert isinstance(exc_info.value, RpcError)
    finally:
        conn.close()


def test_file_base_url_does_not_read_local_file(tmp_path: Path) -> None:
    secret = tmp_path / "secret.json"
    secret.write_text('{"total_papers": 1, "confirmed_findings": 1}', encoding="utf-8")
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(InvalidBaseUrlError):
            RpcClient(conn, base_url=secret.as_uri())
        with pytest.raises(InvalidBaseUrlError):
            RpcClient(conn, base_url=f"file://{secret}")
    finally:
        conn.close()


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_is_not_followed(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    status: int,
) -> None:
    target_body = {"total_papers": 999, "confirmed_findings": 999}
    audit_server.add_route(
        "/rpc/target",
        target_body,
    )
    audit_server.add_route(
        "/rpc/stats.overview",
        '{"moved": true}',
        status=status,
        headers={"Location": f"{audit_server.base_url}/rpc/target"},
    )
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(RpcHttpError) as exc_info:
            client.get_stats_overview()
        assert exc_info.value.status_code == status
        paths = [path.split("?", 1)[0] for path, _ in audit_server.requests]
        assert paths == ["/rpc/stats.overview"]
        assert "/rpc/target" not in paths
    finally:
        conn.close()


def test_response_too_large_rejected(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "MAX_RESPONSE_BYTES", 1024)
    body = b'{"padding":"' + b"a" * 5000 + b'"}'
    audit_server.add_route("/rpc/stats.overview", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(ResponseTooLargeError) as exc_info:
            client.get_stats_overview()
        assert isinstance(exc_info.value, RpcError)
        assert len(audit_server.requests) == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("inf", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("-inf", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("Infinity", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("NaN", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("nan", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("0", 0.0),
        ("-0.5", 0.0),
        ("-30", 0.0),
        ("1e999", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("not-a-date", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("Tue, 15 Nov 1994 12:45:26 GMT", 0.0),
        ("Fri, 01 Jan 2100 00:00:00 GMT", config.MAX_RETRY_AFTER_SEC),
        ("999999999", config.MAX_RETRY_AFTER_SEC),
        ("1.5", 1.5),
        ("10", 10.0),
        (None, config.CIRCUIT_BREAKER_DEFAULT_SEC),
    ],
)
def test_retry_after_edge_values(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    header: str | None,
    expected: float,
) -> None:
    assert parse_retry_after(header) == expected
    headers = {"Retry-After": header} if header is not None else None
    audit_server.add_route(
        "/rpc/stats.overview",
        '{"error": "rate limited"}',
        status=429,
        headers=headers,
    )
    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(RateLimitedError) as exc_info:
            client.get_stats_overview()
        assert math.isfinite(exc_info.value.retry_after)
        assert exc_info.value.retry_after == expected
        row = conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        until = float(row[0])
        assert math.isfinite(until)
        assert until - time.time() <= config.MAX_RETRY_AFTER_SEC + 5.0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "raw_json",
    [
        b'{"total_papers": NaN, "confirmed_findings": 2}',
        b'{"total_papers": Infinity, "confirmed_findings": 2}',
        b'{"total_papers": -Infinity, "confirmed_findings": 2}',
        b'{"total_papers": 2, "confirmed_findings": 1e400}',
    ],
)
def test_non_finite_json_rejected_without_storing(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    raw_json: bytes,
) -> None:
    audit_server.add_route("/rpc/stats.overview", raw_json)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.get_stats_overview()
        rows = conn.execute(
            "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state"
        ).fetchall()
        for next_allowed, circuit_until in rows:
            assert math.isfinite(float(next_allowed))
            assert math.isfinite(float(circuit_until))
    finally:
        conn.close()


def test_non_finite_optional_float_rejected_before_db(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
) -> None:
    for non_finite in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(SchemaChangedError):
            _optional_float(non_finite)
    body = (
        b'{"items":[{"id": 1, "title": "t", "paper_title": "p", "paper_id": "PMC1", '
        b'"impact_score": 1e400}], "total": 1, "page": 1, "page_size": 100, "total_pages": 1}'
    )
    audit_server.add_route("/rpc/findings.list", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.list_findings(1)
        count_row = conn.execute("SELECT COUNT(*) FROM findings").fetchone()
        assert count_row is not None and int(count_row[0]) == 0
    finally:
        conn.close()


def test_overflow_int_and_lone_surrogate_rejected(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
) -> None:
    base_item: dict[str, Any] = {
        "id": 1,
        "title": "title",
        "paper_title": "paper",
        "paper_id": "PMC1234567",
    }
    overflow_id = dict(base_item, id=2**63)
    with pytest.raises(SchemaChangedError):
        parse_finding_item(overflow_id)
    overflow_year = dict(base_item, year=-(2**63) - 1)
    with pytest.raises(SchemaChangedError):
        parse_finding_item(overflow_year)

    audit_server.add_route(
        "/rpc/findings.get",
        {"finding": {"id": 2**63, "title": "t"}},
    )
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.get_finding(1)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "body",
    [
        {"total_papers": -1, "confirmed_findings": 1},
        {"total_papers": 1, "confirmed_findings": -1},
    ],
)
def test_stats_rejects_negative_counts(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    body: dict[str, Any],
) -> None:
    audit_server.add_route("/rpc/stats.overview", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(SchemaChangedError):
            RpcClient(conn, base_url=audit_server.base_url).get_stats_overview()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"total": -1},
        {"total_pages": -3},
        {"page_size": 0},
        {"page": 1},
    ],
)
def test_list_rejects_invalid_metadata(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    overrides: dict[str, Any],
) -> None:
    body: dict[str, Any] = {
        "items": [],
        "total": 0,
        "page": 2,
        "page_size": 100,
        "total_pages": 1,
    }
    body.update(overrides)
    audit_server.add_route("/rpc/findings.list", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.list_findings(2)
    finally:
        conn.close()


def test_429_records_breaker_inside_request_lock(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_server.add_route(
        "/rpc/stats.overview",
        {"error": "rate limited"},
        status=429,
        headers={"Retry-After": "10"},
    )
    active = {"in_lock": False, "recorded_inside": False}
    real_record = record_circuit_open

    @contextmanager
    def fake_lock(conn: Any) -> Iterator[None]:
        active["in_lock"] = True
        try:
            yield
        finally:
            active["in_lock"] = False

    def wrapped_record(conn: Any, retry_after_sec: float) -> None:
        active["recorded_inside"] = bool(active["in_lock"])
        real_record(conn, retry_after_sec)

    monkeypatch.setattr(rpc, "http_request_lock", fake_lock)
    monkeypatch.setattr(rpc, "record_circuit_open", wrapped_record)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(RateLimitedError):
            client.get_stats_overview()
        assert active["recorded_inside"] is True
    finally:
        conn.close()


class _TruncatingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _TruncatingHandler)
        self.lock = threading.Lock()
        self.count = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server_address[1])}"


class _TruncatingHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _TruncatingServer)
        with self.server.lock:
            self.server.count += 1
            count = self.server.count
        if count == 1:
            body = b'{"total_papers":'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + 100))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        body = b'{"total_papers": 10, "confirmed_findings": 2}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def test_truncated_response_is_retried(tmp_path: Path, fast_config: None) -> None:
    server = _TruncatingServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        stats = RpcClient(conn, base_url=server.base_url).get_stats_overview()
        assert stats.total_papers == 10
        assert server.count == 2
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "error",
    [http.client.BadStatusLine("bad"), BrokenPipeError("broken pipe")],
)
def test_http_exception_and_broken_pipe_are_retried(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    audit_server.add_route(
        "/rpc/stats.overview",
        {"total_papers": 10, "confirmed_findings": 2},
    )
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        real_open = client._opener.open
        calls = {"count": 0}

        def flaky_open(request: Any, timeout: float = 30.0) -> Any:
            calls["count"] += 1
            if calls["count"] == 1:
                raise error
            return real_open(request, timeout=timeout)

        monkeypatch.setattr(client._opener, "open", flaky_open)
        stats = client.get_stats_overview()
        assert stats.total_papers == 10
        assert calls["count"] == 2
    finally:
        conn.close()


def test_lone_surrogate_json_string_rejected(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
) -> None:
    body = (
        b'{"items":[{"id": 1, "title": "\\ud800", "paper_title": "p", "paper_id": "PMC1234567"}],'
        b' "total": 1, "page": 1, "page_size": 100, "total_pages": 1}'
    )
    parsed = json.loads(body.decode("utf-8"))
    assert isinstance(parsed, dict)
    audit_server.add_route("/rpc/findings.list", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.list_findings(1)
        with pytest.raises(SchemaChangedError):
            parse_finding_item(parsed["items"][0])
        count_row = conn.execute("SELECT COUNT(*) FROM findings").fetchone()
        assert count_row is not None and int(count_row[0]) == 0
    finally:
        conn.close()


def test_valid_stats_rpc_still_works(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
) -> None:
    audit_server.add_route(
        "/rpc/stats.overview",
        {"total_papers": 123, "confirmed_findings": 45},
    )
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        stats = RpcClient(conn, base_url=audit_server.base_url).get_stats_overview()
        assert stats.total_papers == 123
        assert stats.confirmed_findings == 45
    finally:
        conn.close()


def test_parse_finding_item_normalizes_created_at() -> None:
    base: dict[str, Any] = {
        "id": 1,
        "title": "title",
        "paper_title": "paper",
        "paper_id": "PMC1234567",
    }
    offset = parse_finding_item(dict(base, created_at="2026-12-01T09:00:00+09:00"))
    assert offset.created_at == "2026-12-01T00:00:00.000000Z"
    seconds = parse_finding_item(dict(base, created_at="2026-12-01T00:00:00Z"))
    assert seconds.created_at == "2026-12-01T00:00:00.000000Z"
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(base, created_at="not-a-timestamp"))


@pytest.mark.parametrize("bad_id", [0, -1])
def test_finding_id_below_one_rejected(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    bad_id: int,
) -> None:
    item: dict[str, Any] = {
        "id": bad_id,
        "title": "title",
        "paper_title": "paper",
        "paper_id": "PMC1234567",
    }
    with pytest.raises(SchemaChangedError):
        parse_finding_item(item)

    audit_server.add_route("/rpc/findings.get", {"finding": {"id": bad_id, "title": "t"}})
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.get_finding(bad_id)
        with pytest.raises(SchemaChangedError):
            client.get_finding(1)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/日本語",
        "http://例え.jp",
        "https://audit.science/日本語",
    ],
)
def test_non_ascii_base_url_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(InvalidBaseUrlError):
            RpcClient(conn, base_url=bad_url)
        monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", bad_url)
        with pytest.raises(InvalidBaseUrlError):
            RpcClient(conn)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://user:secret@example.com",
        "https://user:secret@example.com/has space",
        "https://user:secret@example.com/\n",
        "https://user:secret@example.com/" + "a" * 5000,
        "https://user:secret@example.com/日本語",
    ],
)
def test_base_url_error_does_not_leak_credentials_or_huge_input(
    tmp_path: Path, bad_url: str
) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(InvalidBaseUrlError) as exc_info:
            RpcClient(conn, base_url=bad_url)
        message = str(exc_info.value)
        assert "secret" not in message
        assert "user:" not in message
        assert len(message) < 300
    finally:
        conn.close()


class _SlowDripServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *, status: int, body: bytes, interval: float) -> None:
        super().__init__(("127.0.0.1", 0), _SlowDripHandler)
        self.status = status
        self.body = body
        self.interval = interval
        self.request_count = 0
        self.count_lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server_address[1])}"


class _SlowDripHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, _SlowDripServer)
        with server.count_lock:
            server.request_count += 1
        self.send_response(server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(server.body)))
        self.end_headers()
        self.close_connection = True
        with suppress(BrokenPipeError, ConnectionResetError):
            for byte in server.body:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(server.interval)

    def log_message(self, format: str, *args: Any) -> None:
        return


@contextmanager
def _running_drip_server(server: _SlowDripServer) -> Iterator[_SlowDripServer]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _track_lock_release(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    real_lock = http_request_lock
    state: dict[str, Any] = {"entered": 0, "exited": 0}

    @contextmanager
    def tracking_lock(conn: Any) -> Iterator[None]:
        with real_lock(conn):
            state["entered"] += 1
            try:
                yield
            finally:
                state["exited"] += 1

    monkeypatch.setattr(rpc, "http_request_lock", tracking_lock)
    return state


def test_slow_drip_total_deadline_retries_and_releases_lock(
    tmp_path: Path, fast_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b'{"total_papers":1,"confirmed_findings":1,"padding":"' + b"a" * 16 + b'"}'
    server = _SlowDripServer(status=200, body=body, interval=0.03)
    monkeypatch.setattr(config, "HTTP_TIMEOUT_SEC", 0.15)
    monkeypatch.setattr(config, "RETRY_MAX_ATTEMPTS", 1)
    lock_state = _track_lock_release(monkeypatch)

    with _running_drip_server(server):
        conn = db.open_db(tmp_path / "index.db")
        assert conn is not None
        try:
            client = RpcClient(conn, base_url=server.base_url)
            started = time.monotonic()
            with pytest.raises(RpcNetworkError):
                client.get_stats_overview()
            elapsed = time.monotonic() - started
        finally:
            conn.close()

    assert elapsed < 1.5
    assert server.request_count == 2
    assert lock_state["entered"] == 2
    assert lock_state["exited"] == 2


def test_slow_drip_429_opens_breaker_without_reading_body(
    tmp_path: Path, fast_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b'{"error":"rate limited, slow down"}'
    server = _SlowDripServer(status=429, body=body, interval=0.04)
    monkeypatch.setattr(config, "HTTP_TIMEOUT_SEC", 0.15)
    monkeypatch.setattr(config, "RETRY_MAX_ATTEMPTS", 0)
    lock_state = _track_lock_release(monkeypatch)

    with _running_drip_server(server):
        conn = db.open_db(tmp_path / "index.db")
        assert conn is not None
        try:
            client = RpcClient(conn, base_url=server.base_url)
            started = time.monotonic()
            with pytest.raises(RateLimitedError):
                client.get_stats_overview()
            elapsed = time.monotonic() - started
            row = conn.execute(
                "SELECT circuit_open_until, last_status_code FROM rate_limit_state "
                "WHERE singleton = 1"
            ).fetchone()
        finally:
            conn.close()

    assert elapsed < 1.0
    assert server.request_count == 1
    assert lock_state["entered"] == lock_state["exited"] == 1
    assert row is not None
    assert int(row[1]) == 429
    assert float(row[0]) > time.time()


@pytest.mark.parametrize(
    ("requested_size", "overrides"),
    [
        (100, {"page_size": 50}),
        (100, {"total": 1, "items_count": 2}),
        (2, {"page_size": 2, "total": 3, "total_pages": 2, "items_count": 3}),
        (100, {"total": 0, "total_pages": 2}),
        (100, {"total": 1, "total_pages": 0}),
        (100, {"total": 101, "total_pages": 1}),
        (100, {"total": 100, "total_pages": 2}),
    ],
)
def test_list_findings_rejects_inconsistent_pagination(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    requested_size: int,
    overrides: dict[str, Any],
) -> None:
    items_count = int(overrides.pop("items_count", 0))
    body: dict[str, Any] = {
        "items": [
            {
                "id": index + 1,
                "title": "t",
                "paper_title": "p",
                "paper_id": f"PMC{index + 1}",
            }
            for index in range(items_count)
        ],
        "total": 1,
        "page": 1,
        "page_size": 100,
        "total_pages": 1,
    }
    body.update(overrides)
    audit_server.add_route("/rpc/findings.list", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.list_findings(1, page_size=requested_size)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("total", "page_size", "total_pages"),
    [(0, 100, 0), (0, 100, 1), (1, 100, 1), (100, 100, 1), (101, 100, 2), (200, 100, 2)],
)
def test_list_findings_accepts_consistent_pagination(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    total: int,
    page_size: int,
    total_pages: int,
) -> None:
    body = {
        "items": [],
        "total": total,
        "page": 1,
        "page_size": page_size,
        "total_pages": total_pages,
    }
    audit_server.add_route("/rpc/findings.list", body)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        page = RpcClient(conn, base_url=audit_server.base_url).list_findings(1, page_size=page_size)
        assert page.total == total and page.total_pages == total_pages
    finally:
        conn.close()


_BASE_ITEM: dict[str, Any] = {
    "id": 1,
    "title": "title",
    "paper_title": "paper",
    "paper_id": "PMC1234567",
}


@pytest.mark.parametrize(
    "overrides",
    [
        {"severity": "bogus"},
        {"effective_severity": "bogus"},
        {"severity": "High", "effective_severity": "unknown"},
        {"year": -1},
        {"year": 0},
        {"year": 1799},
        {"year": 10000},
        {"year": 2201},
        {"year": True},
        {"year": "2020"},
        {"citations": -1},
        {"citations": True},
        {"citations": "5"},
        {"created_at": "2999-01-01T00:00:00Z"},
        {"impact_score": -1},
        {"impact_score": -1e308},
        {"has_correction": "yes"},
        {"has_correction": 2},
        {"has_expression_of_concern": "unknown"},
        {"is_retracted": []},
        {"pubpeer_url": "https://user@pubpeer.com/publications/X"},
        {"pubpeer_url": "https://user:pass@pubpeer.com/publications/X"},
        {"pubpeer_url": "https://pubpeer.com/\u200bpublications/X"},
        {"pubpeer_url": "https://pubpeer.com/\u200dabc"},
        {"pubpeer_url": "https://pubpeer.com/\ufeffabc"},
        {"pubpeer_url": "https://pubpeer.com/\x00abc"},
        {"pubpeer_url": "https://pubpeer.com/\x85abc"},
        {"pubpeer_url": "https://pubpeer.com/\u00a0abc"},
        {"pubpeer_url": "javascript:alert(1)"},
        {"pubpeer_url": "ftp://pubpeer.com/publications/X"},
        {"pubpeer_url": "http://"},
        {"pubpeer_url": "https://"},
        {"pubpeer_url": "data:text/html,hello"},
        {"pubpeer_url": "https://pubpeer.com/a b"},
    ],
)
def test_parse_finding_item_rejects_invalid_metadata(overrides: dict[str, Any]) -> None:
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, **overrides))


def test_parse_finding_item_accepts_valid_metadata_boundaries() -> None:
    item = dict(
        _BASE_ITEM,
        severity="low",
        effective_severity="critical",
        year=1800,
        citations=0,
        pubpeer_url="https://pubpeer.com/publications/ABC",
    )
    record = parse_finding_item(item)
    assert record.severity == "critical"
    assert record.year == 1800 and record.citations == 0

    max_year = parse_finding_item(dict(_BASE_ITEM, year=2200))
    assert max_year.year == 2200

    nullable = parse_finding_item(
        dict(_BASE_ITEM, year=None, citations=None, pubpeer_url=None, created_at=None)
    )
    assert nullable.year is None and nullable.citations is None
    assert nullable.pubpeer_url is None

    empty_severity = parse_finding_item(dict(_BASE_ITEM, severity=""))
    assert empty_severity.severity == ""
    empty_url = parse_finding_item(dict(_BASE_ITEM, pubpeer_url=""))
    assert not empty_url.pubpeer_url


@pytest.mark.parametrize(
    "field",
    [
        "title",
        "paper_title",
        "summary",
        "journal_canonical",
        "journal",
        "field_canonical",
        "field",
        "issue_type",
        "conclusion_impact",
        "impact_grade",
        "paper_id",
        "paper_doi",
    ],
)
def test_parse_finding_item_rejects_oversized_text_fields(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setattr(config, "MAX_TEXT_FIELD_CHARS", 10)
    valid_value = {
        "paper_id": "PMC1234567",
        "paper_doi": "10.1234/ab",
    }.get(field, "a" * 10)
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, **{field: "a" * 11}))
    record = parse_finding_item(dict(_BASE_ITEM, **{field: valid_value}))
    assert record is not None


def test_parse_finding_item_rejects_oversized_pubpeer_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "MAX_TEXT_FIELD_CHARS", 40)
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, pubpeer_url="https://pubpeer.com/" + "a" * 40))


def test_parse_finding_item_rejects_created_at_after_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = config.utc_now()
    monkeypatch.setattr(config, "utc_now", lambda: now)
    within_skew = config.iso_from_datetime(
        now + timedelta(seconds=config.CREATED_AT_FUTURE_SKEW_SEC - 1)
    )
    assert parse_finding_item(dict(_BASE_ITEM, created_at=within_skew)).created_at is not None

    beyond_skew = config.iso_from_datetime(
        now + timedelta(seconds=config.CREATED_AT_FUTURE_SKEW_SEC + 1)
    )
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, created_at=beyond_skew))


# --- Issue #71: iterative JSON depth guard without recursion-limit escalation ---


def test_deep_json_rejected_without_recursionlimit_change(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_body = b"[" * 9000 + b"]" * 9000
    audit_server.add_route("/rpc/stats.overview", deep_body)
    original_limit = sys.getrecursionlimit()

    def fail_if_raised(limit: int) -> None:
        raise AssertionError(f"setrecursionlimit must not be called (got {limit})")

    monkeypatch.setattr(sys, "setrecursionlimit", fail_if_raised)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(SchemaChangedError):
            client.get_stats_overview()
        assert sys.getrecursionlimit() == original_limit
    finally:
        conn.close()


def test_deep_json_rejected_in_small_stack_thread() -> None:
    old_size = threading.stack_size(256 * 1024)
    errors: list[BaseException] = []

    def target() -> None:
        try:
            rpc._loads_json_strict("[" * 9000 + "]" * 9000)
        except BaseException as exc:
            errors.append(exc)

    try:
        thread = threading.Thread(target=target)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        threading.stack_size(old_size)
    assert len(errors) == 1 and isinstance(errors[0], SchemaChangedError)


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ('{"a": "[[[[\\\\\\"{" , "b": [1, {"c": 2}]}', True),
        ("[" * config.MAX_JSON_DEPTH + "]" * config.MAX_JSON_DEPTH, True),
        ("[" * (config.MAX_JSON_DEPTH + 1) + "]" * (config.MAX_JSON_DEPTH + 1), False),
        ('{"s": "unterminated [", "x": 1}', True),
    ],
)
def test_json_depth_scanner_handles_strings_and_escapes(text: str, ok: bool) -> None:
    if ok:
        rpc._loads_json_strict(text)
    else:
        with pytest.raises(SchemaChangedError):
            rpc._loads_json_strict(text)


# --- Issue #77: 429 breaker resilience, bounded error bodies, TLS/conn retries ---


def _fake_response(
    body: bytes = b'{"total_papers": 1, "confirmed_findings": 1}',
    *,
    status: int = 200,
    headers: Any = None,
    chunk_size: int = 65536,
) -> Any:
    class _Resp:
        def __init__(self) -> None:
            self.headers = headers if headers is not None else Message()
            self.status = status
            self._buf = bytearray(body)
            self._chunk_size = chunk_size

        def getcode(self) -> int:
            return self.status

        def read1(self, amt: int = -1) -> bytes:
            if not self._buf:
                return b""
            n = min(len(self._buf), amt if amt > 0 else self._chunk_size)
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

        def read(self, amt: int = -1) -> bytes:
            return self.read1(amt)

        def close(self) -> None:
            return None

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *args: Any) -> None:
            self.close()

    return _Resp()


def test_429_body_read_failure_still_opens_breaker(
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_calls = {"count": 0}

    def failing_read(response: Any, deadline: float, max_bytes: int) -> bytes:
        read_calls["count"] += 1
        raise RpcNetworkError("body read timed out")

    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="https://audit.science")
        headers_429 = Message()
        headers_429["Retry-After"] = "12"
        exc_429 = urllib.error.HTTPError(
            "https://audit.science/rpc/stats.overview",
            429,
            "Too Many Requests",
            headers_429,
            io.BytesIO(b"slow"),
        )

        def raise_429(*args: Any, **kwargs: Any) -> Any:
            raise exc_429

        monkeypatch.setattr(client._opener, "open", raise_429)
        monkeypatch.setattr(rpc, "_read_body_with_deadline", failing_read)
        with pytest.raises(RateLimitedError) as exc_info:
            client.get_stats_overview()
        assert exc_info.value.retry_after == 12.0
        assert read_calls["count"] == 0
        row = conn.execute(
            "SELECT circuit_open_until, last_status_code FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None and int(row[1]) == 429
        assert float(row[0]) >= time.time() + 10
    finally:
        conn.close()


def test_500_body_read_failure_still_classified_and_retried(
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "RETRY_MAX_ATTEMPTS", 1)
    seen_max_bytes: list[int] = []

    def failing_read(response: Any, deadline: float, max_bytes: int) -> bytes:
        seen_max_bytes.append(max_bytes)
        raise OSError("connection reset while reading error body")

    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="https://audit.science")

        def raise_500(*args: Any, **kwargs: Any) -> Any:
            raise urllib.error.HTTPError(
                "https://audit.science/rpc/stats.overview",
                500,
                "Server Error",
                Message(),
                io.BytesIO(b"boom"),
            )

        monkeypatch.setattr(client._opener, "open", raise_500)
        monkeypatch.setattr(rpc, "_read_body_with_deadline", failing_read)
        with pytest.raises(RpcHttpError) as exc_info:
            client.get_stats_overview()
        assert exc_info.value.status_code == 500
        assert seen_max_bytes and all(v == config.MAX_ERROR_BODY_BYTES for v in seen_max_bytes)
    finally:
        conn.close()


def test_error_body_is_bounded_on_real_4xx(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
) -> None:
    audit_server.add_route("/rpc/stats.overview", b"x" * 1_000_000, status=400)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(RpcHttpError) as exc_info:
            client.get_stats_overview()
        assert exc_info.value.status_code == 400
        assert len(exc_info.value.body.encode("utf-8")) <= config.MAX_ERROR_BODY_BYTES
    finally:
        conn.close()


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: ssl.SSLError("tls read failure"),
        lambda: ConnectionAbortedError("connection aborted"),
        lambda: ConnectionResetError("connection reset"),
        lambda: OSError("generic socket error"),
    ],
)
def test_success_body_transient_errors_are_retried(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
) -> None:
    audit_server.add_route("/rpc/stats.overview", {"total_papers": 42, "confirmed_findings": 7})
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        real_open = client._opener.open
        calls = {"count": 0}

        def flaky_open(request: Any, timeout: float = 30.0) -> Any:
            calls["count"] += 1
            if calls["count"] == 1:
                resp = _fake_response(b"")

                def broken_read1(amt: int = -1) -> bytes:
                    raise error_factory()

                resp.read1 = broken_read1
                return resp
            return real_open(request, timeout=timeout)

        monkeypatch.setattr(client._opener, "open", flaky_open)
        stats = client.get_stats_overview()
        assert stats.total_papers == 42 and stats.confirmed_findings == 7
        assert calls["count"] == 2
    finally:
        conn.close()


# --- Issue #79: metadata tolerance and fallbacks ---


def test_finding_metadata_tolerates_minor_variations(monkeypatch: pytest.MonkeyPatch) -> None:
    now = config.utc_now()
    monkeypatch.setattr(config, "utc_now", lambda: now)
    record = parse_finding_item(
        dict(
            _BASE_ITEM,
            paper_id="bad",
            pmcid="pmc999",
            paper_doi="",
            doi="10.1000/Fallback",
            severity="High",
            journal_canonical="   ",
            journal="Nature",
            field_canonical=" \t ",
            field="biology",
            created_at=config.iso_from_datetime(now + timedelta(seconds=2)),
            has_correction="TRUE",
            has_expression_of_concern="False",
            is_retracted=1,
            impact_score=0,
        )
    )
    assert record.pmcid == "PMC999"
    assert record.paper_key == "PMC999"
    assert record.doi_normalized == "10.1000/fallback"
    assert record.severity == "high"
    assert record.journal == "Nature"
    assert record.field == "biology"
    assert record.has_correction is True
    assert record.has_expression_of_concern is False
    assert record.is_retracted is True
    assert record.impact_score == 0.0

    doi_fallback = parse_finding_item(
        dict(
            _BASE_ITEM,
            paper_id="",
            paper_doi="not a doi",
            doi=None,
            doi_normalized="https://doi.org/10.5555/ABC",
            journal_canonical="  ",
            journal="",
            field_canonical="",
            field="   ",
        )
    )
    assert doi_fallback.doi_normalized == "10.5555/abc"
    assert doi_fallback.pmcid is None
    assert doi_fallback.journal == "" and doi_fallback.field == ""


# --- Issue #85: 1-byte chunk memory boundedness ---


def test_one_byte_chunks_memory_stays_proportional() -> None:
    size = 50_000

    class OneByteStream:
        def __init__(self) -> None:
            self.remaining = size

        def read1(self, amt: int = -1) -> bytes:
            if self.remaining <= 0:
                return b""
            self.remaining -= 1
            return b"a"

    tracemalloc.start()
    try:
        result = _read_body_with_deadline(OneByteStream(), time.monotonic() + 30.0, size + 10)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == b"a" * size
    assert peak < 2_000_000


def test_one_byte_chunk_http_response_parses(
    tmp_path: Path, fast_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b'{"total_papers": 7, "confirmed_findings": 3}'
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="https://audit.science")
        monkeypatch.setattr(
            client._opener, "open", lambda *a, **k: _fake_response(payload, chunk_size=1)
        )
        stats = client.get_stats_overview()
        assert stats.total_papers == 7 and stats.confirmed_findings == 3
    finally:
        conn.close()


# --- Issue #87: HTTP semantics, Retry-After, gzip, Content-Length, types ---


@pytest.mark.parametrize("status", [202, 204])
def test_non_200_2xx_is_http_error_not_schema_changed(
    audit_server: ScriptedServer, tmp_path: Path, fast_config: None, status: int
) -> None:
    audit_server.add_route("/rpc/stats.overview", b"", status=status)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(RpcHttpError) as exc_info:
            client.get_stats_overview()
        assert exc_info.value.status_code == status
    finally:
        conn.close()


@pytest.mark.parametrize("body", [b"", b"not json"])
def test_200_empty_or_non_json_stays_schema_changed(
    audit_server: ScriptedServer, tmp_path: Path, fast_config: None, body: bytes
) -> None:
    audit_server.add_route("/rpc/stats.overview", body, status=200)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with pytest.raises(SchemaChangedError):
            RpcClient(conn, base_url=audit_server.base_url).get_stats_overview()
    finally:
        conn.close()


def test_gzip_response_is_decompressed_and_identity_requested(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compressed = gzip.compress(b'{"total_papers": 123, "confirmed_findings": 45}')
    audit_server.add_route("/rpc/stats.overview", compressed, headers={"Content-Encoding": "gzip"})
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        seen_encodings: list[str | None] = []
        real_open = client._opener.open

        def spy_open(request: Any, timeout: float = 30.0) -> Any:
            seen_encodings.append(request.get_header("Accept-encoding"))
            return real_open(request, timeout=timeout)

        monkeypatch.setattr(client._opener, "open", spy_open)
        stats = client.get_stats_overview()
        assert stats.total_papers == 123 and stats.confirmed_findings == 45
        assert seen_encodings == ["identity"]
    finally:
        conn.close()


def test_gzip_bomb_and_invalid_gzip_classified(
    audit_server: ScriptedServer,
    tmp_path: Path,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "MAX_RESPONSE_BYTES", 1024)
    bomb = gzip.compress(b'{"pad":"' + b"a" * 50_000 + b'"}')
    assert len(bomb) < 1024
    audit_server.add_route("/rpc/stats.overview", bomb, headers={"Content-Encoding": "gzip"})
    audit_server.add_route(
        "/rpc/findings.get", b"not-gzip-at-all", headers={"Content-Encoding": "gzip"}
    )
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        with pytest.raises(ResponseTooLargeError):
            client.get_stats_overview()
        with pytest.raises(SchemaChangedError):
            client.get_finding(1)
    finally:
        conn.close()


def test_conflicting_or_invalid_content_length_rejected(
    tmp_path: Path, fast_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b'{"total_papers": 1, "confirmed_findings": 1}'

    def headers_with(*values: str) -> Message:
        msg = Message()
        for value in values:
            msg["Content-Length"] = value
        return msg

    cases = [
        headers_with(str(len(payload)), str(len(payload) + 5)),
        headers_with("abc"),
        headers_with("-5"),
        headers_with(str(len(payload) + 5)),
        headers_with(str(len(payload) - 2)),
    ]
    for hdrs in cases:
        conn = db.open_db(tmp_path / f"{len(str(hdrs))}_{id(hdrs)}.db")
        assert conn is not None
        try:
            client = RpcClient(conn, base_url="https://audit.science")
            monkeypatch.setattr(
                client._opener, "open", lambda *a, h=hdrs, **k: _fake_response(payload, headers=h)
            )
            with pytest.raises(RpcNetworkError):
                client.get_stats_overview()
        finally:
            conn.close()


def test_gzip_content_length_checked_against_compressed_bytes(
    tmp_path: Path, fast_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    compressed = gzip.compress(b'{"total_papers": 1, "confirmed_findings": 1}')
    hdrs = Message()
    hdrs["Content-Encoding"] = "gzip"
    hdrs["Content-Length"] = str(len(compressed))
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="https://audit.science")
        monkeypatch.setattr(
            client._opener, "open", lambda *a, **k: _fake_response(compressed, headers=hdrs)
        )
        stats = client.get_stats_overview()
        assert stats.total_papers == 1
    finally:
        conn.close()


# --- Issue #95: strict type checks for identifiers and optional fields ---


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("paper_id", 12345),
        ("paper_id", True),
        ("paper_id", ["PMC1234567"]),
        ("pmcid", 999),
        ("paper_doi", 10.1234),
        ("doi", 12345),
        ("doi_normalized", {"value": "10.1000/x"}),
    ],
)
def test_finding_identifier_non_string_rejected(field: str, value: Any) -> None:
    item = dict(_BASE_ITEM, paper_doi="10.1234/valid")
    item[field] = value
    with pytest.raises(SchemaChangedError):
        parse_finding_item(item)


def test_finding_identifier_non_string_does_not_fallback() -> None:
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, paper_id=12345, pmcid="PMC999"))
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, paper_doi=123, doi="10.1000/fallback"))
    none_ids = parse_finding_item(
        dict(_BASE_ITEM, paper_id=None, pmcid=None, paper_doi="10.1000/none-id")
    )
    assert none_ids.doi_normalized == "10.1000/none-id" and none_ids.pmcid is None


@pytest.mark.parametrize(
    "value", ["0.95", True, False, [0.5], {"score": 1}, float("nan"), float("inf")]
)
def test_impact_score_type_deviation_rejected(value: Any) -> None:
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, impact_score=value))


def test_impact_score_none_and_numeric_accepted() -> None:
    assert parse_finding_item(dict(_BASE_ITEM, impact_score=None)).impact_score is None
    assert parse_finding_item(dict(_BASE_ITEM, impact_score=0)).impact_score == 0.0
    assert parse_finding_item(dict(_BASE_ITEM, impact_score=0.95)).impact_score == 0.95


@pytest.mark.parametrize(
    "field",
    [
        "journal_canonical",
        "journal",
        "field_canonical",
        "field",
        "issue_type",
        "conclusion_impact",
        "impact_grade",
        "severity",
        "effective_severity",
        "summary",
        "pubpeer_url",
    ],
)
@pytest.mark.parametrize("value", [123, True, ["x"], {"a": 1}])
def test_optional_string_fields_reject_non_string(field: str, value: Any) -> None:
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, **{field: value}))


def test_optional_string_fields_none_uses_fallback() -> None:
    record = parse_finding_item(
        dict(
            _BASE_ITEM,
            severity=None,
            effective_severity=None,
            journal_canonical=None,
            journal="Nature",
            field_canonical=None,
            field=None,
            summary=None,
            issue_type=None,
            conclusion_impact=None,
            impact_grade=None,
            pubpeer_url=None,
        )
    )
    assert record.journal == "Nature" and record.field == ""
    assert record.severity == "" and record.summary == "" and record.pubpeer_url is None
