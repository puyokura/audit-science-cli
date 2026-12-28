from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, db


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


def test_sync_exact_twenty_percent_drop_is_allowed(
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
    exit_code, payload, _ = _run_sync(capsys)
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
