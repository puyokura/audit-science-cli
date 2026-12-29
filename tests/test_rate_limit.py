from __future__ import annotations

import errno
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conftest import SRC_DIR, ScriptedServer

from audit_science import config, db
from audit_science.rate_limit import (
    RateLimitedError,
    _acquire_os_lock,
    _resolve_lock_path,
    http_request_lock,
    record_circuit_open,
    reserve_slot,
)
from audit_science.rpc import RpcClient


def test_reserve_slot_spaces_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MIN_REQUEST_INTERVAL_SEC", 0.2)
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
        assert first - start < 0.15
        assert second - first >= 0.1
        assert third - second >= 0.1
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
    # Windows runners can delay the timestamp print after reserve_slot returns.
    min_gap = 0.5 if sys.platform == "win32" else 0.8
    assert times[1] - times[0] >= min_gap
    assert times[2] - times[1] >= min_gap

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
    def do_GET(self) -> None:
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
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


def test_http_request_lock_does_not_switch_to_temp_fallback(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        (tmp_path / "index.db.http.lock").mkdir()
        with pytest.raises(db.IndexAccessError):
            with http_request_lock(conn):
                pytest.fail("lock body must not run when lock file cannot be opened")
    finally:
        conn.close()


def test_http_request_lock_timeout_is_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:

        def _timeout(fd: int) -> None:
            raise TimeoutError("Timed out waiting for file lock")

        monkeypatch.setattr("audit_science.rate_limit._acquire_os_lock", _timeout)
        with pytest.raises(db.IndexAccessError):
            with http_request_lock(conn):
                pytest.fail("lock body must not run after lock timeout")
    finally:
        conn.close()


def test_in_memory_http_lock_path_is_deterministic_user_temp_lock() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        first = _resolve_lock_path(conn)
        second = _resolve_lock_path(conn)
    finally:
        conn.close()
    assert first == second
    assert first.parent == Path(tempfile.gettempdir())
    assert first.name.startswith("audit-science-http-")
    assert first.name.endswith(".lock")


def test_record_circuit_open_recovers_missing_singleton_row(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        conn.execute("DELETE FROM rate_limit_state WHERE singleton = 1")
        conn.commit()
        record_circuit_open(conn, 60.0)
        row = conn.execute(
            "SELECT last_status_code, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert int(row[0]) == 429
        assert float(row[1]) > time.time()
        with pytest.raises(RateLimitedError):
            reserve_slot(conn)
    finally:
        conn.close()


class _Win32LockError(OSError):
    def __init__(self, err_no: int | None, winerror: int) -> None:
        if err_no is None:
            super().__init__("lock violation")
        else:
            super().__init__(err_no, os.strerror(err_no))
        self.winerror = winerror


def _make_os_error(err_no: int) -> OSError:
    return OSError(err_no, os.strerror(err_no))


def _install_fake_msvcrt(
    monkeypatch: pytest.MonkeyPatch, locking: Callable[[int, int, int], None]
) -> None:
    fake_msvcrt = type(
        "_FakeMsvcrt", (), {"LK_NBLCK": 1, "LK_UNLCK": 0, "locking": staticmethod(locking)}
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(sys, "platform", "win32")


@pytest.mark.parametrize("err_no", [errno.EINVAL, errno.EBADF, errno.EIO])
def test_win32_acquire_os_lock_raises_non_contention_immediately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, err_no: int
) -> None:
    calls: list[int] = []

    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        calls.append(mode)
        raise _make_os_error(err_no)

    _install_fake_msvcrt(monkeypatch, fake_locking)
    monkeypatch.setattr("audit_science.rate_limit.OS_LOCK_TIMEOUT_SEC", 0.2)

    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(OSError) as exc_info:
            _acquire_os_lock(fd)
    finally:
        os.close(fd)
    assert exc_info.value.errno == err_no
    assert len(calls) == 1


@pytest.mark.parametrize("err_no", [errno.EACCES, errno.EAGAIN, errno.EDEADLK])
def test_win32_acquire_os_lock_retries_contention_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, err_no: int
) -> None:
    attempts = 0

    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise _make_os_error(err_no)

    _install_fake_msvcrt(monkeypatch, fake_locking)

    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _acquire_os_lock(fd)
    finally:
        os.close(fd)
    assert attempts == 3


@pytest.mark.parametrize("winerror", [33, 36])
def test_win32_acquire_os_lock_retries_winerror_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, winerror: int
) -> None:
    attempts = 0

    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _Win32LockError(None, winerror)

    _install_fake_msvcrt(monkeypatch, fake_locking)

    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _acquire_os_lock(fd)
    finally:
        os.close(fd)
    assert attempts == 2


def test_win32_acquire_os_lock_times_out_on_persistent_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_locking(fd: int, mode: int, nbytes: int) -> None:
        raise _make_os_error(errno.EACCES)

    _install_fake_msvcrt(monkeypatch, fake_locking)
    monkeypatch.setattr("audit_science.rate_limit.OS_LOCK_TIMEOUT_SEC", 0.12)

    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(TimeoutError):
            _acquire_os_lock(fd)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_posix_acquire_os_lock_times_out_when_other_fd_holds_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    lock_file = tmp_path / "posix.lock"
    holder_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    waiter_fd = os.open(str(lock_file), os.O_RDWR)
    monkeypatch.setattr("audit_science.rate_limit.OS_LOCK_TIMEOUT_SEC", 0.16)
    try:
        fcntl.flock(holder_fd, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _acquire_os_lock(waiter_fd)
        elapsed = time.monotonic() - start
        assert elapsed >= 0.15
        assert elapsed < 2.0
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)
        os.close(waiter_fd)

    # Once released, the same fd acquires immediately.
    reacquire_fd = os.open(str(lock_file), os.O_RDWR)
    try:
        _acquire_os_lock(reacquire_fd)
    finally:
        os.close(reacquire_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
def test_posix_acquire_os_lock_times_out_when_subprocess_holds_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lock_file = tmp_path / "subproc.lock"
    code = (
        "import fcntl, sys, time\n"
        "fd = open(sys.argv[1], 'w')\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "time.sleep(5)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_file)],
        stdout=subprocess.PIPE,
        text=True,
    )
    waiter_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "locked"
        monkeypatch.setattr("audit_science.rate_limit.OS_LOCK_TIMEOUT_SEC", 0.2)
        with pytest.raises(TimeoutError):
            _acquire_os_lock(waiter_fd)
    finally:
        os.close(waiter_fd)
        proc.kill()
        proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
