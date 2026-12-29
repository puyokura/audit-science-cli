from __future__ import annotations

import json
import sqlite3
import sys
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db, output
from audit_science.models import FindingRecord, FindingsPage, StatsOverview
from audit_science.rpc import RpcClient, parse_finding_item
from audit_science.sync import (
    SyncCountDropError,
    SyncIncompleteError,
    SyncStaleError,
    sync_index,
)


def _configure_routes(
    server: Any,
    fixture_json: Callable[[str], Any],
    *,
    stats: Any = None,
    pages: list[Any] | None = None,
) -> None:
    server.clear_routes()
    server.add_route(
        "/rpc/stats.overview",
        stats if stats is not None else fixture_json("stats_overview.json"),
    )
    if pages is None:
        pages = [fixture_json("findings_list_page1.json")]
    for page in pages:
        server.add_route("/rpc/findings.list", page)


def _set_base_url(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(server.base_url))


def _run_sync(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    exit_code = cli.main(["sync-index", *args])
    captured = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured.out)
    return exit_code, payload, captured.err


def test_sync_pages_dedupe_and_coverage(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    _configure_routes(audit_server, fixture_json)

    exit_code, payload, stderr = _run_sync(capsys)
    assert exit_code == 0
    assert payload["ok"] is True
    assert payload["coverage"] == "public_list_snapshot_as_of"
    assert payload["counts"] == {
        "upstream_confirmed_total": 4633,
        "upstream_public_list_total": 4,
        "local_active_total": 4,
        "added": 4,
        "updated": 0,
        "newly_tombstoned": 0,
    }
    assert payload["snapshot_as_of"].endswith("Z")
    assert payload["finished_at"].endswith("Z")
    assert "Syncing page 1/1..." in stderr
    assert "Syncing page 2/" not in stderr
    assert len(audit_server.requests) == 2

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        finding_count = int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0])
        paper_count = int(conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0])
        fts_count = int(conn.execute("SELECT COUNT(*) FROM findings_fts").fetchone()[0])
        assert finding_count == 4
        assert paper_count == 4
        assert fts_count == 4
        row = conn.execute(
            "SELECT paper_key, pmcid, doi_normalized FROM findings WHERE id = 9113"
        ).fetchone()
        assert row is not None
        assert row[0] == "doi:10.1038/s41586-024-08465-y"
        assert row[1] is None
        assert row[2] == "10.1038/s41586-024-08465-y"
        paper_row = conn.execute(
            "SELECT pmcid, doi_normalized FROM papers WHERE paper_key = ?",
            (row[0],),
        ).fetchone()
        assert paper_row is not None
        assert paper_row[0] is None
        assert paper_row[1] == "10.1038/s41586-024-08465-y"
        state = db.get_sync_state(conn)
        assert state.coverage == "public_list_snapshot_as_of"
        assert state.local_active_total == 4
        assert state.local_tombstoned_total == 0
        assert state.upstream_confirmed_total == 4633
        assert state.upstream_public_list_total == 4
    finally:
        conn.close()

    _configure_routes(audit_server, fixture_json)
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 0
    assert payload["counts"]["added"] == 0
    assert payload["counts"]["updated"] == 4
    assert payload["counts"]["newly_tombstoned"] == 0
    assert payload["counts"]["local_active_total"] == 4


def test_sync_retries_5xx_and_network_errors(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)

    audit_server.clear_routes()
    audit_server.add_route("/rpc/stats.overview", {"error": "boom"}, status=500)
    audit_server.add_route("/rpc/stats.overview", {"error": "boom"}, status=503)
    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 0
    assert payload["ok"] is True
    stats_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/stats.overview")
    ]
    assert len(stats_requests) == 3

    audit_server.clear_routes()
    audit_server.add_route("/rpc/stats.overview", b"", status=0)
    audit_server.add_route("/rpc/stats.overview", b"", status=0)
    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 0
    assert payload["ok"] is True
    stats_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/stats.overview")
    ]
    assert len(stats_requests) == 3


def test_sync_failures_do_not_retry_and_preserve_old_index(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    conn = db.open_db(synced_index)
    assert conn is not None
    old_state = db.get_sync_state(conn)
    old_snapshot = old_state.snapshot_as_of
    old_count = int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0])
    old_fts = int(conn.execute("SELECT COUNT(*) FROM findings_fts").fetchone()[0])

    def assert_old_index() -> None:
        state = db.get_sync_state(conn)
        assert state.snapshot_as_of == old_snapshot
        assert state.local_active_total == 4
        assert int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]) == old_count
        assert int(conn.execute("SELECT COUNT(*) FROM findings_fts").fetchone()[0]) == old_fts

    try:
        audit_server.clear_routes()
        audit_server.add_route(
            "/rpc/stats.overview",
            {"error": "slow down"},
            status=429,
            headers={"Retry-After": "60"},
        )
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "rate_limited"
        assert len(audit_server.requests) == 1
        assert_old_index()
        conn.execute("UPDATE rate_limit_state SET circuit_open_until = 0.0")

        audit_server.clear_routes()
        audit_server.add_route("/rpc/stats.overview", {"error": "gone"}, status=404)
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "upstream_http_error"
        assert payload["details"]["status_code"] == 404
        assert len(audit_server.requests) == 1
        assert_old_index()

        audit_server.clear_routes()
        audit_server.add_route("/rpc/stats.overview", {"total_papers": 1})
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "schema_changed"
        assert len(audit_server.requests) == 1
        assert_old_index()

        audit_server.clear_routes()
        audit_server.add_route("/rpc/stats.overview", b"not json")
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "schema_changed"
        assert len(audit_server.requests) == 1
        assert_old_index()

        audit_server.clear_routes()
        audit_server.add_route("/rpc/stats.overview", {"error": "boom"}, status=500)
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "upstream_http_error"
        assert len(audit_server.requests) == 4
        assert_old_index()

        audit_server.clear_routes()
        audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
        audit_server.add_route("/rpc/findings.list", {"error": "forbidden"}, status=403)
        exit_code, payload, _ = _run_sync(capsys)
        assert exit_code == 1
        assert payload["error"] == "upstream_http_error"
        list_requests = [
            path for path, _ in audit_server.requests if path.startswith("/rpc/findings.list")
        ]
        assert len(list_requests) == 1
        assert_old_index()
    finally:
        conn.close()


