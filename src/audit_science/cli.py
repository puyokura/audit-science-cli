"""Command-line interface, JSON output contract, and exit code handling."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any, NoReturn

from . import config, db
from .checker import IndexNotReadyError, check_identifiers, freshness_fields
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
    RpcClient,
    RpcError,
    RpcHttpError,
    RpcNetworkError,
    SchemaChangedError,
)
from .searcher import search_findings
from .sync import SyncCountDropError, sync_index


class CliUsageError(Exception):
    """Raised for invalid command-line usage."""


class JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports errors as exceptions instead of stderr text."""

    def error(self, message: str) -> NoReturn:
        raise CliUsageError(message)


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))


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
        "message": message,
        "hint": hint,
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
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync-index", help="Fetch the public findings list and build the local index"
    )
    sync_parser.add_argument(
        "--force",
        action="store_true",
        help="Apply the snapshot even if the active count dropped by 20 percent or more",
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
    search_parser.add_argument("--severity", default=None)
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
            progress=lambda message: print(message, file=sys.stderr),
        )
    finally:
        conn.close()
    _emit(result)
    return 0


def _collect_check_inputs(args: argparse.Namespace) -> list[IdentifierInput]:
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
    if not inputs:
        raise CliUsageError("No identifiers or files were provided.")
    return inputs


def _cmd_check(args: argparse.Namespace) -> int:
    inputs = _collect_check_inputs(args)
    conn = db.open_db(create=False)
    if conn is None:
        raise IndexNotReadyError("Local index has not been synced yet.")
    try:
        payload = check_identifiers(conn, inputs, verbose=bool(args.verbose))
    finally:
        conn.close()
    _emit(payload)
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    limit = int(args.limit)
    if limit < 1:
        raise CliUsageError("--limit must be at least 1")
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
    max_chars = int(args.max_chars)
    if max_chars < 1:
        raise CliUsageError("--max-chars must be at least 1")
    conn = db.open_db(create=True)
    if conn is None:
        raise RuntimeError("Failed to open the local index database")
    try:
        payload = get_finding_detail(
            conn,
            int(args.finding_id),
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
    if isinstance(exc, SchemaChangedError):
        _emit_error(
            "schema_changed",
            exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        return 1
    if isinstance(exc, RateLimitedError):
        _emit_error(
            "rate_limited",
            str(exc),
            hint="Wait until the circuit breaker window expires before retrying.",
            details={"retry_after_sec": round(exc.retry_after, 3)},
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except CliUsageError as exc:
        return _handle_exception(exc)
    try:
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
    except Exception as exc:
        return _handle_exception(exc)


if __name__ == "__main__":
    raise SystemExit(main())
