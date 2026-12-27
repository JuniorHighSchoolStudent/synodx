"""Layer 5 markup link scanner: protected path discovery via markdown/HTML links."""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

from synodx.runtime.paths import is_reparse_point
from synodx.telemetry.gc.archive_compressor_primitives import _is_within

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_HREF_SRC_RE = re.compile(
    r"""(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_FENCE_OPENING_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _strip_html_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text)


def _fence_opening(line: str) -> str | None:
    match = _FENCE_OPENING_RE.match(line)
    if match is None:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == "`" and "`" in info:
        return None
    return fence


def _closes_fence(line: str, fence_char: str, fence_len: int) -> bool:
    char = re.escape(fence_char)
    return re.match(
        rf"^ {{0,3}}{char}{{{fence_len},}}[ \t]*$", line) is not None


def _find_backtick_close(line: str, pos: int, run: int) -> int | None:
    length = len(line)
    while pos < length:
        if line[pos] != "`":
            pos += 1
            continue
        start = pos
        while pos < length and line[pos] == "`":
            pos += 1
        if pos - start == run:
            return start
    return None


def _strip_inline_code_spans(line: str) -> str:
    out: list[str] = []
    index = 0
    length = len(line)
    while index < length:
        if line[index] != "`":
            out.append(line[index])
            index += 1
            continue
        start = index
        while index < length and line[index] == "`":
            index += 1
        run = index - start
        close = _find_backtick_close(line, index, run)
        if close is None:
            out.append(line[start:index])
            continue
        end = close + run
        out.append(" " * (end - start))
        index = end
    return "".join(out)


def _strip_markdown_fences(text: str) -> str:
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        if fence_char is None:
            fence = _fence_opening(line)
            if fence is not None:
                fence_char = fence[0]
                fence_len = len(fence)
                continue
            kept.append(_strip_inline_code_spans(line))
            continue
        if _closes_fence(line, fence_char, fence_len):
            fence_char = None
            fence_len = 0
    return "\n".join(kept)


def _normalize_html_target(raw_target: str) -> str:
    # HTML quoted attribute values are the full target; spaces are path chars.
    return raw_target.strip()


def _normalize_markdown_target(raw_target: str) -> str:
    raw = raw_target.strip()
    if raw.startswith("<") and ">" in raw[1:]:
        end = raw.find(">", 1)
        return raw[1:end]
    parts = raw.split()
    return parts[0] if parts else ""


def _resolve_link_target(file_path: Path, raw_target: str, root: Path, *,
                         is_html: bool = False):
    if is_html:
        raw = _normalize_html_target(raw_target)
    else:
        raw = _normalize_markdown_target(raw_target)
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    if not raw or raw.startswith("//") or _SCHEME_RE.match(raw):
        return None
    decoded = unquote(raw)
    if "\x00" in decoded or decoded.startswith("/") or decoded.startswith("\\"):
        return None
    if PureWindowsPath(decoded).drive or PureWindowsPath(decoded).is_absolute():
        return None
    candidate = file_path.parent / decoded
    try:
        if not candidate.exists() or not candidate.is_file():
            return None
        resolved = candidate.resolve(strict=False)
    except OSError:
        return None
    if not _is_within(resolved, root) or is_reparse_point(candidate):
        return None
    return resolved


def _scan_markup_links(root: Path, protected: set[Path]) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            name for name in dirnames
            if not name.startswith(".") and not is_reparse_point(current / name))
        for filename in sorted(filenames):
            suffix = filename.lower()
            if suffix.endswith(".md"):
                kind = "md"
            elif suffix.endswith((".html", ".htm")):
                kind = "html"
            else:
                continue
            path = current / filename
            if is_reparse_point(path):
                continue
            try:
                text = path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            if kind == "md":
                cleaned = _strip_markdown_fences(_strip_html_comments(text))
                targets = _LINK_RE.findall(cleaned)
            else:
                cleaned = _strip_html_comments(text)
                targets = [next((group for group in match if group), "")
                           for match in _HREF_SRC_RE.findall(cleaned)]
            for target in targets:
                resolved = _resolve_link_target(
                    path, target, root, is_html=(kind == "html"))
                if resolved is not None:
                    protected.add(resolved)
