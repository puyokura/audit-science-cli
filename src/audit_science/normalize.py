"""DOI / PMCID normalization and identifier extraction from text files."""

from __future__ import annotations

import bisect
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from . import config
from .models import IdentifierInput, Location

DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:www\.|dx\.)?doi\.org/+|doi\s*:\s*)", re.IGNORECASE)
DOI_RE = re.compile(r"^10\.[0-9]{4,9}/\S+$")
PMCID_URL_PREFIX_RE = re.compile(
    r"^(?:https?://(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/articles/"
    r"|https?://pmc\.ncbi\.nlm\.nih\.gov/articles/)",
    re.IGNORECASE,
)
PMCID_DIRECT_PREFIX_RE = re.compile(r"^pmcid\s*:\s*", re.IGNORECASE)
PMCID_DIRECT_VALUE_RE = re.compile(r"^(PMC[0-9]+)(?:/.*)?$", re.IGNORECASE)
PMCID_RE = re.compile(r"^PMC([0-9]+)$")

# HTML / JATS / PubMed XML tags. Any XML-like open tag is a boundary unless the
# angle segment contains a SICI "::" marker; SICI segments starting with digits
# (e.g. <1::AID-CNCR1>, <234>) are preserved by the [A-Za-z] start requirement.
_XML_TAG_LOOKAHEAD = (
    r"(?:</|<[!?][^<>]*>|<(?:a|b|i|p|q|s|u)(?=[\s/>])[^<>]*>|"
    r"<[A-Za-z][A-Za-z0-9_.:-]+(?![^<>]*::)[^<>]*>)"
)
_UNSAFE_XML_TAG_RE = re.compile(
    r"</|<(?:a|b|i|p|q|s|u)(?=[\s/>])[^<>]*>|"
    r"<[A-Za-z][A-Za-z0-9_.:-]+(?![^<>]*::)[^<>]*>"
)

DOI_EXTRACT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:https?://(?:www\.|dx\.)?doi\.org/+|doi\s*:\s*)?"
    r"10\.[0-9]{4,9}(?:/|%2F)"
    r"(?:(?!;(?:10\.|https?://|doi\s*:|PMC[0-9]))"
    rf"(?!{_XML_TAG_LOOKAHEAD})"
    r"[^\s\"'{}[\]?#`*,，。；：、（）「」『』【】《》〈〉〔〕〖〗［］｛｝＜＞|])+"
)
PMCID_EXTRACT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:https?://(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/articles/"
    r"|https?://pmc\.ncbi\.nlm\.nih\.gov/articles/)?"
    r"PMC[0-9]+(?![A-Za-z0-9])/?"
)

