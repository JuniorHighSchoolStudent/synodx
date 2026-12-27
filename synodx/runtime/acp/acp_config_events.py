"""Extracted submodule ``acp_config_events`` from ``acp_stdio_client.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from synodx.runtime.execution.process_env_policy import (
    fold_env_key,
    lookup_env_value,
    merge_process_env,
    set_env_value,
    validate_blocked_env_keys,
)

from synodx.runtime.acp.acp_path_safety import (
    _COMPLETED_TOOL_STATUSES,
    _MAX_READ_RETURN_BYTES,
    _MAX_READ_SCAN_BYTES,
    _MUTATING_TOOL_KINDS,
    _READONLY_TOOL_KINDS,
    redact_sensitive_output_lines,
)
from synodx.runtime.acp.acp_usage_catalog import _decrement_stat, _increment_stat, _nonneg_count


def _merge_env(
    extra_env: Mapping[str, str] | None,
    permission_log_filter: str | None,
    *,
    blocked_env_keys: Sequence[str] = (),
) -> dict[str, str]:
    blocked = validate_blocked_env_keys(blocked_env_keys, case_insensitive=True)
    overrides = extra_env if isinstance(extra_env, Mapping) else None
    env = merge_process_env(overrides, blocked_env_keys=blocked, case_insensitive=True)
    if not isinstance(permission_log_filter, str) or not permission_log_filter.strip():
        return env
    rust = fold_env_key("RUST_LOG", case_insensitive=True)
    if any(fold_env_key(key, case_insensitive=True) == rust for key in blocked):
        raise ValueError("conflicting_env_policy")
    filt = permission_log_filter.strip()
    existing = lookup_env_value(env, "RUST_LOG", case_insensitive=True)
    existing_text = existing.strip() if isinstance(existing, str) else ""
    merged_log = f"{existing_text},{filt}" if existing_text else filt
    set_env_value(env, "RUST_LOG", merged_log, case_insensitive=True)
    return env


def _find_config_option(
    config_options: Any,
    *,
    categories: tuple[str, ...],
    ids: tuple[str, ...],
) -> Mapping[str, Any] | None:
    if not isinstance(config_options, list):
        return None
    for item in config_options:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("id") or "").strip()
        cat = str(item.get("category") or "").strip()
        if cid and (cat in categories or cid in ids):
            return item
    return None


def _extract_config_value(config_options: Any, *, categories: tuple[str, ...], ids: tuple[str, ...]) -> str | None:
    opt = _find_config_option(config_options, categories=categories, ids=ids)
    if opt is None:
        return None
    val = opt.get("currentValue")
    return val.strip() if isinstance(val, str) and val.strip() else None


def _find_config_id(config_options: Any, *, categories: tuple[str, ...], ids: tuple[str, ...]) -> str | None:
    opt = _find_config_option(config_options, categories=categories, ids=ids)
    return str(opt.get("id") or "").strip() or None if opt is not None else None


def _resolve_model_config_selection(
    config_options: Any,
    requested_model: str | None,
    requested_effort: str | None,
) -> tuple[str | None, str | None, str]:
    """Resolve model/effort against ACP configOptions (value, label, or compound)."""
    if not requested_model:
        return None, requested_effort, "none"
    model_opt = _find_config_option(config_options, categories=("model",), ids=("model",))
    if model_opt is None or not isinstance(model_opt.get("options"), list):
        return requested_model, requested_effort, "raw"
    opts = [o for o in model_opt["options"] if isinstance(o, Mapping)]
    values = [str(o.get("value") or "").strip() for o in opts if isinstance(o.get("value"), str)]
    if requested_model in values:
        return requested_model, requested_effort, "value"
    exact_name = [o for o in opts if str(o.get("name") or "").strip() == requested_model]
    if len(exact_name) == 1 and isinstance(exact_name[0].get("value"), str):
        return exact_name[0]["value"].strip(), requested_effort, "name"
    ci_name = [o for o in opts if str(o.get("name") or "").strip().casefold() == requested_model.casefold()]
    if len(ci_name) == 1 and isinstance(ci_name[0].get("value"), str):
        return ci_name[0]["value"].strip(), requested_effort, "name"
    effort_opt = _find_config_option(
        config_options,
        categories=("thought_level",),
        ids=("reasoning_effort", "thought_level", "thinking", "effort"),
    )
    if effort_opt is not None and isinstance(effort_opt.get("options"), list):
        e_vals = [str(o.get("value") or "").strip() for o in effort_opt["options"] if isinstance(o, Mapping)]
        for mval in sorted(values, key=len, reverse=True):
            if not mval or not requested_model.startswith(mval + "-"):
                continue
            suffix = requested_model[len(mval) + 1:]
            if suffix in e_vals:
                return mval, requested_effort or suffix, "compound"
    return requested_model, requested_effort, "raw"


def _label_for_config_value(config_options: Any, value: str | None) -> str | None:
    if not value:
        return None
    model_opt = _find_config_option(config_options, categories=("model",), ids=("model",))
    if model_opt is None or not isinstance(model_opt.get("options"), list):
        return None
    for opt in model_opt["options"]:
        if isinstance(opt, Mapping) and str(opt.get("value") or "").strip() == value:
            name = opt.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


def _mark_tool_activity_in_state(state: dict[str, Any]) -> None:
    callback = state.get("mark_tool_activity")
    if callable(callback):
        callback()
    else:
        state["saw_tool_activity"] = True
        if state.get("turn_completed_seen") or state.get("response_completed_seen"):
            return
        state["post_tool_chunks"] = []
        state["post_tool_reply_seen"] = False


def _reverse_denied_mutating_tool(
    state: dict[str, Any],
    tool_call_id: Any = None,
) -> None:
    """Reverse a previously registered mutating tool after denial or failure."""
    stats = state.get("stats")
    denied_ids = state.setdefault("denied_tool_ids", set())
    completed_ids = state.get("completed_tool_ids", ())
    categories = state.setdefault("tool_categories", {})
    cid: str | None = None
    explicit_id = tool_call_id.strip() if isinstance(tool_call_id, str) else ""
    if explicit_id:
        if (
            explicit_id not in denied_ids
            and explicit_id not in completed_ids
            and categories.get(explicit_id) == "mutating"
        ):
            cid = explicit_id
    elif tool_call_id is None or (isinstance(tool_call_id, str) and not explicit_id):
        if state.get("permission_policy", "deny_all") != "allow_all":
            for existing_id, category in reversed(list(categories.items())):
                if (
                    category == "mutating"
                    and existing_id not in denied_ids
                    and existing_id not in completed_ids
                ):
                    cid = existing_id
                    break
    if cid is None:
        return
    categories.pop(cid, None)
    denied_ids.add(cid)
    _decrement_stat(stats, "mutating_tool_calls")


def _handle_tool_call_event(update: Mapping[str, Any], state: dict[str, Any]) -> None:
    _mark_tool_activity_in_state(state)
    stats = state["stats"]
    seen_tools = state["seen_tools"]
    raw_id = update.get("toolCallId")
    if isinstance(raw_id, str) and raw_id.strip():
        cid = raw_id
    else:
        cid = f"call-{_nonneg_count(stats.get('tool_calls_count'))}"
    if cid in seen_tools:
        return
    seen_tools.add(cid)
    _increment_stat(stats, "tool_calls_count")
    tkind = str(update.get("kind") or "").strip().lower()
    categories = state.setdefault("tool_categories", {})
    if tkind in _MUTATING_TOOL_KINDS:
        _increment_stat(stats, "mutating_tool_calls")
        categories[cid] = "mutating"
    elif tkind in _READONLY_TOOL_KINDS:
        _increment_stat(stats, "readonly_tool_calls")
        categories[cid] = "readonly"
    status = update.get("status")
    if (
        isinstance(status, str)
        and status.strip().lower() in _COMPLETED_TOOL_STATUSES
        and cid
    ):
        state.setdefault("completed_tool_ids", set()).add(cid)


def _sanitize_content_text_fields(node: Any) -> None:
    if isinstance(node, dict):
        for key, value in list(node.items()):
            if key == "text" and isinstance(value, str):
                node[key] = redact_sensitive_output_lines(value)
            else:
                _sanitize_content_text_fields(value)
    elif isinstance(node, list):
        for item in node:
            _sanitize_content_text_fields(item)


def _resolve_workspace_target(raw_path: Any, ws_root: Path) -> Path:
    candidate = Path(str(raw_path))
    if candidate.is_absolute():
        return candidate.resolve()
    return (ws_root / candidate).resolve()


def _read_text_file_bounded(
    target: Path,
    *,
    line: int | None,
    limit: int | None,
) -> str:
    with target.open("rb") as handle:
        raw = handle.read(_MAX_READ_SCAN_BYTES)
    text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if line is None and limit is None:
        selected = text
    else:
        lines = text.splitlines(keepends=True)
        start = (line - 1) if line is not None else 0
        if limit is not None:
            selected_lines = lines[start:start + limit]
        else:
            selected_lines = lines[start:]
        selected = "".join(selected_lines)
    encoded = selected.encode("utf-8", errors="replace")
    if len(encoded) > _MAX_READ_RETURN_BYTES:
        encoded = encoded[:_MAX_READ_RETURN_BYTES]
        selected = encoded.decode("utf-8", errors="ignore")
    return selected


def _observed_from_set_model(response: Any) -> str | None:
    if not isinstance(response, Mapping):
        return None
    meta = response.get("_meta")
    if not isinstance(meta, Mapping):
        return None
    model_block = meta.get("model")
    if isinstance(model_block, Mapping) and isinstance(model_block.get("Ok"), str):
        return model_block["Ok"].strip() or None
    state = meta.get("modelState")
    if isinstance(state, Mapping) and isinstance(state.get("currentModelId"), str):
        return state["currentModelId"].strip() or None
    return None
