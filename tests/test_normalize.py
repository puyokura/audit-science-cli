from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config
from audit_science.normalize import (
    InvalidInputError,
    extract_identifiers,
    normalize_doi,
    normalize_pmcid,
    read_input_text,
)


def test_normalize_doi_variants() -> None:
    assert normalize_doi("https://doi.org/10.1038/S41586-020-00001.") == "10.1038/s41586-020-00001"
    assert normalize_doi("http://dx.doi.org/10.1038/ABC") == "10.1038/abc"
    assert normalize_doi("doi: 10.1038/ABC") == "10.1038/abc"
    assert normalize_doi("DOI:10.1038/ABC") == "10.1038/abc"
    assert normalize_doi("  10.1000%2Fabc  ") == "10.1000/abc"
    assert normalize_doi("10.1000/abc,") == "10.1000/abc"
    assert normalize_doi("10.1000/abc;") == "10.1000/abc"
    assert normalize_doi("10.1000/abc]") == "10.1000/abc"
    assert normalize_doi("10.1000/abc}") == "10.1000/abc"
    assert normalize_doi("10.1000/abc>") == "10.1000/abc"
    assert normalize_doi("10.1000/abc'") == "10.1000/abc"
    assert normalize_doi('10.1000/abc"') == "10.1000/abc"
    assert normalize_doi("10.1000/abc(1)") == "10.1000/abc(1)"
    assert normalize_doi("10.1000/abc(1)).") == "10.1000/abc(1)"


def test_normalize_doi_rejects_invalid_and_keeps_versions_distinct() -> None:
    assert normalize_doi("10.12/abc") is None
    assert normalize_doi("not a doi") is None
    assert normalize_doi("https://example.com/10.1000/abc") is None
    assert normalize_doi("") is None
    preprint = normalize_doi("10.1101/2020.01.01.123456")
    published = normalize_doi("10.1038/s41586-020-00001")
    assert preprint is not None and published is not None
    assert preprint != published
    v1 = normalize_doi("10.1101/2020.01.01.123456v1")
    v2 = normalize_doi("10.1101/2020.01.01.123456v2")
    assert v1 is not None and v2 is not None
    assert v1 != v2


@pytest.mark.parametrize(
    "text",
    [
        "[10.1038/s41586-024-08465-y](https://doi.org/10.1038/s41586-024-08465-y)",
        "`10.1038/s41586-024-08465-y`",
        "https://doi.org/10.1038/s41586-024-08465-y?foo=bar#sec1",
        "- 10.1038/s41586-024-08465-y:",
    ],
)
def test_extract_doi_normalizes_markup_and_url_variants(text: str) -> None:
    items = extract_identifiers(text, "input.md")
    assert len(items) == 1
    assert items[0].identifier_type == "doi"
    assert items[0].normalized == "10.1038/s41586-024-08465-y"
    assert len(items[0].locations) == (2 if text.startswith("[10.1038") else 1)


def test_extract_doi_variants_deduplicate_to_one_identifier() -> None:
    text = "\n".join(
        [
            "[10.1038/s41586-024-08465-y](https://doi.org/10.1038/s41586-024-08465-y)",
            "`10.1038/s41586-024-08465-y`",
            "https://doi.org/10.1038/s41586-024-08465-y?foo=bar#sec1",
            "- 10.1038/s41586-024-08465-y:",
        ]
    )
    items = extract_identifiers(text, "input.md")
    assert len(items) == 1
    assert items[0].normalized == "10.1038/s41586-024-08465-y"


def test_normalize_pmcid_variants() -> None:
    assert normalize_pmcid("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1234567/") == "PMC1234567"
    assert normalize_pmcid("https://pmc.ncbi.nlm.nih.gov/articles/pmc1234567/") == "PMC1234567"
    assert normalize_pmcid(" pmc1234567/ ") == "PMC1234567"
    assert normalize_pmcid("PMC1234567") == "PMC1234567"
    assert normalize_pmcid("PMC") is None
    assert normalize_pmcid("PMCabc") is None
    assert normalize_pmcid("1234567") is None


