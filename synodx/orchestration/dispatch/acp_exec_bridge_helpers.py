"""Extracted submodule ``acp_exec_bridge_helpers`` from ``acp_exec_bridge.py``."""

from __future__ import annotations

import inspect
import os
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from synodx.runtime.acp.acp_client_transport import _validate_cancel_drain_timeout
from synodx.runtime.acp.acp_stdio_client import (
    ACP_PROTOCOL_VERSION,
    AcpStdioClient,
    AcpTransportError,
    parse_acp_model_catalog,
    parse_config_options_catalog,
)
from synodx.runtime.acp.acp_usage_catalog import normalize_readonly_budget_limit
from synodx.runtime.execution.process_env_policy import validate_blocked_env_keys


_OMITTED = object()


ENVELOPE_SCHEMA = "acp-exec-result/1"


PROBE_SCHEMA = "acp-models-probe/1"


ALLOWED_PERMISSION_POLICIES = frozenset({"deny_all", "allow_readonly", "allow_all"})


def _validate_policy(policy: str) -> str:
    cleaned = str(policy or "deny_all").strip()
    if cleaned not in ALLOWED_PERMISSION_POLICIES:
        raise ValueError(f"invalid_permission_policy: {cleaned}")
    return cleaned


def run_acp_model_probe(
    backend_argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    models_method: str | None = None,
    command_timeout_sec: float = 20.0,
    env: Mapping[str, str] | None = None,
    blocked_env_keys: Sequence[str] = (),
    client_factory: Callable[..., Any] = AcpStdioClient,
) -> dict[str, Any]:
    """Probe an ACP v1 stdio backend for its model catalog with zero model calls."""
    started = time.monotonic()
    try:
        client = _build_acp_client(
            client_factory, backend_argv, cwd=cwd, env=env,
            blocked_env_keys=blocked_env_keys)
    except (AcpTransportError, ValueError) as err:
        return _probe_build_failure(err, started)
    try:
        client.start()
        init = client.initialize(timeout_sec=command_timeout_sec)
        catalog = client.list_models(models_method=models_method, timeout_sec=command_timeout_sec)
        if catalog is None:
            probe_cwd = os.fspath(cwd) if cwd is not None else os.getcwd()
            opened = client.open_session(probe_cwd, timeout_sec=command_timeout_sec)
            catalog = (
                parse_acp_model_catalog(opened.get("models"))
                or parse_config_options_catalog(opened.get("configOptions"))
            )
        meta = init.get("_meta") if isinstance(init.get("_meta"), Mapping) else {}
        agent_version = meta.get("agentVersion") if isinstance(meta.get("agentVersion"), str) else None
        if catalog is None:
            return {
                "schema": PROBE_SCHEMA,
                "ok": False,
                "protocol_version": init.get("protocolVersion", ACP_PROTOCOL_VERSION),
                "agent_version": agent_version,
                "default_model": None,
                "models": [],
                "error_code": "model_catalog_missing",
                "error_message": "ACP initialize/models returned no catalog",
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
            }
        return {
            "schema": PROBE_SCHEMA,
            "ok": True,
            "protocol_version": init.get("protocolVersion", ACP_PROTOCOL_VERSION),
            "agent_version": agent_version,
            "default_model": catalog["default_model"],
            "models": catalog["models"],
            "error_code": None,
            "error_message": None,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
        }
    except AcpTransportError as err:
        return {
            "schema": PROBE_SCHEMA,
            "ok": False,
            "protocol_version": None,
            "agent_version": None,
            "default_model": None,
            "models": [],
            "error_code": err.fault_kind,
            "error_message": str(err),
            "retryable": err.retryable,
            "stderr_tail": err.diagnostic or client.stderr_tail,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
        }
    finally:
        client.close()


def _factory_accepts_blocked(client_factory: Callable[..., Any]) -> bool:
    try:
        parameters = inspect.signature(client_factory).parameters
    except (TypeError, ValueError):
        return False
    return "blocked_env_keys" in parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values())


def _build_acp_client(client_factory, backend_argv, *, cwd, env,
                      blocked_env_keys: Sequence[str] = (),
                      permission_log_filter=_OMITTED):
    kwargs: dict[str, Any] = {"cwd": cwd, "env": env}
    if permission_log_filter is not _OMITTED:
        kwargs["permission_log_filter"] = permission_log_filter
    if blocked_env_keys:
        validate_blocked_env_keys(blocked_env_keys)
        if not _factory_accepts_blocked(client_factory):
            raise AcpTransportError(
                "unsupported_env_policy",
                "client_factory does not support blocked_env_keys",
                retryable=False)
        kwargs["blocked_env_keys"] = blocked_env_keys
    try:
        return client_factory(backend_argv, **kwargs)
    except TypeError as exc:
        message = str(exc)
        rejected = "blocked_env_keys" in message or "unexpected keyword" in message.casefold()
        if blocked_env_keys and rejected:
            raise AcpTransportError(
                "unsupported_env_policy", message, retryable=False) from exc
        raise


