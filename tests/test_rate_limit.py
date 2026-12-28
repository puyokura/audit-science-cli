from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import SRC_DIR, ScriptedServer

from audit_science import config, db
from audit_science.rate_limit import RateLimitedError, record_circuit_open, reserve_slot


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