def _drop_page(fixture_json: Callable[[str], Any]) -> dict[str, Any]:
    page: dict[str, Any] = fixture_json("findings_list_page1.json")
    page["total"] = 2
    page["total_pages"] = 1
    page["items"] = page["items"][:2]
    return page


def test_sync_count_drop_guard_and_force(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    conn = db.open_db(synced_index)
    assert conn is not None
    old_state = db.get_sync_state(conn)
    old_snapshot = old_state.snapshot_as_of
    conn.close()

    drop_page = _drop_page(fixture_json)
    _configure_routes(audit_server, fixture_json, pages=[drop_page])
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["error"] == "sync_count_drop"
    assert payload["previous_count"] == 4
    assert payload["fetched_count"] == 2
    assert payload["details"]["previous_count"] == 4
    assert payload["details"]["fetched_count"] == 2
    assert payload["hint"] == "Use --force if this drop is expected"

    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        assert db.get_sync_state(conn).snapshot_as_of == old_snapshot
        assert int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]) == 4
        assert (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
                ).fetchone()[0]
            )
            == 4
        )
    finally:
        conn.close()

    _configure_routes(audit_server, fixture_json, pages=[drop_page])
    exit_code, payload, _ = _run_sync(capsys, "--force")
    assert exit_code == 0
    assert payload["counts"]["local_active_total"] == 2
    assert payload["counts"]["newly_tombstoned"] == 2
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        state = db.get_sync_state(conn)
        assert state.local_active_total == 2
        assert state.local_tombstoned_total == 2
    finally:
        conn.close()


def test_sync_twenty_five_percent_drop_is_blocked(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    page1 = fixture_json("findings_list_page1.json")
    kept = [item for item in page1["items"] if item["id"] != 9115]
    page = {
        "items": kept,
        "total": 3,
        "page": 1,
        "page_size": 100,
        "total_pages": 1,
    }
    _configure_routes(audit_server, fixture_json, pages=[page])
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["error"] == "sync_count_drop"
    assert payload["previous_count"] == 4
    assert payload["fetched_count"] == 3

    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        assert db.get_sync_state(conn).local_active_total == 4
        assert (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
                ).fetchone()[0]
            )
            == 4
        )
    finally:
        conn.close()

    _configure_routes(audit_server, fixture_json, pages=[page])
    exit_code, payload, _ = _run_sync(capsys, "--force")
    assert exit_code == 0
    assert payload["counts"]["local_active_total"] == 3
    assert payload["counts"]["newly_tombstoned"] == 1


def test_sync_tombstone_and_pmcid_null(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    page1 = fixture_json("findings_list_page1.json")
    kept = [item for item in page1["items"] if item["id"] != 9115]
    page = {
        "items": kept,
        "total": 3,
        "page": 1,
        "page_size": 100,
        "total_pages": 1,
    }
    _configure_routes(audit_server, fixture_json, pages=[page])
    exit_code, payload, _ = _run_sync(capsys, "--force")
    assert exit_code == 0
    assert payload["counts"]["local_active_total"] == 3
    assert payload["counts"]["newly_tombstoned"] == 1

    conn = sqlite3.connect(str(synced_index))
    try:
        row = conn.execute("SELECT tombstoned_at FROM findings WHERE id = 9115").fetchone()
        assert row is not None
        assert row[0] is not None
        active_ids = {
            int(r[0])
            for r in conn.execute("SELECT id FROM findings WHERE tombstoned_at IS NULL").fetchall()
        }
        assert active_ids == {9113, 9114, 9116}
        fts_ids = {
            int(r[0])
            for r in conn.execute("SELECT CAST(finding_id AS INTEGER) FROM findings_fts").fetchall()
        }
        assert fts_ids == {9113, 9114, 9116}
        state = db.get_sync_state(conn)
        assert state.local_active_total == 3
        assert state.local_tombstoned_total == 1
    finally:
        conn.close()


def _page(
    items: list[dict[str, Any]],
    *,
    total: int,
    total_pages: int = 1,
    page: int = 1,
) -> dict[str, Any]:
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": 100,
        "total_pages": total_pages,
    }


def _unique_items(
    fixture_json: Callable[[str], Any],
    count: int,
) -> list[dict[str, Any]]:
    templates = (
        fixture_json("findings_list_page1.json")["items"]
        + fixture_json("findings_list_page2.json")["items"]
    )
    items: list[dict[str, Any]] = []
    for index in range(count):
        item = dict(templates[index % len(templates)])
        item["id"] = 20000 + index
        item["paper_id"] = f"PMID{80000000 + index}"
        item["paper_doi"] = f"10.5555/sync-test.{index}"
        items.append(item)
    return items


def _sync_direct(
    db_path: Path,
    *,
    force: bool = False,
    progress: Callable[[str], None] | None = None,
    client: RpcClient | None = None,
) -> dict[str, Any]:
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        active_client = client if client is not None else RpcClient(conn)
        return sync_index(conn, client=active_client, force=force, progress=progress)
    finally:
        conn.close()


