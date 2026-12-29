from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db, searcher


def _run_search(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    exit_code = cli.main(["search", *args])
    captured = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured.out)
    return exit_code, payload, captured.err


def test_search_special_characters_and_fts(
    synced_index: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for query in ("COVID-19", "p53-dependent", "AND", "OR", "NEAR", '"'):
        exit_code, payload, stderr = _run_search(capsys, query)
        assert exit_code == 0, (query, payload)
        assert stderr == ""
        assert payload["ok"] is True
        assert payload["coverage"] == "public_list_snapshot_as_of"
        assert payload["freshness"] == "fresh"
        assert payload["stale_index"] is False
        assert payload["scope_note"]
        assert payload["untrusted_external_data"] is True
        assert payload["safety_note"] == config.SAFETY_NOTE
        assert payload["query"] == query
        for result in payload["results"]:
            assert result["finding_url"].startswith("https://audit.science/finding/")

    exit_code, covid_payload, _ = _run_search(capsys, "COVID-19")
    assert exit_code == 0
    assert [item["id"] for item in covid_payload["results"]] == [9116]
    exit_code, p53_payload, _ = _run_search(capsys, "p53-dependent")
    assert exit_code == 0
    assert [item["id"] for item in p53_payload["results"]] == [9116]


def test_search_filters_and_sort(synced_index: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code, payload, _ = _run_search(capsys, "--field", "ONCOL")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9114]
    assert payload["filters"]["field"] == "ONCOL"

    exit_code, payload, _ = _run_search(capsys, "--journal", "nature")
    assert exit_code == 0
    assert {item["id"] for item in payload["results"]} == {9113, 9114}

    exit_code, payload, _ = _run_search(capsys, "--severity", "CRITICAL")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9113]

    exit_code, payload, _ = _run_search(capsys, "--year", "2020")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9114]

    exit_code, payload, _ = _run_search(capsys, "--sort", "citations", "--limit", "2")
    assert exit_code == 0
    assert payload["sort"] == "citations"
    assert payload["limit"] == 2
    assert payload["count"] == 2
    assert [item["id"] for item in payload["results"]] == [9113, 9114]
    assert payload["results"][0]["citations"] == 267

    exit_code, payload, _ = _run_search(capsys, "--sort", "newest")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9113, 9114, 9115, 9116]

    exit_code, payload, _ = _run_search(capsys, "--limit", "500")
    assert exit_code == 0
    assert payload["limit"] == 100

    exit_code, payload, _ = _run_search(capsys, "--limit", "0")
    assert exit_code == 2
    assert payload["error"] == "invalid_arguments"


def test_search_like_wildcards_are_literal(
    synced_index: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload, stderr = _run_search(capsys, "--field", "%")
    assert exit_code == 0
    assert stderr == ""
    assert payload["results"] == []
    assert payload["count"] == 0

    # Only materials_science contains a literal underscore; wildcard expansion
    # would return every active finding instead.
    exit_code, payload, _ = _run_search(capsys, "--field", "_")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9113]
    assert payload["count"] == 1

    for flag, value in (("--journal", "%"), ("--journal", "_")):
        exit_code, payload, stderr = _run_search(capsys, flag, value)
        assert exit_code == 0
        assert stderr == ""
        assert payload["results"] == []
        assert payload["count"] == 0

    exit_code, payload, _ = _run_search(capsys, "--field", "oncol")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [9114]

    exit_code, payload, _ = _run_search(capsys, "--journal", "nature")
    assert exit_code == 0
    assert {item["id"] for item in payload["results"]} == {9113, 9114}


