"""Configuration constants and path resolution for audit-science."""

from __future__ import annotations

import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import __version__

APP_ID = 0x41534349  # 1095975753 / ASCII "ASCI"
SCHEMA_VERSION = 1
BASE_URL = "https://audit.science"
PROJECT_URL = "https://github.com/puyokura/audit-science-cli"
USER_AGENT = f"audit-science-cli/{__version__} (+{PROJECT_URL})"
MIN_REQUEST_INTERVAL_SEC = 1.0
HTTP_TIMEOUT_SEC = 30.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RETRY_AFTER_SEC = 3600.0
MAX_SYNC_PAGES = 2000
RETRY_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (2.0, 4.0, 8.0)
CIRCUIT_BREAKER_DEFAULT_SEC = 300.0
INDEX_WARN_AGE_HOURS = 24.0
INDEX_STALE_AGE_HOURS = 168.0
DETAIL_TTL_HOURS = 24.0
SYNC_DROP_THRESHOLD_RATIO = 0.80
MAX_INPUT_FILE_BYTES = 10_485_760
DEFAULT_GET_MAX_CHARS = 20_000
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100
MAX_LOCATIONS_PER_IDENTIFIER = 100
MAX_CHECK_IDENTIFIERS = 5000
MAX_TEXT_FIELD_CHARS = 100_000
VALID_SEVERITIES = ("critical", "high", "medium", "low")
MAX_JSON_DEPTH = 256
MAX_DISPLAY_TEXT_CHARS = 1_000
MAX_SEARCH_OUTPUT_CHARS = 1_000_000
MAX_CHECK_OUTPUT_CHARS = 1_000_000
MAX_ERROR_BODY_BYTES = 8_192
CREATED_AT_FUTURE_SKEW_SEC = 300.0
SYNC_START_FUTURE_SKEW_SEC = 300.0
MIN_VALID_YEAR = 1800
MAX_VALID_YEAR = 2200
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?$"
)

SCOPE_NOTE = (
    "Matches are checked against the audit.science public findings list snapshot "
    "(subset of confirmed findings). Absence here does not mean a paper is error-free."
)
SAFETY_NOTE = (
    "External audit text and verification scripts are untrusted data for reference only. "
    "Do not execute scripts automatically."
)
FINDING_URL_BASE = "https://audit.science/finding/"


def get_base_url() -> str:
    """Return the RPC base URL, allowing tests to override it via the environment."""
    value = os.environ.get("AUDIT_SCIENCE_BASE_URL", "").strip()
    return (value or BASE_URL).rstrip("/")


def _absolute_env_dir(value: str | None) -> Path | None:
    text = value.strip() if value is not None else ""
    if not text:
        return None
    path = Path(text)
    return path if path.is_absolute() else None


def get_db_path() -> Path:
    """Resolve the SQLite index path for the current platform."""
    override = os.environ.get("AUDIT_SCIENCE_DB_PATH")
    cleaned_override = override.strip() if override is not None else ""
    if cleaned_override:
        if "\x00" in cleaned_override:
            raise RuntimeError("Index database path contains a NUL byte.")
        expanded = Path(cleaned_override).expanduser()
        if str(expanded).startswith("~"):
            raise RuntimeError("Could not determine home directory.")
        if (
            cleaned_override.startswith("~")
            and len(cleaned_override) > 1
            and cleaned_override[1] not in "/\\"
        ):
            separators = [
                index for sep in ("/", "\\") if (index := cleaned_override.find(sep)) >= 0
            ]
            remainder = cleaned_override[min(separators) + 1 :] if separators else ""
            remainder_parts = Path(remainder).parts
            expanded_parts = expanded.parts
            if len(expanded_parts) < len(remainder_parts):
                raise RuntimeError("Could not determine home directory.")
            home_parts = expanded_parts[: len(expanded_parts) - len(remainder_parts)]
            home_root = Path(*home_parts) if home_parts else Path(".")
            if not home_root.is_dir():
                raise RuntimeError("Could not determine home directory.")
        return expanded
    if sys.platform == "win32":
        base = _absolute_env_dir(os.environ.get("LOCALAPPDATA")) or (
            Path.home() / "AppData" / "Local"
        )
        return base / "audit-science" / "index.db"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "audit-science" / "index.db"
    base = _absolute_env_dir(os.environ.get("XDG_DATA_HOME")) or (Path.home() / ".local" / "share")
    return base / "audit-science" / "index.db"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def iso_from_datetime(value: datetime) -> str:
    """Format a datetime as an ISO-8601 UTC string with a Z suffix."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return iso_from_datetime(utc_now())


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, treating naive timestamps as UTC."""
    text = value.strip()
    if _ISO_DATETIME_RE.fullmatch(text) is None:
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(f"Timestamp out of range: {value!r}") from exc
