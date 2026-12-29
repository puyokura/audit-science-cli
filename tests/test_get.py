from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db
from audit_science.details import (
    MAX_DETAIL_DEPTH,
    MAX_DETAIL_SERIALIZED_CHARS,
    MAX_TRUNCATED_FIELDS,
    get_finding_detail,
)
from audit_science.rpc import RpcClient, RpcNetworkError, SchemaChangedError


def _run_get(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    exit_code = cli.main(["get", *args])
    captured = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured.out)
    return exit_code, payload, captured.err


def _add_get_route(server: Any, fixture_json: Callable[[str], Any]) -> None:
    server.add_route("/rpc/findings.get", fixture_json("finding_get_9113.json"))


def test_get_default_hides_script_and_evidence_and_has_safety_fields(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, stderr = _run_get(capsys, "9113")
    assert exit_code == 0
    assert stderr == ""
    assert payload["ok"] is True
    assert payload["status"] == "active"
    assert payload["source"] == "upstream"
    assert payload["stale"] is False
    assert payload["finding_id"] == 9113
    assert payload["fetched_at"].endswith("Z")
    assert payload["finding"]["id"] == 9113
    assert payload["finding"]["title"].startswith("All 12,005")
    assert payload["paper"]["doi"] == "10.1038/s41586-024-08465-y"
    assert payload["reviews"][0]["id"] == 9207
    assert payload["sibling_findings"][0]["id"] == 10841
    assert payload["verification_sha256"] == (
        "416fb5c52a439d026ce679fda1204c0ddf1626a3f33001c6f28ff5863dd9cadf"
    )
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE
    assert payload["truncated"] is False
    assert "verification_script" not in payload
    assert "verification_output" not in payload
    assert "evidence_json" not in payload
    for key in (
        "verification_script",
        "verification_output",
        "evidence_json",
        "verification_sha256",
    ):
        assert key not in payload["finding"]
    assert len(audit_server.requests) == 1

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        row = conn.execute(
            "SELECT verification_script, evidence_json FROM finding_details WHERE finding_id = 9113"
        ).fetchone()
        assert row is not None
        assert isinstance(row[0], str) and len(row[0]) > 100
        assert isinstance(row[1], str) and "12005" in row[1]
    finally:
        conn.close()


def test_get_include_script_evidence_and_truncation(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(
        capsys,
        "9113",
        "--include-script",
        "--include-evidence",
        "--max-chars",
        "50",
    )
    assert exit_code == 0
    assert payload["truncated"] is True
    assert {
        "verification_script",
        "verification_output",
        "evidence_json",
    }.issubset(set(payload["truncated_fields"]))
    assert len(payload["verification_script"]) == 50
    assert len(payload["verification_output"]) == 50
    assert len(payload["evidence_json"]) == 50
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE

    audit_server.clear_routes()
    _add_get_route(audit_server, fixture_json)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute("DELETE FROM finding_details")
    finally:
        conn.close()
    exit_code, payload, _ = _run_get(
        capsys,
        "9113",
        "--include-script",
        "--include-evidence",
        "--max-chars",
        "20000",
    )
    assert exit_code == 0
    assert payload["truncated"] is False
    assert len(payload["verification_script"]) > 100
    assert json.loads(payload["evidence_json"])["n_rows"] == 12005


def test_get_cache_ttl_and_sync_invalidation(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    current = [datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(config, "utc_now", lambda: current[0])

    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    _add_get_route(audit_server, fixture_json)
    assert cli.main(["sync-index"]) == 0
    capsys.readouterr()

    current[0] = current[0] + timedelta(hours=1)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    get_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.get")
    ]
    assert len(get_requests) == 1

    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "local_cache"
    assert payload["stale"] is False
    get_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.get")
    ]
    assert len(get_requests) == 1

    current[0] = current[0] + timedelta(hours=25)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    get_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.get")
    ]
    assert len(get_requests) == 2

    audit_server.clear_routes()
    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    current[0] = current[0] + timedelta(hours=1)
    assert cli.main(["sync-index"]) == 0
    capsys.readouterr()
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    get_requests = [
        path for path, _ in audit_server.requests if path.startswith("/rpc/findings.get")
    ]
    assert len(get_requests) == 1


def test_get_tombstoned_returns_only_deleted_state(
    tombstoned_index: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = len(audit_server.requests)
    exit_code, payload, _ = _run_get(capsys, "9115")
    assert exit_code == 0
    assert len(audit_server.requests) == before
    assert payload["ok"] is True
    assert payload["status"] == "tombstoned"
    assert payload["finding_id"] == 9115
    assert payload["tombstoned_at"] is not None
    assert payload["finding_url"] == "https://audit.science/finding/9115"
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE
    for key in (
        "finding",
        "title",
        "paper",
        "summary",
        "script",
        "evidence",
        "verification_script",
        "verification_output",
        "evidence_json",
    ):
        assert key not in payload


def _assert_bounded_tombstone(payload: dict[str, Any], max_chars: int) -> None:
    assert payload["ok"] is True
    assert payload["status"] == "tombstoned"
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE
    assert isinstance(payload["finding_url"], str)
    assert isinstance(payload["tombstoned_at"], str)
    assert len(payload["finding_url"]) <= max_chars
    assert len(payload["tombstoned_at"]) <= max_chars
    assert (
        len(json.dumps(payload, ensure_ascii=False, allow_nan=False)) <= MAX_DETAIL_SERIALIZED_CHARS
    )
    assert (
        len(json.dumps(payload, ensure_ascii=True, allow_nan=False)) + 1
        <= MAX_DETAIL_SERIALIZED_CHARS
    )
    for key in (
        "finding",
        "title",
        "paper",
        "summary",
        "script",
        "evidence",
        "verification_script",
        "verification_output",
        "evidence_json",
    ):
        assert key not in payload


@pytest.mark.parametrize(
    ("max_chars", "url_len", "tombstoned_len"),
    [
        (20_000, 200_000, 150_000),
        (64, 200_000, 150_000),
        (1, 200_000, 150_000),
        (500_000, 200_000, 20),
        (500_000, 200_000, 150_000),
    ],
)
def test_get_tombstoned_oversized_fields_bounded(
    tombstoned_index: Path,
    audit_server: Any,
    capsys: pytest.CaptureFixture[str],
    max_chars: int,
    url_len: int,
    tombstoned_len: int,
) -> None:
    finding_url = "u" * url_len
    tombstoned_at = "2" * tombstoned_len
    conn = db.open_db(tombstoned_index)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE findings SET finding_url = ?, tombstoned_at = ?, title = ? WHERE id = 9115",
            (finding_url, tombstoned_at, "t" * 200_000),
        )
        conn.commit()
    finally:
        conn.close()

    before = len(audit_server.requests)
    args = ["get", "9115", "--max-chars", str(max_chars), "--include-script", "--include-evidence"]
    assert cli.main(args) == 0
    first_raw = capsys.readouterr()
    assert first_raw.err == ""
    assert len(first_raw.out) <= MAX_DETAIL_SERIALIZED_CHARS
    payload: dict[str, Any] = json.loads(first_raw.out)
    _assert_bounded_tombstone(payload, max_chars)
    assert payload["finding_id"] == 9115
    assert payload["truncated"] is True
    assert "finding_url" in payload["truncated_fields"]
    assert len(payload["truncated_fields"]) <= 2
    assert finding_url.startswith(payload["finding_url"])
    assert tombstoned_at.startswith(payload["tombstoned_at"])
    assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload
    assert len(audit_server.requests) == before

    assert cli.main(args) == 0
    second_raw = capsys.readouterr()
    assert second_raw.out == first_raw.out


def test_get_tombstoned_ascii_escape_expansion_is_bounded(
    tombstoned_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn = db.open_db(tombstoned_index)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE findings SET finding_url = ? WHERE id = 9115",
            ("😀" * 20_000,),
        )
        conn.commit()
    finally:
        conn.close()
    assert cli.main(["get", "9115", "--max-chars", "20000"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert len(captured.out) <= MAX_DETAIL_SERIALIZED_CHARS
    payload: dict[str, Any] = json.loads(captured.out)
    assert payload["truncated"] is True
    assert "finding_url" in payload["truncated_fields"]


@pytest.mark.parametrize("mode", ["after_fetch", "stale_fallback"])
def test_get_tombstoned_race_paths_bound_oversized_fields(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    data: dict[str, Any] = fixture_json("finding_get_9113.json")
    conn = db.open_db(db_env)
    other_conn = db.open_db(db_env)
    assert conn is not None and other_conn is not None
    url = "u" * 200_000
    ts = "2" * 150_000
    try:
        conn.execute(
            "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
            "VALUES ('p9113', 'paper', '2026-12-29T00:00:00Z', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO findings "
            "(id, paper_key, title, finding_url, fetched_at) "
            "VALUES (9113, 'p9113', 'finding', "
            "'https://audit.science/finding/9113', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO finding_details (finding_id, raw_json, fetched_at) VALUES (9113, ?, ?)",
            (
                json.dumps(data, ensure_ascii=False),
                config.iso_from_datetime(config.utc_now() - timedelta(hours=25)),
            ),
        )
        client = RpcClient(conn, base_url="http://127.0.0.1:1")

        def _tombstone_during_call(finding_id: int) -> dict[str, Any]:
            other_conn.execute(
                "UPDATE findings SET tombstoned_at = ?, finding_url = ?, title = ? WHERE id = ?",
                (ts, url, "t" * 50_000, finding_id),
            )
            other_conn.execute("DELETE FROM finding_details WHERE finding_id = ?", (finding_id,))
            if mode == "stale_fallback":
                raise RpcNetworkError("boom")
            return data

        monkeypatch.setattr(client, "get_finding", _tombstone_during_call)
        max_chars = 60_000
        payload = get_finding_detail(
            conn,
            9113,
            include_script=True,
            include_evidence=True,
            max_chars=max_chars,
            client=client,
        )
        _assert_bounded_tombstone(payload, max_chars)
        assert payload["finding_id"] == 9113
        assert payload["truncated"] is True
        assert {"finding_url", "tombstoned_at"}.issubset(payload["truncated_fields"])
        assert url.startswith(payload["finding_url"])
        assert ts.startswith(payload["tombstoned_at"])
        assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload
        assert get_finding_detail(conn, 9113, max_chars=max_chars, client=client) == payload
        remaining = conn.execute(
            "SELECT COUNT(*) FROM finding_details WHERE finding_id = 9113"
        ).fetchone()
        assert remaining is not None and remaining[0] == 0
    finally:
        other_conn.close()
        conn.close()


def test_get_tombstoned_escape_heavy_fields_stay_bounded_and_round_trip() -> None:
    from audit_science.details import _tombstoned_payload

    raw_url = '\x00"\\\n' * 40_000
    payload = _tombstoned_payload(9115, ("2026-12-29T00:00:00Z", raw_url), max_chars=200_000)
    serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    assert len(serialized) <= MAX_DETAIL_SERIALIZED_CHARS
    _assert_bounded_tombstone(payload, 200_000)
    assert payload["truncated"] is True
    assert "finding_url" in payload["truncated_fields"]
    assert raw_url.startswith(payload["finding_url"])
    assert json.loads(serialized) == payload


def _expire_cache(db_path: Path) -> None:
    old = config.iso_from_datetime(config.utc_now() - timedelta(hours=25))
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE finding_details SET fetched_at = ? WHERE finding_id = 9113",
            (old,),
        )
    finally:
        conn.close()


def test_get_stale_fallback_on_429_and_network_failure(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"

    _expire_cache(db_env)
    audit_server.clear_routes()
    audit_server.add_route(
        "/rpc/findings.get",
        {"error": "rate limited"},
        status=429,
        headers={"Retry-After": "60"},
    )
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "local_cache"
    assert payload["stale"] is True
    assert payload["stale_reason"].startswith("rate_limited")
    assert payload["finding"]["id"] == 9113
    assert payload["untrusted_external_data"] is True
    assert len(audit_server.requests) == 1

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute("UPDATE rate_limit_state SET circuit_open_until = 0.0")
    finally:
        conn.close()
    _expire_cache(db_env)
    audit_server.clear_routes()
    audit_server.add_route("/rpc/findings.get", b"", status=0)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "local_cache"
    assert payload["stale"] is True
    assert payload["stale_reason"].startswith("network_error")
    assert len(audit_server.requests) == 4


def test_get_without_cache_returns_upstream_error(
    db_env: Path,
    audit_server: Any,
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    audit_server.add_route("/rpc/findings.get", {"error": "not found"}, status=404)
    exit_code, payload, _ = _run_get(capsys, "999999")
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["error"] == "upstream_http_error"
    assert payload["details"]["status_code"] == 404


def test_get_expired_cache_does_not_fallback_on_404_410_or_schema_change(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, cached_payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    old_summary = cached_payload["finding"]["summary"]
    assert isinstance(old_summary, str) and old_summary

    failure_cases = [
        ({"error": "gone"}, 410, "upstream_http_error"),
        ({"error": "server exploded"}, 500, None),
        ({"finding": {"title": "missing id"}}, 200, "schema_changed"),
    ]
    for body, status, expected_error in failure_cases:
        _expire_cache(db_env)
        audit_server.clear_routes()
        audit_server.add_route("/rpc/findings.get", body, status=status)
        exit_code, payload, _ = _run_get(capsys, "9113")
        if expected_error is None:
            assert exit_code == 0
            assert payload["source"] == "local_cache"
            assert payload["stale"] is True
            assert payload["stale_reason"].startswith("upstream_http_error")
        else:
            assert exit_code == 1
            assert payload["ok"] is False
            assert payload["error"] == expected_error
            assert payload.get("stale") is not True
            assert "finding" not in payload
            assert old_summary not in json.dumps(payload, ensure_ascii=False)

    _expire_cache(db_env)
    audit_server.clear_routes()
    audit_server.add_route("/rpc/findings.get", {"error": "not found"}, status=404)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["error"] == "upstream_http_error"
    assert payload["details"]["status_code"] == 404
    assert payload.get("stale") is not True
    assert "finding" not in payload
    assert old_summary not in json.dumps(payload, ensure_ascii=False)


def test_get_max_chars_truncates_all_major_and_unknown_strings(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["finding"]["summary"] = "s" * 500
    data["finding"]["unknown_note"] = "n" * 300
    data["paper"]["abstract"] = "a" * 400
    data["linked_papers"].append({"title": "l" * 350, "doi": "10.1234/example"})
    data["reviews"][0]["rationale"] = "r" * 600
    data["sibling_findings"][0]["summary"] = "b" * 450
    data["extra_unknown_field"] = "u" * 700
    data["extra_unknown_nested"] = {"text": "k" * 500}
    audit_server.add_route("/rpc/findings.get", data)

    max_chars = 40
    exit_code, payload, _ = _run_get(capsys, "9113", "--max-chars", str(max_chars))
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["truncated"] is True
    assert len(payload["truncated_fields"]) > 0
    for expected_field in (
        "finding.summary",
        "reviews[0].rationale",
        "sibling_findings[0].summary",
        "linked_papers[0].title",
        "extra_unknown_field",
    ):
        assert expected_field in payload["truncated_fields"]

    assert payload["finding"]["summary"] == "s" * max_chars
    assert payload["reviews"][0]["rationale"] == "r" * max_chars
    assert payload["sibling_findings"][0]["summary"] == "b" * max_chars
    assert payload["extra_unknown_field"] == "u" * max_chars
    assert payload["extra_unknown_nested"]["text"] == "k" * max_chars

    for section in (
        "finding",
        "paper",
        "linked_papers",
        "reviews",
        "sibling_findings",
        "extra_unknown_field",
        "extra_unknown_nested",
    ):
        _assert_strings_within_limit(payload[section], max_chars)

    assert "verification_script" not in payload
    assert "verification_output" not in payload
    assert "evidence_json" not in payload
    assert len(payload["verification_sha256"]) > max_chars
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE

    exit_code, cached, _ = _run_get(capsys, "9113", "--max-chars", str(max_chars))
    assert exit_code == 0
    assert cached["source"] == "local_cache"
    assert cached["truncated"] is True
    assert cached["finding"]["summary"] == "s" * max_chars
    assert cached["extra_unknown_field"] == "u" * max_chars


def _assert_strings_within_limit(value: Any, max_chars: int) -> None:
    if isinstance(value, str):
        assert len(value) <= max_chars
    elif isinstance(value, dict):
        for item in value.values():
            _assert_strings_within_limit(item, max_chars)
    elif isinstance(value, list):
        for item in value:
            _assert_strings_within_limit(item, max_chars)


def test_get_same_second_microsecond_sync_invalidates_cache(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    base = datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC)
    current = [base]
    monkeypatch.setattr(config, "utc_now", lambda: current[0])

    def _add_sync_routes() -> None:
        audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
        audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))

    _add_sync_routes()
    _add_get_route(audit_server, fixture_json)
    assert cli.main(["sync-index"]) == 0
    capsys.readouterr()

    current[0] = base + timedelta(microseconds=100)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["fetched_at"] == "2026-12-29T00:00:00.000100Z"

    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "local_cache"
    assert len([p for p, _ in audit_server.requests if p.startswith("/rpc/findings.get")]) == 1

    current[0] = base + timedelta(microseconds=200)
    audit_server.clear_routes()
    _add_sync_routes()
    _add_get_route(audit_server, fixture_json)
    assert cli.main(["sync-index"]) == 0
    capsys.readouterr()

    current[0] = base + timedelta(microseconds=300)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["stale"] is False
    assert payload["fetched_at"] == "2026-12-29T00:00:00.000300Z"
    assert len([p for p, _ in audit_server.requests if p.startswith("/rpc/findings.get")]) == 1

    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "local_cache"


def test_get_ignores_future_fetched_at_cache(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE finding_details SET fetched_at = '2099-01-01T00:00:00.000000Z' "
            "WHERE finding_id = 9113"
        )
    finally:
        conn.close()

    audit_server.clear_routes()
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert len(audit_server.requests) == 1


def test_get_records_fetched_at_after_http_fetch(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC)
    times = [base, base + timedelta(seconds=5)]
    monkeypatch.setattr(config, "utc_now", lambda: times.pop(0))
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        data = fixture_json("finding_get_9113.json")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        payload = get_finding_detail(conn, 9113, client=client)
        assert payload["source"] == "upstream"
        assert payload["fetched_at"] == "2026-12-29T00:00:05.000000Z"
        row = conn.execute(
            "SELECT fetched_at FROM finding_details WHERE finding_id = 9113"
        ).fetchone()
        assert row is not None
        assert row[0] == "2026-12-29T00:00:05.000000Z"
    finally:
        conn.close()


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"finding":{"id":9113,"title":"x","bad":1e400},"paper":{}}',
        '{"finding":{"id":9113,"title":"x","bad":Infinity},"paper":{}}',
        '{"finding":{"id":9113,"title":"x","bad":"\\ud800"},"paper":{}}',
    ],
)
def test_get_cache_with_nonfinite_or_lone_surrogate_is_refetched(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_json: str,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO finding_details "
            "(finding_id, evidence_json, verification_script, verification_output, "
            "verification_sha256, reviews_json, raw_json, fetched_at) "
            "VALUES (9113, NULL, NULL, NULL, NULL, '[]', ?, ?)",
            (raw_json, config.utc_now_iso()),
        )
    finally:
        conn.close()
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["finding"]["id"] == 9113


def test_get_bounds_unknown_arrays_and_depth(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    base_body = json.dumps(data, ensure_ascii=False)
    extra_depth = MAX_DETAIL_DEPTH + 10
    deep_json = "[" * extra_depth + "]" * extra_depth
    body = (
        base_body[:-1]
        + ',"extra_big_array":'
        + json.dumps(list(range(50_000)))
        + ',"extra_deep":'
        + deep_json
        + "}"
    )
    audit_server.add_route("/rpc/findings.get", body)
    exit_code, payload, _ = _run_get(capsys, "9113", "--max-chars", "50")
    assert exit_code == 0
    assert payload["truncated"] is True
    assert len(payload["extra_big_array"]) <= 50
    serialized = json.dumps(payload, ensure_ascii=False)
    assert len(serialized) < 100_000
    assert "extra_big_array" in payload["truncated_fields"]


def test_get_bounds_deep_nested_cache_data(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    audit_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    deep = "[" * 1500 + "]" * 1500
    raw_json = (
        '{"finding":{"id":9113,"title":"cached","deep":'
        + deep
        + '},"paper":{},"extra_deep":'
        + deep
        + "}"
    )
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO finding_details "
            "(finding_id, evidence_json, verification_script, verification_output, "
            "verification_sha256, reviews_json, raw_json, fetched_at) "
            "VALUES (9113, NULL, NULL, NULL, NULL, '[]', ?, ?)",
            (raw_json, config.utc_now_iso()),
        )
    finally:
        conn.close()
    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113", "--max-chars", "50")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["finding"]["title"] != "cached"
    assert len(json.dumps(payload, ensure_ascii=False)) < 100_000


def test_get_deep_upstream_response_raises_schema_changed(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = fixture_json("finding_get_9113.json")
    deep: Any = "x"
    for _ in range(config.MAX_JSON_DEPTH + 10):
        deep = [deep]
    data["extra_deep"] = deep
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        with pytest.raises(SchemaChangedError):
            get_finding_detail(conn, 9113, client=client)
    finally:
        conn.close()


def test_get_loads_strict_and_dumps_do_not_raise_recursion_limit() -> None:
    from audit_science.details import _dumps_json, _loads_strict

    before = sys.getrecursionlimit()
    text = "[" * 9000 + "]" * 9000
    assert _loads_strict(text) is None
    assert _loads_strict('{"a": "' + "[" * 500 + '"}') == {"a": "[" * 500}
    with pytest.raises(ValueError):
        _dumps_json({"finding": {"bad": float("nan")}}, allow_nan=False)
    assert sys.getrecursionlimit() == before


def test_get_nested_many_leaves_is_bounded_and_fast(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = fixture_json("finding_get_9113.json")
    data["extra"] = {f"k{i}": ["x" * 200 for _ in range(100)] for i in range(100)}
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        start = time.perf_counter()
        payload = get_finding_detail(conn, 9113, max_chars=100, client=client)
        elapsed = time.perf_counter() - start
        assert payload["truncated"] is True
        assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS
        assert len(payload["truncated_fields"]) <= MAX_TRUNCATED_FIELDS + 1
        assert elapsed < 1.0
    finally:
        conn.close()


def test_get_normalizes_malformed_detail_container_types(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["paper"] = "not-a-dict"
    data["linked_papers"] = 12345
    data["sibling_findings"] = None
    audit_server.add_route("/rpc/findings.get", data)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["paper"] == {}
    assert payload["linked_papers"] == []
    assert payload["sibling_findings"] == []
    assert isinstance(payload["reviews"], list)


@pytest.mark.parametrize(
    "bad_sha",
    ["a" * 1_000_000, "a" * 63, "g" * 64],
)
def test_get_rejects_invalid_verification_sha256_within_total_limit(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_sha: str,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["finding"]["verification_sha256"] = bad_sha
    audit_server.add_route("/rpc/findings.get", data)

    exit_code = cli.main(["get", "9113", "--max-chars", "20000"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert len(captured.out) <= MAX_DETAIL_SERIALIZED_CHARS
    payload = json.loads(captured.out)
    assert payload["verification_sha256"] is None
    assert payload["truncated"] is False
    assert "verification_sha256" not in payload.get("truncated_fields", [])


def test_get_normalizes_uppercase_verification_sha256(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    upper_sha = data["finding"]["verification_sha256"].upper()
    data["finding"]["verification_sha256"] = upper_sha
    audit_server.add_route("/rpc/findings.get", data)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["verification_sha256"] == upper_sha.lower()
    assert payload["truncated"] is False


def test_get_total_limit_covers_fixed_metadata_stale_reason(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = fixture_json("finding_get_9113.json")
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        first = get_finding_detail(conn, 9113, client=client)
        assert first["source"] == "upstream"

        conn.execute(
            "UPDATE finding_details SET fetched_at = ? WHERE finding_id = 9113",
            (config.iso_from_datetime(config.utc_now() - timedelta(hours=25)),),
        )

        def _fail_with_long_message(finding_id: int) -> dict[str, Any]:
            raise RpcNetworkError("x" * 200_000)

        monkeypatch.setattr(client, "get_finding", _fail_with_long_message)
        payload = get_finding_detail(conn, 9113, client=client)
        assert payload["source"] == "local_cache"
        assert payload["stale"] is True
        assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS
    finally:
        conn.close()


def test_get_tombstoned_during_fetch_does_not_return_or_resurrect_details(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data: dict[str, Any] = fixture_json("finding_get_9113.json")
    conn = db.open_db(db_env)
    other_conn = db.open_db(db_env)
    assert conn is not None and other_conn is not None
    try:
        conn.execute(
            "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
            "VALUES ('p9113', 'paper', '2026-12-29T00:00:00Z', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO findings "
            "(id, paper_key, title, finding_url, fetched_at) "
            "VALUES (9113, 'p9113', 'finding', "
            "'https://audit.science/finding/9113', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO finding_details (finding_id, raw_json, fetched_at) "
            "VALUES (9113, '{}', ?)",
            (config.iso_from_datetime(config.utc_now() - timedelta(hours=25)),),
        )
        client = RpcClient(conn, base_url="http://127.0.0.1:1")

        def _tombstone_during_fetch(finding_id: int) -> dict[str, Any]:
            other_conn.execute(
                "UPDATE findings SET tombstoned_at = ? WHERE id = ?",
                ("2026-12-29T00:00:00Z", finding_id),
            )
            other_conn.execute(
                "DELETE FROM finding_details WHERE finding_id = ?",
                (finding_id,),
            )
            return data

        monkeypatch.setattr(client, "get_finding", _tombstone_during_fetch)
        payload = get_finding_detail(conn, 9113, include_script=True, client=client)
        assert payload["ok"] is True
        assert payload["status"] == "tombstoned"
        assert "finding" not in payload
        assert "verification_script" not in payload
        remaining = conn.execute(
            "SELECT COUNT(*) FROM finding_details WHERE finding_id = 9113"
        ).fetchone()
        assert remaining is not None and remaining[0] == 0
    finally:
        other_conn.close()
        conn.close()


def test_get_tombstoned_during_failed_fetch_does_not_return_stale_cache(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data: dict[str, Any] = fixture_json("finding_get_9113.json")
    conn = db.open_db(db_env)
    other_conn = db.open_db(db_env)
    assert conn is not None and other_conn is not None
    try:
        conn.execute(
            "INSERT INTO papers (paper_key, title, fetched_at, updated_at) "
            "VALUES ('p9113', 'paper', '2026-12-29T00:00:00Z', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO findings "
            "(id, paper_key, title, finding_url, fetched_at) "
            "VALUES (9113, 'p9113', 'finding', "
            "'https://audit.science/finding/9113', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO finding_details (finding_id, raw_json, fetched_at) VALUES (9113, ?, ?)",
            (
                json.dumps(data, ensure_ascii=False),
                config.iso_from_datetime(config.utc_now() - timedelta(hours=25)),
            ),
        )
        client = RpcClient(conn, base_url="http://127.0.0.1:1")

        def _tombstone_then_fail(finding_id: int) -> dict[str, Any]:
            other_conn.execute(
                "UPDATE findings SET tombstoned_at = ? WHERE id = ?",
                ("2026-12-29T00:00:00Z", finding_id),
            )
            other_conn.execute(
                "DELETE FROM finding_details WHERE finding_id = ?",
                (finding_id,),
            )
            raise RpcNetworkError("boom")

        monkeypatch.setattr(client, "get_finding", _tombstone_then_fail)
        payload = get_finding_detail(conn, 9113, client=client)
        assert payload["ok"] is True
        assert payload["status"] == "tombstoned"
        assert "finding" not in payload
        remaining = conn.execute(
            "SELECT COUNT(*) FROM finding_details WHERE finding_id = 9113"
        ).fetchone()
        assert remaining is not None and remaining[0] == 0
    finally:
        other_conn.close()
        conn.close()


def test_get_total_limit_trims_script_and_evidence_before_body_and_keeps_types(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["finding"]["verification_script"] = "s" * 150_000
    data["finding"]["verification_output"] = "o" * 150_000
    data["finding"]["evidence_json"] = "e" * 150_000
    audit_server.add_route("/rpc/findings.get", data)

    exit_code, payload, _ = _run_get(
        capsys,
        "9113",
        "--include-script",
        "--include-evidence",
        "--max-chars",
        "150000",
    )
    assert exit_code == 0
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS
    assert payload["truncated"] is True
    assert isinstance(payload["paper"], dict)
    assert payload["paper"]["doi"] == data["paper"]["doi"]
    for key in ("linked_papers", "sibling_findings", "reviews"):
        assert isinstance(payload[key], list)

    audit_server.clear_routes()
    data["linked_papers"] = [{"title": "t" * 150_000} for _ in range(5)]
    audit_server.add_route("/rpc/findings.get", data)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute("DELETE FROM finding_details")
    finally:
        conn.close()
    exit_code, payload, _ = _run_get(
        capsys,
        "9113",
        "--include-script",
        "--include-evidence",
        "--max-chars",
        "150000",
    )
    assert exit_code == 0
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS
    assert isinstance(payload["paper"], dict)
    assert payload["linked_papers"] == []
    assert isinstance(payload["linked_papers"], list)


def test_get_total_limit_holds_for_control_character_truncated_paths(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["extra"] = {f"{index:03d}" + "\x01" * 200: "v" * 500 for index in range(120)}
    audit_server.add_route("/rpc/findings.get", data)
    exit_code, payload, _ = _run_get(capsys, "9113", "--max-chars", "100")
    assert exit_code == 0
    assert payload["truncated"] is True
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS


def test_get_tiny_max_chars_preserves_fixed_structure_and_unique_keys(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = fixture_json("finding_get_9113.json")
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        payload = get_finding_detail(conn, 9113, max_chars=1, client=client)
    finally:
        conn.close()
    assert isinstance(payload["finding"], dict)
    assert payload["finding"]["id"] == 9113
    assert isinstance(payload["paper"], dict)
    assert isinstance(payload["linked_papers"], list)
    assert isinstance(payload["reviews"], list)
    assert isinstance(payload["sibling_findings"], list)

    data = fixture_json("finding_get_9113.json")
    data["abcde1"] = "v1"
    data["abcde2"] = "v2"
    data["extra"] = {"abcde1": "n1", "abcde2": "n2"}
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute("DELETE FROM finding_details")
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        payload = get_finding_detail(conn, 9113, max_chars=5, client=client)
    finally:
        conn.close()
    assert payload["abcde"] == "v1"
    assert payload["abc~2"] == "v2"
    assert payload["extra"] == {"abcde": "n1", "abc~2": "n2"}
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    "fetched_at",
    ["0001-01-01T00:00:00+09:00", "9999-12-31T23:59:59-09:00"],
)
def test_get_boundary_cache_fetched_at_is_invalidated_and_refetched(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fetched_at: str,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    raw_json = json.dumps(fixture_json("finding_get_9113.json"), ensure_ascii=False)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO finding_details "
            "(finding_id, evidence_json, verification_script, verification_output, "
            "verification_sha256, reviews_json, raw_json, fetched_at) "
            "VALUES (9113, NULL, NULL, NULL, NULL, '[]', ?, ?)",
            (raw_json, fetched_at),
        )
    finally:
        conn.close()
    _add_get_route(audit_server, fixture_json)

    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload.get("error") != "unexpected_error"
    assert payload["source"] == "upstream"


def test_get_total_limit_fairly_truncates_large_script_and_output(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    data["finding"]["verification_script"] = "s" * 120_000
    data["finding"]["verification_output"] = "o" * 50_000
    audit_server.add_route("/rpc/findings.get", data)

    exit_code, payload, _ = _run_get(capsys, "9113", "--include-script", "--max-chars", "200000")
    assert exit_code == 0
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS
    assert len(payload["verification_script"]) > 0
    assert len(payload["verification_output"]) > 0
    assert payload["truncated"] is True
    assert {"verification_script", "verification_output"}.issubset(set(payload["truncated_fields"]))


def test_get_truncates_oversized_dict_keys_top_level_and_nested(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    data = fixture_json("finding_get_9113.json")
    long_key = "k" * 50_000
    data[long_key] = "value"
    data["finding"][long_key] = "nested_value"
    audit_server.add_route("/rpc/findings.get", data)

    exit_code, payload, _ = _run_get(capsys, "9113", "--max-chars", "50")
    assert exit_code == 0
    assert payload["truncated"] is True
    assert payload["truncated_fields"]
    assert len(json.dumps(payload, ensure_ascii=False)) <= MAX_DETAIL_SERIALIZED_CHARS

    def _assert_keys_bounded(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                assert len(key) <= 50
                _assert_keys_bounded(item)
        elif isinstance(value, list):
            for item in value:
                _assert_keys_bounded(item)

    _assert_keys_bounded(payload)


@pytest.mark.parametrize(
    "bad_fetched_at",
    [
        "2099-01-01T00:00:00.000000Z",
        "not-a-timestamp",
        "0001-01-01T00:00:00+09:00",
        "9999-12-31T23:59:59-09:00",
    ],
)
def test_get_invalid_or_future_cache_not_used_for_stale_fallback(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_fetched_at: str,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    _add_get_route(audit_server, fixture_json)
    exit_code, _, _ = _run_get(capsys, "9113")
    assert exit_code == 0

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE finding_details SET fetched_at = ? WHERE finding_id = 9113",
            (bad_fetched_at,),
        )
    finally:
        conn.close()

    audit_server.clear_routes()
    audit_server.add_route("/rpc/findings.get", b"", status=0)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload.get("stale") is not True
    assert payload.get("source") != "local_cache"


@pytest.mark.parametrize(
    "broken_raw",
    [
        "{}",
        '{"finding": "not-a-dict", "paper": {}}',
        '{"finding": {"id": 9999, "title": "wrong"}, "paper": {}}',
        '{"finding": {"id": "9113", "title": "str id"}, "paper": {}}',
    ],
)
def test_get_invalid_finding_cache_is_refetched_and_not_stale_fallback(
    db_env: Path,
    audit_server: Any,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    broken_raw: str,
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO finding_details "
            "(finding_id, evidence_json, verification_script, verification_output, "
            "verification_sha256, reviews_json, raw_json, fetched_at) "
            "VALUES (9113, NULL, NULL, NULL, NULL, '[]', ?, ?)",
            (broken_raw, config.iso_from_datetime(config.utc_now() - timedelta(hours=25))),
        )
    finally:
        conn.close()

    _add_get_route(audit_server, fixture_json)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 0
    assert payload["source"] == "upstream"
    assert payload["finding"]["id"] == 9113

    conn = db.open_db(db_env)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE finding_details SET raw_json = ?, fetched_at = ? WHERE finding_id = 9113",
            (broken_raw, config.iso_from_datetime(config.utc_now() - timedelta(hours=25))),
        )
    finally:
        conn.close()
    audit_server.clear_routes()
    audit_server.add_route("/rpc/findings.get", {"error": "server"}, status=500)
    exit_code, payload, _ = _run_get(capsys, "9113")
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload.get("stale") is not True


def test_get_upstream_missing_finding_from_mock_raises_schema_changed(
    db_env: Path,
    fixture_json: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = fixture_json("finding_get_9113.json")
    data.pop("finding", None)
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url="http://127.0.0.1:1")
        monkeypatch.setattr(client, "get_finding", lambda finding_id: data)
        with pytest.raises(SchemaChangedError):
            get_finding_detail(conn, 9113, client=client)
    finally:
        conn.close()
