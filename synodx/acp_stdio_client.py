"""Layer 1: Brand-neutral ACP v1 JSON-RPC 2.0 over stdio transport client.

Pure Python standard library implementation. Handles process spawn, NDJSON
framing, reverse permission/question responses, streaming usage collection,
dual-timer idle/wall timeouts, graceful session/cancel + session/close, and
process-tree termination without binding to any vendor or model brand.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .headless_subprocess_watchdog import terminate_process_tree
from .process_env_policy import (
    fold_env_key, lookup_env_value, merge_process_env, resolve_command_executable,
    set_env_value, validate_blocked_env_keys,
)
from .runtime_usage_extractor import (
    _NATIVE_USAGE_FIELDS,
    native_cost_from_ticks as _cost_from_ticks,
    native_explicit_total_tokens as _explicit_total_tokens,
    native_first_count as _first_count,
    native_pos_int as _pos_int,
    native_total_tokens as _native_total,
    native_usage_semantics as _usage_semantics,
)

ACP_PROTOCOL_VERSION = 1
_MAX_STDERR_TAIL_CHARS = 4096
_MAX_DENIED_PATH_RECORDS = 32
_MAX_READ_SCAN_BYTES = 2 * 1024 * 1024
_MAX_READ_RETURN_BYTES = 512 * 1024
_MAX_WRITE_BYTES = 4 * 1024 * 1024
_SENSITIVE_DIRS = frozenset({".git", ".aws", ".ssh", ".gnupg"})
_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_SENSITIVE_EXACT_FILES = frozenset({
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
    "credentials.json",
    "auth.json",
})
_SENSITIVE_PREFIXES = ("id_rsa", "id_ed25519")
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SEARCH_SENSITIVE_TOKENS = (
    ".env",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
    "credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
)
_MUTATING_TITLE_MARKERS = (
    "write",
    "edit",
    "delete",
    "execute",
    "shell",
    "bash",
    "cmd",
    "terminal",
    "patch",
    "move",
)
_WIN_FLAGS = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0)
    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
)
_AUTH_MARKERS = (
    "authentication failed", "authentication error", "authentication required",
    "auth failed", "auth error", "auth_required", "unauthorized",
    "unauthenticated", "not logged in", "sign in",
    "login required", "invalid api key", "invalid_api_key",
    "expired token", "invalid token",
    "http 401", "http 403",
)
_AUTH_HTTP_STATUS_RE = re.compile(
    r"(?:\bhttp(?:/\d(?:\.\d)?)?\s+"
    r"|\bstatus(?:\s*_?\s*code)?\s*[:=]\s*"
    r"|\berror(?:\s*_?\s*code)?\s*[:=]\s*)(?:401|403)\b",
    re.IGNORECASE,
)
_CAPACITY_MARKERS = (
    "resource-exhausted", "resource_exhausted", "at capacity",
    "rate limit", "rate_limit", "too many requests", "overloaded",
    "try again in a few minutes", "service unavailable", "http 429",
    "status 429", "status 503",
)
_MODEL_FAULT_MARKERS = (
    "model not found", "model_not_found", "unknown model",
    "unknown_model", "invalid model", "invalid_model",
)
_READONLY_TOOL_KINDS = frozenset({"read", "search", "fetch", "grep", "glob", "list", "ls", "find"})
_DIRECTORY_SEARCH_TOOL_KINDS = frozenset({"search", "grep", "glob", "list", "ls", "find"})
_SEARCH_TOKENS = frozenset({"grep", "rg", "glob", "find", "list", "ls", "search"})
_SEARCH_INPUT_KEYS = frozenset({"pattern", "query", "glob", "include", "regex", "search", "find", "grep"})
_PATH_INPUT_KEYS = frozenset({
    "path", "paths", "file", "files", "filepath", "targetfile",
    "filename", "uri", "cwd", "dir", "directory", "root",
})
_MUTATING_TOOL_KINDS = frozenset({"edit", "write", "delete", "execute", "move"})
_REVERSIBLE_TOOL_STATUSES = frozenset({"failed", "error", "denied", "cancelled", "rejected"})
_COMPLETED_TOOL_STATUSES = frozenset({"completed", "succeeded", "success", "done", "ok"})
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_METHOD_NOT_FOUND = -32601


def _is_sensitive_component(part: str) -> bool:
    if not isinstance(part, str):
        return False
    lowered = part.strip().lower()
    if not lowered:
        return False
    if lowered.startswith(".env"):
        return lowered not in _SAFE_ENV_TEMPLATES
    if lowered in _SENSITIVE_DIRS or lowered in _SENSITIVE_EXACT_FILES:
        return True
    if lowered.startswith(_SENSITIVE_PREFIXES):
        return True
    return lowered.endswith(_SENSITIVE_SUFFIXES)


def _has_invalid_raw_path_syntax(raw_path: Any) -> bool:
    if not isinstance(raw_path, str):
        return True
    if not raw_path.strip() or "\x00" in raw_path:
        return True
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        return True
    if raw_path.startswith("~"):
        return True
    if re.match(r"^[A-Za-z]:(?![\\/])", raw_path):
        return True
    without_drive = re.sub(r"^[A-Za-z]:", "", raw_path)
    if ":" in without_drive:
        return True
    return False


def is_safe_readonly_path(
    raw_path: Any,
    workspace_root: str | os.PathLike[str],
    *,
    allow_directory: bool = False,
) -> tuple[bool, str]:
    if _has_invalid_raw_path_syntax(raw_path):
        return False, "invalid_path"
    ws_root = Path(workspace_root).resolve()
    raw_p = Path(raw_path)
    joined = raw_p if raw_p.is_absolute() else (ws_root / raw_p)
    try:
        resolved = joined.resolve()
    except OSError:
        return False, "invalid_path"
    if not resolved.is_relative_to(ws_root):
        return False, "outside_workspace"
    if not raw_p.is_absolute():
        for part in raw_p.parts:
            if part not in (".", "..") and _is_sensitive_component(part):
                return False, "sensitive_path_denied"
    try:
        rel_parts = resolved.relative_to(ws_root).parts
    except ValueError:
        return False, "outside_workspace"
    if any(_is_sensitive_component(part) for part in rel_parts):
        return False, "sensitive_path_denied"
    if resolved == ws_root:
        if allow_directory:
            return True, "ok"
        return False, "not_regular_file"
    if resolved.exists() and resolved.is_dir() and not allow_directory:
        return False, "not_regular_file"
    return True, "ok"


def is_safe_workspace_write_path(
    raw_path: Any,
    workspace_root: str | os.PathLike[str],
) -> tuple[bool, str]:
    if _has_invalid_raw_path_syntax(raw_path):
        return False, "invalid_path"
    ws_root = Path(workspace_root).resolve()
    raw_p = Path(raw_path)
    joined = raw_p if raw_p.is_absolute() else (ws_root / raw_p)
    tail: list[str] = []
    ancestor = joined
    while not ancestor.exists() and ancestor != ancestor.parent:
        tail.append(ancestor.name)
        ancestor = ancestor.parent
    tail.reverse()
    if any(part == ".." for part in tail):
        return False, "outside_workspace"
    try:
        resolved_ancestor = ancestor.resolve()
        resolved = resolved_ancestor.joinpath(*tail) if tail else resolved_ancestor
        direct_resolved = joined.resolve()
    except OSError:
        return False, "invalid_path"
    if not resolved.is_relative_to(ws_root) or not direct_resolved.is_relative_to(ws_root):
        return False, "outside_workspace"
    if resolved == ws_root:
        return False, "not_regular_file"
    if not raw_p.is_absolute():
        for part in raw_p.parts:
            if part not in (".", "..") and _is_sensitive_component(part):
                return False, "sensitive_path_denied"
    try:
        rel_parts = resolved.relative_to(ws_root).parts
    except ValueError:
        return False, "outside_workspace"
    if any(_is_sensitive_component(part) for part in rel_parts):
        return False, "sensitive_path_denied"
    if resolved.exists() and resolved.is_dir():
        return False, "not_regular_file"
    return True, "ok"


def _directory_has_sensitive_files(
    target_dir: Path,
    workspace_root: Path,
    *,
    max_entries: int = 4096,
    max_depth: int = 16,
) -> bool:
    try:
        ws_root = workspace_root.resolve()
        start = target_dir.resolve()
    except (OSError, RuntimeError):
        return True
    if not start.is_relative_to(ws_root):
        return True
    if start != ws_root and _is_sensitive_component(start.name):
        return True
    stack: list[tuple[Path, int]] = [(start, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            return True
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited > max_entries:
                        return True
                    if _is_sensitive_component(entry.name):
                        return True
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                        entry_path = Path(entry.path)
                        resolved = entry_path.resolve()
                    except (OSError, RuntimeError):
                        return True
                    if not resolved.is_relative_to(ws_root):
                        return True
                    if is_dir:
                        stack.append((entry_path, depth + 1))
        except (OSError, RuntimeError):
            return True
    return False


def _line_has_sensitive_segment(line: str) -> bool:
    for segment in re.split(r"[/\\\s\"':=,;()\[\]{}<>|]+", line):
        if _is_sensitive_component(segment):
            return True
    return False


def redact_sensitive_output_lines(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    output: list[str] = []
    for line in text.splitlines(keepends=True):
        ending = ""
        body = line
        if body.endswith("\r\n"):
            ending = "\r\n"
            body = body[:-2]
        elif body.endswith("\n") or body.endswith("\r"):
            ending = body[-1]
            body = body[:-1]
        if _line_has_sensitive_segment(body):
            output.append("[REDACTED_SENSITIVE_PATH]" + ending)
        else:
            output.append(line)
    return "".join(output)


def _record_sensitive_denied_path(bucket: list[str], raw_path: str, ws_root: Path) -> None:
    try:
        ws_resolved = ws_root.resolve()
        candidate = Path(raw_path)
        joined = candidate if candidate.is_absolute() else (ws_resolved / candidate)
        label = joined.resolve().relative_to(ws_resolved).as_posix()
    except (ValueError, OSError, RuntimeError):
        label = Path(raw_path).name
    if label and label not in bucket and len(bucket) < _MAX_DENIED_PATH_RECORDS:
        bucket.append(label)


def _record_outside_denied_path(bucket: list[str], raw_path: str, ws_root: Path) -> None:
    ws_resolved = ws_root.resolve()
    candidate = Path(raw_path)
    joined = candidate if candidate.is_absolute() else (ws_resolved / candidate)
    try:
        target = joined.resolve()
    except (OSError, RuntimeError):
        target = joined
    try:
        label = os.path.relpath(target, ws_resolved).replace("\\", "/")
    except ValueError:
        label = f"<cross_drive>/{Path(raw_path).name.lower()}"
    if label and label not in bucket and len(bucket) < _MAX_DENIED_PATH_RECORDS:
        bucket.append(label)


def _record_sensitive_path_to_stats(stats: dict[str, Any], raw_path: str, ws_root: Path) -> None:
    bucket = stats.get("denied_sensitive_paths")
    if not isinstance(bucket, list):
        bucket = []
        stats["denied_sensitive_paths"] = bucket
    _record_sensitive_denied_path(bucket, raw_path, ws_root)


def _record_outside_path_to_stats(stats: dict[str, Any], raw_path: str, ws_root: Path) -> None:
    bucket = stats.get("denied_outside_paths")
    if not isinstance(bucket, list):
        bucket = []
        stats["denied_outside_paths"] = bucket
    _record_outside_denied_path(bucket, raw_path, ws_root)


def _new_turn_stats() -> dict[str, Any]:
    return {
        "telemetry_complete": False,
        "tool_calls_count": 0,
        "readonly_tool_calls": 0,
        "mutating_tool_calls": 0,
        "denied_tool_calls": 0,
        "denied_mutating_tool_calls": 0,
        "denied_sensitive_read_calls": 0,
        "denied_sensitive_paths": [],
        "denied_outside_paths": [],
        "post_tool_reply_present": False,
        "pre_tool_text": "",
        "compaction_count": 0,
    }


def _nonneg_count(value: Any) -> int:
    if type(value) is int and value >= 0:
        return value
    return 0


def _increment_stat(stats: dict[str, Any] | None, key: str, amount: int = 1) -> None:
    if stats is None:
        return
    stats[key] = _nonneg_count(stats.get(key, 0)) + amount


def _decrement_stat(stats: dict[str, Any] | None, key: str, amount: int = 1) -> None:
    if stats is None:
        return
    current = _nonneg_count(stats.get(key, 0))
    stats[key] = max(0, current - amount)


def _is_positive_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def client_capabilities_for_policy(permission_policy: str) -> dict[str, Any]:
    if permission_policy == "allow_readonly":
        return {"fs": {"readTextFile": True, "writeTextFile": False}}
    if permission_policy == "allow_all":
        return {"fs": {"readTextFile": True, "writeTextFile": True}}
    return {}


class AcpTransportError(RuntimeError):
    """Typed ACP transport or protocol failure with retryability classification."""

    def __init__(
        self,
        fault_kind: str,
        message: str,
        *,
        retryable: bool = False,
        diagnostic: str | None = None,
        rpc_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.fault_kind = fault_kind
        self.retryable = bool(retryable)
        self.diagnostic = diagnostic
        self.rpc_code = rpc_code


def sanitize_diagnostic_tail(text: str, limit: int = _MAX_STDERR_TAIL_CHARS) -> str:
    """Strip ANSI escape sequences and retain a bounded trailing slice."""
    cleaned = _ANSI_RE.sub("", text or "")
    return cleaned[-limit:] if len(cleaned) > limit else cleaned


def classify_acp_error(
    message: str,
    *,
    stderr_tail: str = "",
    rpc_code: int | None = None,
) -> AcpTransportError:
    """Classify an ACP error text/code into a deterministic fault_kind."""
    combined = f"{message}\n{stderr_tail}".lower()
    diag = sanitize_diagnostic_tail(stderr_tail) or None
    if any(marker in combined for marker in _AUTH_MARKERS) or _AUTH_HTTP_STATUS_RE.search(combined) is not None:
        return AcpTransportError(
            "auth_required", message or "ACP authentication required",
            retryable=False, diagnostic=diag, rpc_code=rpc_code,
        )
    if any(marker in combined for marker in _MODEL_FAULT_MARKERS):
        return AcpTransportError(
            "model_not_found", message or "ACP model not found",
            retryable=False, diagnostic=diag, rpc_code=rpc_code,
        )
    if any(marker in combined for marker in _CAPACITY_MARKERS):
        return AcpTransportError(
            "capacity_exhausted", message or "Backend capacity exhausted",
            retryable=True, diagnostic=diag, rpc_code=rpc_code,
        )
    if rpc_code is not None and -32700 <= rpc_code <= -32600:
        return AcpTransportError(
            "protocol_error", message or f"ACP JSON-RPC error {rpc_code}",
            retryable=False, diagnostic=diag, rpc_code=rpc_code,
        )
    return AcpTransportError(
        "native_failure", message or "ACP request failed",
        retryable=True, diagnostic=diag, rpc_code=rpc_code,
    )


def _parse_response_usage(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Parse Messages-style disjoint input buckets from response_completed."""
    base_in = _first_count(raw, _NATIVE_USAGE_FIELDS["input_tokens"])
    cache_read = _pos_int(raw.get("cache_read_input_tokens"))
    if cache_read is None:
        cache_read = _first_count(raw, _NATIVE_USAGE_FIELDS["cached_input_tokens"])
    cache_create = _pos_int(raw.get("cache_creation_input_tokens"))
    output = _first_count(raw, _NATIVE_USAGE_FIELDS["output_tokens"])
    reason = _first_count(raw, _NATIVE_USAGE_FIELDS["reasoning_tokens"])
    result: dict[str, Any] = {
        "input_includes_cached": True, "input_includes_cached_known": True,
    }
    for key, value in (("input_tokens", None if base_in is None else
                        base_in + (cache_read or 0) + (cache_create or 0)),
                       ("cached_input_tokens", cache_read),
                       ("output_tokens", output), ("reasoning_tokens", reason)):
        if value is not None:
            result[key] = value
    _usage_semantics(raw, result, "output_includes_reasoning", reason)
    total = _first_count(raw, _NATIVE_USAGE_FIELDS["total_tokens"])
    if total is None:
        total = _native_total(result)
    if total is not None:
        result["total_tokens"] = total
    return result