_TRAILING_PUNCTUATION = ".,;:)]}>:'\"*!。、，；：）」』】》〉〕〗］｝＞"
_PAIRED_OPENERS = {
    ")": "(",
    "]": "[",
    "}": "{",
    ">": "<",
    "）": "（",
    "」": "「",
    "』": "『",
    "】": "【",
    "》": "《",
    "〉": "〈",
    "〕": "〔",
    "〗": "〖",
    "］": "［",
    "｝": "｛",
    "＞": "＜",
}
_PERCENT_SLASH_RE = re.compile(r"%2F", re.IGNORECASE)
_PERCENT_ESCAPE_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_FORBIDDEN_DECODED_CHARS = frozenset(_TRAILING_PUNCTUATION) | {
    "/",
    "%",
    "?",
    "#",
    "(",
    ")",
    "[",
    "{",
    "<",
}
_BRACKET_PAIRS = (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"))


class _UnsafePercentEncoding(Exception):
    """Raised internally when percent escapes encode control/format/space chars."""


class InputTooLargeError(Exception):
    """Raised when an input file exceeds the configured size limit."""


class InvalidInputError(Exception):
    """Raised for missing, unreadable, or binary input files."""


def _unmatched_prefix_depths(value: str) -> dict[str, list[int]]:
    """Unmatched-opener depth after each prefix position, keyed by closer."""
    closer_for_opener = {opener: closer for closer, opener in _PAIRED_OPENERS.items()}
    active = [closer for closer, opener in _PAIRED_OPENERS.items() if opener in value]
    depths: dict[str, list[int]] = {closer: [] for closer in active}
    if not active:
        return depths
    current = dict.fromkeys(active, 0)
    for char in value:
        closer = closer_for_opener.get(char)
        if closer is not None and closer in current:
            current[closer] += 1
        elif char in current and current[char] > 0:
            current[char] -= 1
        for cl in active:
            depths[cl].append(current[cl])
    return depths


def _strip_trailing_punctuation(value: str) -> str:
    if not value or value[-1] not in _TRAILING_PUNCTUATION:
        return value
    depths = _unmatched_prefix_depths(value)
    end = len(value)
    while end > 0 and value[end - 1] in _TRAILING_PUNCTUATION:
        last = value[end - 1]
        if last in depths:
            # depths[last][i] is the unmatched depth of value[: i + 1].
            unmatched = depths[last][end - 2] if end >= 2 else 0
            if unmatched > 0:
                break
        end -= 1
    return value[:end]


def _is_unsafe_percent_run(decoded: str) -> bool:
    return any(
        char.isspace() or unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") for char in decoded
    )


def _is_safe_decoded_run(text: str) -> bool:
    return bool(text) and not any(
        char in _FORBIDDEN_DECODED_CHARS or char.isspace() for char in text
    )


def _unquote_doi_candidate(candidate: str) -> str:
    """Canonicalize percent escapes without touching literal '%' characters.

    - '%2F' (case-insensitive) becomes '/' so URL-encoded separators match bare '/'.
    - Escapes decoding to space, Cc, or Cf characters are rejected (return None).
    - Escapes that are safe and non-structural decode to their character; remaining
      percent escapes stay lowercase '%xx' so delimiters such as %3F, %23, %5D and
      %2E%2E never collide with literal query/fragment/closer characters.
    """
    parts: list[str] = []
    cursor = 0
    for match in _PERCENT_ESCAPE_RUN_RE.finditer(candidate):
        parts.append(candidate[cursor : match.start()])
        run = match.group(0)
        decoded = unquote(run)
        if _is_unsafe_percent_run(decoded):
            raise _UnsafePercentEncoding
        parts.append(decoded if _is_safe_decoded_run(decoded) else run.lower())
        cursor = match.end()
    parts.append(candidate[cursor:])
    return "".join(parts)


def _decode_balanced_bracket_escapes(candidate: str) -> str:
    """Decode percent-encoded ()/<> that pair with an escaped or literal opener/closer."""
    out: list[str] = []
    stack: list[str] = []
    index = 0
    escapes = {"%28": "(", "%29": ")", "%3c": "<", "%3e": ">"}
    while index < len(candidate):
        piece = candidate[index : index + 3].lower()
        decoded = escapes.get(piece)
        if decoded is not None:
            if decoded in "(<":
                out.append(decoded)
                stack.append(decoded)
            else:
                opener = "(" if decoded == ")" else "<"
                if stack and stack[-1] == opener:
                    out.append(decoded)
                    stack.pop()
                else:
                    out.append(piece)
            index += 3
            continue
        char = candidate[index]
        if char in "(<":
            stack.append(char)
        elif char in ")>" and stack and _PAIRED_OPENERS[char] == stack[-1]:
            stack.pop()
        out.append(char)
        index += 1
    return "".join(out)


def _brackets_balanced(value: str) -> bool:
    stack: list[str] = []
    openers = {opener for pair in _BRACKET_PAIRS for opener in pair[:1]}
    closer_map = dict(_BRACKET_PAIRS)
    for char in value:
        if char in openers:
            stack.append(char)
        elif char in closer_map.values():
            if not stack:
                return False
            if closer_map[stack.pop()] != char:
                return False
    return not stack


def normalize_doi(value: str) -> str | None:
    """Normalize a DOI string, returning None when it is not a valid DOI."""
    candidate = value.strip().lstrip("\ufeff").strip()
    while True:
        stripped = DOI_PREFIX_RE.sub("", candidate, count=1)
        if stripped == candidate:
            break
        candidate = stripped
    candidate = candidate.split("#", 1)[0].split("?", 1)[0]
    candidate = _decode_balanced_bracket_escapes(candidate)
    candidate = _strip_trailing_punctuation(candidate)
    candidate = candidate.rstrip("/")
    candidate = _strip_trailing_punctuation(candidate)
    candidate = _PERCENT_SLASH_RE.sub("/", candidate)
    try:
        candidate = _unquote_doi_candidate(candidate)
    except _UnsafePercentEncoding:
        return None
    candidate = candidate.lower()
    if any(char.isspace() or unicodedata.category(char) in ("Cc", "Cf") for char in candidate):
        return None
    candidate = _strip_trailing_punctuation(candidate)
    candidate = candidate.rstrip("/")
    if _UNSAFE_XML_TAG_RE.search(candidate) is not None:
        return None
    if not _brackets_balanced(candidate):
        return None
    if DOI_RE.fullmatch(candidate) is None:
        return None
    return candidate


def normalize_pmcid(value: str) -> str | None:
    """Normalize a PMCID string, returning None when it is not a valid PMCID."""
    candidate = value.strip().lstrip("\ufeff").strip()
    candidate = PMCID_DIRECT_PREFIX_RE.sub("", candidate, count=1).strip()
    candidate = PMCID_URL_PREFIX_RE.sub("", candidate, count=1)
    candidate = candidate.split("#", 1)[0].split("?", 1)[0]
    candidate = candidate.rstrip("/")
    match = PMCID_DIRECT_VALUE_RE.fullmatch(candidate)
    if match is None:
        return None
    digits = match.group(1)[3:].lstrip("0")
    if not digits:
        return None
    return f"PMC{digits}"


def _decode_input_bytes(data: bytes, source_name: str) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise InvalidInputError(f"Input is not valid UTF-16 text: {source_name}") from exc
        if "\x00" in text:
            raise InvalidInputError(f"Binary input is not supported: {source_name}")
        return text
    if b"\x00" in data:
        raise InvalidInputError(f"Binary input is not supported: {source_name}")
    # ASCII bytes are never consumed as UTF-8 continuation bytes, so replace
    # mode keeps embedded ASCII DOIs/PMCIDs intact regardless of legacy encoding,
    # with or without a leading UTF-8 BOM.
    return data.decode("utf-8-sig", errors="replace")


def _read_stdin_text() -> str:
    stdin = sys.stdin
    buffer = getattr(stdin, "buffer", None)
    max_bytes = config.MAX_INPUT_FILE_BYTES + 1
    if buffer is not None:
        data = buffer.read(max_bytes)
        if len(data) > config.MAX_INPUT_FILE_BYTES:
            raise InputTooLargeError(f"Input exceeds {config.MAX_INPUT_FILE_BYTES} bytes: <stdin>")
        return _decode_input_bytes(data, "<stdin>")

    raw = stdin.read(max_bytes)
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(data) > config.MAX_INPUT_FILE_BYTES:
        raise InputTooLargeError(f"Input exceeds {config.MAX_INPUT_FILE_BYTES} bytes: <stdin>")
    return _decode_input_bytes(data, "<stdin>")


def read_input_text(path: str) -> tuple[str, str]:
    """Read a UTF-8/UTF-16 text input, rejecting oversized and binary content."""
    if path == "-":
        try:
            return _read_stdin_text(), "<stdin>"
        except (OSError, UnicodeError, AttributeError) as exc:
            raise InvalidInputError(f"Cannot read stdin: {exc}") from exc
    else:
        input_path = Path(path)
        try:
            if not input_path.exists() or input_path.is_dir():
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
        doi_starts = [span[0] for span in doi_spans]
        matches: list[tuple[int, str, str]] = [
            (match.start(), "doi", match.group(0)) for match in doi_matches
        ]
        for match in PMCID_EXTRACT_RE.finditer(line):
            index = bisect.bisect_right(doi_starts, match.start()) - 1
            if index >= 0:
                start, end = doi_spans[index]
                if start <= match.start() and match.end() <= end:
                    continue
            matches.append((match.start(), "pmcid", match.group(0)))
        matches.sort(key=lambda item: item[0])

        for _, kind, raw in matches:
            normalized = normalize_doi(raw) if kind == "doi" else normalize_pmcid(raw)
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
            if len(entry.locations) < config.MAX_LOCATIONS_PER_IDENTIFIER:
                location: Location = {
                    "file": source_name,
                    "line": line_number,
                    "raw": raw,
                }
                entry.locations.append(location)
            else:
                entry.locations_truncated = True
    return list(grouped.values())
