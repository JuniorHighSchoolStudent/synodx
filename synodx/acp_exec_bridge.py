"""Layer 4: Brand-neutral ACP v1 stdio execution and model-probe bridge.

Provides one-shot turn execution (emitting ``acp-exec-result/1`` JSON envelopes
with exact reply_text, observed_model_id, structured usage, stop_reason, and
retryable fault classification) and zero-model-call catalog probing
(``acp-models-probe/1``). Strictly brand-neutral; any vendor extension RPC
method names are supplied declaratively via caller arguments or config.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .acp_stdio_client import (
    ACP_PROTOCOL_VERSION,
    AcpStdioClient,
    AcpTransportError,
    parse_acp_model_catalog,
    parse_config_options_catalog,
)
from .process_env_policy import validate_blocked_env_keys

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


def _build_failure_envelope(err: BaseException, started: float) -> dict[str, Any]:
    if isinstance(err, AcpTransportError):
        outcome = _transport_failure_outcome(err, None, None, None)
        diagnostic = err.diagnostic
    else:
        code = str(err) or "invalid_env_policy"
        outcome = {
            "ok": False, "reply_text": "", "observed_model_id": None,
            "observed_effort": None, "session_id": None, "stop_reason": None,
            "fault_kind": code, "retryable": False, "error_code": code,
            "error_message": code, "usage": {},
        }
        diagnostic = None
    outcome["retryable"] = False
    return _build_acp_envelope(None, started, outcome=outcome, stderr_tail=diagnostic or "")


def _heartbeat_writer(stream: Any) -> Callable[[float], None] | None:
    if stream is None:
        return None

    def _emit(elapsed: float) -> None:
        try:
            stream.write(f"[acp-exec] active elapsed={elapsed:.1f}s\n")
            stream.flush()
        except OSError:
            return

    return _emit


def _nonneg_int(value: Any) -> int:
    if type(value) is int and value >= 0:
        return value
    return 0


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _envelope_telemetry(
    client: Any,
    turn: Mapping[str, Any] | None,
    reply_text: str,
) -> dict[str, Any]:
    raw_stats = getattr(client, "last_turn_stats", None)
    stats = raw_stats if isinstance(raw_stats, Mapping) else {}
    turn_map = turn if isinstance(turn, Mapping) else {}

    def pick_int(name: str) -> int:
        if name in stats:
            return _nonneg_int(stats.get(name))
        return _nonneg_int(turn_map.get(name))

    tool_calls_count = pick_int("tool_calls_count")
    telemetry_complete = stats.get("telemetry_complete")
    if not isinstance(telemetry_complete, bool):
        turn_complete = turn_map.get("telemetry_complete")
        telemetry_complete = turn_complete if isinstance(turn_complete, bool) else False
    post_tool_reply_present = stats.get("post_tool_reply_present")
    if not isinstance(post_tool_reply_present, bool):
        if tool_calls_count == 0:
            post_tool_reply_present = bool(reply_text)
        else:
            post_tool_reply_present = False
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
    }


def _build_acp_envelope(
    client: Any,
    started: float,
    *,
    outcome: Mapping[str, Any],
    turn: Mapping[str, Any] | None = None,
    stderr_tail: str | None = None,
) -> dict[str, Any]:
    parsed = outcome if isinstance(outcome, Mapping) else {}
    usage = parsed.get("usage")
    reply_text = str(parsed.get("reply_text") or "")
    telemetry = _envelope_telemetry(client, turn, reply_text)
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
    envelope.update(telemetry)
    envelope.update({
        "usage": dict(usage) if isinstance(usage, Mapping) else {},
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
        "stderr_tail": stderr_tail,
    })
    return envelope


def _initialize_client(
    client: Any,
    *,
    permission_policy: str,
    timeout_sec: float,
) -> Any:
    kwargs: dict[str, Any] = {"timeout_sec": timeout_sec}
    try:
        parameters = inspect.signature(client.initialize).parameters
        accepts_policy = (
            "permission_policy" in parameters
            or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
        )
    except (TypeError, ValueError):
        accepts_policy = False
    if accepts_policy:
        kwargs["permission_policy"] = permission_policy
    return client.initialize(**kwargs)


def _turn_outcome(
    turn: Mapping[str, Any],
    observed_model: str | None,
    observed_effort: str | None,
    session_id: str | None,
) -> dict[str, Any]:
    reply = turn["reply_text"]
    stop_reason = turn["stop_reason"]
    ok = stop_reason == "end_turn" and bool(reply)
    error_code = None if ok else ("empty_reply" if stop_reason == "end_turn" else f"stop_{stop_reason}")
    retryable = (not ok) and stop_reason in ("max_tokens", "max_turn_requests")
    return {
        "ok": ok,
        "reply_text": reply,
        "observed_model_id": observed_model,
        "observed_effort": observed_effort,
        "session_id": session_id,
        "stop_reason": stop_reason,
        "fault_kind": None if ok else "native_failure",
        "retryable": retryable,
        "error_code": error_code,
        "error_message": None if ok else f"ACP turn ended with {error_code}",
        "usage": turn.get("usage"),
    }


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


def _single_acp_attempt(
    backend_argv: Sequence[str],
    *,
    prompt: str,
    cwd: str | os.PathLike[str],
    model: str | None,
    effort: str | None,
    session_mode: str | None,
    permission_policy: str,
    session_meta: Mapping[str, Any] | None,
    session_info_method: str | None,
    usage_method: str | None,
    permission_log_filter: str | None,
    idle_timeout_sec: float,
    wall_timeout_sec: float,
    command_timeout_sec: float,
    env: Mapping[str, str] | None,
    blocked_env_keys: Sequence[str],
    heartbeat_stream: Any,
    client_factory: Callable[..., Any],
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        client = _build_acp_client(
            client_factory, backend_argv, cwd=cwd, env=env,
            blocked_env_keys=blocked_env_keys,
            permission_log_filter=permission_log_filter)
    except (AcpTransportError, ValueError) as err:
        return _build_failure_envelope(err, started)
    observed_model: str | None = None
    observed_effort: str | None = None
    session_id: str | None = None
    try:
        client.start()
        _initialize_client(
            client,
            permission_policy=permission_policy,
            timeout_sec=command_timeout_sec,
        )
        opened = client.open_session(cwd, session_meta=session_meta, timeout_sec=command_timeout_sec)
        session_id = opened.get("sessionId")
        observed_model, observed_effort = client.configure_session(
            session_id,
            model=model,
            effort=effort,
            session_mode=session_mode,
            session_info_method=session_info_method,
            timeout_sec=command_timeout_sec,
        )
        turn = client.run_prompt(
            session_id,
            prompt,
            permission_policy=permission_policy,
            idle_timeout_sec=idle_timeout_sec,
            wall_timeout_sec=wall_timeout_sec,
            usage_method=usage_method,
            on_heartbeat=_heartbeat_writer(heartbeat_stream),
        )
        outcome = _turn_outcome(turn, observed_model, observed_effort, session_id)
        return _build_acp_envelope(client, started, outcome=outcome, turn=turn)
    except AcpTransportError as err:
        outcome = _transport_failure_outcome(err, observed_model, observed_effort, session_id)
        return _build_acp_envelope(
            client,
            started,
            outcome=outcome,
            stderr_tail=err.diagnostic or client.stderr_tail,
        )
    finally:
        client.close()


def run_acp_turn(
    backend_argv: Sequence[str],
    *,
    prompt: str,
    cwd: str | os.PathLike[str],
    model: str | None = None,
    effort: str | None = None,
    session_mode: str | None = None,
    permission_policy: str = "deny_all",
    session_meta: Mapping[str, Any] | None = None,
    session_info_method: str | None = None,
    usage_method: str | None = None,
    permission_log_filter: str | None = None,
    idle_timeout_sec: float = 120.0,
    wall_timeout_sec: float = 480.0,
    command_timeout_sec: float = 30.0,
    capacity_retries: int = 1,
    capacity_backoff_sec: float = 5.0,
    env: Mapping[str, str] | None = None,
    blocked_env_keys: Sequence[str] = (),
    heartbeat_stream: Any = None,
    client_factory: Callable[..., Any] = AcpStdioClient,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one ACP turn with safe backoff retries on transient capacity exhaustion."""
    policy = _validate_policy(permission_policy)
    retries = max(0, int(capacity_retries))
    backoff = max(0.0, float(capacity_backoff_sec))
    last: dict[str, Any] = {}
    for attempt in range(retries + 1):
        result = _single_acp_attempt(
            backend_argv,
            prompt=prompt,
            cwd=cwd,
            model=model,
            effort=effort,
            session_mode=session_mode,
            permission_policy=policy,
            session_meta=session_meta,
            session_info_method=session_info_method,
            usage_method=usage_method,
            permission_log_filter=permission_log_filter,
            idle_timeout_sec=idle_timeout_sec,
            wall_timeout_sec=wall_timeout_sec,
            command_timeout_sec=command_timeout_sec,
            env=env,
            blocked_env_keys=blocked_env_keys,
            heartbeat_stream=heartbeat_stream,
            client_factory=client_factory,
        )
        result["attempts"] = attempt + 1
        last = result
        can_retry = (
            not result["ok"]
            and result.get("fault_kind") == "capacity_exhausted"
            and result.get("retryable") is True
            and result.get("mutating_tool_calls", 0) == 0
            and attempt < retries
        )
        if not can_retry:
            return result
        if backoff > 0:
            sleep_fn(backoff * (2 ** attempt))
    return last


def parse_acp_envelope(raw_stdout: str) -> dict[str, Any] | None:
    """Parse an ``acp-exec-result/1`` JSON object from executor stdout."""
    if not isinstance(raw_stdout, str):
        return None
    text = raw_stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if not candidate.startswith("{"):
                continue
            try:
                parsed = json.loads(candidate)
                break
            except ValueError:
                continue
        else:
            return None
    if not isinstance(parsed, dict) or parsed.get("schema") != ENVELOPE_SCHEMA:
        return None
    return parsed


def load_prompt_text(prompt_file: Path | None, *, use_stdin: bool = False) -> str:
    """Read prompt text from file or stdin."""
    if prompt_file is not None:
        return Path(prompt_file).read_text(encoding="utf-8-sig")
    if use_stdin:
        return sys.stdin.read()
    raise ValueError("prompt_missing")
