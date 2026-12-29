from __future__ import annotations

import io
import json
import os
import sys
import time
from collections.abc import Callable
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from audit_science import cli, config, db
from audit_science.normalize import (
    InputTooLargeError,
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
    db_path = tmp_path / "index.db"
    conn = db.open_db(db_path)
    assert conn is not None
    conn.execute(
        "UPDATE sync_state SET coverage = 'public_list_snapshot_as_of', snapshot_as_of = ? "
        "WHERE singleton = 1",
        (config.utc_now_iso(),),
    )
    conn.close()
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))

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

    invalid_utf16 = tmp_path / "invalid_utf16.txt"
    invalid_utf16.write_bytes(b"\xff\xfe\x00")
    assert cli.main(["check", "--file", str(invalid_utf16)]) == 2
    invalid_payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert invalid_payload["error"] == "invalid_input"


@pytest.mark.parametrize("error", [PermissionError("denied"), IsADirectoryError("is a directory")])
def test_read_input_text_converts_oserror_to_invalid_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
) -> None:
    target = tmp_path / "input.txt"
    target.write_text("10.1000/abc\n", encoding="utf-8")

    def raise_oserror(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(Path, "open", raise_oserror)
    with pytest.raises(InvalidInputError):
        read_input_text(str(target))


def test_read_input_text_bounds_read_and_converts_stdin_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "input.txt"
    target.write_text("10.1000/abc\n", encoding="utf-8")
    requested: list[int] = []

    class FakeFile:
        def __enter__(self) -> FakeFile:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            requested.append(size)
            return b"x" * (config.MAX_INPUT_FILE_BYTES + 1)

    def fake_open(self: Path, *args: Any, **kwargs: Any) -> FakeFile:
        return FakeFile()

    monkeypatch.setattr(Path, "open", fake_open)
    with pytest.raises(InputTooLargeError):
        read_input_text(str(target))
    assert requested == [config.MAX_INPUT_FILE_BYTES + 1]

    class BrokenStdin:
        def __init__(self) -> None:
            self.buffer = self

        def read(self, size: int = -1) -> bytes:
            raise OSError("pipe broken")

    monkeypatch.setattr(sys, "stdin", BrokenStdin())
    with pytest.raises(InvalidInputError):
        read_input_text("-")


def test_fixture_json_loads(fixture_json: Callable[[str], Any]) -> None:
    data = fixture_json("stats_overview.json")
    assert data["confirmed_findings"] == 4633


def test_extract_doi_additional_markup_and_boundaries() -> None:
    text = "\n".join(
        [
            "**10.1038/s41586-020-00001**",
            "論文10.1038/a。また10.1038/b、および（10.1000/c）。",
            "10.1038/s41586-020-00001,PMC1234567",
            "10.1038/a,10.1038/b",
            "10.1002/(SICI)1097-0142(1999)85:1<1::AID-CNCR1>3.0.CO;2-X",
            "https://europepmc.org/article/PMC/PMC1234567",
            "10.1000/foo\x1b[31mbar",
            "10.1000/foo)bar(",
        ]
    )
    items = extract_identifiers(text, "refs.md")
    by_key = {(item.identifier_type, item.normalized): item for item in items}

    bold_and_comma = by_key[("doi", "10.1038/s41586-020-00001")]
    assert [loc["line"] for loc in bold_and_comma.locations] == [1, 3]
    assert ("doi", "10.1038/a") in by_key
    assert ("doi", "10.1038/b") in by_key
    assert ("doi", "10.1000/c") in by_key
    assert ("pmcid", "PMC1234567") in by_key
    assert (
        "doi",
        "10.1002/(sici)1097-0142(1999)85:1<1::aid-cncr1>3.0.co;2-x",
    ) in by_key
    assert all("foo" not in (item.normalized or "") for item in items)


def test_normalize_direct_url_bom_query_and_control() -> None:
    assert (
        normalize_doi("https://www.doi.org/10.1038/S41586-020-00001") == "10.1038/s41586-020-00001"
    )
    assert normalize_doi("\ufeff10.1038/S41586-020-00001") == "10.1038/s41586-020-00001"
    assert (
        normalize_doi("https://doi.org/10.1038/S41586-020-00001?foo=bar#sec1")
        == "10.1038/s41586-020-00001"
    )
    assert normalize_doi("10.1000/foo\x1b[31mbar") is None
    assert normalize_doi("10.1000/foo)bar(") is None
    assert (
        normalize_pmcid("https://pmc.ncbi.nlm.nih.gov/articles/PMC1234567/?report=classic")
        == "PMC1234567"
    )
    assert normalize_pmcid("\ufeffpmc1234567") == "PMC1234567"


def test_read_utf16_and_utf8_bom_files(tmp_path: Path) -> None:
    utf16_path = tmp_path / "refs_utf16.txt"
    utf16_path.write_bytes("10.1038/s41586-020-00001\nPMC1234567\n".encode("utf-16"))
    text, _ = read_input_text(str(utf16_path))
    items = extract_identifiers(text, str(utf16_path))
    assert {(item.identifier_type, item.normalized) for item in items} == {
        ("doi", "10.1038/s41586-020-00001"),
        ("pmcid", "PMC1234567"),
    }

    utf8_bom_path = tmp_path / "refs_bom.txt"
    utf8_bom_path.write_bytes(b"\xef\xbb\xbf10.1038/s41586-020-00001\n")
    text_bom, _ = read_input_text(str(utf8_bom_path))
    bom_items = extract_identifiers(text_bom, str(utf8_bom_path))
    assert bom_items[0].normalized == "10.1038/s41586-020-00001"


def test_extract_pmcid_before_doi_and_overlap() -> None:
    text = "\n".join(
        [
            "PMC1234567 10.1038/s41586-020-00001",
            "See PMC1234567 (doi:10.1038/s41586-020-00001)",
            "10.1000/PMC1234567",
        ]
    )
    items = extract_identifiers(text, "refs.md")
    by_key = {(item.identifier_type, item.normalized): item for item in items}
    pmcid = by_key[("pmcid", "PMC1234567")]
    assert [location["line"] for location in pmcid.locations] == [1, 2]
    doi = by_key[("doi", "10.1038/s41586-020-00001")]
    assert [location["line"] for location in doi.locations] == [1, 2]
    inside_doi = by_key[("doi", "10.1000/pmc1234567")]
    assert [location["line"] for location in inside_doi.locations] == [3]


def test_extract_html_tags_and_trailing_bang() -> None:
    text = "\n".join(
        [
            "<doi>10.1038/s41586-020-00001</doi>",
            "<p>See 10.1038/s41586-020-00001</p>",
            '<a href="https://doi.org/10.1038/s41586-020-00001">10.1038/s41586-020-00001</a>',
            "Check 10.1038/s41586-020-00001!",
        ]
    )
    items = extract_identifiers(text, "refs.html")
    assert len(items) == 1
    assert items[0].identifier_type == "doi"
    assert items[0].normalized == "10.1038/s41586-020-00001"
    assert [location["line"] for location in items[0].locations] == [1, 2, 3, 3, 4]
    assert all("</" not in location["raw"] for location in items[0].locations)


def test_normalize_doi_trailing_slash_and_double_prefix() -> None:
    assert normalize_doi("https://doi.org/10.1038/s41586-020-00001/") == "10.1038/s41586-020-00001"
    assert (
        normalize_doi("doi:https://doi.org/10.1038/s41586-020-00001") == "10.1038/s41586-020-00001"
    )
    assert normalize_doi("doi:doi:10.1038/s41586-020-00001") == "10.1038/s41586-020-00001"


def test_normalize_pmcid_strips_leading_zeroes_and_rejects_zero() -> None:
    assert normalize_pmcid("PMC04331745") == "PMC4331745"
    assert normalize_pmcid("PMC000123") == "PMC123"
    assert normalize_pmcid("PMC0") is None
    assert normalize_pmcid("PMC0000") is None
    items = extract_identifiers("PMC04331745 PMC4331745 PMC000123", "refs.txt")
    by_key = {(item.identifier_type, item.normalized): item for item in items}
    assert ("pmcid", "PMC4331745") in by_key
    assert ("pmcid", "PMC123") in by_key
    assert len(by_key[("pmcid", "PMC4331745")].locations) == 2


def test_extract_semicolon_separated_doi_and_pmcid() -> None:
    items = extract_identifiers(
        "10.1038/x;PMC123\n10.1038/x; PMC123\n"
        "10.1002/(SICI)1097-0142(1999)85:1<1::AID-CNCR1>3.0.CO;2-X",
        "refs.txt",
    )
    by_key = {(item.identifier_type, item.normalized): item for item in items}
    assert ("doi", "10.1038/x") in by_key
    assert ("pmcid", "PMC123") in by_key
    assert len(by_key[("pmcid", "PMC123")].locations) == 2
    assert ("doi", "10.1002/(sici)1097-0142(1999)85:1<1::aid-cncr1>3.0.co;2-x") in by_key


def test_normalize_rejects_non_ascii_digits_and_format_characters() -> None:
    assert normalize_doi("10.１２３４/foo") is None
    assert normalize_doi("10.١٢٣٤/foo") is None
    assert normalize_doi("10.1000/foo\u200bbar") is None
    assert normalize_doi("10.1000/foo\ufeff") is None
    assert normalize_pmcid("PMC１２３４５") is None
    assert normalize_pmcid("PMC١٢٣٤٥") is None
    items = extract_identifiers(
        "10.１２３４/foo 10.١٢٣٤/foo 10.1000/foo\u200bbar PMC１２３４５ PMC١٢٣٤٥",
        "refs.txt",
    )
    assert items == []


def test_extract_identifiers_large_single_line_is_fast() -> None:
    dois = " ".join(f"10.1000/d{i}" for i in range(5000))
    pmcids = " ".join(f"PMC{i + 1}" for i in range(5000))
    line = dois + " " + pmcids
    start = time.perf_counter()
    items = extract_identifiers(line, "large.txt")
    elapsed = time.perf_counter() - start
    assert len(items) == 10_000
    assert elapsed < 0.5


def test_read_shift_jis_and_non_utf8_fallback(tmp_path: Path) -> None:
    shift_jis_path = tmp_path / "refs_sjis.txt"
    shift_jis_path.write_bytes("文献 10.1038/s41586-020-00001\n".encode("shift_jis"))
    text, _ = read_input_text(str(shift_jis_path))
    items = extract_identifiers(text, str(shift_jis_path))
    assert [item.normalized for item in items] == ["10.1038/s41586-020-00001"]

    invalid_plain_path = tmp_path / "invalid_plain.txt"
    invalid_plain_path.write_bytes(b"\x80 10.1038/x")
    text_plain, _ = read_input_text(str(invalid_plain_path))
    assert [item.normalized for item in extract_identifiers(text_plain, "invalid_plain.txt")] == [
        "10.1038/x"
    ]
    invalid_bom_path = tmp_path / "invalid_bom.txt"
    invalid_bom_path.write_bytes(b"\xef\xbb\xbf\xff 10.1038/s41586-020-00001")
    text_bom_invalid, _ = read_input_text(str(invalid_bom_path))
    assert [
        item.normalized for item in extract_identifiers(text_bom_invalid, "invalid_bom.txt")
    ] == ["10.1038/s41586-020-00001"]
    bom_latin1_path = tmp_path / "bom_latin1.txt"
    bom_latin1_path.write_bytes(b"\xef\xbb\xbfM\xfcller 10.1038/s41586-020-00001 PMC12345")
    text_bom_latin1, _ = read_input_text(str(bom_latin1_path))
    bom_latin1_ids = {
        (item.identifier_type, item.normalized)
        for item in extract_identifiers(text_bom_latin1, "bom_latin1.txt")
    }
    assert bom_latin1_ids == {("doi", "10.1038/s41586-020-00001"), ("pmcid", "PMC12345")}


@pytest.mark.parametrize(
    ("opener", "closer"),
    [("(", ")"), ("[", "]"), ("{", "}"), ("（", "）"), ("「", "」"), ("『", "』")],
)
def test_strip_trailing_punctuation_linear_time(opener: str, closer: str) -> None:
    bare = "10.1000/foo" + closer * 20_000
    start = time.perf_counter()
    assert normalize_doi(bare) == "10.1000/foo"
    assert time.perf_counter() - start < 0.5

    paired = f"10.1000/a{opener}x{closer}" + closer * 20_000
    start = time.perf_counter()
    expected = f"10.1000/a{opener}x{closer}".lower()
    assert normalize_doi(paired) == expected
    assert time.perf_counter() - start < 0.5


def test_normalize_doi_percent_encoding_canonical_and_idempotent() -> None:
    assert normalize_doi("10.1000%2Fabc") == "10.1000/abc"
    assert normalize_doi("https://doi.org/10.1000/a%2Fb") == normalize_doi("10.1000/a/b")
    expected = {
        "10.1000/foo%2Fbar": "10.1000/foo/bar",
        "10.1000/a%2fb": "10.1000/a/b",
        "10.1000/foo%252Fbar": "10.1000/foo%252fbar",
        "10.1000/foo%5D": "10.1000/foo%5d",
        "10.1000/foo%2E%2E": "10.1000/foo%2e%2e",
        "10.1000/foo%3Fother": "10.1000/foo%3fother",
        "10.1000/foo%23other": "10.1000/foo%23other",
    }
    for raw, want in expected.items():
        got = normalize_doi(raw)
        assert got == want
        assert got != "10.1000/foo"
        assert normalize_doi(got) == got
    assert len(set(expected.values())) == len(expected)
    assert normalize_doi("https://doi.org/10.1000/foo%3Fother?x=1#frag") == "10.1000/foo%3fother"
    assert normalize_doi("https://doi.org/10.1000/foo%23other?x=1") == "10.1000/foo%23other"
    items = extract_identifiers("10.1000/foo%3Fother 10.1000/foo", "refs.txt")
    assert {item.normalized for item in items} == {
        "10.1000/foo%3fother",
        "10.1000/foo",
    }
    raw_sici = "10.1002/(SICI)1097-4636(19991215)47:4<552::AID-JBM12>3.0.CO;2-4"
    encoded_sici = (
        "https://doi.org/10.1002/%28SICI%291097-4636%2819991215%2947:4"
        "%3C552::AID-JBM12%3E3.0.CO;2-4"
    )
    assert normalize_doi(encoded_sici) == normalize_doi(raw_sici)
    assert normalize_doi(encoded_sici) == raw_sici.lower()
    assert normalize_doi(normalize_doi(encoded_sici) or "") == normalize_doi(encoded_sici)
    assert normalize_doi("10.1000/foo%29") == "10.1000/foo%29"
    assert normalize_doi("10.1000/foo%3E") == "10.1000/foo%3e"


def test_normalize_doi_percent_rejects_control_space_and_keeps_raw_percent() -> None:
    assert normalize_doi("10.1000/100%pure") == "10.1000/100%pure"
    assert normalize_doi("10.1000/100%pure") != normalize_doi("10.1000/100%25pure")
    for bad in (
        "10.1000/abc%00def",
        "10.1000/abc%0adef",
        "10.1000/abc%0Adef",
        "10.1000/abc%20def",
        "10.1000/abc%09def",
        "10.1000/abc%7fdef",
        "10.1000/abc%1fdef",
        "10.1000/abc%C2%ADdef",
    ):
        assert normalize_doi(bad) is None, bad
        assert extract_identifiers(bad, "x") == [], bad
    assert normalize_doi("10.1000/abc%2520def") == "10.1000/abc%2520def"


def test_normalize_doi_encoded_sici_matches_raw_direct_and_extract() -> None:
    raw = "10.1002/(SICI)1097-4636(19991215)47:4<552::AID-JBM12>3.0.CO;2-4"
    expected = raw.lower()
    variants = [
        "https://doi.org/10.1002/%28SICI%291097-4636%2819991215%2947:4"
        "%3C552::AID-JBM12%3E3.0.CO;2-4",
        "10.1002/%28SICI%291097-4636%2819991215%2947:4%3c552::aid-jbm12%3E3.0.CO;2-4",
        "doi:10.1002%2F%28SICI%291097-4636%2819991215%2947:4%3C552::AID-JBM12%3e3.0.CO;2-4",
    ]
    for variant in variants:
        got = normalize_doi(variant)
        assert got == expected
        assert got is not None and normalize_doi(got) == got

    extracted = extract_identifiers(" ".join([raw, *variants]), "sici.txt")
    assert [item.normalized for item in extracted] == [expected]
    assert len(extracted[0].locations) == len(variants) + 1
    assert extracted[0].locations[0]["raw"] == raw
    assert all(";2-4" in location["raw"] for location in extracted[0].locations)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10.1000/a%28b%28c%29d%29e", "10.1000/a(b(c)d)e"),
        ("10.1000/a%28b(c%29d)e", "10.1000/a(b(c)d)e"),
        ("10.1000/a(b%28c)d%29", "10.1000/a(b(c)d)"),
        ("10.1000/a%28)", "10.1000/a()"),
        ("10.1000/a%3C>", "10.1000/a<>"),
        ("10.1000/a(%29", "10.1000/a()"),
        ("10.1000/a<%3E", "10.1000/a<>"),
        ("10.1000/a%28x%29.", "10.1000/a(x)"),
        ("10.1000/a%3C1::b%3E3.0.CO;2-4", "10.1000/a<1::b>3.0.co;2-4"),
    ],
)
def test_normalize_doi_bracket_escape_nesting_and_raw_mixing(value: str, expected: str) -> None:
    got = normalize_doi(value)
    assert got == expected
    assert got is not None and normalize_doi(got) == got
    assert [item.normalized for item in extract_identifiers(value, "x")] == [expected]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10.1000/foo%29", "10.1000/foo%29"),
        ("10.1000/foo%3E", "10.1000/foo%3e"),
        ("10.1000/foo%28bar%29%29", "10.1000/foo(bar)%29"),
        ("10.1000/foo%3Fbar%28baz%29", "10.1000/foo%3fbar(baz)"),
        ("10.1000/foo%23bar%28baz%29", "10.1000/foo%23bar(baz)"),
        ("10.1000/foo%5D%28baz%29", "10.1000/foo%5d(baz)"),
        ("10.1000/foo%2E%2E%28baz%29", "10.1000/foo%2e%2e(baz)"),
        ("10.1000/foo%252F%28baz%29", "10.1000/foo%252f(baz)"),
        ("10.1000/a%2Fb%28c%29", "10.1000/a/b(c)"),
        ("10.1000/100%pure%28x%29", "10.1000/100%pure(x)"),
    ],
)
def test_normalize_doi_unmatched_bracket_escapes_stay_non_colliding(
    value: str, expected: str
) -> None:
    got = normalize_doi(value)
    assert got == expected
    assert got is not None and normalize_doi(got) == got
    assert got != "10.1000/foo"
    assert [item.normalized for item in extract_identifiers(value, "x")] == [expected]


