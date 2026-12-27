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
    _transport_failure_outcome,
    _validate_policy,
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


install_facade_bridge(__name__, (_acp_exec_bridge_helpers,))
