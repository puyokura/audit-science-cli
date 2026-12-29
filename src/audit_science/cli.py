"""Command-line interface, JSON output contract, and exit code handling."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
from collections.abc import Sequence
from typing import Any, NoReturn, TextIO

from . import __version__, config, db, output
from .checker import IndexNotReadyError, check_identifiers, freshness_fields
from .db import IndexAccessError, IndexSchemaError, SchemaVersionError
from .details import get_finding_detail
from .models import IdentifierInput
from .normalize import (
    InputTooLargeError,
    InvalidInputError,
    extract_identifiers,
    normalize_doi,
    normalize_pmcid,
    read_input_text,
)
from .rate_limit import RateLimitedError
from .rpc import (
    InvalidBaseUrlError,
    ResponseTooLargeError,
    RpcClient,
    RpcError,
    RpcHttpError,
    RpcNetworkError,
    SchemaChangedError,
)
from .searcher import VALID_SEVERITIES, search_findings
from .sync import SyncCountDropError, SyncIncompleteError, SyncStaleError, sync_index

MIN_FINDING_ID = 1
MAX_FINDING_ID = 2**63 - 1
MIN_SEARCH_YEAR = config.MIN_VALID_YEAR
MAX_SEARCH_YEAR = config.MAX_VALID_YEAR
MAX_ERROR_TEXT_CHARS = 500


class CliUsageError(Exception):
    """Raised for invalid command-line usage."""


class JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports errors as exceptions instead of stderr text."""

    def error(self, message: str) -> NoReturn:
        raise CliUsageError(message)


