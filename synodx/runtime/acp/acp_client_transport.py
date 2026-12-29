"""Extracted submodule ``acp_client_transport`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from synodx.telemetry.watchdog.headless_subprocess_watchdog import terminate_process_tree
from synodx.runtime.execution.process_env_policy import (
    resolve_command_executable,
    validate_blocked_env_keys,
)

from synodx.runtime.acp.acp_path_safety import _WIN_FLAGS
from synodx.runtime.acp.acp_usage_catalog import (
    AcpTransportError,
    _new_turn_stats,
    classify_acp_error,
    sanitize_diagnostic_tail,
)
from synodx.runtime.acp.acp_config_events import _merge_env


class AcpClientTransportMixin:
    """Mixin for AcpStdioClient (acp_client_transport)."""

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
            except OSError as exc:
                tail = self._drain_stderr_tail()
                err = classify_acp_error(f"ACP stdin write failed: {exc}", stderr_tail=tail)
                if err.fault_kind == "native_failure":
                    err = AcpTransportError(
                        "process_exited", f"ACP stdin write failed: {exc}",
                        retryable=True, diagnostic=tail or None,
                    )
                raise err from exc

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
                tail = self._drain_stderr_tail()
                if rc is None and self._proc is not None:
                    rc = self._proc.poll()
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
