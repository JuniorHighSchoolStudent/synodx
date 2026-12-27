"""Semantic title sanitization and strict UTF-8 head parsing (Layer 3)."""

from __future__ import annotations

import codecs
import re

_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_MARKUP_RE = re.compile(r"^\s*(?:#{1,6}\s*|[-*]\s+)+")
_QUOTED_ABS_PATH_RE = re.compile(
    r"""["'](?:(?:[A-Za-z]:[\\/])|"""
    r"""/(?:Users|home|tmp|var|etc|opt|mnt|root|private|Volumes)/)"""
    r"""[^"'\r\n]*["']"""
)
# A path tail is one filesystem token plus optional space-separated words.
# Continuations require an ASCII capital and a full-word lookahead: they must
# not swallow hyphenated identifiers ("Disk-Verified") or ordinary words after
# an extension ("... Report.md task-file"). Keeping the extension inside the
# token also stops the tail from spanning to a later "*.exe".
_WIN_ABS_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9])[A-Za-z]:[\\/](?:[^\\/:*?"<>|'\r\n]+[\\/])*"""
    r"""[^\\/:*?"<>|'\s]+(?: [A-Z][A-Za-z0-9._]*(?=\s|$))*"""
)
_POSIX_ABS_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9])/(?:Users|home|tmp|var|etc|opt|mnt|root|private|Volumes)/"""
    r"""(?:[^/'\"<>|\r\n]+/)*"""
    r"""[^/'\"<>|\s]+(?: [A-Z][A-Za-z0-9._]*(?=\s|$))*"""
)
_SK_SECRET_RE = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]+")
_BEARER_SECRET_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(r"(?:api_key|token)\s*=\s*\S+", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+)")
_PLAN_PURE_PATH_RE = re.compile(
    r"^(?:(?:[A-Za-z]:[\\/]|/)?(?:[A-Za-z0-9_.*<>-]+[\\/])+[A-Za-z0-9_.*<>-]+"
    r"|\S+\.(?:py|md|json|jsonl|txt|ya?ml|toml|cfg|ini|sh|ps1|js|css|html|svg|sql|lock))$",
    re.IGNORECASE,
)
_PLAN_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def sanitize_semantic_title(value: object, *, max_len: int = 120) -> str | None:
    """Clean one semantic title, never inventing text; unsafe input yields None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    text = _WHITESPACE_RE.sub(" ", text)
    text = _LEADING_MARKUP_RE.sub("", text).strip()
    # Redact credentials BEFORE stripping paths: a path regex may otherwise
    # consume the "Bearer"/"sk-"/"token=" prefix and leave the secret behind.
    for pattern in (_SK_SECRET_RE, _BEARER_SECRET_RE, _KV_SECRET_RE):
        text = pattern.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    for pattern in (_QUOTED_ABS_PATH_RE, _WIN_ABS_PATH_RE, _POSIX_ABS_PATH_RE):
        text = pattern.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    if max_len > 0 and len(text) > max_len:
        text = text[:max_len] + "…"
    return text


def _looks_like_pure_path(text: str) -> bool:
    stripped = text.strip().strip("`").strip()
    if not stripped or len(stripped.split()) != 1:
        return False
    return bool(_PLAN_PURE_PATH_RE.match(stripped))


def _looks_like_pure_sha(text: str) -> bool:
    stripped = text.strip().strip("`").strip()
    if not stripped or len(stripped.split()) != 1:
        return False
    return bool(_PLAN_HEX_SHA_RE.match(stripped))


def decode_utf8_head_strict(raw: bytes, *, truncated: bool) -> str:
    """Decode a bounded head; only a fixed-length tail may stay incomplete."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    return decoder.decode(raw, final=not truncated)


def extract_markdown_heading_from_head(
    raw: bytes, *, truncated: bool, max_len: int = 120,
) -> str | None:
    """Extract the first safe Markdown heading from a bounded UTF-8 head."""
    try:
        text = decode_utf8_head_strict(raw, truncated=truncated)
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines):
        return None
    if lines[index].strip() == "---":
        closing = None
        for pos in range(index + 1, len(lines)):
            if lines[pos].strip() == "---":
                closing = pos
                break
        if closing is None:
            return None
        index = closing + 1
        while index < len(lines) and not lines[index].strip():
            index += 1
    if index >= len(lines):
        return None
    match = _HEADING_RE.match(lines[index])
    if match is None:
        return None
    return sanitize_semantic_title(match.group(1), max_len=max_len)


def _attach_semantic_titles(
    record: dict, *, task_title, wp_title, slice_title,
) -> None:
    """Attach only non-None sanitized semantic titles to a telemetry record."""
    for key, value in (("task_title", task_title), ("wp_title", wp_title),
                       ("slice_title", slice_title)):
        cleaned = sanitize_semantic_title(value)
        if cleaned is not None:
            record[key] = cleaned
