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
from contextlib import contextmanager
from pathlib import Path

from . import config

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

    candidates: list[Path] = []
    if db_file:
        candidates.append(Path(f"{db_file}.http.lock"))
    candidates.append(Path(tempfile.gettempdir()) / f"audit-science-http-{_user_tag()}.lock")
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            continue
    return candidates[-1]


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

        fcntl.flock(fd, fcntl.LOCK_EX)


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
    lock_path = _resolve_lock_path(conn)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        fallback = Path(tempfile.gettempdir()) / f"audit-science-http-{_user_tag()}.lock"
        fd = os.open(str(fallback), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            try:
                fchmod(fd, 0o600)
            except OSError:
                pass
        _acquire_os_lock(fd)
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
        next_allowed = float(row[0])
        circuit_until = float(row[1])
        if not math.isfinite(next_allowed) or next_allowed - now > max(60.0, step * 60.0):
            next_allowed = now
        if not math.isfinite(circuit_until) or circuit_until > now + config.MAX_RETRY_AFTER_SEC:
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
    except Exception:
        if conn.in_transaction:
            conn.rollback()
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