def _probe_build_failure(err: BaseException, started: float) -> dict[str, Any]:
    if isinstance(err, AcpTransportError):
        code, message = err.fault_kind, str(err)
        diagnostic = err.diagnostic or ""
    else:
        code = str(err) or "invalid_env_policy"
        message, diagnostic = code, ""
    return {
        "schema": PROBE_SCHEMA,
        "ok": False,
        "protocol_version": None,
        "agent_version": None,
        "default_model": None,
        "models": [],
        "error_code": code,
        "error_message": message,
        "retryable": False,
        "stderr_tail": diagnostic,
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
    }


def _nonneg_int(value: Any) -> int:
    if type(value) is int and value >= 0:
        return value
    return 0


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _snapshot_client_turn_stats(client: Any) -> dict[str, Any] | None:
    if client is None:
        return None
    try:
        raw = getattr(client, "last_turn_stats", None)
        return dict(raw) if isinstance(raw, Mapping) else None
    except Exception:
        return None


def _run_prompt_accepts_budget(client: Any, budget_keys: Sequence[str]) -> bool:
    try:
        parameters = inspect.signature(client.run_prompt).parameters
    except (TypeError, ValueError):
        return False
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return True
    return all(key in parameters for key in budget_keys)


def _invoke_run_prompt_with_budget(
    client: Any,
    session_id: str | None,
    prompt: str,
    *,
    base_kwargs: Mapping[str, Any],
    budget_kwargs: Mapping[str, Any],
) -> Any:
    if budget_kwargs and not _run_prompt_accepts_budget(client, tuple(budget_kwargs)):
        raise AcpTransportError(
            "unsupported_readonly_budget",
            "client.run_prompt does not support readonly budget arguments",
            retryable=False,
        )
    try:
        return client.run_prompt(session_id, prompt, **base_kwargs, **budget_kwargs)
    except TypeError as exc:
        msg = str(exc).casefold()
        if budget_kwargs and (
            "unexpected keyword" in msg or any(k.casefold() in msg for k in budget_kwargs)
        ):
            raise AcpTransportError("unsupported_readonly_budget", str(exc), retryable=False) from exc
        raise


def _has_verified_budget_accounting(
    stats_snapshot: Mapping[str, Any] | None,
    *,
    permission_policy: str,
    max_calls: int | None,
    max_bytes: int | None,
) -> bool:
    if permission_policy != "allow_readonly" or (max_calls is None and max_bytes is None):
        return True
    if not isinstance(stats_snapshot, dict):
        return False
    if max_calls is not None:
        calls = stats_snapshot.get("readonly_budget_consumed_calls")
        if type(calls) is not int or calls < 0:
            return False
        if stats_snapshot.get("readonly_call_budget_enforcement") != "client_mediated_permission_and_fs":
            return False
    if max_bytes is not None:
        rbytes = stats_snapshot.get("readonly_return_bytes")
        if type(rbytes) is not int or rbytes < 0:
            return False
        if stats_snapshot.get("readonly_byte_budget_enforcement") != "client_fs_return_bytes_only":
            return False
        if not isinstance(stats_snapshot.get("readonly_budget_exhausted"), bool):
            return False
        if not isinstance(stats_snapshot.get("readonly_return_truncated"), bool):
            return False
    return True


