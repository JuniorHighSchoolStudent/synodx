"""Extracted submodule ``acp_tool_policy`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from synodx.runtime.acp.acp_path_safety import (
    _DIRECTORY_SEARCH_TOOL_KINDS,
    _MUTATING_TITLE_MARKERS,
    _MUTATING_TOOL_KINDS,
    _PATH_INPUT_KEYS,
    _READONLY_TOOL_KINDS,
    _SEARCH_INPUT_KEYS,
    _SEARCH_SENSITIVE_TOKENS,
    _SEARCH_TOKENS,
    _directory_has_sensitive_files,
    _record_outside_path_to_stats,
    _record_sensitive_path_to_stats,
    is_safe_readonly_path,
)
from synodx.runtime.acp.acp_usage_catalog import _increment_stat


def _get_raw_input(tool_call: Mapping[str, Any] | None) -> Any:
    if not isinstance(tool_call, Mapping):
        return None
    raw = tool_call.get("rawInput")
    if raw is None:
        raw = tool_call.get("raw_input")
    return raw


def _tool_call_raw_input(tool_call: Mapping[str, Any] | None) -> Mapping[str, Any]:
    raw = _get_raw_input(tool_call)
    return raw if isinstance(raw, Mapping) else {}


def _append_path_value(target: list[str], value: Any) -> None:
    if isinstance(value, str) and value.strip():
        target.append(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                target.append(item)


def _append_location_values(target: list[str], locations: Any) -> None:
    if isinstance(locations, str) and locations.strip():
        target.append(locations)
        return
    if isinstance(locations, Mapping):
        for key in ("path", "file_path", "filePath"):
            value = locations.get(key)
            if isinstance(value, str) and value.strip():
                target.append(value)
        return
    if isinstance(locations, (list, tuple)):
        for item in locations:
            if isinstance(item, str) and item.strip():
                target.append(item)
            elif isinstance(item, Mapping):
                for key in ("path", "file_path", "filePath"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        target.append(value)


def _extract_paths_from_raw_input(raw_input: Mapping[str, Any]) -> list[str]:
    if not isinstance(raw_input, Mapping):
        return []
    found: list[str] = []
    for key in ("path", "file_path", "filePath"):
        _append_path_value(found, raw_input.get(key))
    _append_location_values(found, raw_input.get("locations"))
    return list(dict.fromkeys(found))


def _extract_tool_call_paths(tool_call: Mapping[str, Any] | None) -> list[str]:
    return _extract_paths_from_raw_input(_tool_call_raw_input(tool_call))


def _extract_search_roots(tool_call: Mapping[str, Any] | None) -> list[str]:
    raw_input = _tool_call_raw_input(tool_call)
    found: list[str] = []
    for key in ("path", "file_path", "filePath", "root", "roots", "directory", "dir", "paths"):
        _append_path_value(found, raw_input.get(key))
    _append_location_values(found, raw_input.get("locations"))
    roots = list(dict.fromkeys(found))
    return roots if roots else ["."]


def _normalized_tool_kind(tool_kind: str | None, tool_call: Mapping[str, Any] | None) -> str:
    if isinstance(tool_kind, str) and tool_kind.strip():
        return tool_kind.strip().lower()
    if isinstance(tool_call, Mapping):
        for key in ("kind", "toolKind"):
            value = tool_call.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return ""


def _title_operation_tokens(value: str, paths: Sequence[str] = ()) -> list[str]:
    text = value
    cleaned_paths = sorted(
        (path.strip() for path in paths if isinstance(path, str) and path.strip()),
        key=len,
        reverse=True,
    )
    for path in cleaned_paths:
        text = re.sub(re.escape(path), " ", text, flags=re.IGNORECASE)
    fragments: list[str] = []
    for fragment in re.split(r"\s+", text):
        if not fragment:
            continue
        if (
            "/" in fragment
            or "\\" in fragment
            or re.search(r"\.[a-z0-9]{1,8}\b", fragment, re.IGNORECASE)
        ):
            continue
        fragments.append(fragment)
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", " ".join(fragments))
    return re.findall(r"[a-z0-9]+", spaced.lower())


def _tool_call_is_mutating(tool_kind: str | None, tool_call: Mapping[str, Any] | None) -> bool:
    kind = _normalized_tool_kind(tool_kind, tool_call)
    if kind in _MUTATING_TOOL_KINDS:
        return True
    if isinstance(tool_call, Mapping):
        for field in ("name", "toolName"):
            value = tool_call.get(field)
            if isinstance(value, str):
                spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)
                tokens = re.findall(r"[a-z0-9]+", spaced.lower())
                if any(token in _MUTATING_TITLE_MARKERS for token in tokens):
                    return True
        title = tool_call.get("title")
        if isinstance(title, str):
            tokens = _title_operation_tokens(title, _extract_tool_call_paths(tool_call))
            if any(token in _MUTATING_TITLE_MARKERS for token in tokens):
                return True
    return kind not in _READONLY_TOOL_KINDS


def _string_indicates_search(value: str) -> bool:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)
    tokens = re.findall(r"[a-z0-9]+", spaced.lower())
    return any(token in _SEARCH_TOKENS for token in tokens)


def _is_search_input_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.strip().lower().replace("_", "").replace("-", "")
    if not normalized or normalized in _PATH_INPUT_KEYS:
        return False
    return normalized in _SEARCH_INPUT_KEYS or _string_indicates_search(key)


def _raw_input_indicates_search(raw_input: Any) -> bool:
    if isinstance(raw_input, str):
        tokens = _title_operation_tokens(raw_input)
        return any(token in _SEARCH_TOKENS for token in tokens)
    if not isinstance(raw_input, Mapping):
        return False
    return any(_is_search_input_key(key) for key in raw_input)


def _is_directory_search_tool(
    tool_kind: str | None,
    tool_call: Mapping[str, Any] | None,
    workspace_root: str | os.PathLike[str] | None,
) -> bool:
    kind = _normalized_tool_kind(tool_kind, tool_call)
    if kind in _DIRECTORY_SEARCH_TOOL_KINDS:
        return True
    if not isinstance(tool_call, Mapping):
        return False
    for field in ("name", "toolName"):
        value = tool_call.get(field)
        if isinstance(value, str) and _string_indicates_search(value):
            return True
    if _raw_input_indicates_search(_get_raw_input(tool_call)):
        return True
    paths = _extract_tool_call_paths(tool_call)
    base = Path(workspace_root) if workspace_root is not None else None
    all_non_directory = bool(paths)
    for path_text in paths:
        try:
            candidate = Path(path_text)
            if not candidate.is_absolute() and base is not None:
                candidate = base / candidate
            if candidate.is_dir():
                return True
        except OSError:
            all_non_directory = False
            continue
    explicit_single_file_read = kind == "read" and all_non_directory
    if not explicit_single_file_read:
        title = tool_call.get("title")
        if isinstance(title, str):
            tokens = _title_operation_tokens(title, paths)
            if any(token in _SEARCH_TOKENS for token in tokens):
                return True
    return False


def _value_has_sensitive_search_token(value: Any) -> bool:
    if isinstance(value, str):
        lowered = value.lower()
        return any(token in lowered for token in _SEARCH_SENSITIVE_TOKENS)
    if isinstance(value, (list, tuple)):
        return any(_value_has_sensitive_search_token(item) for item in value)
    if isinstance(value, Mapping):
        return any(_value_has_sensitive_search_token(item) for item in value.values())
    return False


def _directory_search_is_allowed(
    tool_call: Mapping[str, Any] | None,
    workspace_root: str | os.PathLike[str],
) -> bool:
    raw_input = _get_raw_input(tool_call)
    if isinstance(raw_input, str):
        if _value_has_sensitive_search_token(raw_input):
            return False
    elif isinstance(raw_input, Mapping):
        for key, value in raw_input.items():
            if not _is_search_input_key(key):
                continue
            if _value_has_sensitive_search_token(value):
                return False
    ws_root = Path(workspace_root).resolve()
    for root in _extract_search_roots(tool_call):
        ok_root, _reason = is_safe_readonly_path(root, ws_root, allow_directory=True)
        if not ok_root:
            return False
        candidate = Path(root)
        try:
            resolved = (
                candidate.resolve()
                if candidate.is_absolute()
                else (ws_root / candidate).resolve()
            )
        except OSError:
            return False
        if _directory_has_sensitive_files(resolved, ws_root):
            return False
    return True


def _readonly_tool_allowed(
    tool_kind: str | None,
    tool_call: Mapping[str, Any] | None,
    workspace_root: str | os.PathLike[str] | None,
    stats: dict[str, Any] | None,
) -> bool:
    if _tool_call_is_mutating(tool_kind, tool_call):
        _increment_stat(stats, "denied_tool_calls")
        _increment_stat(stats, "denied_mutating_tool_calls")
        return False
    if _is_directory_search_tool(tool_kind, tool_call, workspace_root):
        if workspace_root is not None and not _directory_search_is_allowed(tool_call, workspace_root):
            _increment_stat(stats, "denied_tool_calls")
            _increment_stat(stats, "denied_sensitive_read_calls")
            return False
        return True
    if workspace_root is not None:
        paths = _extract_tool_call_paths(tool_call)
        if paths:
            ws_root = Path(workspace_root)
            single_file_target = len(paths) == 1
            for raw_path in paths:
                ok_p, reason = is_safe_readonly_path(raw_path, ws_root, allow_directory=False)
                if ok_p:
                    continue
                _increment_stat(stats, "denied_tool_calls")
                if reason == "sensitive_path_denied":
                    _increment_stat(stats, "denied_sensitive_read_calls")
                    if stats is not None and single_file_target:
                        _record_sensitive_path_to_stats(stats, raw_path, ws_root)
                elif reason == "outside_workspace":
                    if stats is not None and single_file_target:
                        _record_outside_path_to_stats(stats, raw_path, ws_root)
                return False
    return True


def _permission_option(options: Any, predicate: Callable[[Any], bool]) -> str | None:
    for opt in options or ():
        if not isinstance(opt, Mapping):
            continue
        if not predicate(opt.get("kind")):
            continue
        option_id = opt.get("optionId")
        if isinstance(option_id, str) and option_id:
            return option_id
    return None


def _allow_option(options: Any, *, prefer_always: bool) -> str | None:
    if prefer_always:
        chosen = _permission_option(options, lambda kind: kind == "allow_always")
        if chosen:
            return chosen
    chosen = _permission_option(options, lambda kind: kind == "allow_once")
    if chosen:
        return chosen
    return _permission_option(options, lambda kind: str(kind or "").startswith("allow"))


def _reject_option(options: Any) -> str | None:
    chosen = _permission_option(options, lambda kind: kind == "reject_once")
    if chosen:
        return chosen
    return _permission_option(options, lambda kind: str(kind or "").startswith("reject"))


def _selected_or_cancelled(option_id: str | None) -> dict[str, Any]:
    if isinstance(option_id, str) and option_id:
        return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return {"outcome": {"outcome": "cancelled"}}


def select_permission_outcome(
    options: Any,
    policy: str,
    *,
    tool_kind: str | None = None,
    tool_call: Mapping[str, Any] | None = None,
    workspace_root: str | os.PathLike[str] | None = None,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically select a permission option for reverse ACP requests."""
    if policy == "allow_all":
        return _selected_or_cancelled(_allow_option(options, prefer_always=True))
    if policy == "allow_readonly":
        if _readonly_tool_allowed(tool_kind, tool_call, workspace_root, stats):
            return _selected_or_cancelled(_allow_option(options, prefer_always=False))
        return _selected_or_cancelled(_reject_option(options))
    _increment_stat(stats, "denied_tool_calls")
    if _tool_call_is_mutating(tool_kind, tool_call):
        _increment_stat(stats, "denied_mutating_tool_calls")
    return _selected_or_cancelled(_reject_option(options))
