from __future__ import annotations

import math
import sqlite3

from hypothesis import example, given, settings
from hypothesis import strategies as st

from audit_science import config
from audit_science.normalize import extract_identifiers, normalize_doi, normalize_pmcid
from audit_science.rpc import parse_retry_after
from audit_science.searcher import build_fts_query


@settings(max_examples=150, deadline=None)
@given(st.text(max_size=120))
def test_normalize_doi_idempotent_and_safe(raw: str) -> None:
    result = normalize_doi(raw)
    if result is None:
        return
    assert result == result.lower()
    assert result.startswith("10.")
    assert "/" in result
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in result)
    assert normalize_doi(result) == result


@settings(max_examples=150, deadline=None)
@given(st.text(max_size=120))
def test_normalize_pmcid_idempotent_and_safe(raw: str) -> None:
    result = normalize_pmcid(raw)
    if result is None:
        return
    assert result.startswith("PMC")
    assert result[3:].isdigit()
    assert normalize_pmcid(result) == result


@settings(max_examples=100, deadline=None)
@given(st.text(max_size=300))
def test_extract_identifiers_never_crashes_and_deduplicates(text: str) -> None:
    entries = extract_identifiers(text, "fuzz.md")
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        assert entry.normalized is not None
        key = (entry.identifier_type, entry.normalized)
        assert key not in seen
        seen.add(key)
        assert len(entry.locations) >= 1


@settings(max_examples=120, deadline=None)
@example("\x00")
@example("foo\x00bar")
@example('"""')
@example("AND OR NOT NEAR")
@given(st.text(max_size=100))
def test_build_fts_query_never_triggers_sqlite_syntax_error(query: str) -> None:
    fts = build_fts_query(query)
    if fts is None:
        assert query.replace("\x00", "").strip() == ""
        return
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='unicode61')")
        conn.execute("INSERT INTO t VALUES ('COVID-19 p53-dependent example study')")
        conn.execute("SELECT x FROM t WHERE t MATCH ?", (fts,)).fetchall()
    finally:
        conn.close()


@settings(max_examples=150, deadline=None)
@given(
    st.one_of(
        st.none(),
        st.text(max_size=64),
        st.floats(allow_nan=True, allow_infinity=True).map(str),
    )
)
def test_parse_retry_after_always_finite_and_bounded(header: str | None) -> None:
    seconds = parse_retry_after(header)
    assert math.isfinite(seconds)
    assert 0.0 <= seconds <= config.MAX_RETRY_AFTER_SEC