def parse_native_usage(raw: Any) -> dict[str, Any]:
    """Parse camelCase or snake_case ACP native usage payloads."""
    if not isinstance(raw, Mapping):
        return {}
    if any(k in raw for k in ("cache_read_input_tokens", "cache_creation_input_tokens")):
        return _parse_response_usage(raw)
    result: dict[str, Any] = {}
    for field, aliases in _NATIVE_USAGE_FIELDS.items():
        value = _first_count(raw, aliases)
        if value is not None:
            result[field] = value
    _usage_semantics(raw, result, "input_includes_cached", result.get("cached_input_tokens"))
    _usage_semantics(raw, result, "output_includes_reasoning", result.get("reasoning_tokens"))
    if "total_tokens" not in result:
        total = _native_total(result)
        if total is not None:
            result["total_tokens"] = total
    cost = _cost_from_ticks(raw.get("costUsdTicks"))
    if cost is not None:
        result["cost_usd"] = cost
    return result


class AcpUsageAccumulator:
    """Tracks streamed response/turn usage without double-counting."""

    def __init__(self) -> None:
        self._seen_messages: set[str] = set()
        self._summed: dict[str, int] = {}
        self._turn_final: dict[str, Any] = {}
        self._semantics: dict[str, bool | None] = {}
        self._explicit_seen: dict[str, set[bool]] = {}
        self._total_unreliable = False
        self._semantics_conflict = False
        self._explicit_final_total = False
        self._explicit_final_total_value: int | None = None

    def _observe_semantics(self, parsed: Mapping[str, Any]) -> None:
        for count, flag in (("cached_input_tokens", "input_includes_cached"),
                            ("reasoning_tokens", "output_includes_reasoning")):
            explicit = (
                parsed.get(flag)
                if parsed.get(flag + "_known") is True
                and isinstance(parsed.get(flag), bool) else None
            )
            if isinstance(explicit, bool):
                seen = self._explicit_seen.setdefault(flag, set())
                seen.add(explicit)
                if len(seen) > 1:
                    self._semantics_conflict = True
                    self._semantics[flag] = None
                    self._total_unreliable = True
                    self._summed.pop("total_tokens", None)
                    continue
            if not parsed.get(count) and explicit is None:
                continue
            if flag not in self._semantics:
                self._semantics[flag] = explicit
            elif self._semantics[flag] != explicit:
                prev = self._semantics[flag]
                if isinstance(prev, bool) and isinstance(explicit, bool):
                    self._semantics_conflict = True
                self._semantics[flag] = None
                self._total_unreliable = True
                self._summed.pop("total_tokens", None)
            if self._semantics[flag] is None and explicit is not None:
                self._total_unreliable = True
                self._summed.pop("total_tokens", None)

    def observe_response(self, usage_raw: Any, message_id: str | None = None) -> None:
        if message_id:
            if message_id in self._seen_messages:
                return
            self._seen_messages.add(message_id)
        parsed = parse_native_usage(usage_raw)
        self._observe_semantics(parsed)
        if any(k in parsed for k in ("input_tokens", "output_tokens")) and "total_tokens" not in parsed:
            self._total_unreliable = True
            self._summed.pop("total_tokens", None)
        for key in ("input_tokens", "cached_input_tokens", "output_tokens",
                    "reasoning_tokens", "total_tokens"):
            val = parsed.get(key)
            if type(val) is int and not (key == "total_tokens" and self._total_unreliable):
                self._summed[key] = self._summed.get(key, 0) + val

    def observe_turn_or_rpc(self, usage_raw: Any) -> None:
        parsed = parse_native_usage(usage_raw)
        if parsed:
            self._observe_semantics(parsed)
            self._turn_final.update(parsed)
        explicit_total = _explicit_total_tokens(usage_raw)
        if explicit_total is not None:
            self._explicit_final_total = True
            self._explicit_final_total_value = explicit_total

    def snapshot(self) -> dict[str, Any]:
        merged: dict[str, Any] = dict(self._summed)
        merged.update(self._turn_final)
        if not merged and not self._semantics and self._explicit_final_total_value is None:
            return {}
        for flag in ("input_includes_cached", "output_includes_reasoning"):
            value = self._semantics.get(flag)
            merged[flag] = value if value is not None else False
            merged[flag + "_known"] = value is not None
        if self._semantics_conflict:
            merged["total_tokens"] = None
        elif self._total_unreliable and not self._explicit_final_total:
            merged["total_tokens"] = None
        if not self._semantics_conflict and self._explicit_final_total_value is not None:
            merged["total_tokens"] = self._explicit_final_total_value
        return merged


