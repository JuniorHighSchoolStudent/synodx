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
from synodx.runtime.acp.acp_usage_catalog import (
    DEFAULT_MAX_READONLY_RETURN_BYTES,
    DEFAULT_MAX_READONLY_TOOL_CALLS,
    MAX_CONSECUTIVE_READONLY_BUDGET_DENIALS,
    _increment_stat,
    _nonneg_count,
    normalize_readonly_budget_limit,
    record_readonly_budget_denial_stats,
)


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
    items = locations if isinstance(locations, (list, tuple)) else (locations,)
    for item in items:
        if isinstance(item, str) and item.strip():
            target.append(item)
        elif isinstance(item, Mapping):
            for key in ("path", "file_path", "filePath"):
                _append_path_value(target, item.get(key))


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
    for path in sorted((p.strip() for p in paths if isinstance(p, str) and p.strip()), key=len, reverse=True):
        text = re.sub(re.escape(path), " ", text, flags=re.IGNORECASE)
    fragments = [
        frag for frag in re.split(r"\s+", text)
        if frag and "/" not in frag and "\\" not in frag and not re.search(r"\.[a-z0-9]{1,8}\b", frag, re.IGNORECASE)
    ]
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
    tool_kind: str | None, tool_call: Mapping[str, Any] | None,
    workspace_root: str | os.PathLike[str] | None, *, check_fs: bool = True,
) -> bool:
    kind = _normalized_tool_kind(tool_kind, tool_call)
    if kind in _DIRECTORY_SEARCH_TOOL_KINDS:
        return True
    if not isinstance(tool_call, Mapping):
        return False
    if any(isinstance(tool_call.get(f), str) and _string_indicates_search(tool_call[f]) for f in ("name", "toolName")):
        return True
    if _raw_input_indicates_search(_get_raw_input(tool_call)):
        return True
    paths = _extract_tool_call_paths(tool_call)
    base = Path(workspace_root) if workspace_root is not None else None
    all_non_directory = bool(paths)
    if check_fs:
        for path_text in paths:
            try:
                cand = Path(path_text)
                if not cand.is_absolute() and base is not None:
                    cand = base / cand
                if cand.is_dir():
                    return True
            except OSError:
                all_non_directory = False
    if not (kind == "read" and all_non_directory):
        title = tool_call.get("title")
        if isinstance(title, str) and any(t in _SEARCH_TOKENS for t in _title_operation_tokens(title, paths)):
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
    tool_call: Mapping[str, Any] | None, workspace_root: str | os.PathLike[str], *, check_fs: bool = True,
) -> bool:
    raw_input = _get_raw_input(tool_call)
    if isinstance(raw_input, str) and _value_has_sensitive_search_token(raw_input):
        return False
    if isinstance(raw_input, Mapping) and any(
        _is_search_input_key(k) and _value_has_sensitive_search_token(v) for k, v in raw_input.items()
    ):
        return False
    if not check_fs:
        return True
    ws_root = Path(workspace_root).resolve()
    for root in _extract_search_roots(tool_call):
        ok_root, _reason = is_safe_readonly_path(root, ws_root, allow_directory=True)
        if not ok_root:
            return False
        cand = Path(root)
        try:
            resolved = cand.resolve() if cand.is_absolute() else (ws_root / cand).resolve()
        except OSError:
            return False
        if _directory_has_sensitive_files(resolved, ws_root):
            return False
    return True


def _check_readonly_paths(
    paths: Sequence[str],
    workspace_root: str | os.PathLike[str],
    stats: dict[str, Any] | None,
    *,
    dir_as_budget: bool = False,
) -> str:
    ws_root = Path(workspace_root)
    single_file_target = len(paths) == 1
    first_sec: tuple[str, str] | None = None
    saw_dir_budget = False
    for raw_path in paths:
        ok_p, reason = is_safe_readonly_path(raw_path, ws_root, allow_directory=False)
        if ok_p:
            continue
        if dir_as_budget and reason == "not_regular_file":
            saw_dir_budget = True
            continue
        if first_sec is None or (reason == "sensitive_path_denied" and first_sec[0] != "sensitive_path_denied"):
            first_sec = (reason, raw_path)
    if first_sec is not None:
        reason, raw_path = first_sec
        _increment_stat(stats, "denied_tool_calls")
        if reason == "sensitive_path_denied":
            _increment_stat(stats, "denied_sensitive_read_calls")
            if stats is not None and single_file_target:
                _record_sensitive_path_to_stats(stats, raw_path, ws_root)
        elif reason == "outside_workspace" and stats is not None and single_file_target:
            _record_outside_path_to_stats(stats, raw_path, ws_root)
        return "security"
    return "budget" if saw_dir_budget else "ok"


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
            return _check_readonly_paths(paths, workspace_root, stats) == "ok"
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


def _allow_option(options: Any, *, prefer_always: bool, strict_once: bool = False) -> str | None:
    if strict_once:
        return _permission_option(options, lambda kind: kind == "allow_once")
    for target in (("allow_always", "allow_once") if prefer_always else ("allow_once",)):
        chosen = _permission_option(options, lambda kind, t=target: kind == t)
        if chosen:
            return chosen
    return _permission_option(options, lambda kind: str(kind or "").startswith("allow"))


