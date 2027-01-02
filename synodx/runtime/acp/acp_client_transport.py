"""Extracted submodule ``acp_client_transport`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import contextlib
import json
import math
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from synodx.telemetry.watchdog.headless_subprocess_watchdog import terminate_process_tree
from synodx.runtime.execution.process_env_policy import resolve_command_executable, validate_blocked_env_keys
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from synodx.runtime.acp.acp_path_safety import _WIN_FLAGS
from synodx.runtime.acp.acp_usage_catalog import AcpTransportError, _new_turn_stats, classify_acp_error, sanitize_diagnostic_tail
from synodx.runtime.acp.acp_config_events import _merge_env

_ACP_CONFIRMED_CANCEL_REASON = "cancelled"
_ACP_CONFIRMED_COMPLETION_REASONS = frozenset({"end_turn", "max_tokens", "max_turn_requests", "refusal"})


def _validate_cancel_drain_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid_cancel_drain_timeout")
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("invalid_cancel_drain_timeout")
    return val


def _classify_prompt_terminal_response(msg: Mapping[str, Any]) -> str:
    if "error" in msg:
        return "unconfirmed"
    res = msg.get("result")
    if not isinstance(res, Mapping):
        return "unconfirmed"
    sr = res.get("stopReason")
    if sr == _ACP_CONFIRMED_CANCEL_REASON:
        return "cancelled_confirmed"
    if isinstance(sr, str) and sr in _ACP_CONFIRMED_COMPLETION_REASONS:
        return "completed_confirmed"
    return "unconfirmed"


class AcpClientTransportMixin:
    """Mixin for AcpStdioClient (acp_client_transport)."""

    def __init__(
        self, argv: Sequence[str], *, cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None, permission_log_filter: str | None = None,
        blocked_env_keys: Sequence[str] = (), client_name: str = "synodx", client_version: str = "0.1.0",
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
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail = ""
        self._next_id = 0
        self._closed = False
        self.initialize_result: dict[str, Any] = {}
        self.session_id: str | None = None
        self._session_cwd: str | None = None
        self.config_options: list[dict[str, Any]] = []
        self.last_turn_stats: dict[str, Any] = _new_turn_stats()
        self._active_turn: dict[str, Any] | None = None
        self._ensure_breaker_state()

    def _ensure_breaker_state(self) -> threading.Lock:
        d = self.__dict__
        lock = d.setdefault("_breaker_lock", threading.Lock())
        for k, v in (("_breaker_generation", 0), ("_active_breaker_gen", None), ("_active_breaker_outcome", None),
                     ("_readonly_budget_circuit_broken", False), ("_readonly_byte_budget_exhausted", False),
                     ("_circuit_breaker_cancel_sent", False), ("_turn_cancel_unconfirmed", False),
                     ("_circuit_breaker_drain_deadline", None), ("_circuit_breaker_send_error", None), ("_circuit_breaker_timer", None)):
            d.setdefault(k, v)
        return lock

    @property
    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return self._stderr_tail

    def start(self) -> None:
        if self._proc is not None:
            return
        if not self._argv or not self._argv[0].strip():
            raise AcpTransportError("not_installed", "ACP command argv is empty", retryable=False)
        seam = require_replay_seam_or_none("io.acp.stdio_transport")
        if seam is not None:
            self._proc = seam.intercept_acp_start(self._argv)
        else:
            argv = list(self._argv)
            resolved = resolve_command_executable(argv[0], self._env, blocked_env_keys=self._blocked_env_keys)
            if not resolved:
                raise AcpTransportError("not_installed", f"ACP executable not found: {self._argv[0]}", retryable=False)
            argv[0] = resolved
            kwargs: dict[str, Any] = {"creationflags": _WIN_FLAGS} if os.name == "nt" else {"start_new_session": True}
            try:
                self._proc = subprocess.Popen(
                    argv, cwd=self._cwd, env=self._env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", bufsize=1, shell=False, **kwargs,
                )
            except FileNotFoundError as exc:
                raise AcpTransportError("not_installed", f"ACP executable not found: {self._argv[0]}", retryable=False) from exc
            except OSError as exc:
                raise AcpTransportError("unavailable", f"Failed to spawn ACP process: {exc}", retryable=True) from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stderr_tail(self, timeout_sec: float = 0.5) -> str:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=timeout_sec)
        return self.stderr_tail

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
            except (OSError, ValueError) as exc:
                tail = self._drain_stderr_tail()
                err = classify_acp_error(f"ACP stdin write failed: {exc}", stderr_tail=tail)
                if err.fault_kind == "native_failure":
                    err = AcpTransportError("process_exited", f"ACP stdin write failed: {exc}", retryable=True, diagnostic=tail or None)
                raise err from exc

    def _begin_prompt_breaker_generation(self) -> int:
        with self._ensure_breaker_state():
            if self._turn_cancel_unconfirmed:
                raise AcpTransportError("session_unconfirmed_after_cancel", "ACP transport has unconfirmed cancelled turn; close and recreate client", retryable=False)
            self._breaker_generation += 1
            self._readonly_budget_circuit_broken = False
            self._readonly_byte_budget_exhausted = False
            self._circuit_breaker_cancel_sent = False
            self._circuit_breaker_drain_deadline = None
            self._circuit_breaker_send_error = None
            self._active_breaker_gen = None
            self._active_breaker_outcome = None
            return self._breaker_generation

    def _arm_circuit_breaker(self, gen: int | None, drain_timeout_sec: float) -> bool:
        timer: threading.Timer | None = None
        with self._ensure_breaker_state():
            self._readonly_budget_circuit_broken = True
            if gen is None or (self._active_breaker_gen == gen and self._circuit_breaker_drain_deadline is not None):
                return False
            self._active_breaker_gen = gen
            self._active_breaker_outcome = None
            self._circuit_breaker_drain_deadline = time.monotonic() + float(drain_timeout_sec)
            timer = threading.Timer(max(0.005, float(drain_timeout_sec)), self._abort_stalled_transport, args=(gen,))
            timer.daemon = True
            self._circuit_breaker_timer = timer
        timer.start()
        return True

    def _abort_stalled_transport(self, gen: int) -> None:
        with self._ensure_breaker_state():
            if self._active_breaker_gen != gen or self._active_breaker_outcome is not None:
                return
            self._active_breaker_outcome = "aborted"
            self._turn_cancel_unconfirmed = True
            proc = self._proc
        if proc is not None:
            with contextlib.suppress(Exception):
                terminate_process_tree(proc, graceful_sec=0.2)
            with contextlib.suppress(OSError, ValueError):
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()

    def _finalize_circuit_breaker_drain(
        self, gen: int, *, confirmed: bool, reason: str | None = None,
    ) -> AcpTransportError:
        with self._ensure_breaker_state():
            if confirmed and self._active_breaker_gen == gen and self._active_breaker_outcome is None:
                self._active_breaker_outcome = "confirmed"
            else:
                if self._active_breaker_gen == gen and self._active_breaker_outcome is None:
                    self._active_breaker_outcome = "aborted"
                self._turn_cancel_unconfirmed = True
            send_err = self._circuit_breaker_send_error
        parts = [p for p in (reason, send_err, self.stderr_tail or None) if p]
        return AcpTransportError(
            "readonly_budget_circuit_broken", "ACP readonly budget circuit breaker tripped",
            retryable=False, diagnostic="; ".join(parts) if parts else None,
        )

    def _cleanup_circuit_breaker_drain(self, gen: int | None) -> None:
        timer: threading.Timer | None = None
        with self._ensure_breaker_state():
            if gen is None or self._active_breaker_gen == gen:
                timer = self._circuit_breaker_timer
                self._circuit_breaker_timer = None
                self._circuit_breaker_drain_deadline = None
                self._circuit_breaker_send_error = None
                self._circuit_breaker_cancel_sent = False
                if self._active_breaker_outcome == "confirmed":
                    self._active_breaker_gen = None
        if timer is not None:
            timer.cancel()

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._send_json({"jsonrpc": "2.0", "method": method, "params": dict(params)})

    def _send_rpc_error(self, req_id: Any, code: int, message: str) -> None:
        self._send_json({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        })

    def _dispatch_rpc_response(self, msg: Mapping[str, Any]) -> Any:
        if "error" in msg and msg["error"] is not None:
            err = msg["error"] if isinstance(msg["error"], Mapping) else {"message": str(msg["error"])}
            code = err.get("code") if type(err.get("code")) is int else None
            text = str(err.get("message") or err.get("data") or "ACP error")
            if isinstance(err.get("data"), str) and err["data"] and err["data"] not in text:
                text = f"{text}: {err['data']}"
            from synodx.runtime.evidence.provider_errors import error_record
            failure = classify_acp_error(text, stderr_tail=self.stderr_tail, rpc_code=code)
            failure.upstream_error = error_record(err, origin="acp.transport")
            raise failure
        return msg.get("result")

    def request(
        self, method: str, params: Mapping[str, Any], *,
        timeout_sec: float = 30.0, idle_timeout_sec: float | None = None,
        permission_policy: str = "deny_all",
        on_notification: Callable[[str, dict[str, Any]], None] | None = None,
        on_heartbeat: Callable[[float], None] | None = None,
        cancel_session_id: str | None = None,
        cancel_drain_timeout_sec: float = 1.5, turn_gen: int | None = None,
    ) -> Any:
        self._ensure_breaker_state()
        _validate_cancel_drain_timeout(cancel_drain_timeout_sec)
        self._next_id += 1
        req_id = self._next_id
        self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params)})
        started = last_activity = last_hb = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                in_drain = turn_gen is not None and method != "session/close" and self._active_breaker_gen == turn_gen
                if in_drain:
                    deadline = self._circuit_breaker_drain_deadline
                    if self._active_breaker_outcome == "aborted" or self._circuit_breaker_send_error is not None or (deadline is not None and now >= deadline):
                        raise self._finalize_circuit_breaker_drain(turn_gen, confirmed=False)
                    wait = min(0.05, max(0.005, (deadline - now) if deadline is not None else 0.05))
                else:
                    if now - started >= timeout_sec:
                        self._cancel_best_effort(cancel_session_id)
                        raise AcpTransportError("timeout", f"ACP {method} exceeded wall timeout ({timeout_sec}s)", retryable=True, diagnostic=self.stderr_tail or None)
                    if idle_timeout_sec is not None and now - last_activity >= idle_timeout_sec:
                        self._cancel_best_effort(cancel_session_id)
                        raise AcpTransportError("idle_timeout", f"ACP {method} stalled with no events for {idle_timeout_sec}s", retryable=True, diagnostic=self.stderr_tail or None)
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
                    if in_drain:
                        raise self._finalize_circuit_breaker_drain(turn_gen, confirmed=False, reason="eof_during_cancel_drain")
                    rc = envelope.get("returncode")
                    tail = self._drain_stderr_tail()
                    if rc is None and self._proc is not None:
                        rc = self._proc.poll()
                    err = classify_acp_error(f"ACP process exited before responding to {method} (rc={rc})", stderr_tail=tail)
                    if err.fault_kind == "native_failure":
                        err = AcpTransportError("process_exited", str(err), retryable=True, diagnostic=tail or None)
                    raise err
                if kind == "parse_error":
                    last_activity = time.monotonic()
                    continue
                msg = envelope["payload"]
                if "id" in msg and "method" not in msg:
                    if msg["id"] == req_id:
                        if in_drain:
                            cls = _classify_prompt_terminal_response(msg)
                            confirmed = cls in ("cancelled_confirmed", "completed_confirmed")
                            raise self._finalize_circuit_breaker_drain(turn_gen, confirmed=confirmed, reason=None if confirmed else f"unconfirmed_terminal_response:{cls}")
                        return self._dispatch_rpc_response(msg)
                    continue
                last_activity = time.monotonic()
                if "id" in msg and isinstance(msg.get("method"), str):
                    req_params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                    if in_drain:
                        try:
                            self._reply_server_request(msg["id"], msg["method"], req_params, permission_policy)
                        except (AcpTransportError, OSError, ValueError) as exc:
                            raise self._finalize_circuit_breaker_drain(turn_gen, confirmed=False, reason=str(exc)) from exc
                    else:
                        self._reply_server_request(msg["id"], msg["method"], req_params, permission_policy)
                    if turn_gen is not None and method != "session/close" and self._active_breaker_gen == turn_gen and self._circuit_breaker_send_error is not None:
                        raise self._finalize_circuit_breaker_drain(turn_gen, confirmed=False)
                    continue
                if isinstance(msg.get("method"), str) and on_notification is not None:
                    notif_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    on_notification(msg["method"], notif_params)
        finally:
            if turn_gen is not None:
                self._cleanup_circuit_breaker_drain(turn_gen)

    def _cancel_best_effort(self, session_id: str | None) -> None:
        self._ensure_breaker_state()
        if not session_id or self._circuit_breaker_cancel_sent:
            return
        with contextlib.suppress(AcpTransportError, OSError, ValueError):
            self.notify("session/cancel", {"sessionId": session_id})
            time.sleep(0.3)

    def close(self, *, close_timeout_sec: float = 2.0) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        with self._ensure_breaker_state():
            skip_close_rpc = bool(self._turn_cancel_unconfirmed or self._active_breaker_outcome == "aborted")
        caps = self.initialize_result.get("agentCapabilities")
        sess_caps = caps.get("sessionCapabilities") if isinstance(caps, Mapping) else {}
        if not skip_close_rpc and self.session_id and isinstance(sess_caps, Mapping) and "close" in sess_caps and proc.poll() is None:
            try:
                self._closed = False
                with contextlib.suppress(Exception):
                    self.request("session/close", {"sessionId": self.session_id}, timeout_sec=close_timeout_sec)
            finally:
                self._closed = True
        try:
            if proc.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    proc.stdin.close()
            if proc.poll() is None:
                if skip_close_rpc:
                    terminate_process_tree(proc, graceful_sec=min(0.2, close_timeout_sec))
                else:
                    try:
                        proc.wait(timeout=close_timeout_sec)
                    except subprocess.TimeoutExpired:
                        terminate_process_tree(proc, graceful_sec=1.0)
        finally:
            for handle in (proc.stdout, proc.stderr):
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()