def _active_finding_count(db_path: Path) -> int:
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        return int(
            conn.execute("SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL").fetchone()[0]
        )
    finally:
        conn.close()


@pytest.mark.parametrize(("total", "unique_count", "raw_count"), [(1000, 3, 3), (150, 100, 150)])
def test_sync_upstream_total_mismatch_aborts_and_force(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    total: int,
    unique_count: int,
    raw_count: int,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    base_items = _unique_items(fixture_json, unique_count)
    raw_items = list(base_items)
    for index in range(raw_count - unique_count):
        raw_items.append(dict(base_items[index % unique_count]))
    total_pages = max(1, (total + 99) // 100)
    pages: list[dict[str, Any]] = []
    for page_number in range(1, total_pages + 1):
        chunk = raw_items[(page_number - 1) * 100 : page_number * 100]
        if page_number == 2 and raw_count <= 100:
            chunk = []
        pages.append(
            _page(
                chunk,
                total=total,
                total_pages=total_pages,
                page=page_number,
            )
        )
    _configure_routes(audit_server, fixture_json, pages=pages)

    with pytest.raises(SyncIncompleteError) as exc_info:
        _sync_direct(synced_index)
    exc = exc_info.value
    assert exc.expected_count == total
    assert exc.fetched_count == unique_count
    assert str(exc)

    assert _active_finding_count(synced_index) == 4
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        assert db.get_sync_state(conn).local_active_total == 4
    finally:
        conn.close()

    _configure_routes(audit_server, fixture_json, pages=pages)
    result = _sync_direct(synced_index, force=True)
    assert result["ok"] is True
    assert result["counts"]["local_active_total"] == unique_count
    assert _active_finding_count(synced_index) == unique_count

    # CLI entry point must also refuse without --force and leave the old index intact.
    _configure_routes(audit_server, fixture_json, pages=pages)
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["error"] == "sync_incomplete"
    assert _active_finding_count(synced_index) == unique_count


def test_sync_initial_empty_list_aborts_and_force(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    _configure_routes(audit_server, fixture_json, pages=[_page([], total=0)])

    with pytest.raises(SyncIncompleteError) as exc_info:
        _sync_direct(db_env)
    assert exc_info.value.fetched_count == 0
    assert str(exc_info.value)

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        state = db.get_sync_state(conn)
        assert state.last_sync_finished_at is None
        assert state.local_active_total == 0
    finally:
        conn.close()

    _configure_routes(audit_server, fixture_json, pages=[_page([], total=0)])
    result = _sync_direct(db_env, force=True)
    assert result["ok"] is True
    assert result["counts"]["local_active_total"] == 0


def test_sync_total_pages_increases_and_empty_page_stops(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    items = _unique_items(fixture_json, 5)
    pages = [
        _page(items[0:2], total=150, total_pages=2, page=1),
        _page(items[2:4], total=250, total_pages=3, page=2),
        _page(items[4:5], total=250, total_pages=3, page=3),
    ]
    _configure_routes(audit_server, fixture_json, pages=pages)
    messages: list[str] = []
    result = _sync_direct(db_env, force=True, progress=messages.append)
    assert result["counts"]["local_active_total"] == 5
    assert "Syncing page 3/3..." in messages
    list_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.list")
    ]
    assert len(list_requests) == 3

    # An empty intermediate page must stop pagination instead of looping to total_pages.
    _configure_routes(
        audit_server,
        fixture_json,
        pages=[
            _page(items[0:2], total=250, total_pages=3, page=1),
            _page([], total=250, total_pages=3, page=2),
        ],
    )
    messages = []
    result = _sync_direct(db_env, force=True, progress=messages.append)
    assert result["counts"]["local_active_total"] == 2
    assert result["counts"]["newly_tombstoned"] == 3
    assert not any(msg.startswith("Syncing page 3/") for msg in messages)
    list_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.list")
    ]
    assert len(list_requests) == 2


@pytest.mark.parametrize(("previous_n", "next_n"), [(7, 5)])
def test_sync_twenty_percent_drop_boundaries_abort_and_force(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    previous_n: int,
    next_n: int,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    items = _unique_items(fixture_json, previous_n)
    _configure_routes(audit_server, fixture_json, pages=[_page(items, total=previous_n)])
    seed_result = _sync_direct(db_env)
    assert seed_result["counts"]["local_active_total"] == previous_n

    drop_page = _page(items[:next_n], total=next_n)
    _configure_routes(audit_server, fixture_json, pages=[drop_page])
    with pytest.raises(SyncCountDropError) as exc_info:
        _sync_direct(db_env)
    assert exc_info.value.previous_count == previous_n
    assert exc_info.value.fetched_count == next_n
    assert _active_finding_count(db_env) == previous_n

    _configure_routes(audit_server, fixture_json, pages=[drop_page])
    forced = _sync_direct(db_env, force=True)
    assert forced["counts"]["local_active_total"] == next_n
    assert forced["counts"]["updated"] == next_n
    assert forced["counts"]["newly_tombstoned"] == previous_n - next_n


@pytest.mark.parametrize(("previous_n", "next_n"), [(10, 8), (5, 4)])
def test_sync_exact_twenty_percent_drop_is_allowed(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    previous_n: int,
    next_n: int,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    items = _unique_items(fixture_json, previous_n)
    _configure_routes(audit_server, fixture_json, pages=[_page(items, total=previous_n)])
    seed_result = _sync_direct(db_env)
    assert seed_result["counts"]["local_active_total"] == previous_n

    drop_page = _page(items[:next_n], total=next_n)
    _configure_routes(audit_server, fixture_json, pages=[drop_page])
    result = _sync_direct(db_env)
    assert result["counts"]["local_active_total"] == next_n
    assert result["counts"]["newly_tombstoned"] == previous_n - next_n
    assert _active_finding_count(db_env) == next_n


def test_sync_removes_orphan_papers_and_counts_tombstone_revival_as_updated(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        old_row = conn.execute("SELECT paper_key FROM findings WHERE id = 9113").fetchone()
        assert old_row is not None
        old_paper_key = str(old_row[0])
        conn.execute(
            "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
            "VALUES ('doi:10.0000/orphan', 'Orphan', '2026-01-01T00:00:00Z', "
            "'2026-01-01T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    # First tombstone one finding while moving another finding to a PMCID paper_key.
    page1 = fixture_json("findings_list_page1.json")
    kept = [dict(item) for item in page1["items"] if item["id"] != 9115]
    kept[0]["paper_id"] = "PMC123456789"
    _configure_routes(
        audit_server, fixture_json, pages=[_page(kept, total=len(kept), total_pages=1)]
    )
    messages: list[str] = []
    result = _sync_direct(synced_index, force=True, progress=messages.append)
    assert result["counts"]["updated"] == 3
    assert result["counts"]["added"] == 0
    assert result["counts"]["newly_tombstoned"] == 1
    assert messages and all("/" in msg for msg in messages)

    # Revive the tombstoned finding: still an existing row, so counted as updated.
    full_items = [dict(item) for item in page1["items"]]
    full_items[0]["paper_id"] = "PMC123456789"
    _configure_routes(audit_server, fixture_json, pages=[_page(full_items, total=4, total_pages=1)])
    revived = _sync_direct(synced_index)
    assert revived["counts"]["updated"] == 4
    assert revived["counts"]["added"] == 0
    assert revived["counts"]["newly_tombstoned"] == 0

    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        keys = {str(row[0]) for row in conn.execute("SELECT paper_key FROM papers").fetchall()}
        assert "PMC123456789" in keys
        assert old_paper_key not in keys
        assert "doi:10.0000/orphan" not in keys
        assert len(keys) == 4
        orphan_findings = int(
            conn.execute(
                "SELECT COUNT(*) FROM findings f LEFT JOIN papers p "
                "ON f.paper_key = p.paper_key WHERE p.paper_key IS NULL"
            ).fetchone()[0]
        )
        assert orphan_findings == 0
    finally:
        conn.close()


def test_sync_deletes_details_for_tombstoned_findings(
    synced_index: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO finding_details "
            "(finding_id, evidence_json, verification_script, verification_output, "
            "verification_sha256, reviews_json, raw_json, fetched_at) "
            "VALUES (9115, '{}', 'script', 'out', 'sha', '[]', '{}', ?)",
            (config.utc_now_iso(),),
        )
    finally:
        conn.close()

    page1 = fixture_json("findings_list_page1.json")
    kept = [item for item in page1["items"] if item["id"] != 9115]
    _configure_routes(audit_server, fixture_json, pages=[_page(kept, total=3)])
    result = _sync_direct(synced_index, force=True)
    assert result["counts"]["newly_tombstoned"] == 1

    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        row = conn.execute(
            "SELECT finding_id FROM finding_details WHERE finding_id = 9115"
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_sync_total_pages_safety_limit(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    item = fixture_json("findings_list_page1.json")["items"][0]
    oversized_pages = config.MAX_SYNC_PAGES + 1
    page = _page(
        [item],
        total=oversized_pages * 100,
        total_pages=oversized_pages,
    )
    _configure_routes(audit_server, fixture_json, pages=[page])
    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["error"] == "schema_changed"
    list_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.list")
    ]
    assert len(list_requests) == 1
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        assert db.get_sync_state(conn).coverage == "not_synced"
    finally:
        conn.close()


def test_sync_same_paper_key_preserves_non_null_fields_and_flags(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    base = fixture_json("findings_list_page1.json")["items"][1]
    rich = dict(base)
    rich.update(
        {
            "id": 9501,
            "paper_id": "PMC7654321",
            "paper_doi": "10.1038/s41586-020-00001",
            "paper_title": "Shared Paper Title",
            "journal_canonical": "Journal of Testing",
            "field_canonical": "biology",
            "year": 2021,
            "citations": 42,
            "pubpeer_url": "https://pubpeer.com/publications/SHARED",
            "is_retracted": True,
        }
    )
    sparse = dict(rich)
    sparse.update(
        {
            "id": 9502,
            "title": "Second finding on the same paper",
            "paper_title": "",
            "journal_canonical": "",
            "journal": "",
            "field_canonical": "",
            "field": "",
            "paper_doi": None,
            "year": None,
            "citations": None,
            "pubpeer_url": None,
            "is_retracted": False,
        }
    )
    _configure_routes(audit_server, fixture_json, pages=[_page([rich, sparse], total=2)])

    result = _sync_direct(db_env)
    assert result["ok"] is True
    assert result["counts"]["local_active_total"] == 2

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        paper_count = int(conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0])
        assert paper_count == 1
        row = conn.execute(
            "SELECT paper_key, pmcid, doi_normalized, title, journal, field, year, "
            "citations, is_retracted, pubpeer_url FROM papers WHERE paper_key = ?",
            ("PMC7654321",),
        ).fetchone()
        assert row is not None
        assert tuple(row) == (
            "PMC7654321",
            "PMC7654321",
            "10.1038/s41586-020-00001",
            "Shared Paper Title",
            "Journal of Testing",
            "biology",
            2021,
            42,
            1,
            "https://pubpeer.com/publications/SHARED",
        )
    finally:
        conn.close()


class _StaticListClient(RpcClient):
    """Offline RpcClient stub returning fixed records with an optional fetch hook."""

    def __init__(
        self,
        records: list[FindingRecord],
        *,
        on_list: Callable[[], None] | None = None,
    ) -> None:
        self._records = records
        self._on_list = on_list

    def get_stats_overview(self) -> StatsOverview:
        count = len(self._records)
        return StatsOverview(total_papers=count, confirmed_findings=count)

    def list_findings(self, page: int, page_size: int = 100) -> FindingsPage:
        if self._on_list is not None:
            self._on_list()
        return FindingsPage(
            items=self._records,
            total=len(self._records),
            page=page,
            page_size=page_size,
            total_pages=1,
        )


def test_sync_rejects_stale_sync_when_newer_sync_applies_first(
    db_env: Path,
    fixture_json: Callable[[str], Any],
) -> None:
    a_records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]
    b_raw = _unique_items(fixture_json, 5)
    b_records = [parse_finding_item(b_raw[i]) for i in (0, 1, 2, 4)]

    conn = db.open_db(db_env)
    assert conn is not None
    conn.close()

    a_fetch_started = threading.Event()
    release_a = threading.Event()

    def hold_a_fetch() -> None:
        a_fetch_started.set()
        if not release_a.wait(timeout=15):
            raise TimeoutError("Timed out waiting to release slow sync A")

    stale_errors: list[SyncStaleError] = []
    unexpected_errors: list[Exception] = []

    def run_slow_sync_a() -> None:
        conn_a = db.open_db(db_env)
        if conn_a is None:
            unexpected_errors.append(AssertionError("Could not open DB for sync A"))
            return
        try:
            sync_index(
                conn_a,
                client=_StaticListClient(a_records, on_list=hold_a_fetch),
                progress=lambda _: None,
            )
        except SyncStaleError as exc:
            stale_errors.append(exc)
        except Exception as exc:
            unexpected_errors.append(exc)
        finally:
            conn_a.close()

    thread_a = threading.Thread(target=run_slow_sync_a)
    thread_a.start()
    result_b: dict[str, Any] = {}
    try:
        assert a_fetch_started.wait(timeout=10)
        # Sync B starts after A and completes while A is still fetching.
        result_b = _sync_direct(db_env, client=_StaticListClient(b_records))
        assert result_b["ok"] is True
    finally:
        release_a.set()
        thread_a.join(timeout=15)

    assert not thread_a.is_alive()
    assert unexpected_errors == []
    assert len(stale_errors) == 1
    assert str(stale_errors[0])

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        active_ids = {
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM findings WHERE tombstoned_at IS NULL"
            ).fetchall()
        }
        expected_ids = {record.id for record in b_records}
        assert active_ids == expected_ids
        assert int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]) == len(b_records)
        assert int(conn.execute("SELECT COUNT(*) FROM findings_fts").fetchone()[0]) == len(
            b_records
        )
        state = db.get_sync_state(conn)
        assert state.snapshot_as_of == result_b["snapshot_as_of"]
        assert state.last_sync_started_at == result_b["snapshot_as_of"]
        assert state.last_sync_finished_at == result_b["finished_at"]
        assert state.local_active_total == len(b_records)
        assert state.local_tombstoned_total == 0
    finally:
        conn.close()


def test_sync_stale_check_compares_parsed_utc_instants(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = _unique_items(fixture_json, 3)
    records = [parse_finding_item(item) for item in items]
    first = _sync_direct(db_env, client=_StaticListClient(records))
    assert first["ok"] is True

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        # 2026-12-28T18:33:00-05:00 is 23:33Z (180s ahead, within future skew),
        # which is NEWER than 23:30Z even though naive string comparison
        # ("18:33" < "23:30") would treat it as older.
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = ? WHERE singleton = 1",
            ("2026-12-28T18:33:00-05:00",),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(config, "utc_now_iso", lambda: "2026-12-28T23:30:00Z")
    with pytest.raises(SyncStaleError) as exc_info:
        _sync_direct(db_env, force=False, client=_StaticListClient(records))
    assert str(exc_info.value)

    # force=True bypasses this stale rejection and overwrites with the sync start.
    forced = _sync_direct(db_env, force=True, client=_StaticListClient(records))
    assert forced["ok"] is True
    assert forced["snapshot_as_of"] == "2026-12-28T23:30:00Z"

    # Note: forced sync above overwrote last_sync_started_at, so re-verify the
    # rejected state on a fresh row below.
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = ? WHERE singleton = 1",
            ("2026-12-28T18:33:00-05:00",),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(SyncStaleError):
        _sync_direct(db_env, force=False, client=_StaticListClient(records))

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        state = db.get_sync_state(conn)
        assert state.last_sync_started_at == "2026-12-28T18:33:00-05:00"
        assert state.local_active_total == 3
        active_ids = {
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM findings WHERE tombstoned_at IS NULL"
            ).fetchall()
        }
        assert active_ids == {record.id for record in records}
    finally:
        conn.close()

    # Reverse direction: 2026-12-29T01:00:00+02:00 is 23:00Z, older than 23:30Z,
    # even though its date string ("2026-12-29") sorts after "2026-12-28".
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = ? WHERE singleton = 1",
            ("2026-12-29T01:00:00+02:00",),
        )
        conn.commit()
    finally:
        conn.close()

    applied = _sync_direct(db_env, force=False, client=_StaticListClient(records))
    assert applied["ok"] is True
    assert applied["snapshot_as_of"] == "2026-12-28T23:30:00Z"

    # Identical instants are not "existing newer" and must also be accepted.
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = ? WHERE singleton = 1",
            ("2026-12-29T08:30:00+09:00",),
        )
        conn.commit()
    finally:
        conn.close()
    same_instant = _sync_direct(db_env, force=False, client=_StaticListClient(records))
    assert same_instant["ok"] is True


def test_sync_recovers_missing_sync_state_row(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_base_url(monkeypatch, audit_server)
    items = _unique_items(fixture_json, 3)
    _configure_routes(audit_server, fixture_json, pages=[_page(items, total=3)])

    # Keep this connection open: reopening via db.open_db would re-run schema DDL
    # (INSERT OR IGNORE INTO sync_state) and mask the missing singleton row.
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn)
        conn.execute("DELETE FROM sync_state WHERE singleton = 1")
        assert conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0] == 0

        result = sync_index(conn, client=client, progress=lambda _: None)
        assert result["ok"] is True

        assert (
            conn.execute("SELECT COUNT(*) FROM sync_state WHERE singleton = 1").fetchone()[0] == 1
        )
        state = db.get_sync_state(conn)
        assert state.coverage == "public_list_snapshot_as_of"
        assert state.snapshot_as_of == result["snapshot_as_of"]
        assert state.last_sync_started_at == result["snapshot_as_of"]
        assert state.last_sync_finished_at == result["finished_at"]
        assert state.local_active_total == 3
        assert db.is_index_ready(state) is True
    finally:
        conn.close()

    raw_conn = sqlite3.connect(str(db_env))
    try:
        row = raw_conn.execute(
            "SELECT coverage, local_active_total FROM sync_state WHERE singleton = 1"
        ).fetchone()
        assert row == ("public_list_snapshot_as_of", 3)
    finally:
        raw_conn.close()