@pytest.mark.parametrize(
    "value",
    [
        "10.1000/foo%28",
        "10.1000/foo%3C",
        "10.1000/foo%3c",
        "10.1000/foo%28bar",
        "10.1000/foo%3Cbar",
        "10.1000/foo%28bar%3E",
        "10.1000/foo%3Cbar%29",
        "10.1000/a%28b%20c%29",
        "10.1000/a%00%29",
        "10.1000/a%28b%0ac%29",
    ],
)
def test_normalize_doi_unclosed_or_unsafe_bracket_escapes_are_rejected(value: str) -> None:
    assert normalize_doi(value) is None
    assert extract_identifiers(value, "x") == []


def test_normalize_doi_bracket_escape_exhaustive_idempotency() -> None:
    tokens = ("a", "(", ")", "%28", "%29", "%3C", "%3E")
    for size in (1, 2, 3):
        for combo in product(tokens, repeat=size):
            value = "10.1000/" + "".join(combo)
            got = normalize_doi(value)
            if got is not None:
                assert normalize_doi(got) == got, value


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10.1038/a、10.1016/b", ["10.1038/a", "10.1016/b"]),
        ("【10.1038/a】と《10.1016/b》", ["10.1038/a", "10.1016/b"]),
        ("〈10.1038/a〉〔10.1016/b〕［10.1038/c］", ["10.1038/a", "10.1016/b", "10.1038/c"]),
        ("10.1038/a。10.1016/b、10.1038/c", ["10.1038/a", "10.1016/b", "10.1038/c"]),
        (
            '<ext-link ext-link-type="doi" xlink:href="https://doi.org/10.1038/a">'
            "10.1038/a</ext-link>",
            ["10.1038/a"],
        ),
        ("10.1038/a<ext-link>foo</ext-link>10.1016/b", ["10.1038/a", "10.1016/b"]),
        ('10.1038/a<xref rid="B1">1</xref>', ["10.1038/a"]),
        ("10.1038/a<xref>1</xref>10.1016/b", ["10.1038/a", "10.1016/b"]),
        ("10.1038/a<xref/>10.1016/b", ["10.1038/a", "10.1016/b"]),
        ("10.1038/a<article-id>10.1016/b</article-id>", ["10.1038/a", "10.1016/b"]),
        ("10.1038/a<custom-tag attr='x'>10.1016/b</custom-tag>", ["10.1038/a", "10.1016/b"]),
        ("id=9910.1038/a foo10.1038/a", []),
        ("x9910.1038/a abc10.1038/c", []),
        ("_10.1038/b", ["10.1038/b"]),
        ("doi:10.1038/a https://doi.org/10.1016/b", ["10.1038/a", "10.1016/b"]),
        (
            "10.1002/1097-0258(2000)19:13<39::aid-sim704>3.0.CO;2-4",
            ["10.1002/1097-0258(2000)19:13<39::aid-sim704>3.0.co;2-4"],
        ),
        (
            "10.1002/(SICI)1097-0142(1999)85:1<1::AID-CNCR1>3.0.CO;2-4",
            ["10.1002/(sici)1097-0142(1999)85:1<1::aid-cncr1>3.0.co;2-4"],
        ),
    ],
)
def test_extract_doi_japanese_xml_and_boundary_rules(text: str, expected: list[str]) -> None:
    items = extract_identifiers(text, "input.xml")
    assert [item.normalized for item in items] == expected