def _extract_effort_ids(meta: Mapping[str, Any]) -> list[str]:
    efforts = meta.get("reasoningEfforts")
    if not isinstance(efforts, list):
        return []
    found: list[str] = []
    for item in efforts:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id") or item.get("value")
        if isinstance(raw_id, str) and raw_id.strip() and raw_id.strip() not in found:
            found.append(raw_id.strip())
    return found


def parse_acp_model_catalog(raw: Any) -> dict[str, Any] | None:
    """Normalize an ACP modelState dict into a brand-neutral catalog."""
    if not isinstance(raw, Mapping):
        return None
    if isinstance(raw.get("result"), Mapping) and "availableModels" in raw["result"]:
        raw = raw["result"]
    available = raw.get("availableModels")
    if not isinstance(available, list):
        return None
    models: list[dict[str, Any]] = []
    for item in available:
        if not isinstance(item, Mapping):
            continue
        model_id = item.get("modelId") or item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        label = item.get("name") if isinstance(item.get("name"), str) else model_id
        meta = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else {}
        row: dict[str, Any] = {"id": model_id.strip(), "label": label.strip()}
        ctx = _pos_int(meta.get("totalContextTokens"))
        if ctx is not None and ctx > 0:
            row["context_window"] = ctx
        efforts = _extract_effort_ids(meta)
        if efforts:
            row["reasoning_efforts"] = efforts
        models.append(row)
    if not models:
        return None
    default = raw.get("currentModelId")
    default_id = default.strip() if isinstance(default, str) and default.strip() else models[0]["id"]
    return {"default_model": default_id, "models": models}


