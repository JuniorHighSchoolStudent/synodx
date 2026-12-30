"""Extracted submodule ``acp_usage_catalog`` from ``acp_stdio_client.py``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from synodx.runtime.discovery.runtime_usage_extractor import (
    _NATIVE_USAGE_FIELDS,
    native_cost_from_ticks as _cost_from_ticks,
    native_explicit_total_tokens as _explicit_total_tokens,
    native_first_count as _first_count,
    native_pos_int as _pos_int,
    native_total_tokens as _native_total,
    native_usage_semantics as _usage_semantics,
)

from synodx.runtime.acp.acp_path_safety import (
    _ANSI_RE,
    _AUTH_HTTP_STATUS_RE,
    _AUTH_MARKERS,
    _CAPACITY_MARKERS,
    _MAX_STDERR_TAIL_CHARS,
    _MODEL_FAULT_MARKERS,
)


DEFAULT_MAX_READONLY_TOOL_CALLS = 12
DEFAULT_MAX_READONLY_RETURN_BYTES = 262144
MAX_CONSECUTIVE_READONLY_BUDGET_DENIALS = 3


def _new_turn_stats() -> dict[str, Any]:
    return {
        "telemetry_complete": False,
        "tool_calls_count": 0,
        "readonly_tool_calls": 0,
        "readonly_return_bytes": 0,
        "readonly_budget_consumed_calls": 0,
        "mutating_tool_calls": 0,
        "denied_tool_calls": 0,
        "denied_mutating_tool_calls": 0,
        "denied_sensitive_read_calls": 0,
        "denied_readonly_budget_calls": 0,
        "denied_sensitive_paths": [],
        "denied_outside_paths": [],
        "post_tool_reply_present": False,
        "pre_tool_text": "",
        "compaction_count": 0,
        "readonly_budget_exhausted": False,
        "readonly_return_truncated": False,
        "readonly_budget_circuit_broken": False,
        "consecutive_readonly_budget_denials": 0,
        "readonly_call_budget_enforcement": "unconfigured",
        "readonly_byte_budget_enforcement": "unconfigured",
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


def normalize_readonly_budget_limit(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is int and value >= 0:
        return value
    raise ValueError("invalid_readonly_budget_limit")


def record_readonly_budget_denial_stats(stats: dict[str, Any] | None, *, exhausted: bool) -> bool:
    _increment_stat(stats, "denied_tool_calls")
    _increment_stat(stats, "denied_readonly_budget_calls")
    if stats is None:
        return False
    if exhausted:
        stats["readonly_budget_exhausted"] = True
    _increment_stat(stats, "consecutive_readonly_budget_denials")
    if _nonneg_count(stats.get("consecutive_readonly_budget_denials")) > MAX_CONSECUTIVE_READONLY_BUDGET_DENIALS:
        stats["readonly_budget_circuit_broken"] = True
        return True
    return False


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