def test_search_excludes_tombstoned_findings(
    tombstoned_index: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload, _ = _run_search(capsys, "Removed")
    assert exit_code == 0
    assert payload["results"] == []

    exit_code, payload, _ = _run_search(capsys, "--severity", "medium")
    assert exit_code == 0
    assert payload["results"] == []

    exit_code, payload, _ = _run_search(capsys)
    assert exit_code == 0
    ids = {item["id"] for item in payload["results"]}
    assert ids == {9113, 9114, 9116}
    assert 9115 not in ids


def test_search_unsynced_guard_does_not_touch_network(
    db_env: Path,
    audit_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    exit_code, payload, _ = _run_search(capsys, "cancer")
    assert exit_code == 2
    assert payload["error"] == "index_not_ready"
    assert payload["message"] == "Local index has not been synced yet."
    assert audit_server.requests == []
    assert not db_env.exists()


def test_search_whitespace_filters_are_ignored(
    synced_index: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for flag in ("--severity", "--field", "--journal"):
        exit_code, payload, stderr = _run_search(capsys, flag, "   ")
        assert exit_code == 0
        assert stderr == ""
        assert {item["id"] for item in payload["results"]} == {9113, 9114, 9115, 9116}


@pytest.mark.parametrize("query", ["", "   ", "\t \n"])
def test_search_blank_query_cli_returns_invalid_arguments(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
    query: str,
) -> None:
    exit_code, payload, stderr = _run_search(capsys, query)
    assert exit_code == 2
    assert payload["ok"] is False
    assert payload["error"] == "invalid_arguments"
    assert stderr == ""


def test_search_rejects_unknown_severity(
    synced_index: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for severity in ("bogus", "hihg"):
        exit_code, payload, stderr = _run_search(capsys, "--severity", severity)
        assert exit_code == 2
        assert payload["ok"] is False
        assert payload["error"] == "invalid_arguments"
        assert stderr == ""


@pytest.mark.parametrize("flag", ["--field", "--journal"])
def test_search_long_filter_does_not_hit_sqlite_like_limit(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    value = "a" * 60_000
    exit_code, payload, stderr = _run_search(capsys, flag, value)
    assert exit_code == 0
    assert payload["ok"] is True
    assert payload["count"] == 0
    assert stderr == ""


@pytest.mark.parametrize("query", ["", "   ", "\t \n"])
def test_search_blank_query_direct_call_raises_value_error(
    synced_index: Path,
    query: str,
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        with pytest.raises(ValueError):
            searcher.search_findings(conn, query=query)
    finally:
        conn.close()


def _insert_search_row(
    conn: Any,
    finding_id: int,
    *,
    field: str = "oncology",
    journal: str = "Nature",
    title: str = "Bulk cancer study",
    summary: str = "cancer finding summary",
    created_at: str = "2026-01-01T00:00:00.000000Z",
) -> None:
    paper_key = f"PMC{bulk_pmcid(finding_id)}"
    conn.execute(
        "INSERT INTO papers (paper_key, pmcid, doi_normalized, title, journal, field, "
        "year, citations, has_correction, has_expression_of_concern, is_retracted, "
        "pubpeer_url, fetched_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?)",
        (
            paper_key,
            paper_key,
            f"10.1000/bulk-{finding_id}",
            title,
            journal,
            field,
            2026,
            1,
            "https://pubpeer.com/",
            created_at,
            created_at,
        ),
    )
    conn.execute(
        "INSERT INTO findings (id, paper_key, pmcid, doi_normalized, title, summary, "
        "issue_type, severity, conclusion_impact, impact_grade, impact_score, "
        "finding_url, created_at, fetched_at, tombstoned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            finding_id,
            paper_key,
            paper_key,
            f"10.1000/bulk-{finding_id}",
            title,
            summary,
            "data_duplication",
            "high",
            "minor",
            "B",
            10.0,
            f"https://audit.science/finding/{finding_id}",
            created_at,
            created_at,
        ),
    )
    conn.execute(
        "INSERT INTO findings_fts "
        "(rowid, finding_id, paper_title, finding_title, summary, journal, field) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (finding_id, str(finding_id), title, title, summary, journal, field),
    )


def bulk_pmcid(finding_id: int) -> int:
    return 80_000_000 + finding_id


def _sync_counts(conn: Any) -> None:
    conn.execute(
        "UPDATE sync_state SET local_active_total = ("
        "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
        ") WHERE singleton = 1"
    )


def test_search_unicode_casefold_and_filter_normalization(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        _insert_search_row(
            conn,
            95001,
            field="Épidémiologie",
            journal="ÉTUDES Cliniques",
        )
        _sync_counts(conn)
    finally:
        conn.close()

    for query_field in ("épidémiologie", "ÉPIDÉMIOLOGIE", "Épidémio"):
        exit_code, payload, _ = _run_search(capsys, "--field", query_field)
        assert exit_code == 0
        assert payload["filters"]["field"] == query_field
        assert 95001 in [item["id"] for item in payload["results"]]

    for query_journal in ("études", "ÉTUDES"):
        exit_code, payload, _ = _run_search(capsys, "--journal", query_journal)
        assert exit_code == 0
        assert 95001 in [item["id"] for item in payload["results"]]

    exit_code, payload, _ = _run_search(
        capsys, "--field", " \t ", "--journal", " \n", "--severity", "   "
    )
    assert exit_code == 0
    assert payload["filters"] == {
        "severity": None,
        "field": None,
        "journal": None,
        "year": None,
    }
    assert {item["id"] for item in payload["results"]} >= {9113, 9114, 9115, 9116, 95001}

    exit_code, payload, _ = _run_search(capsys, "--field", "  ONCOL  ")
    assert exit_code == 0
    assert payload["filters"]["field"] == "ONCOL"
    assert [item["id"] for item in payload["results"]] == [9114]

    exit_code, payload, _ = _run_search(capsys, "--severity", "  CRITICAL ")
    assert exit_code == 0
    assert payload["filters"]["severity"] == "critical"
    assert [item["id"] for item in payload["results"]] == [9113]


def test_search_reports_effective_sort(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload, _ = _run_search(capsys)
    assert exit_code == 0
    assert payload["sort"] == "newest"
    exit_code, explicit, _ = _run_search(capsys, "--sort", "newest")
    assert exit_code == 0
    assert [item["id"] for item in payload["results"]] == [
        item["id"] for item in explicit["results"]
    ]

    exit_code, payload, _ = _run_search(capsys, "--sort", "relevance")
    assert exit_code == 0
    assert payload["sort"] == "newest"

    exit_code, payload, _ = _run_search(capsys, "COVID-19", "--sort", "relevance")
    assert exit_code == 0
    assert payload["sort"] == "relevance"

    exit_code, payload, _ = _run_search(capsys, "--sort", "citations")
    assert exit_code == 0
    assert payload["sort"] == "citations"


def test_search_enforces_display_and_total_output_limits(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    long_text = "cancer " + ("長" * 100_000)
    try:
        for offset in range(100):
            _insert_search_row(
                conn,
                96000 + offset,
                field=long_text,
                journal=long_text,
                title=long_text,
                summary=long_text,
            )
        _sync_counts(conn)
    finally:
        conn.close()

    exit_code, payload, stderr = _run_search(capsys, "cancer", "--limit", "100")
    assert exit_code == 0
    assert stderr == ""
    serialized = json.dumps(payload, ensure_ascii=False)
    assert len(serialized) <= config.MAX_SEARCH_OUTPUT_CHARS
    assert len(json.dumps(payload, ensure_ascii=True)) <= config.MAX_SEARCH_OUTPUT_CHARS
    assert payload["count"] == 100
    assert len(payload["results"]) == 100
    assert payload["truncated"] is True
    assert "results[].summary" in payload["truncated_fields"]
    ids = [item["id"] for item in payload["results"]]
    assert len(set(ids)) == 100
    assert all(isinstance(item["id"], int) for item in payload["results"])
    for item in payload["results"]:
        for value in item.values():
            if isinstance(value, str):
                assert len(value) <= config.MAX_DISPLAY_TEXT_CHARS

    # Even if per-field display cap alone would exceed the total budget,
    # the dynamic budget fitter must shrink further without dropping rows or ids.
    monkeypatch.setattr(config, "MAX_DISPLAY_TEXT_CHARS", 100_000)
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        direct = searcher.search_findings(conn, query="cancer", limit=100)
    finally:
        conn.close()
    assert direct["count"] == 100
    assert len(direct["results"]) == 100
    assert direct["truncated"] is True
    assert len(json.dumps(direct, ensure_ascii=False)) <= config.MAX_SEARCH_OUTPUT_CHARS