def _emit(payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        text = json.dumps(payload, ensure_ascii=True, allow_nan=False)
    print(text, flush=True)


def _clip_error_text(value: str) -> str:
    if len(value) <= MAX_ERROR_TEXT_CHARS:
        return value
    return value[: MAX_ERROR_TEXT_CHARS - 3] + "..."


def _error_payload(
    error: str,
    message: str,
    *,
    hint: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error": error,
        "message": _clip_error_text(message),
        "hint": _clip_error_text(hint) if hint is not None else None,
        "details": details if details is not None else {},
    }


def _emit_error(
    error: str,
    message: str,
    *,
    hint: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    _emit(_error_payload(error, message, hint=hint, details=details))


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="audit-science",
        description="Local audit.science public findings snapshot CLI",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version information as JSON and exit",
    )
    subparsers = parser.add_subparsers(dest="command", required=False)

    sync_parser = subparsers.add_parser(
        "sync-index", help="Fetch the public findings list and build the local index"
    )
    sync_parser.add_argument(
        "--force",
        action="store_true",
        help="Apply the snapshot even if the active count dropped by more than 20 percent",
    )

    check_parser = subparsers.add_parser(
        "check", help="Check DOIs, PMCIDs, and reference files against the local index"
    )
    check_parser.add_argument("--doi", action="extend", nargs="+", default=[], metavar="DOI")
    check_parser.add_argument("--pmcid", action="extend", nargs="+", default=[], metavar="PMCID")
    check_parser.add_argument("--file", action="extend", nargs="+", default=[], metavar="PATH")
    check_parser.add_argument(
        "--verbose",
        action="store_true",
        help="Include the full results array in the output",
    )

    search_parser = subparsers.add_parser(
        "search", help="Search active findings in the local FTS5 index"
    )
    search_parser.add_argument("query", nargs="?", default=None)
    search_parser.add_argument(
        "--severity",
        default=None,
        help="Filter by severity: critical, high, medium, or low",
    )
    search_parser.add_argument("--field", default=None)
    search_parser.add_argument("--journal", default=None)
    search_parser.add_argument("--year", type=int, default=None)
    search_parser.add_argument(
        "--sort",
        choices=("relevance", "newest", "citations"),
        default="relevance",
    )
    search_parser.add_argument("--limit", type=int, default=config.DEFAULT_SEARCH_LIMIT)

    get_parser = subparsers.add_parser(
        "get", help="Get one finding detail, using cache and upstream fetch"
    )
    get_parser.add_argument("finding_id", type=int)
    get_parser.add_argument("--include-script", action="store_true")
    get_parser.add_argument("--include-evidence", action="store_true")
    get_parser.add_argument("--max-chars", type=int, default=config.DEFAULT_GET_MAX_CHARS)

    subparsers.add_parser("status", help="Show local index status without network access")
    return parser


def _cmd_sync(args: argparse.Namespace) -> int:
    conn = db.open_db(create=True)
    if conn is None:
        raise RuntimeError("Failed to open the local index database")
    try:
        client = RpcClient(conn)
        result = sync_index(
            conn,
            client=client,
            force=bool(args.force),
            progress=lambda message: output.safe_stderr_write(f"{message}\n"),
        )
    finally:
        conn.close()
    _emit(result)
    return 0


def _collect_check_inputs(args: argparse.Namespace) -> list[IdentifierInput]:
    if not args.doi and not args.pmcid and not args.file:
        raise CliUsageError("No identifiers or files were provided.")
    inputs: list[IdentifierInput] = []
    for doi_raw in args.doi:
        raw = str(doi_raw)
        inputs.append(
            IdentifierInput(
                identifier_type="doi",
                raw=raw.strip(),
                normalized=normalize_doi(raw),
                locations=[],
            )
        )
    for pmcid_raw in args.pmcid:
        raw = str(pmcid_raw)
        inputs.append(
            IdentifierInput(
                identifier_type="pmcid",
                raw=raw.strip(),
                normalized=normalize_pmcid(raw),
                locations=[],
            )
        )
    for file_path in args.file:
        text, source_name = read_input_text(str(file_path))
        inputs.extend(extract_identifiers(text, source_name))
    return inputs


def _cmd_check(args: argparse.Namespace) -> int:
    if not args.doi and not args.pmcid and not args.file:
        raise CliUsageError("No identifiers or files were provided.")
    conn = db.open_db(create=False)
    if conn is None:
        raise IndexNotReadyError("Local index has not been synced yet.")
    try:
        state = db.get_sync_state(conn)
        if not db.is_index_ready(state):
            raise IndexNotReadyError("Local index has not been synced yet.")
        inputs = _collect_check_inputs(args)
        payload = check_identifiers(conn, inputs, verbose=bool(args.verbose))
    finally:
        conn.close()
    _emit(payload)
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    if args.query is not None and args.query.replace("\x00", "").strip() == "":
        raise CliUsageError("query must not be empty or whitespace-only")
    if (
        args.severity is not None
        and args.severity.strip() != ""
        and args.severity.strip().lower() not in VALID_SEVERITIES
    ):
        raise CliUsageError(f"--severity must be one of: {', '.join(VALID_SEVERITIES)}")
    limit = int(args.limit)
    if limit < 1:
        raise CliUsageError("--limit must be at least 1")
    if args.year is not None:
        year = int(args.year)
        if year < MIN_SEARCH_YEAR or year > MAX_SEARCH_YEAR:
            raise CliUsageError(f"--year must be between {MIN_SEARCH_YEAR} and {MAX_SEARCH_YEAR}")
    conn = db.open_db(create=False)
    if conn is None:
        raise IndexNotReadyError("Local index has not been synced yet.")
    try:
        payload = search_findings(
            conn,
            query=args.query,
            severity=args.severity,
            field=args.field,
            journal=args.journal,
            year=args.year,
            sort=str(args.sort),
            limit=limit,
        )
    finally:
        conn.close()
    _emit(payload)
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    finding_id = int(args.finding_id)
    if finding_id < MIN_FINDING_ID or finding_id > MAX_FINDING_ID:
        raise CliUsageError(f"finding_id must be between {MIN_FINDING_ID} and {MAX_FINDING_ID}")
    max_chars = int(args.max_chars)
    if max_chars < 1:
        raise CliUsageError("--max-chars must be at least 1")
    conn = db.open_db(create=True)
    if conn is None:
        raise RuntimeError("Failed to open the local index database")
    try:
        payload = get_finding_detail(
            conn,
            finding_id,
            include_script=bool(args.include_script),
            include_evidence=bool(args.include_evidence),
            max_chars=max_chars,
        )
    finally:
        conn.close()
    _emit(payload)
    return 0


def _cmd_status() -> int:
    conn = db.open_db(create=False)
    if conn is None:
        payload: dict[str, Any] = {
            "ok": True,
            "coverage": "not_synced",
            "snapshot_as_of": None,
            "last_sync_started_at": None,
            "last_sync_finished_at": None,
            "index_age_hours": None,
            "freshness": None,
            "stale_index": False,
            "scope_note": config.SCOPE_NOTE,
            "upstream_confirmed_total": None,
            "upstream_public_list_total": None,
            "local_active_total": 0,
            "local_tombstoned_total": 0,
        }
        _emit(payload)
        return 0
    try:
        state, fields = freshness_fields(conn)
    finally:
        conn.close()
    payload = {
        "ok": True,
        **fields,
        "last_sync_started_at": state.last_sync_started_at,
        "last_sync_finished_at": state.last_sync_finished_at,
        "upstream_confirmed_total": state.upstream_confirmed_total,
        "upstream_public_list_total": state.upstream_public_list_total,
        "local_active_total": state.local_active_total,
        "local_tombstoned_total": state.local_tombstoned_total,
    }
    _emit(payload)
    return 0


def _handle_exception(exc: Exception) -> int:
    if isinstance(exc, IndexNotReadyError):
        _emit_error(
            "index_not_ready",
            "Local index has not been synced yet.",
            hint="Run 'audit-science sync-index' to build the local index.",
        )
        return 2
    if isinstance(exc, CliUsageError):
        _emit_error(
            "invalid_arguments",
            str(exc),
            hint="Run 'audit-science --help' for usage.",
        )
        return 2
    if isinstance(exc, InputTooLargeError):
        _emit_error(
            "input_too_large",
            str(exc),
            hint="Provide an input of 10 MB or less.",
        )
        return 2
    if isinstance(exc, InvalidInputError):
        _emit_error(
            "invalid_input",
            str(exc),
            hint="Provide a readable UTF-8 text file.",
        )
        return 2
    if isinstance(exc, SchemaVersionError):
        _emit_error(
            "schema_version_mismatch",
            str(exc),
            hint="Run 'audit-science sync-index' to rebuild the local index.",
        )
        return 1
    if isinstance(exc, IndexSchemaError):
        _emit_error(
            "invalid_index",
            str(exc),
            hint="Run 'audit-science sync-index' to rebuild the local index.",
        )
        return 1
    if isinstance(exc, IndexAccessError):
        _emit_error(
            "index_access_error",
            str(exc),
            hint="Check the index path, file permissions, and SQLite lock state.",
        )
        return 1
    if isinstance(exc, db.ForeignDatabaseError):
        _emit_error(
            "foreign_database",
            str(exc),
            hint="Choose another path with AUDIT_SCIENCE_DB_PATH.",
        )
        return 1
    if isinstance(exc, SyncCountDropError):
        payload = _error_payload(
            "sync_count_drop",
            str(exc),
            hint="Use --force if this drop is expected",
            details={
                "previous_count": exc.previous_count,
                "fetched_count": exc.fetched_count,
            },
        )
        payload["previous_count"] = exc.previous_count
        payload["fetched_count"] = exc.fetched_count
        _emit(payload)
        return 1
    if isinstance(exc, SyncIncompleteError):
        details: dict[str, Any] = {}
        for attr in ("expected_count", "fetched_count"):
            if hasattr(exc, attr):
                details[attr] = getattr(exc, attr)
        _emit_error(
            "sync_incomplete",
            str(exc),
            hint="Retry later or inspect the upstream response.",
            details=details,
        )
        return 1
    if isinstance(exc, SyncStaleError):
        _emit_error(
            "sync_stale",
            str(exc),
            hint="Run 'audit-science sync-index' again to rebuild the local index.",
        )
        return 1
    if isinstance(exc, InvalidBaseUrlError):
        _emit_error(
            "invalid_base_url",
            str(exc),
            hint="Set AUDIT_SCIENCE_BASE_URL to a valid HTTP(S) URL.",
        )
        return 1
    if isinstance(exc, ResponseTooLargeError):
        _emit_error(
            "response_too_large",
            str(exc),
            hint="Retry later or narrow the upstream request.",
        )
        return 1
    if isinstance(exc, SchemaChangedError):
        _emit_error(
            "schema_changed",
            exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        return 1
    if isinstance(exc, RateLimitedError):
        retry_after = float(exc.retry_after)
        _emit_error(
            "rate_limited",
            str(exc),
            hint="Wait until the circuit breaker window expires before retrying.",
            details={
                "retry_after_sec": round(retry_after, 3) if math.isfinite(retry_after) else None
            },
        )
        return 1
    if isinstance(exc, RpcHttpError):
        _emit_error(
            "upstream_http_error",
            exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        return 1
    if isinstance(exc, RpcNetworkError):
        _emit_error(
            "network_error",
            exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        return 1
    if isinstance(exc, RpcError):
        _emit_error(
            "rpc_error",
            exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        return 1
    _emit_error(
        "unexpected_error",
        f"{type(exc).__name__}: {exc}",
    )
    return 1


_SavedStdout = tuple[TextIO, TextIO]
_saved_broken_stdout: _SavedStdout | None = None


def _restore_broken_stdout() -> None:
    global _saved_broken_stdout
    saved = _saved_broken_stdout
    if saved is None:
        return
    _saved_broken_stdout = None
    original_stream, devnull = saved
    if sys.stdout is devnull and not getattr(original_stream, "closed", False):
        with contextlib.suppress(OSError, ValueError):
            original_stream.flush()
        sys.stdout = original_stream
    with contextlib.suppress(OSError, ValueError):
        devnull.close()


def _silence_broken_stdout() -> None:
    global _saved_broken_stdout
    _restore_broken_stdout()
    try:
        # Kept open until the next main() call so exit-time flushes discard output.
        devnull = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        return
    original_stream = sys.stdout
    sys.stdout = devnull
    _saved_broken_stdout = (original_stream, devnull)


def _run_main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.version:
            if args.command is not None:
                raise CliUsageError("--version cannot be combined with a subcommand.")
            _emit({"ok": True, "version": __version__})
            return 0
        if args.command is None:
            raise CliUsageError("A subcommand is required.")
        command = str(args.command)
        if command == "sync-index":
            return _cmd_sync(args)
        if command == "check":
            return _cmd_check(args)
        if command == "search":
            return _cmd_search(args)
        if command == "get":
            return _cmd_get(args)
        if command == "status":
            return _cmd_status()
        raise CliUsageError(f"Unknown command: {command}")
    except BrokenPipeError:
        raise
    except KeyboardInterrupt as exc:
        _emit_error(
            "interrupted",
            str(exc) or "Interrupted by user.",
            hint="Re-run the command to retry.",
            details={},
        )
        return 1
    except Exception as exc:  # noqa: BLE001 — top-level CLI JSON error boundary
        return _handle_exception(exc)


def main(argv: Sequence[str] | None = None) -> int:
    _restore_broken_stdout()
    try:
        return _run_main(argv)
    except BrokenPipeError:
        _silence_broken_stdout()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