def parse_config_options_catalog(config_options: Any) -> dict[str, Any] | None:
    """Fallback catalog extraction from standard ACP session configOptions."""
    if not isinstance(config_options, list):
        return None
    model_opt = next(
        (item for item in config_options
         if isinstance(item, Mapping)
         and (item.get("category") == "model" or item.get("id") == "model")),
        None,
    )
    if not isinstance(model_opt, Mapping) or not isinstance(model_opt.get("options"), list):
        return None
    effort_opt = next(
        (item for item in config_options
         if isinstance(item, Mapping)
         and (item.get("category") == "thought_level"
              or item.get("id") in ("reasoning_effort", "thought_level", "thinking", "effort"))),
        None,
    )
    efforts = []
    if isinstance(effort_opt, Mapping) and isinstance(effort_opt.get("options"), list):
        for opt in effort_opt["options"]:
            if isinstance(opt, Mapping) and isinstance(opt.get("value"), str) and opt["value"].strip():
                efforts.append(opt["value"].strip())
    models: list[dict[str, Any]] = []
    for opt in model_opt["options"]:
        if not isinstance(opt, Mapping):
            continue
        mid = opt.get("value")
        if not isinstance(mid, str) or not mid.strip():
            continue
        label = opt.get("name") if isinstance(opt.get("name"), str) and opt["name"].strip() else mid
        row: dict[str, Any] = {"id": mid.strip(), "label": label.strip()}
        if efforts:
            row["reasoning_efforts"] = list(efforts)
        models.append(row)
    if not models:
        return None
    cur = model_opt.get("currentValue")
    default_id = cur.strip() if isinstance(cur, str) and cur.strip() else models[0]["id"]
    return {"default_model": default_id, "models": models}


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