@pytest.mark.parametrize("err_no", [errno.EINVAL, errno.EBADF, errno.ENOLCK])
def test_posix_acquire_os_lock_raises_non_contention_immediately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, err_no: int
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    calls: list[int] = []

    def fake_flock(fd: int, operation: int) -> None:
        calls.append(operation)
        raise _make_os_error(err_no)

    monkeypatch.setattr(fcntl, "flock", fake_flock)
    monkeypatch.setattr("audit_science.rate_limit.OS_LOCK_TIMEOUT_SEC", 0.2)
    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(OSError) as exc_info:
            _acquire_os_lock(fd)
    finally:
        os.close(fd)
    assert exc_info.value.errno == err_no
    assert len(calls) == 1
    assert calls[0] == (fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")
@pytest.mark.parametrize("err_no", [errno.EACCES, errno.EAGAIN, errno.EDEADLK])
def test_posix_acquire_os_lock_retries_contention_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, err_no: int
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    operations: list[int] = []

    def fake_flock(fd: int, operation: int) -> None:
        operations.append(operation)
        if len(operations) <= 2:
            raise _make_os_error(err_no)

    monkeypatch.setattr(fcntl, "flock", fake_flock)
    fd = os.open(str(tmp_path / "test.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _acquire_os_lock(fd)
    finally:
        os.close(fd)
    assert operations == [fcntl.LOCK_EX | fcntl.LOCK_NB] * 3


def test_record_circuit_open_does_not_shorten_existing_breaker(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        record_circuit_open(conn, 600.0, clock=lambda: 1_000.0)
        record_circuit_open(conn, 10.0, clock=lambda: 1_001.0)
        row = conn.execute(
            "SELECT circuit_open_until, last_status_code FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert float(row[0]) == pytest.approx(1_600.0)
        assert int(row[1]) == 429

        # A longer breaker still extends the window.
        record_circuit_open(conn, 900.0, clock=lambda: 1_010.0)
        row = conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert float(row[0]) == pytest.approx(1_910.0)

        # Max-capped retry_after (3600s) is not shortened by a default 300s fallback.
        record_circuit_open(conn, 3600.0, clock=lambda: 1_020.0)
        record_circuit_open(conn, math.nan, clock=lambda: 1_021.0)
        row = conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert float(row[0]) == pytest.approx(1_020.0 + config.MAX_RETRY_AFTER_SEC)
    finally:
        conn.close()


@pytest.mark.parametrize("function_name", ["reserve_slot", "record_circuit_open"])
def test_keyboard_interrupt_rolls_back_open_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    function_name: str,
) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        before = conn.execute(
            "SELECT next_allowed_at, circuit_open_until, updated_at FROM rate_limit_state "
            "WHERE singleton = 1"
        ).fetchone()

        def raise_interrupt() -> str:
            raise KeyboardInterrupt

        monkeypatch.setattr(config, "utc_now_iso", raise_interrupt)
        with pytest.raises(KeyboardInterrupt):
            if function_name == "reserve_slot":
                reserve_slot(conn)
            else:
                record_circuit_open(conn, 60.0)
        assert conn.in_transaction is False

        monkeypatch.undo()
        after = conn.execute(
            "SELECT next_allowed_at, circuit_open_until, updated_at FROM rate_limit_state "
            "WHERE singleton = 1"
        ).fetchone()
        assert before is not None and after is not None
        assert tuple(after) == tuple(before)
    finally:
        conn.close()


@pytest.mark.parametrize("bad_value", ["broken", "NaN", "Infinity", "-inf", float("inf")])
def test_reserve_slot_classifies_corrupted_rate_limit_values(
    tmp_path: Path, bad_value: object
) -> None:
    for column in ("next_allowed_at", "circuit_open_until"):
        conn = db.open_db(tmp_path / "index.db")
        assert conn is not None
        try:
            conn.execute(
                "UPDATE rate_limit_state SET next_allowed_at = 0.0, circuit_open_until = 0.0"
            )
            conn.execute(
                f"UPDATE rate_limit_state SET {column} = ? WHERE singleton = 1", (bad_value,)
            )
            conn.commit()
            with pytest.raises(db.IndexSchemaError):
                reserve_slot(conn, interval=0.0)
            assert conn.in_transaction is False
        finally:
            conn.close()


@pytest.mark.parametrize("bad_value", ["broken", "NaN", "Infinity", float("inf")])
def test_record_circuit_open_classifies_corrupted_existing_value_and_rolls_back(
    tmp_path: Path, bad_value: object
) -> None:
    conn = db.open_db(tmp_path / "index.db")
    assert conn is not None
    try:
        conn.execute(
            "UPDATE rate_limit_state SET circuit_open_until = ? WHERE singleton = 1", (bad_value,)
        )
        conn.commit()
        with pytest.raises(db.IndexSchemaError):
            record_circuit_open(conn, 60.0)
        assert conn.in_transaction is False
        row = conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        assert row is not None
        assert row[0] == bad_value or str(row[0]) == str(bad_value)
    finally:
        conn.close()
