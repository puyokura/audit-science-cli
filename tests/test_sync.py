from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db
from audit_science.rpc import RpcClient
from audit_science.sync import SyncCountDropError, SyncIncompleteError, sync_index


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
        pages = [
            fixture_json("findings_list_page1.json"),
            fixture_json("findings_list_page2.json"),
        ]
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
    assert "Syncing page 1/2..." in stderr
    assert "Syncing page 2/2..." in stderr
    assert len(audit_server.requests) == 3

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
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page2.json"))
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
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page2.json"))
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
    page2 = fixture_json("findings_list_page2.json")
    kept = page1["items"] + [item for item in page2["items"] if item["id"] == 9116]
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
    page2 = fixture_json("findings_list_page2.json")
    kept = page1["items"] + [item for item in page2["items"] if item["id"] == 9116]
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
) -> dict[str, Any]:
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        client = RpcClient(conn)
        return sync_index(conn, client=client, force=force, progress=progress)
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
    page = _page(raw_items, total=total)
    _configure_routes(audit_server, fixture_json, pages=[page])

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

    _configure_routes(audit_server, fixture_json, pages=[page])
    result = _sync_direct(synced_index, force=True)
    assert result["ok"] is True
    assert result["counts"]["local_active_total"] == unique_count
    assert _active_finding_count(synced_index) == unique_count

    # CLI entry point must also refuse without --force and leave the old index intact.
    _configure_routes(audit_server, fixture_json, pages=[page])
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
        _page(items[0:2], total=5, total_pages=2, page=1),
        _page(items[2:4], total=5, total_pages=3, page=2),
        _page(items[4:5], total=5, total_pages=3, page=3),
    ]
    _configure_routes(audit_server, fixture_json, pages=pages)
    messages: list[str] = []
    result = _sync_direct(db_env, progress=messages.append)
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
            _page(items[0:2], total=2, total_pages=5, page=1),
            _page([], total=2, total_pages=5, page=2),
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
    page2 = fixture_json("findings_list_page2.json")
    kept = [dict(item) for item in page1["items"] + page2["items"] if item["id"] != 9115]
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
    full_items = [dict(item) for item in page1["items"] + page2["items"]]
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
    page2 = fixture_json("findings_list_page2.json")
    kept = page1["items"] + [item for item in page2["items"] if item["id"] == 9116]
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
    page = _page([item], total=1, total_pages=config.MAX_SYNC_PAGES + 1)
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
