"""Helpers for writing non-contract diagnostic output safely."""

from __future__ import annotations

import sys


def safe_stderr_write(text: str) -> None:
    """Write text to stderr without letting encoding or pipe failures abort work."""
    stream = sys.stderr
    try:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        safe_text = text.encode(encoding, errors="backslashreplace").decode(
            encoding, errors="replace"
        )
    except (LookupError, UnicodeError):
        safe_text = text.encode("ascii", errors="backslashreplace").decode("ascii")
    try:
        stream.write(safe_text)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        return