def test_normalize_doi_accepts_double_slash_and_doi_space_prefix() -> None:
    assert normalize_doi("https://doi.org//10.1038/a") == "10.1038/a"
    assert normalize_doi("http://dx.doi.org//10.1038/a") == "10.1038/a"
    assert normalize_doi("doi :10.1038/a") == "10.1038/a"
    assert normalize_doi("doi : 10.1038/a") == "10.1038/a"
    assert normalize_doi("doi:https://doi.org//10.1038/a") == "10.1038/a"


@pytest.mark.parametrize(
    "value",
    [
        "10.1000/abc[def",
        "10.1000/abc<def",
        "10.1000/abc]def[",
        "10.1000/abc>def<",
        "10.1000/abc{def",
        "10.1000/abc}def{",
        "10.1000/abc(def",
        "10.1000/abc)def(",
    ],
)
def test_normalize_doi_rejects_unbalanced_brackets(value: str) -> None:
    assert normalize_doi(value) is None


def test_normalize_doi_keeps_balanced_sici_and_bracket_segments() -> None:
    assert normalize_doi("10.1000/a[1]b<c>d(e)") == "10.1000/a[1]b<c>d(e)"
    assert normalize_doi("10.1000/a[1]]") == "10.1000/a[1]"
    assert normalize_doi("10.1000/sici<39::aid-sim704>") == "10.1000/sici<39::aid-sim704>"


