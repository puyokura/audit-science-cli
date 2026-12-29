from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import SRC_DIR, ScriptedServer

from audit_science import config, db
from audit_science.rate_limit import (
    RateLimitedError,
    http_request_lock,
    record_circuit_open,
    reserve_slot,
)
from audit_science.rpc import RpcClient


def test_reserve_slot_spaces_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MIN_REQUEST_INTERVAL_SEC", 0.05)
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        start = time.monotonic()
        reserve_slot(conn)
        first = time.monotonic()
        reserve_slot(conn)
        second = time.monotonic()
        reserve_slot(conn)
        third = time.monotonic()
        assert first - start < 0.04
        assert second - first >= 0.04
        assert third - second >= 0.04
        row = conn.execute(
            "SELECT next_allowed_at, updated_at FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert float(row[0]) > start
        assert str(row[1]) != ""
    finally:
        conn.close()


def test_circuit_breaker_blocks_other_connection(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    conn_a = db.open_db(db_path)
    conn_b = db.open_db(db_path)
    assert conn_a is not None and conn_b is not None
    try:
        record_circuit_open(conn_a, 60.0)
        row = conn_a.execute(
            "SELECT last_status_code, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert int(row[0]) == 429
        assert float(row[1]) > time.time()
        with pytest.raises(RateLimitedError) as exc_info:
            reserve_slot(conn_b)
        assert exc_info.value.retry_after > 0
        conn_b.execute("UPDATE rate_limit_state SET circuit_open_until = 0.0")
        reserve_slot(conn_b, interval=0.0)
    finally:
        conn_a.close()
        conn_b.close()


def _subprocess_env(db_path: Path, base_url: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_DIR) if not existing else f"{SRC_DIR}{os.pathsep}{existing}"
    env["AUDIT_SCIENCE_DB_PATH"] = str(db_path)
    if base_url is not None:
        env["AUDIT_SCIENCE_BASE_URL"] = base_url
    return env


def test_multi_process_rate_limit_and_circuit_breaker(
    tmp_path: Path, audit_server: ScriptedServer
) -> None:
    db_path = tmp_path / "index.db"
    init_conn = db.open_db(db_path)
    assert init_conn is not None
    init_conn.close()

    worker = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from audit_science import db, rate_limit\n"
        "conn = db.open_db(Path(sys.argv[1]))\n"
        "assert conn is not None\n"
        "rate_limit.reserve_slot(conn)\n"
        "print(f'{time.monotonic():.6f}', flush=True)\n"
        "conn.close()\n"
    )
    env = _subprocess_env(db_path)
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", worker, str(db_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(3)
    ]
    times: list[float] = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stderr
        assert "database is locked" not in stderr.lower()
        times.append(float(stdout.strip()))
    times.sort()
    assert times[1] - times[0] >= 0.8
    assert times[2] - times[1] >= 0.8

    audit_server.add_route(
        "/rpc/findings.get",
        {"error": "rate limited"},
        status=429,
        headers={"Retry-After": "120"},
    )
    env_http = _subprocess_env(db_path, audit_server.base_url)
    result = subprocess.run(
        [sys.executable, "-m", "audit_science.cli", "get", "9113"],
        capture_output=True,
        text=True,
        env=env_http,
        timeout=20,
    )
    assert result.returncode == 1
    payload: dict[str, Any] = json.loads(result.stdout)
    assert payload["error"] == "rate_limited"
    assert len(audit_server.requests) == 1

    breaker_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from audit_science import db, rate_limit\n"
        "conn = db.open_db(Path(sys.argv[1]))\n"
        "assert conn is not None\n"
        "try:\n"
        "    rate_limit.reserve_slot(conn)\n"
        "except rate_limit.RateLimitedError as exc:\n"
        "    print(f'blocked {exc.retry_after:.1f}')\n"
        "    sys.exit(0)\n"
        "sys.exit(3)\n"
    )
    blocked = subprocess.run(
        [sys.executable, "-c", breaker_worker, str(db_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert blocked.returncode == 0, blocked.stderr
    assert blocked.stdout.startswith("blocked")

    check_conn = sqlite3.connect(str(db_path))
    try:
        row = check_conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert float(row[0]) > time.time()
    finally:
        check_conn.close()


def test_reserve_slot_recovers_from_clock_rollback(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        now = time.time()
        conn.execute(
            "UPDATE rate_limit_state SET next_allowed_at = ?, circuit_open_until = 0.0 "
            "WHERE singleton = 1",
            (now + 10000.0,),
        )
        start = time.monotonic()
        reserve_slot(conn, interval=0.01)
        elapsed = time.monotonic() - start
        assert elapsed < 1.0
        row = conn.execute(
            "SELECT next_allowed_at FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert math.isfinite(float(row[0]))
        assert float(row[0]) <= time.time() + 1.0
    finally:
        conn.close()


def test_record_circuit_open_rejects_non_finite_and_bounds_delay(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        for bad in (math.inf, -math.inf, math.nan, -10.0, 1e300):
            record_circuit_open(conn, bad)
            row = conn.execute(
                "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
            ).fetchone()
            assert row is not None
            until = float(row[0])
            assert math.isfinite(until)
            assert until <= time.time() + config.MAX_RETRY_AFTER_SEC + 5.0
            if bad in (math.inf, -math.inf, math.nan, -10.0):
                assert until <= time.time() + config.CIRCUIT_BREAKER_DEFAULT_SEC + 5.0
        with pytest.raises(RateLimitedError) as exc_info:
            reserve_slot(conn)
        assert math.isfinite(exc_info.value.retry_after)
        assert 0 < exc_info.value.retry_after <= config.MAX_RETRY_AFTER_SEC
        assert math.isfinite(RateLimitedError(math.inf).retry_after)
        assert math.isfinite(RateLimitedError(math.nan).retry_after)
    finally:
        conn.close()


class _SlowServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SlowHandler)
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.start_times: list[float] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server_address[1])}"


class _SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        server = cast_server(self.server)
        with server.lock:
            server.active += 1
            server.max_active = max(server.max_active, server.active)
            server.start_times.append(time.monotonic())
        try:
            time.sleep(1.2)
            body = json.dumps({"total_papers": 10, "confirmed_findings": 2}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            with server.lock:
                server.active -= 1

    def log_message(self, format: str, *args: Any) -> None:
        return


def cast_server(raw: Any) -> _SlowServer:
    assert isinstance(raw, _SlowServer)
    return raw


def test_multi_process_slow_requests_never_overlap(
    tmp_path: Path,
) -> None:
    server = _SlowServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    db_path = tmp_path / "index.db"
    init_conn = db.open_db(db_path)
    assert init_conn is not None
    init_conn.close()
    worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from audit_science import db\n"
        "from audit_science.rpc import RpcClient\n"
        "conn = db.open_db(Path(sys.argv[1]))\n"
        "assert conn is not None\n"
        "try:\n"
        "    stats = RpcClient(conn, base_url=sys.argv[2]).get_stats_overview()\n"
        "    assert stats.total_papers == 10\n"
        "finally:\n"
        "    conn.close()\n"
    )
    env = _subprocess_env(db_path, server.base_url)
    try:
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", worker, str(db_path), server.base_url],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(3)
        ]
        for process in processes:
            _stdout, stderr = process.communicate(timeout=40)
            assert process.returncode == 0, stderr
            assert "database is locked" not in stderr.lower()
        assert server.max_active == 1
        times = sorted(server.start_times)
        assert len(times) == 3
        assert times[1] - times[0] >= 0.95
        assert times[2] - times[1] >= 0.95
        assert (tmp_path / "index.db.http.lock").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_multi_thread_slow_requests_never_overlap(tmp_path: Path) -> None:
    server = _SlowServer()
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    db_path = tmp_path / "index.db"
    init_conn = db.open_db(db_path)
    assert init_conn is not None
    init_conn.close()
    errors: list[Exception] = []

    def worker() -> None:
        conn = db.open_db(db_path)
        assert conn is not None
        try:
            stats = RpcClient(conn, base_url=server.base_url).get_stats_overview()
            assert stats.total_papers == 10
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    try:
        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert server.max_active == 1
        times = sorted(server.start_times)
        assert len(times) == 3
        assert times[1] - times[0] >= 0.95
        assert times[2] - times[1] >= 0.95
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


def test_http_lock_path_and_permissions(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        with http_request_lock(conn):
            pass
    finally:
        conn.close()
    lock_path = tmp_path / "index.db.http.lock"
    assert lock_path.exists()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    assert not (tmp_path / "index.db.lock").exists()
