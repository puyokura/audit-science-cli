from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from audit_science import __version__, cli, config, db


def _assert_single_json_line(text: str) -> dict[str, Any]:
    assert text.endswith("\n")
    assert text.count("\n") == 1
    payload: dict[str, Any] = json.loads(text)
    assert isinstance(payload, dict)
    return payload


def test_stream_separation_and_exit_codes(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))

    assert cli.main(["status"]) == 0
    captured = capsys.readouterr()
    status_payload = _assert_single_json_line(captured.out)
    assert status_payload["coverage"] == "not_synced"
    assert status_payload["freshness"] is None
    assert status_payload["stale_index"] is False
    assert captured.err == ""
    assert audit_server.requests == []
    assert not db_env.exists()

    assert cli.main(["check", "--doi", "10.1038/s41586-020-00001"]) == 2
    captured = capsys.readouterr()
    check_payload = _assert_single_json_line(captured.out)
    assert check_payload["error"] == "index_not_ready"
    assert check_payload["hint"] == "Run 'audit-science sync-index' to build the local index."
    assert captured.err == ""
    assert audit_server.requests == []

    assert cli.main(["search", "cancer"]) == 2
    captured = capsys.readouterr()
    search_payload = _assert_single_json_line(captured.out)
    assert search_payload["error"] == "index_not_ready"
    assert captured.err == ""
    assert audit_server.requests == []

    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page2.json"))
    assert cli.main(["sync-index"]) == 0
    captured = capsys.readouterr()
    sync_payload = _assert_single_json_line(captured.out)
    assert sync_payload["ok"] is True
    assert sync_payload["coverage"] == "public_list_snapshot_as_of"
    assert "Syncing page 1/2..." in captured.err
    assert "Syncing page 2/2..." in captured.err
    assert "Syncing" not in captured.out
    assert len(audit_server.requests) == 3

    assert cli.main(["status"]) == 0
    captured = capsys.readouterr()
    synced_status = _assert_single_json_line(captured.out)
    assert synced_status["coverage"] == "public_list_snapshot_as_of"
    assert synced_status["freshness"] == "fresh"
    assert synced_status["stale_index"] is False
    assert synced_status["local_active_total"] == 4
    assert synced_status["local_tombstoned_total"] == 0
    assert synced_status["upstream_confirmed_total"] == 4633
    assert synced_status["upstream_public_list_total"] == 4
    assert synced_status["scope_note"] == config.SCOPE_NOTE
    assert isinstance(synced_status["index_age_hours"], float)
    assert captured.err == ""
    assert len(audit_server.requests) == 3

    assert cli.main(["search", "COVID-19"]) == 0
    captured = capsys.readouterr()
    search_ok = _assert_single_json_line(captured.out)
    assert search_ok["ok"] is True
    assert [item["id"] for item in search_ok["results"]] == [9116]
    assert captured.err == ""

    audit_server.add_route("/rpc/findings.get", fixture_json("finding_get_9113.json"))
    assert cli.main(["get", "9113"]) == 0
    captured = capsys.readouterr()
    get_ok = _assert_single_json_line(captured.out)
    assert get_ok["ok"] is True
    assert get_ok["source"] == "upstream"
    assert get_ok["untrusted_external_data"] is True
    assert captured.err == ""

    audit_server.clear_routes()
    audit_server.add_route("/rpc/findings.get", {"error": "not found"}, status=404)
    assert cli.main(["get", "999999"]) == 1
    captured = capsys.readouterr()
    get_error = _assert_single_json_line(captured.out)
    assert get_error["ok"] is False
    assert get_error["error"] == "upstream_http_error"
    assert captured.err == ""

    assert cli.main(["check"]) == 2
    captured = capsys.readouterr()
    no_input = _assert_single_json_line(captured.out)
    assert no_input["error"] == "invalid_arguments"
    assert captured.err == ""

    assert cli.main(["unknown-command"]) == 2
    captured = capsys.readouterr()
    unknown = _assert_single_json_line(captured.out)
    assert unknown["error"] == "invalid_arguments"
    assert captured.err == ""

    assert cli.main(["search", "--sort", "bad"]) == 2
    captured = capsys.readouterr()
    bad_sort = _assert_single_json_line(captured.out)
    assert bad_sort["error"] == "invalid_arguments"
    assert captured.err == ""