def test_normalize_pmcid_direct_matches_extraction() -> None:
    variants = [
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/table/T1/",
        "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/bin/suppl.pdf",
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/?report=classic",
        "pmcid:PMC123",
        "PMCID: PMC123",
        "pmcid: PMC123",
    ]
    for raw in variants:
        assert normalize_pmcid(raw) == "PMC123", raw
        extracted = [
            item.normalized
            for item in extract_identifiers(raw, "x")
            if item.identifier_type == "pmcid"
        ]
        assert extracted == ["PMC123"], raw


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process substitution FIFO")
def test_read_input_text_accepts_fifo(tmp_path: Path) -> None:
    import threading

    fifo_path = tmp_path / "input.fifo"
    mkfifo = vars(os)["mkfifo"]
    mkfifo(fifo_path)
    writer_done = threading.Event()

    def write_fifo() -> None:
        try:
            fd = os.open(str(fifo_path), os.O_WRONLY)
            try:
                os.write(fd, b"10.1038/fromfifo PMC123\n")
            finally:
                os.close(fd)
        finally:
            writer_done.set()

    writer = threading.Thread(target=write_fifo, daemon=True)
    writer.start()
    text, name = read_input_text(str(fifo_path))
    assert writer_done.wait(timeout=3)
    assert name == str(fifo_path)
    assert {item.normalized for item in extract_identifiers(text, name)} == {
        "10.1038/fromfifo",
        "PMC123",
    }


