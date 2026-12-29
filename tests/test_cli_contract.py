from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest

from audit_science import __version__, cli, config, db
from audit_science import output as output_mod
from audit_science.sync import SyncStaleError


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
    assert cli.main(["sync-index"]) == 0
    captured = capsys.readouterr()
    sync_payload = _assert_single_json_line(captured.out)
    assert sync_payload["ok"] is True
    assert sync_payload["coverage"] == "public_list_snapshot_as_of"
    assert "Syncing page 1/1..." in captured.err
    assert "Syncing page 2/" not in captured.err
    assert "Syncing" not in captured.out
    assert len(audit_server.requests) == 2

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
    assert len(audit_server.requests) == 2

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


class _BrokenPipeStdout:
    """Stdout stub raising BrokenPipeError on write or on flush."""

    def __init__(self, *, fail_on_flush: bool = False) -> None:
        self.fail_on_flush = fail_on_flush

    def write(self, text: str) -> int:
        if not self.fail_on_flush:
            raise BrokenPipeError(32, "Broken pipe")
        return len(text)

    def flush(self) -> None:
        raise BrokenPipeError(32, "Broken pipe")

    def fileno(self) -> int:
        raise io.UnsupportedOperation("no fileno")


@pytest.mark.parametrize("fail_on_flush", [False, True])
@pytest.mark.parametrize("argv", [["status"], ["unknown-command"]])
def test_broken_pipe_on_stdout_returns_nonzero_without_reraising(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_on_flush: bool,
    argv: list[str],
) -> None:
    broken = _BrokenPipeStdout(fail_on_flush=fail_on_flush)
    monkeypatch.setattr(sys, "stdout", broken)
    exit_code = cli.main(argv)
    assert exit_code != 0
    assert sys.stdout is not broken
    assert capsys.readouterr().err == ""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe inheritance")
def test_broken_pipe_closed_pipe_subprocess_exits_quietly(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    env = dict(os.environ)
    env["AUDIT_SCIENCE_DB_PATH"] = str(tmp_path / "index.db")
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = (
        src_dir + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src_dir
    )
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from audit_science.cli import main; sys.exit(main(['status']))",
            ],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            env=env,
        )
    finally:
        os.close(write_fd)
    _, stderr_bytes = proc.communicate(timeout=15)
    assert proc.returncode != 0
    assert proc.returncode != 120
    assert stderr_bytes is not None
    assert b"Traceback" not in stderr_bytes
    assert b"Exception ignored" not in stderr_bytes


@pytest.mark.parametrize("fail_on_flush", [False, True])
def test_broken_pipe_stdout_recovers_for_subsequent_main_calls(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_on_flush: bool,
) -> None:
    healthy_stdout = sys.stdout
    broken = _BrokenPipeStdout(fail_on_flush=fail_on_flush)
    monkeypatch.setattr(sys, "stdout", broken)
    assert cli.main(["status"]) != 0
    assert sys.stdout is not broken

    monkeypatch.setattr(sys, "stdout", healthy_stdout)
    assert cli.main(["status"]) == 0
    first = _assert_single_json_line(capsys.readouterr().out)
    assert first["ok"] is True

    assert cli.main(["--version"]) == 0
    second = _assert_single_json_line(capsys.readouterr().out)
    assert second == {"ok": True, "version": __version__}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe inheritance")