def test_extract_markdown_and_bibtex_locations(fixtures_dir: Path) -> None:
    markdown_path = fixtures_dir / "sample_draft.md"
    markdown_text, markdown_name = read_input_text(str(markdown_path))
    markdown_ids = {
        (item.identifier_type, item.normalized): item
        for item in extract_identifiers(markdown_text, markdown_name)
    }

    example = markdown_ids[("doi", "10.1038/s41586-020-00001")]
    assert len(example.locations) == 3
    assert example.locations == [
        {
            "file": str(markdown_path),
            "line": 3,
            "raw": "https://doi.org/10.1038/s41586-020-00001",
        },
        {
            "file": str(markdown_path),
            "line": 4,
            "raw": "doi:10.1038/s41586-020-00001.",
        },
        {
            "file": str(markdown_path),
            "line": 9,
            "raw": "10.1038/s41586-020-00001",
        },
    ]

    pmcid = markdown_ids[("pmcid", "PMC1234567")]
    assert pmcid.locations == [
        {
            "file": str(markdown_path),
            "line": 7,
            "raw": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1234567/",
        },
        {
            "file": str(markdown_path),
            "line": 9,
            "raw": "PMC1234567",
        },
    ]

    encoded = markdown_ids[("doi", "10.1000/attention.0001")]
    assert encoded.locations[0]["line"] == 6
    assert "10.1000%2Fattention.0001" in encoded.locations[0]["raw"]
    assert ("doi", "10.1038/s41586-024-08465-y") in markdown_ids
    assert len(markdown_ids) == 5

    bib_path = fixtures_dir / "sample_refs.bib"
    bib_text, bib_name = read_input_text(str(bib_path))
    bib_ids = {
        (item.identifier_type, item.normalized): item
        for item in extract_identifiers(bib_text, bib_name)
    }
    assert len(bib_ids) == 4
    assert bib_ids[("doi", "10.1038/s41586-020-00001")].locations == [
        {"file": str(bib_path), "line": 3, "raw": "10.1038/s41586-020-00001"}
    ]
    assert bib_ids[("pmcid", "PMC1234567")].locations == [
        {"file": str(bib_path), "line": 4, "raw": "PMC1234567"}
    ]
    assert bib_ids[("doi", "10.1038/s41586-024-08465-y")].locations == [
        {
            "file": str(bib_path),
            "line": 10,
            "raw": "https://doi.org/10.1038/s41586-024-08465-y",
        }
    ]
    assert bib_ids[("doi", "10.1000/attention.0001")].locations == [
        {"file": str(bib_path), "line": 11, "raw": "doi:10.1000/attention.0001."}
    ]


def test_input_file_errors_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(tmp_path / "index.db"))

    missing = tmp_path / "missing.md"
    assert cli.main(["check", "--file", str(missing)]) == 2
    missing_payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert missing_payload["ok"] is False
    assert missing_payload["error"] == "invalid_input"

    binary = tmp_path / "binary.bin"
    binary.write_bytes(b"\x00\x01\x02binary")
    assert cli.main(["check", "--file", str(binary)]) == 2
    binary_payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert binary_payload["error"] == "invalid_input"

    oversized = tmp_path / "oversized.txt"
    oversized.write_bytes(b"a" * (config.MAX_INPUT_FILE_BYTES + 1))
    assert cli.main(["check", "--file", str(oversized)]) == 2
    oversized_payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert oversized_payload["error"] == "input_too_large"
    assert oversized_payload["ok"] is False


@pytest.mark.parametrize("error", [PermissionError("denied"), IsADirectoryError("is a directory")])
def test_read_input_text_converts_oserror_to_invalid_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
) -> None:
    target = tmp_path / "input.txt"
    target.write_text("10.1000/abc\n", encoding="utf-8")

    def raise_oserror(self: Path) -> bytes:
        raise error

    monkeypatch.setattr(Path, "read_bytes", raise_oserror)
    with pytest.raises(InvalidInputError):
        read_input_text(str(target))


def test_fixture_json_loads(fixture_json: Callable[[str], Any]) -> None:
    data = fixture_json("stats_overview.json")
    assert data["confirmed_findings"] == 4633
