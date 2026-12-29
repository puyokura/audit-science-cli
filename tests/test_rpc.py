from __future__ import annotations

import http.client
import json
import math
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import timedelta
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
        ("0", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("-30", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("1e999", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("not-a-date", config.CIRCUIT_BREAKER_DEFAULT_SEC),
        ("Tue, 15 Nov 1994 12:45:26 GMT", config.CIRCUIT_BREAKER_DEFAULT_SEC),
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


def test_slow_drip_429_error_body_uses_total_deadline(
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
            with pytest.raises(RpcNetworkError):
                client.get_stats_overview()
            elapsed = time.monotonic() - started
        finally:
            conn.close()

    assert elapsed < 1.0
    assert server.request_count == 1
    assert lock_state["entered"] == lock_state["exited"] == 1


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
        {"year": -1},
        {"year": 0},
        {"year": 10000},
        {"year": True},
        {"year": "2020"},
        {"citations": -1},
        {"citations": True},
        {"citations": "5"},
        {"created_at": "2999-01-01T00:00:00Z"},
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
        year=1,
        citations=0,
        pubpeer_url="https://pubpeer.com/publications/ABC",
    )
    record = parse_finding_item(item)
    assert record.severity == "critical"
    assert record.year == 1 and record.citations == 0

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
    future = config.iso_from_datetime(now + timedelta(microseconds=1))
    with pytest.raises(SchemaChangedError):
        parse_finding_item(dict(_BASE_ITEM, created_at=future))