def test_broken_pipe_real_fd1_does_not_leak_or_break_next_main(tmp_path: Path) -> None:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["AUDIT_SCIENCE_DB_PATH"] = str(tmp_path / "index.db")
    env["PYTHONPATH"] = (
        src_dir + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src_dir
    )
    script = """
import os, sys
from audit_science import cli

def open_fds():
    if not os.path.isdir('/proc/self/fd'):
        return None
    return sorted(os.listdir('/proc/self/fd'))

read_fd, write_fd = os.pipe()
os.close(read_fd)
before = open_fds()
os.dup2(write_fd, 1)
os.close(write_fd)
first = cli.main(['status'])
after_first = open_fds()
r2, w2 = os.pipe()
os.dup2(w2, 1)
os.close(w2)
second = cli.main(['status'])
data = os.read(r2, 65536)
os.close(r2)
after_second = open_fds()
assert first == 1, first
assert second == 0, second
assert b'"ok": true' in data, data
if before is not None:
    assert len(after_first) <= len(before), (before, after_first)
    assert len(after_second) <= len(before), (before, after_second)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == ""


class _FailingStderr:
    """Stderr stub simulating a closed pipe or broken terminal."""

    encoding = "cp932"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def write(self, text: str) -> int:
        raise self._exc

    def flush(self) -> None:
        raise self._exc


@pytest.mark.parametrize(
    "exc",
    [BrokenPipeError(32, "Broken pipe"), OSError(5, "I/O error"), ValueError("closed")],
)
def test_sync_progress_stderr_failures_do_not_abort_sync(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
) -> None:
    def _fake_sync(*args: Any, progress: Any = None, **kwargs: Any) -> dict[str, Any]:
        assert progress is not None
        progress("Syncing page 1/1...")
        return {"ok": True, "coverage": "public_list_snapshot_as_of"}

    monkeypatch.setattr(cli, "sync_index", _fake_sync)
    monkeypatch.setattr(sys, "stderr", _FailingStderr(exc))
    assert cli.main(["sync-index"]) == 0
    captured = capsys.readouterr()
    assert _assert_single_json_line(captured.out)["ok"] is True
    assert captured.err == ""


def test_backup_notification_survives_cp932_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "索引-🎉.db"
    conn = db.open_db(db_path, create=True)
    assert conn is not None
    conn.close()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    finally:
        conn.close()

    raw = io.BytesIO()
    cp932_stderr = io.TextIOWrapper(raw, encoding="cp932", errors="strict")
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    monkeypatch.setattr(sys, "stderr", cp932_stderr)
    monkeypatch.setattr(cli, "sync_index", lambda *a, **kw: {"ok": True})
    assert cli.main(["sync-index"]) == 0
    cp932_stderr.flush()
    assert Path(f"{db_path}.bak").exists()
    assert b"Backed up database" in raw.getvalue()
    assert capsys.readouterr().out


def test_safe_stderr_write_handles_cp932_unencodable_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp932", errors="strict")
    monkeypatch.setattr(sys, "stderr", stream)
    output_mod.safe_stderr_write("Backup /tmp/索引-🎉.db\n")
    assert raw.getvalue()


def test_search_year_constants_match_config() -> None:
    assert cli.MIN_SEARCH_YEAR == config.MIN_VALID_YEAR
    assert cli.MAX_SEARCH_YEAR == config.MAX_VALID_YEAR


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "relative/dir", "  relative/dir  ", "~", "~/share"],
)
def test_xdg_data_home_invalid_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("AUDIT_SCIENCE_DB_PATH", raising=False)
    if value is None:
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_HOME", value)
    expected = Path.home() / ".local" / "share" / "audit-science" / "index.db"
    assert config.get_db_path() == expected


def test_xdg_data_home_absolute_is_used(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("AUDIT_SCIENCE_DB_PATH", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert config.get_db_path() == tmp_path / "audit-science" / "index.db"


@pytest.mark.parametrize("value", [None, "", "   ", "relative/dir"])
def test_local_app_data_invalid_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("AUDIT_SCIENCE_DB_PATH", raising=False)
    if value is None:
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
    else:
        monkeypatch.setenv("LOCALAPPDATA", value)
    expected = Path.home() / "AppData" / "Local" / "audit-science" / "index.db"
    assert config.get_db_path() == expected


def test_local_app_data_absolute_is_used(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("AUDIT_SCIENCE_DB_PATH", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config.get_db_path() == tmp_path / "audit-science" / "index.db"


@pytest.mark.parametrize("query", ["", "   ", "\t\n"])
def test_search_empty_query_returns_invalid_arguments(
    synced_index: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
    query: str,
) -> None:
    before = len(audit_server.requests)
    assert cli.main(["search", query]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_arguments"
    assert captured.err == ""
    assert len(audit_server.requests) == before


@pytest.mark.parametrize("query", ["", "   "])
def test_search_empty_query_unsynced_still_invalid_arguments(
    db_env: Path,
    capsys: pytest.CaptureFixture[str],
    query: str,
) -> None:
    assert cli.main(["search", query]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_arguments"
    assert captured.err == ""
    assert not db_env.exists()


def test_db_path_env_strips_surrounding_whitespace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected = tmp_path / "index.db"
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", f"  {expected}  ")
    assert config.get_db_path() == expected


def test_unexpanded_tilde_db_path_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "expanduser", lambda self: self)
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", "~audit_science_nosuchuser/index.db")
    with pytest.raises(RuntimeError):
        config.get_db_path()


def test_guessed_tilde_user_home_must_exist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", "~audit_science_nosuchuser/index.db")
    monkeypatch.setattr(
        Path,
        "expanduser",
        lambda self: tmp_path / "missing-user" / "index.db",
    )
    with pytest.raises(RuntimeError):
        config.get_db_path()

    monkeypatch.setattr(Path, "expanduser", lambda self: tmp_path / "index.db")
    assert config.get_db_path() == tmp_path / "index.db"


def test_invalid_base_url_cli_returns_invalid_base_url(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", "http://127.0.0.1:99999")
    assert cli.main(["sync-index"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_base_url"
    assert captured.err == ""


@pytest.mark.parametrize("query", ["\x00", " \x00 "])
def test_search_nul_only_query_returns_invalid_arguments(
    synced_index: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
    query: str,
) -> None:
    before = len(audit_server.requests)
    assert cli.main(["search", query]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_arguments"
    assert captured.err == ""
    assert len(audit_server.requests) == before


def test_ascii_stdout_encoding_still_emits_valid_json(
    synced_index: Path,
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE papers SET title = ? WHERE doi_normalized = ?",
            ("日本語タイトル", "10.1038/s41586-020-00001"),
        )
        conn.execute(
            "UPDATE findings_fts SET paper_title = ? WHERE finding_id IN "
            "(SELECT f.id FROM findings f WHERE f.paper_key IN "
            "(SELECT paper_key FROM papers WHERE doi_normalized = ?))",
            ("日本語タイトル", "10.1038/s41586-020-00001"),
        )
    finally:
        conn.close()
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["AUDIT_SCIENCE_DB_PATH"] = str(synced_index)
    env["PYTHONIOENCODING"] = "ascii"
    env["PYTHONPATH"] = (
        src_dir + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src_dir
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "audit_science.cli",
            "check",
            "--doi",
            "10.1038/s41586-020-00001",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    payload = _assert_single_json_line(result.stdout)
    assert payload["hits"][0]["paper"]["title"] == "日本語タイトル"
    assert result.stderr == ""


def test_huge_integer_argument_error_is_bounded(
    db_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    huge = "9" * 20_000
    assert cli.main(["get", huge]) == 2
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_arguments"
    assert len(payload["message"]) <= cli.MAX_ERROR_TEXT_CHARS
    assert len(captured.out) < 2_000


def test_db_path_errors_return_index_access_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(parent_file / "index.db"))
    assert cli.main(["status"]) == 1
    payload = _assert_single_json_line(capsys.readouterr().out)
    assert payload["error"] == "index_access_error"

    monkeypatch.setenv(
        "AUDIT_SCIENCE_DB_PATH",
        "~audit-science-no-such-user-12345/index.db",
    )
    assert cli.main(["status"]) == 1
    payload = _assert_single_json_line(capsys.readouterr().out)
    assert payload["error"] == "index_access_error"

    fake_environ = dict(os.environ)
    fake_environ["AUDIT_SCIENCE_DB_PATH"] = str(tmp_path / "index.db") + "\x00"
    monkeypatch.setattr("os.environ", fake_environ)
    for argv in (["status"], ["sync-index"]):
        assert cli.main(argv) == 1
        payload = _assert_single_json_line(capsys.readouterr().out)
        assert payload["error"] == "index_access_error"


@pytest.mark.parametrize(
    "value",
    ["2026-12-29", "2026-W01-1", "20261229", "2026-12", "2026-W01", "not-a-date"],
)
def test_parse_utc_iso_rejects_date_only_and_week_formats(value: str) -> None:
    with pytest.raises(ValueError):
        config.parse_utc_iso(value)


@pytest.mark.parametrize(
    ("value", "expected_hour"),
    [
        ("2026-12-29T12:34:56Z", 12),
        ("2026-12-29T12:34:56+09:00", 3),
        ("2026-12-29T12:34:56.123456Z", 12),
        ("2026-12-29 12:34:56+00:00", 12),
    ],
)
def test_parse_utc_iso_accepts_datetime_values(
    value: str,
    expected_hour: int,
) -> None:
    parsed = config.parse_utc_iso(value)
    assert parsed.tzinfo is not None
    assert parsed.astimezone(UTC).hour == expected_hour


def test_sync_stale_error_is_mapped_to_sync_stale(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _raise_stale(*args: Any, **kwargs: Any) -> Any:
        raise SyncStaleError(
            "2026-12-29T00:00:01.000000Z",
            "2026-12-29T00:00:00.000000Z",
        )

    monkeypatch.setattr(cli, "sync_index", _raise_stale)
    assert cli.main(["sync-index"]) == 1
    payload = _assert_single_json_line(capsys.readouterr().out)
    assert payload["error"] == "sync_stale"


def test_base_url_credentials_are_not_echoed_by_cli(
    db_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", "https://user:supersecret@example.com")
    assert cli.main(["sync-index"]) == 1
    captured = capsys.readouterr()
    payload = _assert_single_json_line(captured.out)
    assert payload["error"] == "invalid_base_url"
    assert "supersecret" not in captured.out
    assert "supersecret" not in captured.err