def _envelope_telemetry(
    client: Any,
    turn: Mapping[str, Any] | None,
    reply_text: str,
    *,
    stats_snapshot: Any = _OMITTED,
) -> dict[str, Any]:
    if stats_snapshot is _OMITTED:
        raw_stats = getattr(client, "last_turn_stats", None)
        stats: Mapping[str, Any] = raw_stats if isinstance(raw_stats, Mapping) else {}
    else:
        stats = stats_snapshot if isinstance(stats_snapshot, Mapping) else {}
    turn_map = turn if isinstance(turn, Mapping) else {}

    def pick_int(name: str) -> int:
        if name in stats:
            return _nonneg_int(stats.get(name))
        return _nonneg_int(turn_map.get(name))

    def pick_bool(name: str) -> bool:
        val = stats.get(name)
        if isinstance(val, bool):
            return val
        tval = turn_map.get(name)
        return tval if isinstance(tval, bool) else False

    def pick_enforcement(name: str) -> str:
        val = stats.get(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
        tval = turn_map.get(name)
        return tval.strip() if isinstance(tval, str) and tval.strip() else "unconfigured"

    tool_calls_count = pick_int("tool_calls_count")
    telemetry_complete = pick_bool("telemetry_complete")
    post_tool_reply_present = stats.get("post_tool_reply_present")
    if not isinstance(post_tool_reply_present, bool):
        post_tool_reply_present = bool(reply_text) if tool_calls_count == 0 else False
    pre_tool_text = stats.get("pre_tool_text", "")
    if not isinstance(pre_tool_text, str):
        pre_tool_text = ""
    return {
        "telemetry_complete": telemetry_complete,
        "tool_calls_count": tool_calls_count,
        "readonly_tool_calls": pick_int("readonly_tool_calls"),
        "mutating_tool_calls": pick_int("mutating_tool_calls"),
        "denied_tool_calls": pick_int("denied_tool_calls"),
        "denied_mutating_tool_calls": pick_int("denied_mutating_tool_calls"),
        "denied_sensitive_read_calls": pick_int("denied_sensitive_read_calls"),
        "denied_sensitive_paths": _string_list(stats.get("denied_sensitive_paths")),
        "denied_outside_paths": _string_list(stats.get("denied_outside_paths")),
        "post_tool_reply_present": post_tool_reply_present,
        "pre_tool_text": pre_tool_text,
        "compaction_count": pick_int("compaction_count"),
        "readonly_return_bytes": pick_int("readonly_return_bytes"),
        "readonly_budget_consumed_calls": pick_int("readonly_budget_consumed_calls"),
        "denied_readonly_budget_calls": pick_int("denied_readonly_budget_calls"),
        "consecutive_readonly_budget_denials": pick_int("consecutive_readonly_budget_denials"),
        "readonly_budget_exhausted": pick_bool("readonly_budget_exhausted"),
        "readonly_return_truncated": pick_bool("readonly_return_truncated"),
        "readonly_budget_circuit_broken": pick_bool("readonly_budget_circuit_broken"),
        "readonly_call_budget_enforcement": pick_enforcement("readonly_call_budget_enforcement"),
        "readonly_byte_budget_enforcement": pick_enforcement("readonly_byte_budget_enforcement"),
    }


def _build_acp_envelope(
    client: Any,
    started: float,
    *,
    outcome: Mapping[str, Any],
    turn: Mapping[str, Any] | None = None,
    stderr_tail: str | None = None,
    stats_snapshot: Any = _OMITTED,
) -> dict[str, Any]:
    parsed = outcome if isinstance(outcome, Mapping) else {}
    usage = parsed.get("usage")
    reply_text = str(parsed.get("reply_text") or "")
    telemetry = _envelope_telemetry(client, turn, reply_text, stats_snapshot=stats_snapshot)
    if stderr_tail is None:
        stderr_tail = getattr(client, "stderr_tail", "") or ""
    envelope: dict[str, Any] = {
        "schema": ENVELOPE_SCHEMA,
        "ok": bool(parsed.get("ok")),
        "reply_text": reply_text,
        "observed_model_id": parsed.get("observed_model_id"),
        "observed_effort": parsed.get("observed_effort"),
        "session_id": parsed.get("session_id"),
        "stop_reason": parsed.get("stop_reason"),
        "fault_kind": parsed.get("fault_kind"),
        "retryable": bool(parsed.get("retryable")),
        "error_code": parsed.get("error_code"),
        "error_message": parsed.get("error_message"),
    }
    if parsed.get("upstream_error"):
        envelope["upstream_error"] = parsed["upstream_error"]
    envelope.update(telemetry)
    envelope.update({
        "usage": dict(usage) if isinstance(usage, Mapping) else {},
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
        "stderr_tail": stderr_tail,
    })
    return envelope


def _transport_failure_outcome(
    err: AcpTransportError,
    observed_model: str | None,
    observed_effort: str | None,
    session_id: str | None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "reply_text": "",
        "observed_model_id": observed_model,
        "observed_effort": observed_effort,
        "session_id": session_id,
        "stop_reason": None,
        "fault_kind": err.fault_kind,
        "retryable": err.retryable,
        "error_code": err.fault_kind,
        "error_message": str(err),
        "usage": {},
    }
