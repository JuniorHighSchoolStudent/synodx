"""Shared pure helpers for the exact first-line audit verdict protocol."""

from __future__ import annotations

from collections.abc import Sequence

VERDICT_PREFIX = "VERDICT: "
ADVISORY_VERDICT_PREFIX = "ADVISORY_VERDICT: "


def first_nonempty_line(text: str) -> str | None:
    """Return the first stripped non-empty line, or None when absent."""
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return None


def accepted_verdict_lines(prefix: str, verdict: str) -> tuple[str, ...]:
    """Exact accepted lines: colon followed by zero or one space."""
    if (not isinstance(prefix, str) or not prefix.endswith(": ")
            or not isinstance(verdict, str) or not verdict):
        return ()
    compact_prefix = prefix[:-1]
    if compact_prefix != compact_prefix.rstrip() or verdict != verdict.strip():
        return ()
    return (f"{compact_prefix}{verdict}", f"{prefix}{verdict}")


def match_verdict_line(text: str, prefix: str, allowed_verdicts: Sequence[str]) -> str | None:
    """Return the allowed verdict matching the exact first non-empty line."""
    first = first_nonempty_line(text)
    if (first is None or not isinstance(allowed_verdicts, Sequence)
            or isinstance(allowed_verdicts, (str, bytes))):
        return None
    for verdict in allowed_verdicts:
        if first in accepted_verdict_lines(prefix, verdict):
            return verdict
    return None