def test_sync_clears_paper_metadata_removed_upstream(
    db_env: Path,
    fixture_json: Callable[[str], Any],
) -> None:
    base = fixture_json("findings_list_page1.json")["items"][0]
    rich = dict(
        base,
        id=9601,
        paper_id="PMC7654321",
        paper_doi="10.1038/s41586-020-00001",
        paper_title="Original Paper Title",
        journal_canonical="Original Journal",
        field_canonical="biology",
        year=1999,
        citations=100,
        pubpeer_url="https://pubpeer.com/publications/OLD",
        has_correction=True,
        has_expression_of_concern=True,
        is_retracted=True,
    )
    _sync_direct(db_env, client=_StaticListClient([parse_finding_item(rich)]))

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        seeded = conn.execute(
            "SELECT doi_normalized, year, citations, pubpeer_url, has_correction, "
            "has_expression_of_concern, is_retracted FROM papers WHERE paper_key = ?",
            ("PMC7654321",),
        ).fetchone()
        assert seeded == (
            "10.1038/s41586-020-00001",
            1999,
            100,
            "https://pubpeer.com/publications/OLD",
            1,
            1,
            1,
        )
    finally:
        conn.close()

    cleared = dict(
        rich,
        paper_doi=None,
        year=None,
        citations=None,
        pubpeer_url=None,
        has_correction=False,
        has_expression_of_concern=False,
        is_retracted=False,
        paper_title="Updated Paper Title",
        journal_canonical="",
        journal="",
        field_canonical="",
        field="",
    )
    second = dict(cleared, id=9602, title="Second finding on cleared paper")
    _sync_direct(
        db_env,
        client=_StaticListClient([parse_finding_item(cleared), parse_finding_item(second)]),
    )

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        row = conn.execute(
            "SELECT pmcid, doi_normalized, title, journal, field, year, citations, "
            "has_correction, has_expression_of_concern, is_retracted, pubpeer_url "
            "FROM papers WHERE paper_key = ?",
            ("PMC7654321",),
        ).fetchone()
        assert row is not None
        assert tuple(row) == (
            "PMC7654321",
            None,
            "Updated Paper Title",
            "",
            "",
            None,
            None,
            0,
            0,
            0,
            None,
        )
        finding_dois = {
            row[0] for row in conn.execute("SELECT doi_normalized FROM findings").fetchall()
        }
        assert finding_dois == {None}
    finally:
        conn.close()

    # Zero is a non-null numeric value and must not be dropped by truthiness checks.
    zero_citations = dict(cleared, citations=0)
    _sync_direct(db_env, force=True, client=_StaticListClient([parse_finding_item(zero_citations)]))
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        assert conn.execute(
            "SELECT citations FROM papers WHERE paper_key = ?", ("PMC7654321",)
        ).fetchone() == (0,)
    finally:
        conn.close()


