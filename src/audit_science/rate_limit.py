"""Cross-process rate limiting and 429 circuit breaker backed by SQLite."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

from . import config


class RateLimitedError(Exception):
    """Raised when a request slot is blocked by the 429 circuit breaker."""

    def __init__(self, retry_after: float, message: str | None = None) -> None:
        self.retry_after = max(0.0, retry_after)
        super().__init__(message or f"Rate limited; retry after {self.retry_after:.1f} seconds")


def reserve_slot(
    conn: sqlite3.Connection,
    *,
    interval: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Reserve the next global request slot and wait until it is allowed."""
    step = config.MIN_REQUEST_INTERVAL_SEC if interval is None else interval
    now_func = clock if clock is not None else time.time
    sleep_func = sleep if sleep is not None else time.sleep

    now = now_func()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            conn.execute("INSERT OR IGNORE INTO rate_limit_state (singleton) VALUES (1)")
            row = conn.execute(
                "SELECT next_allowed_at, circuit_open_until FROM rate_limit_state "
                "WHERE singleton = 1"
            ).fetchone()
        if row is None:
            raise RuntimeError("rate_limit_state singleton row is missing")
        next_allowed = float(row[0])
        circuit_until = float(row[1])
        if circuit_until > now:
            raise RateLimitedError(circuit_until - now)
        scheduled = max(now, next_allowed)
        new_next = scheduled + step
        conn.execute(
            "UPDATE rate_limit_state SET next_allowed_at = ?, updated_at = ? WHERE singleton = 1",
            (new_next, config.utc_now_iso()),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    wait_sec = scheduled - now_func()
    if wait_sec > 0:
        sleep_func(wait_sec)


def record_circuit_open(
    conn: sqlite3.Connection,
    retry_after_sec: float,
    *,
    clock: Callable[[], float] | None = None,
) -> None:
    """Open the shared 429 circuit breaker until now + retry_after_sec."""
    now_func = clock if clock is not None else time.time
    until = now_func() + max(0.0, retry_after_sec)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE rate_limit_state SET circuit_open_until = ?, last_status_code = 429, "
            "updated_at = ? WHERE singleton = 1",
            (until, config.utc_now_iso()),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
