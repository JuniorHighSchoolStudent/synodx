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
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient, AcpTransportError

from synodx.orchestration.dispatch.acp_exec_bridge_helpers import (
    ENVELOPE_SCHEMA,
    _build_acp_client,
    _build_acp_envelope,
    _has_verified_budget_accounting,
    _invoke_run_prompt_with_budget,
    _snapshot_client_turn_stats,
    _transport_failure_outcome,
    _validate_cancel_drain_timeout,
    _validate_policy,
    normalize_readonly_budget_limit,
    PROBE_SCHEMA,
    ALLOWED_PERMISSION_POLICIES,
    run_acp_model_probe,
)

from synodx.orchestration.dispatch import (
    acp_exec_bridge_helpers as _acp_exec_bridge_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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


def _budget_prompt_kwargs(
    *,
    max_calls: int | None,
    max_bytes: int | None,
    prior_calls: int,
    prior_bytes: int,
    drain_timeout: float,
) -> dict[str, Any]:
    if (
        max_calls is None and max_bytes is None
        and prior_calls <= 0 and prior_bytes <= 0 and drain_timeout == 1.5
    ):
        return {}
    return {
        "max_readonly_tool_calls": max_calls,
        "max_readonly_return_bytes": max_bytes,
        "prior_readonly_tool_calls": prior_calls,
        "prior_readonly_return_bytes": prior_bytes,
        "cancel_drain_timeout_sec": drain_timeout,
    }


def _enforce_budget_accounting_error(
    err: AcpTransportError,
    stats_snapshot: dict[str, Any] | None,
    *,
    entered_prompt: bool,
    permission_policy: str,
    max_calls: int | None,
    max_bytes: int | None,
) -> AcpTransportError:
    if (
        entered_prompt and permission_policy == "allow_readonly"
        and (max_calls is not None or max_bytes is not None)
        and err.fault_kind == "capacity_exhausted" and err.retryable is True
        and not _has_verified_budget_accounting(
            stats_snapshot, permission_policy=permission_policy,
            max_calls=max_calls, max_bytes=max_bytes,
        )
    ):
        return AcpTransportError(
            "readonly_budget_accounting_unverified",
            f"capacity_exhausted without verified readonly budget accounting: {err}",
            retryable=False, diagnostic=err.diagnostic,
        )
    return err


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
    max_readonly_tool_calls: int | None = None,
    max_readonly_return_bytes: int | None = None,
    prior_readonly_tool_calls: int = 0,
    prior_readonly_return_bytes: int = 0,
    cancel_drain_timeout_sec: float = 1.5,
) -> dict[str, Any]:
    started = time.monotonic()
    started_ms = time.time_ns() // 1_000_000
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
    entered_prompt = False
    try:
        client.start()
        _initialize_client(
            client, permission_policy=permission_policy, timeout_sec=command_timeout_sec,
        )
        opened = client.open_session(cwd, session_meta=session_meta, timeout_sec=command_timeout_sec)
        session_id = opened.get("sessionId")
        observed_model, observed_effort = client.configure_session(
            session_id, model=model, effort=effort, session_mode=session_mode,
            session_info_method=session_info_method, timeout_sec=command_timeout_sec,
        )
        base_kw = {
            "permission_policy": permission_policy, "idle_timeout_sec": idle_timeout_sec,
            "wall_timeout_sec": wall_timeout_sec, "usage_method": usage_method,
            "on_heartbeat": _heartbeat_writer(heartbeat_stream),
        }
        budget_kw = _budget_prompt_kwargs(
            max_calls=max_readonly_tool_calls, max_bytes=max_readonly_return_bytes,
            prior_calls=prior_readonly_tool_calls, prior_bytes=prior_readonly_return_bytes,
            drain_timeout=cancel_drain_timeout_sec,
        )
        entered_prompt = True
        turn = _invoke_run_prompt_with_budget(
            client, session_id, prompt, base_kwargs=base_kw, budget_kwargs=budget_kw,
        )
        stats_snapshot = _snapshot_client_turn_stats(client)
        outcome = _turn_outcome(turn, observed_model, observed_effort, session_id)
        if not outcome["ok"]:
            from synodx.runtime.adapters.adapters import acp_native_failure
            from synodx.runtime.evidence.provider_errors import attach_failure
            record = turn.get("upstream_error")
            if not record and outcome["stop_reason"] == "refusal":
                record = acp_native_failure(backend_argv, cwd, session_id, prompt, started_ms)
            attach_failure(outcome, record)
        return _build_acp_envelope(
            client, started, outcome=outcome, turn=turn, stats_snapshot=stats_snapshot,
        )
    except AcpTransportError as err:
        stats_snapshot = _snapshot_client_turn_stats(client)
        err = _enforce_budget_accounting_error(
            err, stats_snapshot, entered_prompt=entered_prompt,
            permission_policy=permission_policy,
            max_calls=max_readonly_tool_calls, max_bytes=max_readonly_return_bytes,
        )
        from synodx.runtime.evidence.provider_errors import attach_failure
        outcome = _transport_failure_outcome(err, observed_model, observed_effort, session_id)
        attach_failure(outcome, getattr(err, "upstream_error", None))
        return _build_acp_envelope(
            client, started, outcome=outcome,
            stderr_tail=err.diagnostic or client.stderr_tail,
            stats_snapshot=stats_snapshot,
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
    max_readonly_tool_calls: int | None = None,
    max_readonly_return_bytes: int | None = None,
    cancel_drain_timeout_sec: float = 1.5,
) -> dict[str, Any]:
    """Run one ACP turn with safe backoff retries on transient capacity exhaustion."""
    policy = _validate_policy(permission_policy)
    max_calls = normalize_readonly_budget_limit(max_readonly_tool_calls)
    max_bytes = normalize_readonly_budget_limit(max_readonly_return_bytes)
    drain_timeout = _validate_cancel_drain_timeout(cancel_drain_timeout_sec)
    retries = max(0, int(capacity_retries))
    backoff = max(0.0, float(capacity_backoff_sec))
    last: dict[str, Any] = {}
    cum_calls = cum_bytes = cum_denied_budget = 0
    any_exhausted = any_truncated = sticky_byte_exhausted = False
    for attempt in range(retries + 1):
        eff_prior_bytes = max_bytes if (sticky_byte_exhausted and max_bytes is not None) else cum_bytes
        result = _single_acp_attempt(
            backend_argv, prompt=prompt, cwd=cwd, model=model, effort=effort,
            session_mode=session_mode, permission_policy=policy,
            session_meta=session_meta, session_info_method=session_info_method,
            usage_method=usage_method, permission_log_filter=permission_log_filter,
            idle_timeout_sec=idle_timeout_sec, wall_timeout_sec=wall_timeout_sec,
            command_timeout_sec=command_timeout_sec, env=env,
            blocked_env_keys=blocked_env_keys, heartbeat_stream=heartbeat_stream,
            client_factory=client_factory,
            max_readonly_tool_calls=max_calls, max_readonly_return_bytes=max_bytes,
            prior_readonly_tool_calls=cum_calls, prior_readonly_return_bytes=eff_prior_bytes,
            cancel_drain_timeout_sec=drain_timeout,
        )
        cum_calls += result["readonly_budget_consumed_calls"]
        cum_bytes += result["readonly_return_bytes"]
        cum_denied_budget += result["denied_readonly_budget_calls"]
        any_exhausted = any_exhausted or bool(result["readonly_budget_exhausted"])
        any_truncated = any_truncated or bool(result["readonly_return_truncated"])
        ambiguous_stop = False
        if policy == "allow_readonly" and max_bytes is not None:
            if result["readonly_return_truncated"] is True or cum_bytes >= max_bytes:
                sticky_byte_exhausted = True
            elif (
                not sticky_byte_exhausted and result["readonly_budget_exhausted"] is True
                and cum_bytes < max_bytes and (max_calls is None or cum_calls < max_calls)
            ):
                ambiguous_stop = True
        result["readonly_budget_consumed_calls"] = cum_calls
        result["readonly_return_bytes"] = cum_bytes
        result["denied_readonly_budget_calls"] = cum_denied_budget
        result["readonly_budget_exhausted"] = any_exhausted
        result["readonly_return_truncated"] = any_truncated
        if (
            ambiguous_stop and result.get("fault_kind") == "capacity_exhausted"
            and result.get("retryable") is True
        ):
            result["retryable"] = False
        result["attempts"] = attempt + 1
        last = result
        can_retry = (
            not result["ok"]
            and result.get("fault_kind") == "capacity_exhausted"
            and result.get("retryable") is True
            and result.get("mutating_tool_calls", 0) == 0
            and not ambiguous_stop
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


install_facade_bridge(__name__, (_acp_exec_bridge_helpers,))
