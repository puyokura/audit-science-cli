from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db
from audit_science.checker import check_identifiers
from audit_science.models import IdentifierInput, Location


def _run_check(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    exit_code = cli.main(["check", *args])
    captured = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured.out)
    return exit_code, payload, captured.err


def _set_snapshot_age(db_path: Path, hours: float) -> None:
    snapshot = config.iso_from_datetime(config.utc_now() - timedelta(hours=hours))
    conn = db.open_db(db_path)
    assert conn is not None
    try:
        conn.execute(
            "UPDATE sync_state SET snapshot_as_of = ?, last_sync_finished_at = ? "
            "WHERE singleton = 1",
            (snapshot, snapshot),
        )
    finally:
        conn.close()


def test_check_three_layer_output_and_verbose(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload, stderr = _run_check(
        capsys,
        "--doi",
        "10.1038/s41586-020-00001",
        "--pmcid",
        "PMC7654321",
        "--doi",
        "not-a-doi",
        "--pmcid",
        "PMC1234567",
        "--doi",
        "10.1000/none.0001",
    )
    assert exit_code == 0
    assert stderr == ""
    assert payload["ok"] is True
    assert payload["coverage"] == "public_list_snapshot_as_of"
    assert payload["freshness"] == "fresh"
    assert payload["stale_index"] is False
    assert isinstance(payload["index_age_hours"], float)
    assert payload["scope_note"] == config.SCOPE_NOTE
    assert payload["untrusted_external_data"] is True
    assert payload["safety_note"] == config.SAFETY_NOTE
    assert payload["summary"] == {
        "total_checked": 5,
        "hits_count": 3,
        "attention_count": 1,
        "no_public_finding_count": 1,
    }
    assert len(payload["hits"]) == 3
    assert len(payload["attention"]) == 1
    assert "results" not in payload

    doi_hit = next(
        item for item in payload["hits"] if item["identifier"] == "10.1038/s41586-020-00001"
    )
    assert doi_hit["identifier_type"] == "doi"
    assert doi_hit["status"] == "finding_present"
    assert doi_hit["locations"] == []
    assert doi_hit["paper"] == {
        "pmcid": "PMC1234567",
        "doi": "10.1038/s41586-020-00001",
        "title": "Example Study",
        "journal": "Nature",
        "year": 2020,
        "has_correction": False,
        "has_expression_of_concern": False,
        "is_retracted": False,
        "pubpeer_url": "https://pubpeer.com/publications/EXAMPLE",
    }
    assert doi_hit["findings"] == [
        {
            "id": 9114,
            "title": "Duplicated data series in Figure 2",
            "summary": "Figure 2 panels overlap across treatment groups.",
            "severity": "high",
            "issue_type": "data_duplication",
            "conclusion_impact": "undermines_key_figure",
            "impact_grade": "B",
            "finding_url": "https://audit.science/finding/9114",
        }
    ]

    invalid = payload["attention"][0]
    assert invalid["identifier"] == "not-a-doi"
    assert invalid["identifier_type"] == "doi"
    assert invalid["status"] == "invalid_identifier"
    assert invalid["note"] == "Not a valid DOI."

    exit_code, verbose_payload, _ = _run_check(
        capsys,
        "--verbose",
        "--doi",
        "10.1038/s41586-020-00001",
        "--pmcid",
        "PMC7654321",
        "--doi",
        "not-a-doi",
        "--pmcid",
        "PMC1234567",
        "--doi",
        "10.1000/none.0001",
    )
    assert exit_code == 0
    assert verbose_payload["untrusted_external_data"] is True
    assert verbose_payload["safety_note"] == config.SAFETY_NOTE
    assert len(verbose_payload["results"]) == 5
    statuses = [item["status"] for item in verbose_payload["results"]]
    assert statuses.count("finding_present") == 3
    assert statuses.count("invalid_identifier") == 1
    assert statuses.count("no_public_finding_as_of") == 1


def test_check_file_extraction_merge_and_pmcid_null(
    synced_index: Path,
    fixtures_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    draft = fixtures_dir / "sample_draft.md"
    exit_code, payload, _ = _run_check(capsys, "--file", str(draft))
    assert exit_code == 0
    assert payload["summary"] == {
        "total_checked": 5,
        "hits_count": 5,
        "attention_count": 0,
        "no_public_finding_count": 0,
    }
    battery = next(
        item for item in payload["hits"] if item["identifier"] == "10.1038/s41586-024-08465-y"
    )
    assert battery["paper"]["pmcid"] is None
    assert battery["paper"]["doi"] == "10.1038/s41586-024-08465-y"
    assert battery["findings"][0]["id"] == 9113
    assert battery["locations"] == [
        {"file": str(draft), "line": 8, "raw": "doi:10.1038/s41586-024-08465-y"}
    ]
    example = next(
        item for item in payload["hits"] if item["identifier"] == "10.1038/s41586-020-00001"
    )
    assert len(example["locations"]) == 3
    assert example["locations"][1] == {
        "file": str(draft),
        "line": 4,
        "raw": "doi:10.1038/s41586-020-00001.",
    }
    pmcid = next(item for item in payload["hits"] if item["identifier"] == "PMC1234567")
    assert len(pmcid["locations"]) == 2

    bib = fixtures_dir / "sample_refs.bib"
    exit_code, bib_payload, _ = _run_check(capsys, "--file", str(bib))
    assert exit_code == 0
    assert bib_payload["summary"]["total_checked"] == 4
    assert bib_payload["summary"]["hits_count"] == 4


def test_check_tombstoned_had_previous_record(
    tombstoned_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload, _ = _run_check(
        capsys,
        "--pmcid",
        "PMC7654321",
        "--doi",
        "10.1000/none.0001",
    )
    assert exit_code == 0
    assert payload["summary"] == {
        "total_checked": 2,
        "hits_count": 0,
        "attention_count": 1,
        "no_public_finding_count": 1,
    }
    assert payload["hits"] == []
    assert len(payload["attention"]) == 1
    attention = payload["attention"][0]
    assert attention["identifier"] == "PMC7654321"
    assert attention["identifier_type"] == "pmcid"
    assert attention["status"] == "no_public_finding_as_of"
    assert attention["had_previous_record"] is True
    assert "false positive" in attention["note"]
    assert attention["locations"] == []

    exit_code, payload, _ = _run_check(capsys, "--doi", "10.1000/attention.0001")
    assert exit_code == 0
    assert payload["summary"]["attention_count"] == 1
    assert payload["attention"][0]["had_previous_record"] is True


def test_check_freshness_two_stage_boundaries(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_snapshot_age(synced_index, 1.0)
    exit_code, payload, _ = _run_check(capsys, "--doi", "10.1038/s41586-020-00001")
    assert exit_code == 0
    assert payload["freshness"] == "fresh"
    assert payload["stale_index"] is False
    assert payload["hits"][0]["status"] == "finding_present"
    assert payload["index_age_hours"] < 2

    _set_snapshot_age(synced_index, 25.0)
    exit_code, payload, _ = _run_check(capsys, "--doi", "10.1038/s41586-020-00001")
    assert exit_code == 0
    assert payload["freshness"] == "warn"
    assert payload["stale_index"] is False
    assert len(payload["hits"]) == 1

    _set_snapshot_age(synced_index, 169.0)
    exit_code, payload, _ = _run_check(
        capsys,
        "--doi",
        "10.1038/s41586-020-00001",
        "--doi",
        "10.1000/none.0001",
    )
    assert exit_code == 0
    assert payload["freshness"] == "stale_index"
    assert payload["stale_index"] is True
    assert payload["index_age_hours"] > 168
    assert payload["hits"] == []
    assert payload["summary"] == {
        "total_checked": 2,
        "hits_count": 0,
        "attention_count": 1,
        "no_public_finding_count": 1,
    }
    stale_entry = payload["attention"][0]
    assert stale_entry["status"] == "stale_finding_unverified"
    assert stale_entry["identifier"] == "10.1038/s41586-020-00001"
    assert stale_entry["paper"]["title"] == "Example Study"
    assert stale_entry["findings"][0]["id"] == 9114
    assert "stale" in stale_entry["note"].lower()


def test_check_unsynced_guard_does_not_touch_network(
    db_env: Path,
    audit_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", str(audit_server.base_url))
    exit_code, payload, _ = _run_check(capsys, "--doi", "10.1038/s41586-020-00001")
    assert exit_code == 2
    assert payload == {
        "ok": False,
        "error": "index_not_ready",
        "message": "Local index has not been synced yet.",
        "hint": "Run 'audit-science sync-index' to build the local index.",
        "details": {},
    }
    assert audit_server.requests == []
    assert not db_env.exists()


def test_check_duplicate_invalid_identifiers_are_collapsed(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload, _ = _run_check(capsys, "--doi", "bad", "--doi", "bad")
    assert exit_code == 0
    assert payload["summary"] == {
        "total_checked": 1,
        "hits_count": 0,
        "attention_count": 1,
        "no_public_finding_count": 0,
    }
    assert len(payload["attention"]) == 1

    exit_code, payload, _ = _run_check(capsys, "--doi", "bad", "--doi", "worse", "--pmcid", "bad")
    assert exit_code == 0
    assert payload["summary"]["total_checked"] == 3
    assert payload["summary"]["attention_count"] == 3
    assert {item["identifier"] for item in payload["attention"]} == {"bad", "worse"}


def test_check_preserves_metadata_for_multiple_papers_sharing_doi(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO papers (paper_key, pmcid, doi_normalized, title, journal, field, "
            "year, citations, has_correction, has_expression_of_concern, is_retracted, "
            "pubpeer_url, fetched_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "PMC9999999",
                "PMC9999999",
                "10.1038/s41586-020-00001",
                "Second Version",
                "Journal",
                "oncology",
                2020,
                1,
                0,
                0,
                1,
                "https://pubpeer.com/publications/SECOND",
                "2026-01-01T00:00:00.000000Z",
                "2026-01-01T00:00:00.000000Z",
            ),
        )
        conn.execute(
            "INSERT INTO findings (id, paper_key, pmcid, doi_normalized, title, summary, "
            "issue_type, severity, conclusion_impact, impact_grade, impact_score, "
            "finding_url, created_at, fetched_at, tombstoned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                9999,
                "PMC9999999",
                "PMC9999999",
                "10.1038/s41586-020-00001",
                "Second finding",
                "Second paper finding",
                "data_duplication",
                "high",
                "minor",
                "C",
                20.0,
                "https://audit.science/finding/9999",
                None,
                "2026-01-01T00:00:00.000000Z",
            ),
        )
        conn.execute(
            "INSERT INTO findings_fts "
            "(rowid, finding_id, paper_title, finding_title, summary, journal, field) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                9999,
                "9999",
                "Second Version",
                "Second finding",
                "Second paper finding",
                "Journal",
                "oncology",
            ),
        )
        conn.execute(
            "UPDATE sync_state SET local_active_total = ("
            "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
            ") WHERE singleton = 1"
        )
    finally:
        conn.close()

    exit_code, payload, _ = _run_check(capsys, "--doi", "10.1038/s41586-020-00001")
    assert exit_code == 0
    assert len(payload["hits"]) == 2
    pmcids = {hit["paper"]["pmcid"] for hit in payload["hits"]}
    assert pmcids == {"PMC1234567", "PMC9999999"}
    second = next(hit for hit in payload["hits"] if hit["paper"]["pmcid"] == "PMC9999999")
    assert second["paper"]["is_retracted"] is True
    assert second["paper"]["pubpeer_url"] == "https://pubpeer.com/publications/SECOND"
    assert second["findings"][0]["id"] == 9999
    assert payload["summary"]["total_checked"] == 1
    assert payload["summary"]["hits_count"] == 2


def test_check_caps_locations_per_identifier_and_marks_truncation(
    synced_index: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    refs = tmp_path / "many_refs.md"
    refs.write_text("10.1038/s41586-020-00001\n" * 150, encoding="utf-8")
    exit_code, payload, stderr = _run_check(capsys, "--file", str(refs), "--verbose")
    assert exit_code == 0
    assert stderr == ""
    assert payload["truncated"] is True
    assert payload["locations_truncated"] is True
    assert payload["identifiers_truncated"] is False
    assert len(payload["hits"]) == 1
    hit = payload["hits"][0]
    assert len(hit["locations"]) == config.MAX_LOCATIONS_PER_IDENTIFIER
    assert hit["locations_truncated"] is True
    assert payload["results"][0]["locations"] == hit["locations"]
    assert len(json.dumps(payload, ensure_ascii=False)) < 100_000


def test_check_caps_locations_when_merging_files(
    synced_index: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("10.1038/s41586-020-00001\n" * 60, encoding="utf-8")
    second.write_text("10.1038/s41586-020-00001\n" * 60, encoding="utf-8")
    exit_code, payload, _ = _run_check(
        capsys,
        "--file",
        str(first),
        "--file",
        str(second),
    )
    assert exit_code == 0
    hit = payload["hits"][0]
    assert len(hit["locations"]) == config.MAX_LOCATIONS_PER_IDENTIFIER
    assert hit["locations_truncated"] is True
    assert payload["locations_truncated"] is True
    assert payload["summary"]["total_checked"] == 1


def test_check_caps_total_identifiers(
    synced_index: Path,
) -> None:
    conn = db.open_db(synced_index, create=False)
    assert conn is not None
    try:
        total = config.MAX_CHECK_IDENTIFIERS + 7
        inputs = [
            IdentifierInput(
                identifier_type="doi",
                raw=f"10.1000/no-match-{index}",
                normalized=f"10.1000/no-match-{index}",
                locations=[],
            )
            for index in range(total)
        ]
        payload = check_identifiers(conn, inputs)
    finally:
        conn.close()
    assert payload["truncated"] is True
    assert payload["identifiers_truncated"] is True
    assert payload["locations_truncated"] is False
    assert payload["summary"]["total_checked"] == config.MAX_CHECK_IDENTIFIERS
    assert payload["summary"]["no_public_finding_count"] == config.MAX_CHECK_IDENTIFIERS
    assert payload["summary"]["skipped_count"] == 7


def test_check_enforces_total_limit_with_many_locations(
    synced_index: Path,
) -> None:
    conn = db.open_db(synced_index, create=False)
    assert conn is not None
    try:
        inputs = []
        for index in range(120):
            locations: list[Location] = [
                {"file": "f" * 200, "line": line, "raw": "r" * 100}
                for line in range(config.MAX_LOCATIONS_PER_IDENTIFIER)
            ]
            inputs.append(
                IdentifierInput(
                    identifier_type="doi",
                    raw="invalid-" + "x" * 200 + str(index),
                    normalized=None,
                    locations=locations,
                )
            )
        payload = check_identifiers(conn, inputs, verbose=True)
    finally:
        conn.close()
    assert payload["truncated"] is True
    assert len(json.dumps(payload, ensure_ascii=True)) <= config.MAX_CHECK_OUTPUT_CHARS
    assert payload["summary"]["attention_count"] == 120
    assert len(payload["attention"]) == 120


def test_check_enforces_display_and_total_output_limits(
    synced_index: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = db.open_db(synced_index)
    assert conn is not None
    long_title = "Title " + ("あ" * 100_000)
    long_summary = "Summary " + ("い" * 100_000)
    long_journal = "Journal " + ("う" * 100_000)
    dois: list[str] = []
    try:
        for index in range(100):
            finding_id = 97000 + index
            paper_key = f"PMC{90_000_000 + finding_id}"
            doi = f"10.1000/bulk-check-{index}"
            dois.append(doi)
            conn.execute(
                "INSERT INTO papers (paper_key, pmcid, doi_normalized, title, journal, "
                "field, year, citations, has_correction, has_expression_of_concern, "
                "is_retracted, pubpeer_url, fetched_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'oncology', 2026, 1, 0, 0, 0, "
                "'https://pubpeer.com/', ?, ?)",
                (
                    paper_key,
                    paper_key,
                    doi,
                    long_title,
                    long_journal,
                    "2026-01-01T00:00:00.000000Z",
                    "2026-01-01T00:00:00.000000Z",
                ),
            )
            conn.execute(
                "INSERT INTO findings (id, paper_key, pmcid, doi_normalized, title, "
                "summary, issue_type, severity, conclusion_impact, impact_grade, "
                "impact_score, finding_url, created_at, fetched_at, tombstoned_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'data_duplication', 'high', 'minor', 'B', "
                "10.0, ?, '2026-01-01T00:00:00.000000Z', "
                "'2026-01-01T00:00:00.000000Z', NULL)",
                (
                    finding_id,
                    paper_key,
                    paper_key,
                    doi,
                    long_title,
                    long_summary,
                    f"https://audit.science/finding/{finding_id}",
                ),
            )
            conn.execute(
                "INSERT INTO findings_fts "
                "(rowid, finding_id, paper_title, finding_title, summary, journal, field) "
                "VALUES (?, ?, ?, ?, ?, ?, 'oncology')",
                (finding_id, str(finding_id), long_title, long_title, long_summary, long_journal),
            )
        conn.execute(
            "UPDATE sync_state SET local_active_total = ("
            "SELECT COUNT(*) FROM findings WHERE tombstoned_at IS NULL"
            ") WHERE singleton = 1"
        )
    finally:
        conn.close()

    args = ["--verbose"]
    for doi in dois:
        args.extend(["--doi", doi])
    exit_code, payload, stderr = _run_check(capsys, *args)
    assert exit_code == 0
    assert stderr == ""
    assert len(json.dumps(payload, ensure_ascii=False)) <= config.MAX_CHECK_OUTPUT_CHARS
    assert len(json.dumps(payload, ensure_ascii=True)) <= config.MAX_CHECK_OUTPUT_CHARS
    assert payload["truncated"] is True
    assert payload["truncated_fields"]
    assert len(payload["hits"]) == 100
    assert payload["summary"]["hits_count"] == 100
    assert len(payload["results"]) == 100
    assert all(item["status"] == "finding_present" for item in payload["results"])
    assert all(
        set(item) == {"identifier", "identifier_type", "status"} for item in payload["results"]
    )
    for hit in payload["hits"]:
        assert len(hit["paper"]["title"]) <= config.MAX_DISPLAY_TEXT_CHARS
        assert len(hit["findings"][0]["summary"]) <= config.MAX_DISPLAY_TEXT_CHARS
        assert hit["truncated"] is True

    # Force budget-driven secondary reduction below MAX_DISPLAY_TEXT_CHARS.
    monkeypatch.setattr(config, "MAX_CHECK_OUTPUT_CHARS", 300_000)
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        inputs = [
            IdentifierInput(
                identifier_type="doi",
                raw=doi,
                normalized=doi,
                locations=[],
            )
            for doi in dois
        ]
        compact = check_identifiers(conn, inputs, verbose=True)
    finally:
        conn.close()
    assert compact["truncated"] is True
    assert len(compact["hits"]) == 100
    assert len(compact["summary"].values()) >= 4
    assert len(json.dumps(compact, ensure_ascii=False)) <= 300_000
    assert len(json.dumps(compact, ensure_ascii=True)) <= 300_000


# --- Issue #95: reject unknown identifier_type ---


@pytest.mark.parametrize("identifier_type", ["pmid", "PMCID", "DOI", "isbn", ""])
@pytest.mark.parametrize("normalized", [None, "PMC1234567"])
def test_check_identifiers_rejects_unknown_identifier_type(
    synced_index: Path, identifier_type: str, normalized: str | None
) -> None:
    conn = db.open_db(synced_index, create=False)
    assert conn is not None
    try:
        inputs = [
            IdentifierInput(
                identifier_type="doi",
                raw="10.1038/s41586-020-00001",
                normalized="10.1038/s41586-020-00001",
                locations=[],
            ),
            IdentifierInput(
                identifier_type=identifier_type,
                raw="12345",
                normalized=normalized,
                locations=[],
            ),
        ]
        with pytest.raises(ValueError, match="identifier_type"):
            check_identifiers(conn, inputs)
    finally:
        conn.close()