def test_status_synced_and_tombstoned_counts(
    synced_index: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = len(audit_server.requests)
    assert cli.main(["status"]) == 0
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["coverage"] == "public_list_snapshot_as_of"
    assert payload["freshness"] == "fresh"
    assert payload["local_active_total"] == 4
    assert payload["local_tombstoned_total"] == 0
    assert payload["snapshot_as_of"] == payload["last_sync_started_at"]
    assert payload["last_sync_finished_at"] is not None
    assert captured.err == ""
    assert len(audit_server.requests) == before


def test_status_tombstoned_counts(
    tombstoned_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["status"]) == 0
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["local_active_total"] == 3
    assert payload["local_tombstoned_total"] == 1


def test_check_reads_stdin_with_dash(
    synced_index: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeStdin:
        def __init__(self, data: bytes) -> None:
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(sys, "stdin", FakeStdin(b"Reference: PMC1234567\n"))
    assert cli.main(["check", "--file", "-"]) == 0
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["summary"]["total_checked"] == 1
    assert payload["summary"]["hits_count"] == 1
    hit = payload["hits"][0]
    assert hit["identifier"] == "PMC1234567"
    assert hit["locations"] == [{"file": "<stdin>", "line": 1, "raw": "PMC1234567"}]
    assert captured.err == ""


def test_check_file_without_identifiers_returns_empty_success(
    synced_index: Path,
    tmp_path: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    input_file = tmp_path / "no_ids.txt"
    input_file.write_text(
        "References are still being drafted.\nNo DOI or PMCID here yet.\n",
        encoding="utf-8",
    )
    before = len(audit_server.requests)

    assert cli.main(["check", "--file", str(input_file)]) == 0
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is True
    assert payload["summary"]["total_checked"] == 0
    assert payload["hits"] == []
    assert payload["attention"] == []
    assert captured.err == ""
    assert len(audit_server.requests) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["get", "0"],
        ["get", "-1"],
        ["get", "18446744073709551616"],
        ["get", "9223372036854775808"],
        ["search", "--year", "1799"],
        ["search", "--year", "2201"],
    ],
)
def test_out_of_range_arguments_fail_before_upstream(
    argv: list[str],
    db_env: Path,
    audit_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", audit_server.base_url)
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_arguments"
    assert captured.err == ""
    assert audit_server.requests == []
    assert not db_env.exists()


def test_version_flag_outputs_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload == {"ok": True, "version": __version__}
    assert captured.err == ""


def test_version_with_subcommand_is_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--version", "status"]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_arguments"
    assert captured.err == ""


def test_check_unsynced_does_not_read_input_file(
    db_env: Path,
    tmp_path: Path,
    audit_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", audit_server.base_url)
    missing = tmp_path / "missing.md"
    assert cli.main(["check", "--file", str(missing)]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "index_not_ready"
    assert captured.err == ""
    assert audit_server.requests == []
    assert not db_env.exists()


def test_invalid_or_future_snapshot_returns_invalid_index(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        conn.execute("UPDATE sync_state SET snapshot_as_of = 'not-a-timestamp' WHERE singleton = 1")
    finally:
        conn.close()
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_index"

    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET snapshot_as_of = '2099-01-01T00:00:00.000000Z' "
            "WHERE singleton = 1"
        )
    finally:
        conn.close()
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_index"
    assert cli.main(["check", "--doi", "10.1038/s41586-020-00001"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_index"


def test_keyboard_interrupt_returns_single_json(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _raise_interrupt(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "sync_index", _raise_interrupt)
    assert cli.main(["sync-index"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "interrupted"
    assert isinstance(payload["message"], str) and payload["message"]
    assert payload["hint"]
    assert payload["details"] == {}
    assert captured.err == ""