def test_sync_rejects_corrupted_last_sync_timestamp_as_invalid_index(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_base_url(monkeypatch, audit_server)
    _configure_routes(audit_server, fixture_json)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = 'not-a-timestamp' WHERE singleton = 1"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(db.IndexSchemaError):
        _sync_direct(db_env)

    exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["error"] == "invalid_index"


def _sync_state_row(conn: sqlite3.Connection) -> tuple[Any, ...] | None:
    row = conn.execute(
        "SELECT last_sync_started_at, last_sync_finished_at, local_active_total, "
        "local_tombstoned_total FROM sync_state WHERE singleton = 1"
    ).fetchone()
    return tuple(row) if row is not None else None


def test_sync_recovers_far_future_last_sync_started_at_without_force(
    db_env: Path,
    fixture_json: Callable[[str], Any],
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 6)]
    seeded = _sync_direct(db_env, client=_StaticListClient(records))
    assert seeded["ok"] is True

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = '2999-01-01T00:00:00Z' "
            "WHERE singleton = 1"
        )
        conn.commit()
    finally:
        conn.close()

    result = _sync_direct(db_env, client=_StaticListClient(records[:5]), force=False)
    assert result["ok"] is True
    assert result["snapshot_as_of"] != "2999-01-01T00:00:00Z"

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        state = db.get_sync_state(conn)
        assert state.last_sync_started_at == result["snapshot_as_of"]
        assert state.snapshot_as_of == result["snapshot_as_of"]
        assert state.local_active_total == 5
    finally:
        conn.close()