def test_read_input_text_stdin_without_buffer_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TextOnlyStdin:
        def read(self, size: int = -1) -> str:
            return "10.1038/stdin PMC123"

    monkeypatch.setattr(sys, "stdin", TextOnlyStdin())
    text, name = read_input_text("-")
    assert name == "<stdin>"
    assert {item.normalized for item in extract_identifiers(text, name)} == {
        "10.1038/stdin",
        "PMC123",
    }

    class RaisingTextStdin:
        def read(self, size: int = -1) -> str:
            raise UnicodeError("bad encoding")

    monkeypatch.setattr(sys, "stdin", RaisingTextStdin())
    with pytest.raises(InvalidInputError):
        read_input_text("-")

    class OversizedTextStdin:
        def read(self, size: int = -1) -> str:
            return "x" * size

    monkeypatch.setattr(sys, "stdin", OversizedTextStdin())
    with pytest.raises(InputTooLargeError):
        read_input_text("-")

    monkeypatch.setattr(sys, "stdin", io.StringIO("10.1038/str"))
    text_io, _ = read_input_text("-")
    assert extract_identifiers(text_io, "stdin")[0].normalized == "10.1038/str"

    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"10.1038/bytesio"))
    text_bytes_io, _ = read_input_text("-")
    assert extract_identifiers(text_bytes_io, "stdin")[0].normalized == "10.1038/bytesio"