class AcpStdioClient:
    """Line-delimited JSON-RPC 2.0 ACP v1 stdio client."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        permission_log_filter: str | None = None,
        blocked_env_keys: Sequence[str] = (),
        client_name: str = "synodx",
        client_version: str = "0.1.0",
    ) -> None:
        self._argv = [str(part) for part in argv]
        self._cwd = os.path.abspath(os.fspath(cwd)) if cwd is not None else None
        self._blocked_env_keys = validate_blocked_env_keys(blocked_env_keys)
        self._env = _merge_env(
            env, permission_log_filter, blocked_env_keys=self._blocked_env_keys)
        self._client_name = client_name
        self._client_version = client_version
        self._proc: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._stderr_tail = ""
        self._next_id = 0
        self._closed = False
        self.initialize_result: dict[str, Any] = {}
        self.session_id: str | None = None
        self._session_cwd: str | None = None
        self.config_options: list[dict[str, Any]] = []
        self.last_turn_stats: dict[str, Any] = _new_turn_stats()
        self._active_turn: dict[str, Any] | None = None

    @property
    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return self._stderr_tail

    def start(self) -> None:
        if self._proc is not None:
            return
        if not self._argv or not self._argv[0].strip():
            raise AcpTransportError("not_installed", "ACP command argv is empty", retryable=False)
        argv = list(self._argv)
        resolved = resolve_command_executable(
            argv[0], self._env, blocked_env_keys=self._blocked_env_keys)
        if not resolved:
            raise AcpTransportError(
                "not_installed", f"ACP executable not found: {self._argv[0]}", retryable=False)
        argv[0] = resolved
        kwargs: dict[str, Any] = (
            {"creationflags": _WIN_FLAGS} if os.name == "nt" else {"start_new_session": True}
        )
        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=self._cwd,
                env=self._env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                **kwargs,
            )
        except FileNotFoundError as exc:
            raise AcpTransportError(
                "not_installed", f"ACP executable not found: {self._argv[0]}", retryable=False
            ) from exc
        except OSError as exc:
            raise AcpTransportError(
                "unavailable", f"Failed to spawn ACP process: {exc}", retryable=True
            ) from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except ValueError:
                    self._messages.put({"_kind": "parse_error", "raw": text[:400]})
                    continue
                if isinstance(payload, dict):
                    self._messages.put({"_kind": "jsonrpc", "payload": payload})
        finally:
            self._messages.put({"_kind": "eof", "returncode": self._proc.poll()})

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for chunk in iter(lambda: self._proc.stderr.read(4096), ""):
            if not chunk:
                break
            with self._stderr_lock:
                self._stderr_tail = sanitize_diagnostic_tail(self._stderr_tail + chunk)

    def _send_json(self, message: Mapping[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._closed:
            raise AcpTransportError("unavailable", "ACP transport is not connected", retryable=True)
        wire = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                self._proc.stdin.write(wire)
                self._proc.stdin.flush()
            except OSError as exc:
                raise AcpTransportError(
                    "process_exited", f"ACP stdin write failed: {exc}",
                    retryable=True, diagnostic=self.stderr_tail or None,
                ) from exc

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._send_json({"jsonrpc": "2.0", "method": method, "params": dict(params)})

    def _send_rpc_error(self, req_id: Any, code: int, message: str) -> None:
        self._send_json({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        })

    def _resolve_workspace_root(self) -> Path:
        base = self._session_cwd or self._cwd or os.getcwd()
        return Path(base).resolve()

    def _valid_session_param(self, params: Mapping[str, Any]) -> bool:
        if self.session_id is None:
            return True
        return params.get("sessionId") == self.session_id

    def _reverse_turn_state(self) -> dict[str, Any]:
        if isinstance(self._active_turn, dict):
            return self._active_turn
        state: dict[str, Any] = {
            "stats": self.last_turn_stats,
            "seen_tools": set(),
            "tool_categories": {},
            "denied_tool_ids": set(),
            "completed_tool_ids": set(),
            "saw_tool_activity": False,
            "post_tool_reply_seen": False,
            "response_completed_seen": False,
            "turn_completed_seen": False,
            "mark_tool_activity": None,
        }
        self._active_turn = state
        return state

    def _track_reverse_tool_request(self, state: dict[str, Any]) -> None:
        _increment_stat(state["stats"], "tool_calls_count")
        _mark_tool_activity_in_state(state)

    def _account_denied_permission_tool(
        self,
        state: dict[str, Any],
        tool_call: Mapping[str, Any],
    ) -> None:
        stats = state["stats"]
        cid_value = tool_call.get("toolCallId")
        cid = cid_value.strip() if isinstance(cid_value, str) and cid_value.strip() else None
        if cid is None:
            _increment_stat(stats, "tool_calls_count")
            return
        denied_ids = state.setdefault("denied_tool_ids", set())
        seen_tools = state["seen_tools"]
        if cid not in seen_tools:
            denied_ids.add(cid)
            seen_tools.add(cid)
            _increment_stat(stats, "tool_calls_count")
            return
        categories = state.setdefault("tool_categories", {})
        category = categories.get(cid)
        if category == "mutating":
            _reverse_denied_mutating_tool(state, cid)
            return
        categories.pop(cid, None)
        denied_ids.add(cid)
        if category == "readonly":
            _decrement_stat(stats, "readonly_tool_calls")

    def _reply_permission_request(
        self,
        req_id: Any,
        params: Mapping[str, Any],
        permission_policy: str,
    ) -> None:
        state = self._reverse_turn_state()
        stats = state["stats"]
        raw_tool_call = params.get("toolCall")
        tool_call = raw_tool_call if isinstance(raw_tool_call, Mapping) else {}
        kind = tool_call.get("kind") if isinstance(tool_call.get("kind"), str) else None
        workspace_root = self._resolve_workspace_root()
        state["response_completed_seen"] = False
        state["turn_completed_seen"] = False
        _mark_tool_activity_in_state(state)
        before_denied = _nonneg_count(stats.get("denied_tool_calls"))
        outcome = select_permission_outcome(
            params.get("options"),
            permission_policy,
            tool_kind=kind,
            tool_call=tool_call,
            workspace_root=workspace_root,
            stats=stats,
        )
        after_denied = _nonneg_count(stats.get("denied_tool_calls"))
        if after_denied > before_denied:
            self._account_denied_permission_tool(state, tool_call)
        self._send_json({"jsonrpc": "2.0", "id": req_id, "result": outcome})

    def _reply_fs_read_text_file(
        self,
        req_id: Any,
        params: Mapping[str, Any],
        permission_policy: str,
    ) -> None:
        if not self._valid_session_param(params):
            self._send_rpc_error(req_id, -32602, "Invalid sessionId")
            return
        if "line" in params and not _is_positive_int(params.get("line")):
            self._send_rpc_error(req_id, -32602, "Invalid line")
            return
        if "limit" in params and not _is_positive_int(params.get("limit")):
            self._send_rpc_error(req_id, -32602, "Invalid limit")
            return
        state = self._reverse_turn_state()
        stats = state["stats"]
        self._track_reverse_tool_request(state)
        ws_root = self._resolve_workspace_root()
        if permission_policy == "deny_all":
            _increment_stat(stats, "denied_tool_calls")
            self._send_rpc_error(req_id, -32000, "Read denied: permission_policy")
            return
        raw_path = params.get("path")
        ok_p, reason = is_safe_readonly_path(raw_path, ws_root, allow_directory=False)
        if not ok_p:
            _increment_stat(stats, "denied_tool_calls")
            if reason == "sensitive_path_denied":
                _increment_stat(stats, "denied_sensitive_read_calls")
                _record_sensitive_path_to_stats(stats, str(raw_path), ws_root)
            elif reason == "outside_workspace":
                _record_outside_path_to_stats(stats, str(raw_path), ws_root)
            self._send_rpc_error(req_id, -32000, f"Read denied: {reason}")
            return
        target = _resolve_workspace_target(raw_path, ws_root)
        if not target.is_file():
            self._send_rpc_error(req_id, -32001, "File not found")
            return
        line = params.get("line") if "line" in params else None
        limit = params.get("limit") if "limit" in params else None
        try:
            content = _read_text_file_bounded(target, line=line, limit=limit)
        except OSError:
            self._send_rpc_error(req_id, -32000, "Read failed")
            return
        _increment_stat(stats, "readonly_tool_calls")
        self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"content": content}})

    def _reply_fs_write_text_file(
        self,
        req_id: Any,
        params: Mapping[str, Any],
        permission_policy: str,
    ) -> None:
        if not self._valid_session_param(params):
            self._send_rpc_error(req_id, -32602, "Invalid sessionId")
            return
        content = params.get("content")
        if not isinstance(content, str):
            self._send_rpc_error(req_id, -32602, "Invalid content")
            return
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError:
            self._send_rpc_error(req_id, -32602, "Invalid content")
            return
        if len(encoded) > _MAX_WRITE_BYTES:
            self._send_rpc_error(req_id, -32602, "Content too large")
            return
        state = self._reverse_turn_state()
        stats = state["stats"]
        state.setdefault("permission_policy", permission_policy)
        state["response_completed_seen"] = False
        state["turn_completed_seen"] = False
        self._track_reverse_tool_request(state)
        ws_root = self._resolve_workspace_root()
        if permission_policy != "allow_all":
            _increment_stat(stats, "denied_tool_calls")
            _increment_stat(stats, "denied_mutating_tool_calls")
            _reverse_denied_mutating_tool(state, params.get("toolCallId"))
            self._send_rpc_error(req_id, -32000, "Write denied: permission_policy")
            return
        raw_path = params.get("path")
        ok_p, reason = is_safe_workspace_write_path(raw_path, ws_root)
        if not ok_p:
            _increment_stat(stats, "denied_tool_calls")
            _increment_stat(stats, "denied_mutating_tool_calls")
            _reverse_denied_mutating_tool(state, params.get("toolCallId"))
            self._send_rpc_error(req_id, -32000, f"Write denied: {reason}")
            return
        target = _resolve_workspace_target(raw_path, ws_root)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
        except OSError:
            _reverse_denied_mutating_tool(state, params.get("toolCallId"))
            self._send_rpc_error(req_id, -32000, "Write failed")
            return
        _increment_stat(stats, "mutating_tool_calls")
        self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})

    def _reply_terminal_request(
        self,
        req_id: Any,
        method: str,
        permission_policy: str,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        state = self._reverse_turn_state()
        stats = state["stats"]
        state.setdefault("permission_policy", permission_policy)
        state["response_completed_seen"] = False
        state["turn_completed_seen"] = False
        self._track_reverse_tool_request(state)
        if permission_policy != "allow_all":
            _increment_stat(stats, "denied_tool_calls")
            _increment_stat(stats, "denied_mutating_tool_calls")
            raw_tid = params.get("toolCallId") if isinstance(params, Mapping) else None
            _reverse_denied_mutating_tool(state, raw_tid)
            self._send_rpc_error(req_id, -32000, "Terminal access denied")
            return
        self._send_rpc_error(
            req_id,
            _METHOD_NOT_FOUND,
            f"Unsupported client method: {method}",
        )

    def _reply_server_request(
        self,
        req_id: Any,
        method: str,
        params: Mapping[str, Any],
        permission_policy: str,
    ) -> None:
        if method == "session/request_permission":
            self._reply_permission_request(req_id, params, permission_policy)
            return
        if method == "fs/read_text_file":
            self._reply_fs_read_text_file(req_id, params, permission_policy)
            return
        if method == "fs/write_text_file":
            self._reply_fs_write_text_file(req_id, params, permission_policy)
            return
        if isinstance(method, str) and method.startswith("terminal/"):
            self._reply_terminal_request(req_id, method, permission_policy, params)
            return
        if "question" in method.lower():
            self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": "cancelled"}})
            return
        self._send_rpc_error(
            req_id,
            _METHOD_NOT_FOUND,
            f"Unsupported client method: {method}",
        )

    def _dispatch_rpc_response(self, msg: Mapping[str, Any]) -> Any:
        if "error" in msg and msg["error"] is not None:
            err = msg["error"] if isinstance(msg["error"], Mapping) else {"message": str(msg["error"])}
            code = err.get("code") if type(err.get("code")) is int else None
            text = str(err.get("message") or err.get("data") or "ACP error")
            if isinstance(err.get("data"), str) and err["data"] and err["data"] not in text:
                text = f"{text}: {err['data']}"
            raise classify_acp_error(text, stderr_tail=self.stderr_tail, rpc_code=code)
        return msg.get("result")

    def request(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_sec: float = 30.0,
        idle_timeout_sec: float | None = None,
        permission_policy: str = "deny_all",
        on_notification: Callable[[str, dict[str, Any]], None] | None = None,
        on_heartbeat: Callable[[float], None] | None = None,
        cancel_session_id: str | None = None,
    ) -> Any:
        self._next_id += 1
        req_id = self._next_id
        self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params)})
        started = last_activity = last_hb = time.monotonic()
        while True:
            now = time.monotonic()
            if now - started >= timeout_sec:
                self._cancel_best_effort(cancel_session_id)
                raise AcpTransportError(
                    "timeout", f"ACP {method} exceeded wall timeout ({timeout_sec}s)",
                    retryable=True, diagnostic=self.stderr_tail or None,
                )
            if idle_timeout_sec is not None and now - last_activity >= idle_timeout_sec:
                self._cancel_best_effort(cancel_session_id)
                raise AcpTransportError(
                    "idle_timeout", f"ACP {method} stalled with no events for {idle_timeout_sec}s",
                    retryable=True, diagnostic=self.stderr_tail or None,
                )
            if on_heartbeat is not None and now - last_hb >= 10.0:
                on_heartbeat(now - started)
                last_hb = now
            wait = min(0.25, max(0.02, timeout_sec - (now - started)))
            try:
                envelope = self._messages.get(timeout=wait)
            except queue.Empty:
                continue
            kind = envelope.get("_kind")
            if kind == "eof":
                rc = envelope.get("returncode")
                if rc is None and self._proc is not None:
                    rc = self._proc.poll()
                tail = self.stderr_tail
                err = classify_acp_error(
                    f"ACP process exited before responding to {method} (rc={rc})",
                    stderr_tail=tail,
                )
                if err.fault_kind == "native_failure":
                    err = AcpTransportError(
                        "process_exited", str(err), retryable=True, diagnostic=tail or None
                    )
                raise err
            if kind == "parse_error":
                last_activity = time.monotonic()
                continue
            msg = envelope["payload"]
            if "id" in msg and "method" not in msg:
                if msg["id"] == req_id:
                    return self._dispatch_rpc_response(msg)
                continue
            last_activity = time.monotonic()
            if "id" in msg and isinstance(msg.get("method"), str):
                req_params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                self._reply_server_request(msg["id"], msg["method"], req_params, permission_policy)
                continue
            if isinstance(msg.get("method"), str) and on_notification is not None:
                notif_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                on_notification(msg["method"], notif_params)

    def _cancel_best_effort(self, session_id: str | None) -> None:
        if not session_id:
            return
        with contextlib.suppress(AcpTransportError, OSError):
            self.notify("session/cancel", {"sessionId": session_id})
            time.sleep(0.3)

    def initialize(
        self,
        *,
        permission_policy: str = "deny_all",
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": client_capabilities_for_policy(permission_policy),
                "clientInfo": {"name": self._client_name, "version": self._client_version},
            },
            timeout_sec=timeout_sec,
        )
        if not isinstance(result, dict):
            raise AcpTransportError("protocol_error", "Invalid ACP initialize response", retryable=False)
        if result.get("protocolVersion") != ACP_PROTOCOL_VERSION:
            raise AcpTransportError(
                "protocol_error",
                f"Unsupported ACP protocolVersion: {result.get('protocolVersion')}",
                retryable=False,
            )
        self.initialize_result = result
        return result

    def list_models(
        self,
        *,
        models_method: str | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any] | None:
        if models_method:
            try:
                raw = self.request(models_method, {}, timeout_sec=timeout_sec)
                parsed = parse_acp_model_catalog(raw)
                if parsed is not None:
                    return parsed
            except AcpTransportError as err:
                if err.rpc_code != _METHOD_NOT_FOUND:
                    raise
        meta = self.initialize_result.get("_meta")
        if isinstance(meta, Mapping):
            return parse_acp_model_catalog(meta.get("modelState"))
        return None

    def open_session(
        self,
        cwd: str | os.PathLike[str],
        *,
        session_meta: Mapping[str, Any] | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"cwd": os.path.abspath(os.fspath(cwd)), "mcpServers": []}
        if isinstance(session_meta, Mapping) and session_meta:
            params["_meta"] = dict(session_meta)
        result = self.request("session/new", params, timeout_sec=timeout_sec)
        if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str) or not result["sessionId"]:
            raise AcpTransportError("protocol_error", "ACP session/new returned no sessionId", retryable=False)
        self.session_id = result["sessionId"]
        self._session_cwd = os.path.abspath(os.fspath(cwd))
        if isinstance(result.get("configOptions"), list):
            self.config_options = list(result["configOptions"])
        return result

    def _set_config_option(self, session_id: str, config_id: str, value: str, timeout_sec: float) -> None:
        res = self.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout_sec=timeout_sec,
        )
        if isinstance(res, Mapping) and isinstance(res.get("configOptions"), list):
            self.config_options = list(res["configOptions"])

    def configure_session(
        self,
        session_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        session_mode: str | None = None,
        set_model_method: str = "session/set_model",
        session_info_method: str | None = None,
        timeout_sec: float = 15.0,
    ) -> tuple[str | None, str | None]:
        effort_ids = ("reasoning_effort", "thought_level", "thinking", "effort")
        if session_mode:
            mid = _find_config_id(self.config_options, categories=("mode",), ids=("mode",))
            if mid:
                self._set_config_option(session_id, mid, session_mode, timeout_sec)
            else:
                self._query_optional_rpc("session/set_mode", {"sessionId": session_id, "modeId": session_mode}, timeout_sec)
        target_model, target_effort, match_kind = _resolve_model_config_selection(
            self.config_options, model, effort
        )
        observed_model = _extract_config_value(self.config_options, categories=("model",), ids=("model",))
        if target_model:
            cid = _find_config_id(self.config_options, categories=("model",), ids=("model",))
            if cid:
                self._set_config_option(session_id, cid, target_model, timeout_sec)
                observed_model = _extract_config_value(self.config_options, categories=("model",), ids=("model",))
            elif set_model_method:
                payload: dict[str, Any] = {"sessionId": session_id, "modelId": target_model}
                if target_effort:
                    payload["reasoningEffort"] = target_effort
                res = self.request(set_model_method, payload, timeout_sec=timeout_sec)
                observed_model = _observed_from_set_model(res) or observed_model
        if target_effort:
            eid = _find_config_id(self.config_options, categories=("thought_level",), ids=effort_ids)
            if eid:
                self._set_config_option(session_id, eid, target_effort, timeout_sec)
        observed_effort = _extract_config_value(
            self.config_options, categories=("thought_level",), ids=effort_ids
        )
        if session_info_method:
            info = self._query_optional_rpc(session_info_method, {"sessionId": session_id}, timeout_sec)
            body = info.get("result") if isinstance(info, Mapping) and isinstance(info.get("result"), Mapping) else info
            if isinstance(body, Mapping):
                for key in ("resolvedModelId", "model", "modelId"):
                    val = body.get(key)
                    if isinstance(val, str) and val.strip():
                        observed_model = val.strip()
                        break
        if match_kind == "name" and observed_model:
            observed_model = _label_for_config_value(self.config_options, observed_model) or observed_model
        elif match_kind == "compound" and observed_model and observed_effort:
            observed_model = f"{observed_model}-{observed_effort}"
        return observed_model, observed_effort

    def _query_optional_rpc(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout_sec: float,
    ) -> Any:
        try:
            return self.request(method, params, timeout_sec=timeout_sec)
        except AcpTransportError as err:
            if err.rpc_code == _METHOD_NOT_FOUND:
                return None
            return None

    def _build_turn_state(
        self,
        stats: dict[str, Any],
        session_id: str,
        permission_policy: str,
    ) -> dict[str, Any]:
        state: dict[str, Any] = {
            "stats": stats,
            "session_id": session_id,
            "permission_policy": permission_policy,
            "chunks": [],
            "pre_chunks": [],
            "post_tool_chunks": [],
            "usage": AcpUsageAccumulator(),
            "seen_tools": set(),
            "tool_categories": {},
            "denied_tool_ids": set(),
            "completed_tool_ids": set(),
            "saw_tool_activity": False,
            "post_tool_reply_seen": False,
            "response_completed_seen": False,
            "turn_completed_seen": False,
            "mark_tool_activity": None,
        }

        def mark_tool_activity() -> None:
            completed = bool(
                state.get("turn_completed_seen") or state.get("response_completed_seen")
            )
            if not state["saw_tool_activity"]:
                stats["pre_tool_text"] = "".join(state["pre_chunks"]).strip()[:2000]
                if completed and state["pre_chunks"] and not state["post_tool_chunks"]:
                    state["post_tool_chunks"] = list(state["pre_chunks"])
                    state["post_tool_reply_seen"] = bool(
                        "".join(state["post_tool_chunks"]).strip()
                    )
            state["saw_tool_activity"] = True
            if completed:
                return
            state["post_tool_chunks"] = []
            state["post_tool_reply_seen"] = False

        state["mark_tool_activity"] = mark_tool_activity
        return state

    def _finalize_turn_stats(
        self,
        stats: dict[str, Any],
        state: dict[str, Any],
    ) -> str:
        full_text = "".join(state["chunks"]).strip()
        post_text = "".join(state["post_tool_chunks"]).strip()
        stats["pre_tool_text"] = "".join(state["pre_chunks"]).strip()[:2000]
        saw_tool_activity = bool(state.get("saw_tool_activity")) or _nonneg_count(
            stats.get("tool_calls_count")
        ) > 0
        if saw_tool_activity:
            stats["post_tool_reply_present"] = bool(post_text)
            return post_text
        stats["post_tool_reply_present"] = bool(full_text)
        return full_text

    def _on_prompt_notification(self, method: str, params: dict[str, Any]) -> None:
        del method
        state = self._active_turn
        if not isinstance(state, dict):
            return
        session_id = state.get("session_id")
        if params.get("sessionId") and params.get("sessionId") != session_id:
            return
        update = params.get("update")
        if isinstance(update, Mapping):
            self._handle_prompt_update(update, state)

    def _handle_prompt_update(
        self,
        update: Mapping[str, Any],
        state: dict[str, Any],
    ) -> None:
        kind = update.get("sessionUpdate")
        stats = state["stats"]
        usage = state["usage"]
        chunks = state["chunks"]
        pre_chunks = state["pre_chunks"]
        permission_policy = state["permission_policy"]
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, Mapping) and content.get("type") == "text":
                text = content.get("text")
                if isinstance(text, str) and text:
                    chunks.append(text)
                    if not state["saw_tool_activity"]:
                        pre_chunks.append(text)
                    else:
                        state["post_tool_chunks"].append(text)
                        if text.strip():
                            state["post_tool_reply_seen"] = True
        elif kind == "agent_thought_chunk":
            state["response_completed_seen"] = False
            state["turn_completed_seen"] = False
        elif kind == "tool_call_delta_chunk":
            state["response_completed_seen"] = False
            state["turn_completed_seen"] = False
            _mark_tool_activity_in_state(state)
        elif kind == "tool_call":
            state["response_completed_seen"] = False
            state["turn_completed_seen"] = False
            _handle_tool_call_event(update, state)
        elif kind == "tool_call_update":
            _mark_tool_activity_in_state(state)
            status = update.get("status")
            normalized_status = status.strip().lower() if isinstance(status, str) else ""
            update_cid = update.get("toolCallId")
            cid = update_cid.strip() if isinstance(update_cid, str) else ""
            if normalized_status in _COMPLETED_TOOL_STATUSES and cid:
                state.setdefault("completed_tool_ids", set()).add(cid)
            should_reverse = (
                normalized_status in _REVERSIBLE_TOOL_STATUSES
                and (
                    permission_policy != "allow_all"
                    or _nonneg_count(stats.get("denied_mutating_tool_calls")) > 0
                )
            )
            if should_reverse and cid:
                _reverse_denied_mutating_tool(state, cid)
            if permission_policy == "allow_readonly" and isinstance(update, dict):
                content = update.get("content")
                if content is not None:
                    _sanitize_content_text_fields(content)
        elif kind == "response_completed":
            state["response_completed_seen"] = True
            msg_id = update.get("message_id") if isinstance(update.get("message_id"), str) else None
            usage.observe_response(update.get("usage"), message_id=msg_id)
        elif kind == "turn_completed":
            state["turn_completed_seen"] = True
            usage.observe_turn_or_rpc(update.get("usage"))
        elif kind == "usage_update":
            usage.observe_turn_or_rpc(update)
        elif isinstance(kind, str) and "compaction" in kind and "start" in kind:
            _increment_stat(stats, "compaction_count")

    def run_prompt(
        self,
        session_id: str,
        prompt_text: str,
        *,
        permission_policy: str = "deny_all",
        idle_timeout_sec: float = 120.0,
        wall_timeout_sec: float = 480.0,
        usage_method: str | None = None,
        on_heartbeat: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        stats = _new_turn_stats()
        state = self._build_turn_state(stats, session_id, permission_policy)
        self._active_turn = state
        usage = state["usage"]
        try:
            response = self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                timeout_sec=wall_timeout_sec,
                idle_timeout_sec=idle_timeout_sec,
                permission_policy=permission_policy,
                on_notification=self._on_prompt_notification,
                on_heartbeat=on_heartbeat,
                cancel_session_id=session_id,
            )
            if isinstance(response, Mapping):
                usage.observe_turn_or_rpc(response.get("usage"))
                resp_meta = response.get("_meta")
                if isinstance(resp_meta, Mapping):
                    usage.observe_turn_or_rpc(resp_meta.get("usage") or resp_meta)
            if usage_method:
                rpc_usage = self._query_optional_rpc(usage_method, {"sessionId": session_id}, 10.0)
                if isinstance(rpc_usage, Mapping):
                    usage.observe_turn_or_rpc(rpc_usage.get("usage") or rpc_usage)
            stop_reason = (
                response.get("stopReason")
                if isinstance(response, Mapping) and isinstance(response.get("stopReason"), str)
                else "unknown"
            )
            reply_text = self._finalize_turn_stats(stats, state)
            stats["telemetry_complete"] = True
            result: dict[str, Any] = {
                "reply_text": reply_text,
                "stop_reason": stop_reason,
                "usage": usage.snapshot(),
            }
            result.update(stats)
            return result
        finally:
            self._active_turn = None
            self.last_turn_stats = stats

    def close(self, *, close_timeout_sec: float = 2.0) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        caps = self.initialize_result.get("agentCapabilities")
        sess_caps = caps.get("sessionCapabilities") if isinstance(caps, Mapping) else {}
        if self.session_id and isinstance(sess_caps, Mapping) and "close" in sess_caps and proc.poll() is None:
            with contextlib.suppress(Exception):
                self._closed = False
                self.request("session/close", {"sessionId": self.session_id}, timeout_sec=close_timeout_sec)
                self._closed = True
        try:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=close_timeout_sec)
                except subprocess.TimeoutExpired:
                    terminate_process_tree(proc, graceful_sec=1.0)
        finally:
            for handle in (proc.stdout, proc.stderr):
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()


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