def _reject_option(options: Any, *, strict_once: bool = False) -> str | None:
    chosen = _permission_option(options, lambda kind: kind == "reject_once")
    if chosen or strict_once:
        return chosen
    return _permission_option(options, lambda kind: str(kind or "").startswith("reject"))


def _selected_or_cancelled(option_id: str | None) -> dict[str, Any]:
    if isinstance(option_id, str) and option_id:
        return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return {"outcome": {"outcome": "cancelled"}}


def _budget_denial_outcome(options: Any, stats: dict[str, Any] | None, *, exhausted: bool) -> dict[str, Any]:
    if record_readonly_budget_denial_stats(stats, exhausted=exhausted):
        return {"outcome": {"outcome": "cancelled"}}
    return _selected_or_cancelled(_reject_option(options, strict_once=True))


def _select_budgeted_readonly_outcome(
    options: Any, tool_kind: str | None, tool_call: Mapping[str, Any] | None,
    workspace_root: str | os.PathLike[str] | None, stats: dict[str, Any] | None,
    max_calls: int | None, max_bytes: int | None, eff_calls: int, eff_bytes: int,
    byte_budget_exhausted: bool,
) -> dict[str, Any]:
    if _tool_call_is_mutating(tool_kind, tool_call):
        _increment_stat(stats, "denied_tool_calls")
        _increment_stat(stats, "denied_mutating_tool_calls")
        return _selected_or_cancelled(_reject_option(options, strict_once=True))
    if byte_budget_exhausted or (max_bytes is not None and eff_bytes >= max_bytes) or (max_calls is not None and eff_calls >= max_calls):
        return _budget_denial_outcome(options, stats, exhausted=True)
    if max_bytes is not None:
        if _is_directory_search_tool(tool_kind, tool_call, None, check_fs=False):
            if not _directory_search_is_allowed(tool_call, ".", check_fs=False):
                _increment_stat(stats, "denied_tool_calls")
                _increment_stat(stats, "denied_sensitive_read_calls")
                return _selected_or_cancelled(_reject_option(options, strict_once=True))
            return _budget_denial_outcome(options, stats, exhausted=False)
        paths = _extract_tool_call_paths(tool_call)
        if _normalized_tool_kind(tool_kind, tool_call) != "read" or not paths or workspace_root is None:
            return _budget_denial_outcome(options, stats, exhausted=False)
        path_status = _check_readonly_paths(paths, workspace_root, stats, dir_as_budget=True)
        if path_status != "ok":
            return _budget_denial_outcome(options, stats, exhausted=False) if path_status == "budget" else _selected_or_cancelled(_reject_option(options, strict_once=True))
    elif not _readonly_tool_allowed(tool_kind, tool_call, workspace_root, stats):
        return _selected_or_cancelled(_reject_option(options, strict_once=True))
    chosen = _allow_option(options, prefer_always=False, strict_once=True)
    if chosen is None:
        return _budget_denial_outcome(options, stats, exhausted=False)
    if stats is not None:
        stats["consecutive_readonly_budget_denials"] = 0
    return _selected_or_cancelled(chosen)


def select_permission_outcome(
    options: Any, policy: str, *,
    tool_kind: str | None = None, tool_call: Mapping[str, Any] | None = None,
    workspace_root: str | os.PathLike[str] | None = None, stats: dict[str, Any] | None = None,
    max_readonly_tool_calls: int | None = None, max_readonly_return_bytes: int | None = None,
    used_readonly_tool_calls: int | None = None, used_readonly_return_bytes: int | None = None,
    byte_budget_exhausted: bool = False, circuit_broken: bool = False,
) -> dict[str, Any]:
    """Deterministically select a permission option for reverse ACP requests."""
    if circuit_broken is True or (isinstance(stats, Mapping) and stats.get("readonly_budget_circuit_broken") is True):
        return {"outcome": {"outcome": "cancelled"}}
    max_calls = normalize_readonly_budget_limit(max_readonly_tool_calls)
    max_bytes = normalize_readonly_budget_limit(max_readonly_return_bytes)
    used_calls = normalize_readonly_budget_limit(used_readonly_tool_calls)
    used_bytes = normalize_readonly_budget_limit(used_readonly_return_bytes)
    if policy == "allow_all":
        return _selected_or_cancelled(_allow_option(options, prefer_always=True))
    if policy == "allow_readonly":
        if max_calls is not None or max_bytes is not None or byte_budget_exhausted:
            eff_calls = used_calls if used_calls is not None else (_nonneg_count(stats.get("readonly_budget_consumed_calls")) if isinstance(stats, Mapping) else 0)
            eff_bytes = used_bytes if used_bytes is not None else (_nonneg_count(stats.get("readonly_return_bytes")) if isinstance(stats, Mapping) else 0)
            return _select_budgeted_readonly_outcome(
                options, tool_kind, tool_call, workspace_root, stats,
                max_calls, max_bytes, eff_calls, eff_bytes, bool(byte_budget_exhausted),
            )
        if _readonly_tool_allowed(tool_kind, tool_call, workspace_root, stats):
            return _selected_or_cancelled(_allow_option(options, prefer_always=False))
        return _selected_or_cancelled(_reject_option(options))
    _increment_stat(stats, "denied_tool_calls")
    if _tool_call_is_mutating(tool_kind, tool_call):
        _increment_stat(stats, "denied_mutating_tool_calls")
    return _selected_or_cancelled(_reject_option(options))