@pytest.mark.parametrize(
    ("payload", "want_type", "want_id"),
    [
        (
            b"M\xfcller et al. 2020, 10.1038/s41586-020-00001\n",
            "doi",
            "10.1038/s41586-020-00001",
        ),
        (b"\x93PMC12345\n", "pmcid", "PMC12345"),
        (
            "① 髙橋 10.1038/s41586-020-00001\n".encode("cp932"),
            "doi",
            "10.1038/s41586-020-00001",
        ),
    ],
)
def test_non_utf8_legacy_encodings_keep_ascii_identifiers(
    tmp_path: Path,
    payload: bytes,
    want_type: str,
    want_id: str,
) -> None:
    path = tmp_path / "legacy.txt"
    path.write_bytes(payload)
    text, name = read_input_text(str(path))
    items = extract_identifiers(text, name)
    assert (want_type, want_id) in {(item.identifier_type, item.normalized) for item in items}


def test_extract_doi_markdown_semicolon_and_html_boundaries() -> None:
    text = "\n".join(
        [
            "|10.1038/s41586-020-00001|PMC12345|",
            "10.1038/s41586-020-00001;10.1016/j.cell.2020.01.001",
            "10.1038/s41586-020-00001;https://doi.org/10.1016/j.cell.2020.01.001",
            "10.1038/s41586-020-00001;doi:10.1016/j.cell.2020.01.001",
            "10.1038/s41586-020-00001;http://example.org/x",
            "10.1038/s41586-020-00001<br>PMC12345",
            "10.1038/s41586-020-00001<p>PMC12345</p>",
            "10.1002/(SICI)1097-0142(1999)85:1<1::AID-CNCR1>3.0.CO;2-4",
        ]
    )
    items = extract_identifiers(text, "refs.md")
    by_key = {(item.identifier_type, item.normalized): item for item in items}
    assert len(by_key[("doi", "10.1038/s41586-020-00001")].locations) == 7
    assert len(by_key[("pmcid", "PMC12345")].locations) == 3
    assert ("doi", "10.1016/j.cell.2020.01.001") in by_key
    assert (
        "doi",
        "10.1002/(sici)1097-0142(1999)85:1<1::aid-cncr1>3.0.co;2-4",
    ) in by_key
    assert all("|PMC" not in (item.normalized or "") for item in items)


