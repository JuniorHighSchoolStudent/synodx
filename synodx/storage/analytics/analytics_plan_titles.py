"""Parse shared WP ID -> semantic title pairs from frozen implementation plans (Layer 3)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from synodx.storage.analytics.analytics_semantic_titles import _looks_like_pure_path, _looks_like_pure_sha, sanitize_semantic_title

_PLAN_NUMBER_PREFIX = r"(?:\d+(?:\.\d+)*\.?\s+)?"
_PLAN_WP_TOKEN = r"(?:__integration__|WP[-_][A-Za-z0-9_-]+)"
_PLAN_H3_RE = re.compile(r"^\s*###\s+(?P<body>.+?)\s*$")
_PLAN_TICK_HEADING_RE = re.compile(
    r"^" + _PLAN_NUMBER_PREFIX + r"`(?P<wp>" + _PLAN_WP_TOKEN + r")`(?P<rest>.*)$",
    re.IGNORECASE,
)
_PLAN_PLAIN_HEADING_RE = re.compile(
    r"^" + _PLAN_NUMBER_PREFIX + r"(?P<wp>" + _PLAN_WP_TOKEN + r")(?P<rest>.*)$",
    re.IGNORECASE,
)
_PLAN_TABLE_TICK_ID_RE = re.compile(
    r"`\s*(" + _PLAN_WP_TOKEN + r")\s*`", re.IGNORECASE)
_PLAN_TABLE_PLAIN_ID_RE = re.compile(
    r"^(" + _PLAN_WP_TOKEN + r")$", re.IGNORECASE)
_PLAN_TASK_TRAITS = frozenset((
    "adapter_integration", "core_architecture", "domain_module",
    "high_risk_contract", "test_scaffold",
))
_PLAN_DEPENDENCY_LIST_RE = re.compile(
    r"^\[\s*(?:(?:`?WP[-_][A-Za-z0-9_-]+`?)\s*(?:,|，)?\s*)*\]$",
    re.IGNORECASE,
)
_PLAN_ROLE_CELL_RE = re.compile(
    r"^(?:EXEC|REVIEW|SUP|AUDIT)(?:[-_][A-Za-z0-9*]+)?$", re.IGNORECASE)
_PLAN_NUM_ROLE_CELL_RE = re.compile(r"^\d+\s*[（(][^）)]*[）)]$")
_PLAN_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_PLAN_PATH_EXT_RE = re.compile(
    r"\.(?:py|md|json|jsonl|txt|ya?ml|toml|cfg|ini|sh|ps1|js|css|html|svg|sql|lock)$",
    re.IGNORECASE,
)
_PLAN_REL_PATH_RE = re.compile(
    r"^[A-Za-z0-9_.*<>@:+~-]+(?:[\\/][A-Za-z0-9_.*<>@:+~-]+)+$")
_PLAN_HEADING_FILE_COUNT_RE = re.compile(
    r"\s*(?:[（(]\s*\d+\s*(?:个)?\s*(?:文件|files?)\s*[）)]"
    r"|[,，]\s*\d+\s*(?:个)?\s*(?:文件|files?)\s*)$",
    re.IGNORECASE,
)
_PLAN_TABLE_SKIP_HEADER_HINTS = (
    "commit", "sha", "hash", "状态", "status", "state", "rank",
    "写集", "文件", "路径", "write set", "write_set", "path", "files", "file",
    "属性", "trait", "依赖", "depend", "角色", "role", "验收", "accept",
    "层级", "tier", "分支", "branch", "派发", "dispatch",
)
_PLAN_TABLE_TITLE_HEADER_HINTS = (
    "说明", "标题", "描述", "目标", "职责", "范围", "内容", "摘要", "任务",
    "description", "title", "goal", "objective", "responsibility", "scope",
    "summary", "purpose", "task",
)


def _plan_content_lines(text: str) -> list[str] | None:
    """Return plan lines after optional YAML frontmatter and fenced code blocks."""
    lines = text.lstrip("\ufeff").splitlines()
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and lines[index].strip() == "---":
        closing = None
        for pos in range(index + 1, len(lines)):
            if lines[pos].strip() in ("---", "..."):
                closing = pos
                break
        if closing is None:
            return None
        index = closing + 1
    result: list[str] = []
    fenced = False
    for line in lines[index:]:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fenced = not fenced
            continue
        if not fenced:
            result.append(line)
    return result


def _normalize_plan_wp_id(raw: str) -> str:
    text = raw.strip()
    if text.lower() == "__integration__":
        return "__integration__"
    return text.upper()


def _strip_plan_title_counts(text: str) -> str:
    result = text.strip()
    while True:
        updated = _PLAN_HEADING_FILE_COUNT_RE.sub("", result).strip()
        if updated == result:
            return result
        result = updated


def _plan_heading_identity(body: str) -> tuple[str, str] | None:
    for pattern in (_PLAN_TICK_HEADING_RE, _PLAN_PLAIN_HEADING_RE):
        match = pattern.match(body)
        if match is not None:
            return match.group("wp"), match.group("rest")
    return None


def _plan_heading_title(rest: str) -> str | None:
    text = rest.strip()
    if not text:
        return None
    text = re.sub(r"^[\s:：\-—–|]+\s*", "", text)
    match = re.match(r"^[（(]([^）)]*)[）)]\s*[:：\-—–]?\s*(.*)$", text)
    if match is not None:
        inner, after = match.group(1), match.group(2)
        text = after.strip() if after.strip() else inner.strip()
    text = text.replace("`", "")
    if text.startswith("（") and text.endswith("）"):
        text = text[1:-1].strip()
    elif text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    text = _strip_plan_title_counts(text)
    text = re.sub(r"^[\s:：\-—–|]+\s*", "", text).strip().strip("*").strip()
    cleaned = sanitize_semantic_title(text)
    if cleaned is None or _looks_like_pure_path(cleaned) or _looks_like_pure_sha(cleaned):
        return None
    return cleaned


def _plan_piece_is_path(token: str) -> bool:
    if not token:
        return False
    if re.match(r"^[A-Za-z]:[\\/]", token) or token.startswith(("/", "\\")):
        return True
    if "/" in token or "\\" in token:
        return bool(_PLAN_REL_PATH_RE.match(token))
    return bool(_PLAN_PATH_EXT_RE.search(token)) and " " not in token


def _plan_cell_is_pure_paths(original: str) -> bool:
    text = original.replace("`", "")
    text = _PLAN_HTML_BR_RE.sub("\n", text)
    saw_path = False
    for chunk in text.splitlines():
        cleaned_chunk = re.sub(r"[（(][^）)]*[）)]", " ", chunk)
        for piece in re.split(r"[,，;；]", cleaned_chunk):
            token = piece.strip().strip("*").strip()
            if not token:
                continue
            if not _plan_piece_is_path(token):
                return False
            saw_path = True
    return saw_path


def _plan_cell_is_non_description(cleaned: str, original: str) -> bool:
    lowered = cleaned.lower()
    if lowered in _PLAN_TASK_TRAITS or lowered in ("-", "—", "–", "n/a", "none", "无"):
        return True
    if _PLAN_NUM_ROLE_CELL_RE.match(cleaned) or _PLAN_ROLE_CELL_RE.match(cleaned):
        return True
    if _PLAN_DEPENDENCY_LIST_RE.match(cleaned):
        return True
    if re.fullmatch(
            r"(?:WP[-_][A-Za-z0-9_-]+|\d+)", cleaned, re.IGNORECASE):
        return True
    return _plan_cell_is_pure_paths(original)


def _plan_table_description(cell: str) -> str | None:
    text = cell.strip()
    if not text:
        return None
    cleaned = _PLAN_HTML_BR_RE.sub(" ", text.replace("`", ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip("*").strip()
    if not cleaned or _plan_cell_is_non_description(cleaned, text):
        return None
    title = _strip_plan_title_counts(cleaned).strip("*").strip()
    title = sanitize_semantic_title(title)
    if title is None or _looks_like_pure_path(title) or _looks_like_pure_sha(title):
        return None
    return title


def _plan_table_wp_id(cell: str) -> str | None:
    text = cell.strip()
    match = _PLAN_TABLE_TICK_ID_RE.search(text)
    if match is not None:
        return match.group(1)
    match = _PLAN_TABLE_PLAIN_ID_RE.match(text.replace("*", "").strip())
    return match.group(1) if match is not None else None


def _plan_table_row(stripped: str) -> tuple[str | None, list[str]]:
    parts = [part.strip() for part in stripped.strip("|").split("|")]
    if len(parts) < 2:
        return None, []
    raw_wp = _plan_table_wp_id(parts[0])
    if raw_wp is None:
        return None, []
    return _normalize_plan_wp_id(raw_wp), parts[1:]


def _plan_table_title(
    cells: Sequence[str], column_order: Sequence[int] | None = None,
) -> str | None:
    indices = range(len(cells)) if column_order is None else column_order
    for index in indices:
        if 0 <= index < len(cells):
            title = _plan_table_description(cells[index])
            if title is not None:
                return title
    return None


def _plan_table_cells(stripped: str) -> list[str]:
    return [part.strip() for part in stripped.strip("|").split("|")]


def _plan_table_is_separator(stripped: str) -> bool:
    if not stripped.startswith("|"):
        return False
    cells = _plan_table_cells(stripped)
    return bool(cells) and all(
        re.fullmatch(r":?-{1,}:?", cell) for cell in cells)


def _plan_table_header_order(header_cells: Sequence[str]) -> list[int] | None:
    """Order description columns first while skipping non-semantic columns."""
    preferred: list[int] = []
    fallback: list[int] = []
    for offset, raw in enumerate(header_cells[1:]):
        lowered = str(raw).strip().strip("*`").strip().lower()
        if not lowered:
            continue
        if any(hint in lowered for hint in _PLAN_TABLE_SKIP_HEADER_HINTS):
            continue
        if any(hint in lowered for hint in _PLAN_TABLE_TITLE_HEADER_HINTS):
            preferred.append(offset)
        else:
            fallback.append(offset)
    if not preferred and not fallback:
        return None
    return preferred + fallback


def _plan_heading_titles(lines: Sequence[str]) -> tuple[dict[str, str], set[str]]:
    titles: dict[str, str] = {}
    heading_ids: set[str] = set()
    for line in lines:
        match = _PLAN_H3_RE.match(line)
        if match is None:
            continue
        body = re.sub(r"\s+#+\s*$", "", match.group("body")).strip()
        identity = _plan_heading_identity(body)
        if identity is None:
            continue
        raw_wp, rest = identity
        wp_id = _normalize_plan_wp_id(raw_wp)
        title = _plan_heading_title(rest)
        if title is None:
            continue
        heading_ids.add(wp_id)
        if wp_id not in titles:
            titles[wp_id] = title
    return titles, heading_ids


def _parse_plan_table_titles(
    lines: Sequence[str], titles: dict[str, str], heading_ids: set[str],
) -> None:
    index = 0
    column_order: list[int] | None = None
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped.startswith("|"):
            column_order = None
            index += 1
            continue
        if (index + 1 < len(lines)
                and _plan_table_is_separator(lines[index + 1].strip())):
            column_order = _plan_table_header_order(_plan_table_cells(stripped))
            index += 2
            continue
        wp_id, cells = _plan_table_row(stripped)
        if (wp_id is not None and wp_id not in heading_ids
                and wp_id not in titles):
            title = _plan_table_title(cells, column_order)
            if title is not None:
                titles[wp_id] = title
        index += 1


def parse_plan_wp_titles(text: str) -> dict[str, str]:
    """Parse shared WP ID -> semantic title pairs from a frozen implementation plan."""
    if not isinstance(text, str) or not text.strip():
        return {}
    lines = _plan_content_lines(text)
    if lines is None:
        return {}
    titles, heading_ids = _plan_heading_titles(lines)
    _parse_plan_table_titles(lines, titles, heading_ids)
    return titles
