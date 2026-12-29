"""Cross-process rate limiting and 429 circuit breaker backed by SQLite."""

from __future__ import annotations

import errno
import math
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from . import config
from .db import IndexAccessError, IndexSchemaError

MAX_RESERVE_WAIT_SEC = 60.0
OS_LOCK_TIMEOUT_SEC = 60.0

_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_LOCK_CONTENTION_WINERRORS = frozenset({33, 36})


class RateLimitedError(Exception):
    """Raised when a request slot is blocked by the 429 circuit breaker."""

    def __init__(self, retry_after: float, message: str | None = None) -> None:
        if not math.isfinite(retry_after):
            bounded = config.CIRCUIT_BREAKER_DEFAULT_SEC
        else:
            bounded = min(max(0.0, retry_after), config.MAX_RETRY_AFTER_SEC)
        self.retry_after = bounded
        super().__init__(message or f"Rate limited; retry after {self.retry_after:.1f} seconds")


def _resolve_lock_path(conn: sqlite3.Connection) -> Path:
    db_file = ""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            if len(row) >= 3 and str(row[1]) == "main" and row[2]:
                candidate = str(row[2])
                if candidate != ":memory:":
                    db_file = candidate
                    break
    except sqlite3.Error:
        db_file = ""

    if db_file:
        return Path(f"{Path(db_file).resolve()}.http.lock")
    return Path(tempfile.gettempdir()) / f"audit-science-http-{_user_tag()}.lock"


def _user_tag() -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        return str(getuid())
    return os.environ.get("USERNAME") or os.environ.get("USER") or str(os.getpid())


def _acquire_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        deadline = time.monotonic() + OS_LOCK_TIMEOUT_SEC
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                contended = exc.errno in _LOCK_CONTENTION_ERRNOS or (
                    getattr(exc, "winerror", None) in _LOCK_CONTENTION_WINERRORS
                )
                if not contended:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for file lock after {OS_LOCK_TIMEOUT_SEC:.0f}s"
                    ) from exc
                time.sleep(0.05)
    else:
        import fcntl

        deadline = time.monotonic() + OS_LOCK_TIMEOUT_SEC
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for file lock after {OS_LOCK_TIMEOUT_SEC:.0f}s"
                    ) from exc
                time.sleep(0.05)


def _state_float(value: Any, column: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise IndexSchemaError(f"Invalid rate_limit_state.{column} value: {value!r}") from exc
    if not math.isfinite(parsed):
        raise IndexSchemaError(f"Non-finite rate_limit_state.{column} value: {value!r}")
    return parsed


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        with suppress(sqlite3.Error):
            conn.rollback()


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def http_request_lock(conn: sqlite3.Connection) -> Iterator[None]:
    """Hold an exclusive cross-process lock covering an entire HTTP request."""
    try:
        lock_path = _resolve_lock_path(conn)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise IndexAccessError(f"Failed to open HTTP request lock: {exc}") from exc
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            with suppress(OSError):
                fchmod(fd, 0o600)
        try:
            _acquire_os_lock(fd)
        except TimeoutError as exc:
            raise IndexAccessError(f"Timed out waiting for HTTP request lock: {exc}") from exc
        except OSError as exc:
            raise IndexAccessError(f"Failed to acquire HTTP request lock: {exc}") from exc
        try:
            yield
        finally:
            _release_os_lock(fd)
    finally:
        os.close(fd)


def reserve_slot(
    conn: sqlite3.Connection,
    *,
    interval: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Reserve the next global request slot and wait until it is allowed."""
    step = config.MIN_REQUEST_INTERVAL_SEC if interval is None else interval
    if not math.isfinite(step) or step < 0.0:
        step = config.MIN_REQUEST_INTERVAL_SEC
    now_func = clock if clock is not None else time.time
    sleep_func = sleep if sleep is not None else time.sleep

    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_func()
        if not math.isfinite(now):
            now = time.time()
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
        next_allowed = _state_float(row[0], "next_allowed_at")
        circuit_until = _state_float(row[1], "circuit_open_until")
        if next_allowed - now > max(60.0, step * 60.0):
            next_allowed = now
        if circuit_until > now + config.MAX_RETRY_AFTER_SEC:
            circuit_until = 0.0
        if circuit_until > now:
            raise RateLimitedError(circuit_until - now)
        scheduled = max(now, next_allowed)
        new_next = scheduled + step
        conn.execute(
            "UPDATE rate_limit_state SET next_allowed_at = ?, updated_at = ? WHERE singleton = 1",
            (new_next, config.utc_now_iso()),
        )
        conn.commit()
    except BaseException:
        _rollback_quietly(conn)
        raise

    wait_sec = scheduled - now_func()
    if math.isfinite(wait_sec) and wait_sec > 0:
        sleep_func(min(wait_sec, MAX_RESERVE_WAIT_SEC))


def record_circuit_open(
    conn: sqlite3.Connection,
    retry_after_sec: float,
    *,
    clock: Callable[[], float] | None = None,
) -> None:
    """Open the shared 429 circuit breaker until now + retry_after_sec."""
    now_func = clock if clock is not None else time.time
    now = now_func()
    if not math.isfinite(now):
        now = time.time()
    if not math.isfinite(retry_after_sec) or retry_after_sec < 0.0:
        delay = config.CIRCUIT_BREAKER_DEFAULT_SEC
    else:
        delay = min(retry_after_sec, config.MAX_RETRY_AFTER_SEC)
    until = min(now + delay, now + config.MAX_RETRY_AFTER_SEC)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT OR IGNORE INTO rate_limit_state (singleton) VALUES (1)")
        row = conn.execute(
            "SELECT circuit_open_until FROM rate_limit_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("rate_limit_state singleton row is missing")
        existing_until = _state_float(row[0], "circuit_open_until")
        effective_until = max(existing_until, until)
        conn.execute(
            "UPDATE rate_limit_state SET circuit_open_until = ?, last_status_code = 429, "
            "updated_at = ? WHERE singleton = 1",
            (effective_until, config.utc_now_iso()),
        )
        conn.commit()
    except BaseException:
        _rollback_quietly(conn)
        raise