def test_extract_preserves_sici_angle_segments_and_strips_known_html_tags() -> None:
    items = extract_identifiers(
        "10.1000/sici<234>\n10.1000/abc<1::def>\n10.1000/plain<br>PMC12345\n"
        "10.1038/a<custom>10.1016/b\n10.1038/a<disp-quote>10.1016/b\n"
        "<div>10.1038/s41586-020-00001<cite>Nature</cite></div>\n"
        "10.1038/s41586-020-00001<time>2020</time>",
        "refs.md",
    )
    by_key = {(item.identifier_type, item.normalized) for item in items}
    assert ("doi", "10.1000/sici<234>") in by_key
    assert ("doi", "10.1000/abc<1::def>") in by_key
    assert ("doi", "10.1000/plain") in by_key
    assert ("doi", "10.1038/a") in by_key
    assert ("doi", "10.1016/b") in by_key
    assert ("pmcid", "PMC12345") in by_key
    assert ("doi", "10.1038/s41586-020-00001") in by_key
    assert normalize_doi("10.1000/sici<234>") == "10.1000/sici<234>"
    assert normalize_doi("10.1038/a<custom>10.1016/b") is None
    assert normalize_doi("10.1000/a[1]b<c>d(e)") == "10.1000/a[1]b<c>d(e)"
    bracket_items = extract_identifiers("10.1000/a<c>d(e)", "refs.md")
    assert [item.normalized for item in bracket_items] == ["10.1000/a<c>d(e)"]


def test_extract_identifiers_caps_locations_and_sets_flag() -> None:
    limit = config.MAX_LOCATIONS_PER_IDENTIFIER
    exact = extract_identifiers("\n".join(["10.1038/s41586-020-00001"] * limit), "refs.txt")
    assert len(exact[0].locations) == limit
    assert exact[0].locations_truncated is False

    items = extract_identifiers("10.1038/s41586-020-00001\n" * 100_000, "refs.txt")
    assert len(items) == 1
    assert len(items[0].locations) <= config.MAX_LOCATIONS_PER_IDENTIFIER
    assert items[0].locations_truncated is True