def test_sync_force_bypasses_stale_but_preserves_corrupted_timestamp_error(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 6)]
    _sync_direct(db_env, client=_StaticListClient(records))

    monkeypatch.setattr(config, "utc_now_iso", lambda: "2026-12-28T23:30:00Z")
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = '2026-12-28T23:33:00Z' "
            "WHERE singleton = 1"
        )
        conn.commit()
    finally:
        conn.close()

    # Within-skew newer existing start time is stale without force.
    with pytest.raises(SyncStaleError):
        _sync_direct(db_env, force=False, client=_StaticListClient(records[:5]))
    assert _active_finding_count(db_env) == 6

    # force=True bypasses the stale check and overwrites with the current sync start.
    forced = _sync_direct(db_env, force=True, client=_StaticListClient(records[:5]))
    assert forced["ok"] is True
    assert forced["snapshot_as_of"] == "2026-12-28T23:30:00Z"
    assert _active_finding_count(db_env) == 5

    # Corrupted timestamps remain IndexSchemaError even with force=True.
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = 'broken-timestamp' WHERE singleton = 1"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(db.IndexSchemaError):
        _sync_direct(db_env, force=True, client=_StaticListClient(records[:5]))


def test_sync_keyboard_interrupt_rolls_back_transaction(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import audit_science.sync as sync_module

    initial_records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]
    _sync_direct(db_env, client=_StaticListClient(initial_records))

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        before_findings = conn.execute(
            "SELECT id, paper_key, title, tombstoned_at FROM findings ORDER BY id"
        ).fetchall()
        before_papers = conn.execute(
            "SELECT paper_key, title, citations FROM papers ORDER BY paper_key"
        ).fetchall()
        before_state = _sync_state_row(conn)
        conn.commit()

        original_upsert = sync_module._upsert_records

        def interrupting_upsert(
            c: sqlite3.Connection,
            records: list[FindingRecord],
            fetched_at: str,
        ) -> None:
            # Write part of the new snapshot inside the open transaction first.
            original_upsert(c, records[:2], fetched_at)
            assert c.in_transaction
            raise KeyboardInterrupt

        monkeypatch.setattr(sync_module, "_upsert_records", interrupting_upsert)
        raw_items = [
            dict(item, paper_title="Changed during interrupted sync")
            for item in _unique_items(fixture_json, 4)
        ]
        new_records = [parse_finding_item(item) for item in raw_items]
        with pytest.raises(KeyboardInterrupt):
            sync_index(
                conn,
                client=_StaticListClient(new_records),
                progress=lambda _: None,
            )
        assert conn.in_transaction is False

        after_findings = conn.execute(
            "SELECT id, paper_key, title, tombstoned_at FROM findings ORDER BY id"
        ).fetchall()
        after_papers = conn.execute(
            "SELECT paper_key, title, citations FROM papers ORDER BY paper_key"
        ).fetchall()
        assert [tuple(r) for r in after_findings] == [tuple(r) for r in before_findings]
        assert [tuple(r) for r in after_papers] == [tuple(r) for r in before_papers]
        assert _sync_state_row(conn) == before_state
    finally:
        conn.close()


