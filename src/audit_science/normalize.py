"""DOI / PMCID normalization and identifier extraction from text files."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

from . import config
from .models import IdentifierInput, Location

DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:www\.|dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
PMCID_URL_PREFIX_RE = re.compile(
    r"^(?:https?://(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/articles/"
    r"|https?://pmc\.ncbi\.nlm\.nih\.gov/articles/)",
    re.IGNORECASE,
)
PMCID_RE = re.compile(r"^PMC\d+$")

DOI_EXTRACT_RE = re.compile(
    r"(?i)(?:https?://(?:www\.|dx\.)?doi\.org/|doi:\s*)?"
    r"10\.\d{4,9}(?:/|%2F)(?:(?!</)[^\s\"'{}[\]?#`*,，、。；：（）「」『』])+"
)
PMCID_EXTRACT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:https?://(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/articles/"
    r"|https?://pmc\.ncbi\.nlm\.nih\.gov/articles/)?"
    r"PMC\d+(?![A-Za-z0-9])/?"
)

_TRAILING_PUNCTUATION = ".,;:)]}>:'\"*!。、，；：）」』"
_PAIRED_OPENERS = {")": "(", "]": "[", "}": "{", "）": "（", "」": "「", "』": "『"}


class InputTooLargeError(Exception):
    """Raised when an input file exceeds the configured size limit."""


class InvalidInputError(Exception):
    """Raised for missing, unreadable, or binary input files."""


def _has_unmatched_opener(value: str, opener: str, closer: str) -> bool:
    depth = 0
    for char in value:
        if char == opener:
            depth += 1
        elif char == closer and depth > 0:
            depth -= 1
    return depth > 0


def _strip_trailing_punctuation(value: str) -> str:
    result = value
    while result and result[-1] in _TRAILING_PUNCTUATION:
        last = result[-1]
        opener = _PAIRED_OPENERS.get(last)
        if opener is not None and _has_unmatched_opener(result[:-1], opener, last):
            break
        result = result[:-1]
    return result


def _parentheses_balanced(value: str) -> bool:
    depth = 0
    for char in value:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def normalize_doi(value: str) -> str | None:
    """Normalize a DOI string, returning None when it is not a valid DOI."""
    candidate = value.strip().lstrip("\ufeff").strip()
    candidate = unquote(candidate)
    while True:
        stripped = DOI_PREFIX_RE.sub("", candidate, count=1)
        if stripped == candidate:
            break
        candidate = stripped
    candidate = candidate.split("#", 1)[0].split("?", 1)[0]
    candidate = _strip_trailing_punctuation(candidate)
    candidate = candidate.rstrip("/")
    candidate = _strip_trailing_punctuation(candidate)
    candidate = candidate.lower()
    if any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in candidate):
        return None
    if not _parentheses_balanced(candidate):
        return None
    if DOI_RE.fullmatch(candidate) is None:
        return None
    return candidate


def normalize_pmcid(value: str) -> str | None:
    """Normalize a PMCID string, returning None when it is not a valid PMCID."""
    candidate = value.strip().lstrip("\ufeff").strip()
    candidate = PMCID_URL_PREFIX_RE.sub("", candidate, count=1)
    candidate = candidate.split("#", 1)[0].split("?", 1)[0]
    candidate = candidate.rstrip("/")
    candidate = candidate.upper()
    if PMCID_RE.fullmatch(candidate) is None:
        return None
    return candidate


def _decode_input_bytes(data: bytes, source_name: str) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
        if "\x00" in text:
            raise InvalidInputError(f"Binary input is not supported: {source_name}")
        return text
    if b"\x00" in data:
        raise InvalidInputError(f"Binary input is not supported: {source_name}")
    return data.decode("utf-8-sig", errors="replace")


def read_input_text(path: str) -> tuple[str, str]:
    """Read a UTF-8/UTF-16 text input, rejecting oversized and binary content."""
    if path == "-":
        try:
            data = sys.stdin.buffer.read(config.MAX_INPUT_FILE_BYTES + 1)
        except OSError as exc:
            raise InvalidInputError(f"Cannot read stdin: {exc}") from exc
        source_name = "<stdin>"
    else:
        input_path = Path(path)
        try:
            if not input_path.exists() or not input_path.is_file():
                raise InvalidInputError(f"Input file not found: {path}")
            with input_path.open("rb") as handle:
                data = handle.read(config.MAX_INPUT_FILE_BYTES + 1)
        except OSError as exc:
            raise InvalidInputError(f"Cannot read input file {path}: {exc}") from exc
        source_name = path

    if len(data) > config.MAX_INPUT_FILE_BYTES:
        raise InputTooLargeError(
            f"Input exceeds {config.MAX_INPUT_FILE_BYTES} bytes: {source_name}"
        )
    return _decode_input_bytes(data, source_name), source_name


def extract_identifiers(text: str, source_name: str) -> list[IdentifierInput]:
    """Extract DOI and PMCID occurrences, deduplicated by normalized identifier."""
    grouped: dict[tuple[str, str], IdentifierInput] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        doi_matches = list(DOI_EXTRACT_RE.finditer(line))
        doi_spans = [(match.start(), match.end()) for match in doi_matches]
        matches: list[tuple[int, str, str]] = [
            (match.start(), "doi", match.group(0)) for match in doi_matches
        ]
        for match in PMCID_EXTRACT_RE.finditer(line):
            if any(start <= match.start() and match.end() <= end for start, end in doi_spans):
                continue
            matches.append((match.start(), "pmcid", match.group(0)))
        matches.sort(key=lambda item: item[0])

        for _, kind, raw in matches:
            if kind == "doi":
                normalized = normalize_doi(raw)
            else:
                normalized = normalize_pmcid(raw)
            if normalized is None:
                continue
            key = (kind, normalized)
            entry = grouped.get(key)
            if entry is None:
                entry = IdentifierInput(
                    identifier_type=kind,
                    raw=normalized,
                    normalized=normalized,
                    locations=[],
                )
                grouped[key] = entry
            location: Location = {"file": source_name, "line": line_number, "raw": raw}
            entry.locations.append(location)
    return list(grouped.values())