def test_sync_trigger_integrity_error_maps_to_index_schema_error(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", "http://127.0.0.1:9")
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 3)]
    _sync_direct(db_env, client=_StaticListClient(records))

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "CREATE TRIGGER extra_abort_trigger AFTER INSERT ON findings "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        conn.commit()
        before_state = _sync_state_row(conn)

        new_records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]
        with pytest.raises(db.IndexSchemaError) as exc_info:
            sync_index(conn, client=_StaticListClient(new_records), progress=lambda _: None)
        assert isinstance(exc_info.value.__cause__, sqlite3.IntegrityError)
        assert conn.in_transaction is False
        assert _sync_state_row(conn) == before_state
        assert int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]) == 3
    finally:
        conn.close()

    # CLI must classify it as invalid_index, not unexpected_error. Inject the trigger
    # on the CLI's connection right before fetching items (after open_db schema checks).
    holder: dict[str, sqlite3.Connection] = {}
    original_open_db = db.open_db

    def capture_open_db(*args: Any, **kwargs: Any) -> sqlite3.Connection | None:
        opened = original_open_db(*args, **kwargs)
        if opened is not None and "conn" not in holder:
            holder["conn"] = opened
        return opened

    def on_list() -> None:
        holder["conn"].execute(
            "CREATE TRIGGER cli_extra_abort_trigger AFTER INSERT ON findings "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        holder["conn"].commit()

    cli_records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]

    def fake_client(*args: Any, **kwargs: Any) -> _StaticListClient:
        return _StaticListClient(cli_records, on_list=on_list)

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(db, "open_db", capture_open_db)
        patcher.setattr(cli, "RpcClient", fake_client)
        exit_code, payload, _ = _run_sync(capsys)
    assert exit_code == 1
    assert payload["error"] == "invalid_index"


def test_sync_trigger_operational_error_maps_to_index_access_error(
    db_env: Path,
    fixture_json: Callable[[str], Any],
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 3)]
    _sync_direct(db_env, client=_StaticListClient(records))

    # Open once and create the broken trigger on this connection so a later
    # db.open_db(create=True) schema rebuild does not replace the database first.
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute("CREATE TABLE extra_side_table (x TEXT)")
        conn.execute(
            "CREATE TRIGGER extra_missing_table_trigger AFTER INSERT ON findings "
            "BEGIN INSERT INTO extra_side_table VALUES (new.id); END"
        )
        conn.commit()
        conn.execute("DROP TABLE extra_side_table")
        conn.commit()
        before_state = _sync_state_row(conn)
        new_records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]
        with pytest.raises(db.IndexAccessError) as exc_info:
            sync_index(conn, client=_StaticListClient(new_records), progress=lambda _: None)
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
        assert conn.in_transaction is False
        assert _sync_state_row(conn) == before_state
        assert int(conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]) == 3
    finally:
        conn.close()


def _read_paper_metadata(db_path: Path, paper_key: str) -> tuple[Any, ...] | None:
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        row = conn.execute(
            "SELECT doi_normalized, title, journal, field, year, citations, "
            "pubpeer_url, has_correction, has_expression_of_concern, is_retracted "
            "FROM papers WHERE paper_key = ?",
            (paper_key,),
        ).fetchone()
        return tuple(row) if row is not None else None
    finally:
        conn.close()


def test_sync_paper_aggregation_is_deterministic_across_finding_order(
    db_env: Path,
    fixture_json: Callable[[str], Any],
) -> None:
    base = fixture_json("findings_list_page1.json")["items"][1]
    lower_id = dict(
        base,
        id=9701,
        paper_id="PMC9999999",
        paper_doi="10.1038/first-doi",
        paper_title="",
        journal_canonical="Journal A",
        field_canonical="",
        field="",
        year=None,
        citations=0,
        pubpeer_url=None,
        has_correction=False,
        has_expression_of_concern=True,
        is_retracted=False,
    )
    higher_id = dict(
        base,
        id=9702,
        paper_id="PMC9999999",
        paper_doi="10.1038/second-doi",
        paper_title="Second Paper Title",
        journal_canonical="Journal B",
        field_canonical="genetics",
        year=2020,
        citations=88,
        pubpeer_url="https://pubpeer.com/publications/ORDER",
        has_correction=True,
        has_expression_of_concern=False,
        is_retracted=True,
    )
    rec_low = parse_finding_item(lower_id)
    rec_high = parse_finding_item(higher_id)
    assert rec_low.paper_key == rec_high.paper_key == "PMC9999999"

    # Put higher id first on input so input-order-first would pick its values.
    first_run = _sync_direct(
        db_env,
        client=_StaticListClient([rec_high, rec_low]),
        force=True,
    )
    assert first_run["ok"] is True
    meta_first = _read_paper_metadata(db_env, "PMC9999999")
    assert meta_first == (
        "10.1038/first-doi",
        "Second Paper Title",
        "Journal A",
        "genetics",
        2020,
        0,
        "https://pubpeer.com/publications/ORDER",
        1,
        1,
        1,
    )

    second_run = _sync_direct(
        db_env,
        client=_StaticListClient([rec_low, rec_high]),
        force=True,
    )
    assert second_run["ok"] is True
    assert _read_paper_metadata(db_env, "PMC9999999") == meta_first


class _BrokenStderr:
    encoding = "cp932"

    def write(self, text: str) -> int:
        raise BrokenPipeError("closed stderr pipe")

    def flush(self) -> None:
        raise BrokenPipeError("closed stderr pipe")


def test_sync_default_progress_survives_broken_stderr(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 2)]
    calls: list[str] = []
    original_safe_write = output.safe_stderr_write

    def tracking_safe_write(text: str) -> None:
        calls.append(text)
        original_safe_write(text)

    monkeypatch.setattr(output, "safe_stderr_write", tracking_safe_write)

    # Broken pipe stderr must not abort sync when progress is omitted (default).
    monkeypatch.setattr(sys, "stderr", _BrokenStderr())
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        result = sync_index(conn, client=_StaticListClient(records))
    finally:
        conn.close()
    assert result["ok"] is True
    assert calls and "Syncing page 1/1..." in "".join(calls)

    # Missing stderr stream entirely (e.g. Windows pythonw) must also survive.
    monkeypatch.setattr(sys, "stderr", None)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        result_none = sync_index(conn, client=_StaticListClient(records))
    finally:
        conn.close()
    assert result_none["ok"] is True


@pytest.mark.parametrize(
    ("offset_seconds", "should_apply"),
    [
        (config.SYNC_START_FUTURE_SKEW_SEC, False),
        (config.SYNC_START_FUTURE_SKEW_SEC + 1.0, True),
        (-10.0, True),
    ],
)
def test_sync_future_skew_boundary(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
    offset_seconds: float,
    should_apply: bool,
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 4)]
    _sync_direct(db_env, client=_StaticListClient(records))

    monkeypatch.setattr(config, "utc_now_iso", lambda: "2026-12-28T23:30:00.000000Z")
    existing_iso = config.iso_from_datetime(
        config.parse_utc_iso("2026-12-28T23:30:00.000000Z") + timedelta(seconds=offset_seconds)
    )
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET last_sync_started_at = ? WHERE singleton = 1",
            (existing_iso,),
        )
        conn.commit()
    finally:
        conn.close()

    if should_apply:
        result = _sync_direct(db_env, client=_StaticListClient(records), force=False)
        assert result["ok"] is True
    else:
        with pytest.raises(SyncStaleError):
            _sync_direct(db_env, client=_StaticListClient(records), force=False)


def test_sync_default_progress_survives_unicode_error_and_stderr_none(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [parse_finding_item(item) for item in _unique_items(fixture_json, 2)]

    class _UnicodeFailStream:
        encoding = "cp932"

        def write(self, text: str) -> int:
            raise UnicodeEncodeError("cp932", text, 0, 1, "cannot encode")

        def flush(self) -> None:
            return None

    monkeypatch.setattr(sys, "stderr", _UnicodeFailStream())
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        result = sync_index(conn, client=_StaticListClient(records))
        assert result["ok"] is True
    finally:
        conn.close()

    monkeypatch.setattr(sys, "stderr", None)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        result_none = sync_index(conn, client=_StaticListClient(records))
        assert result_none["ok"] is True
    finally:
        conn.close()
