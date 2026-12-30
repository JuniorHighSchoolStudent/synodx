"""Extracted submodule ``acp_client_requests`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.runtime.acp.acp_path_safety import (
    _MAX_WRITE_BYTES, _METHOD_NOT_FOUND, _record_outside_path_to_stats,
    _record_sensitive_path_to_stats, is_safe_readonly_path, is_safe_workspace_write_path,
)
from synodx.runtime.acp.acp_usage_catalog import (
    AcpTransportError, _decrement_stat, _increment_stat, _is_positive_int,
    _nonneg_count, normalize_readonly_budget_limit, record_readonly_budget_denial_stats,
)
from synodx.runtime.acp.acp_tool_policy import select_permission_outcome
from synodx.runtime.acp.acp_config_events import (
    _mark_tool_activity_in_state, _read_text_file_bounded,
    _resolve_workspace_target, _reverse_denied_mutating_tool,
)


def _norm_cid(mapping: Mapping[str, Any] | None) -> str | None:
    raw = mapping.get("toolCallId") if isinstance(mapping, Mapping) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _new_budget_ledger(prior_calls: int = 0, prior_bytes: int = 0) -> dict[str, Any]:
    return {
        "prior_calls": prior_calls, "prior_bytes": prior_bytes,
        "consumed_calls": 0, "consumed_bytes": 0,
        "reserved_permission_ids": set(), "settled_ids": set(),
        "byte_budget_exhausted_latched": False, "circuit_broken_latched": False,
    }


class AcpClientRequestsMixin:
    """Mixin for AcpStdioClient (acp_client_requests)."""

    def _resolve_workspace_root(self) -> Path:
        return Path(self._session_cwd or self._cwd or os.getcwd()).resolve()

    def _valid_session_param(self, params: Mapping[str, Any]) -> bool:
        return self.session_id is None or params.get("sessionId") == self.session_id

    def _reverse_turn_state(self) -> dict[str, Any]:
        if isinstance(self._active_turn, dict):
            return self._active_turn
        state: dict[str, Any] = {
            "stats": self.last_turn_stats, "seen_tools": set(), "tool_categories": {},
            "denied_tool_ids": set(), "completed_tool_ids": set(),
            "saw_tool_activity": False, "post_tool_reply_seen": False,
            "response_completed_seen": False, "turn_completed_seen": False, "mark_tool_activity": None,
        }
        self._active_turn = state
        return state

    def _track_reverse_tool_request(self, state: dict[str, Any]) -> None:
        _increment_stat(state["stats"], "tool_calls_count")
        _mark_tool_activity_in_state(state)

    def _account_denied_permission_tool(self, state: dict[str, Any], tool_call: Mapping[str, Any]) -> None:
        stats = state["stats"]
        cid = _norm_cid(tool_call)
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

    def _init_turn_readonly_budget(
        self, state: dict[str, Any], *, permission_policy: str,
        max_calls: int | None, max_bytes: int | None, prior_calls: int, prior_bytes: int,
        turn_gen: int | None, cancel_drain_timeout_sec: float,
    ) -> None:
        stats = state["stats"]
        state.update({
            "readonly_budget_ledger": _new_budget_ledger(prior_calls, prior_bytes),
            "max_readonly_tool_calls": max_calls, "max_readonly_return_bytes": max_bytes,
            "turn_gen": turn_gen, "cancel_drain_timeout_sec": cancel_drain_timeout_sec,
        })
        if permission_policy == "allow_readonly":
            if max_calls is not None:
                stats["readonly_call_budget_enforcement"] = "client_mediated_permission_and_fs"
            if max_bytes is not None:
                stats["readonly_byte_budget_enforcement"] = "client_fs_return_bytes_only"
                if prior_bytes >= max_bytes:
                    self._latch_byte_budget_exhausted(state)

    def _readonly_budget_ledger(self, state: dict[str, Any]) -> dict[str, Any]:
        ledger = state.get("readonly_budget_ledger")
        if not isinstance(ledger, dict):
            ledger = _new_budget_ledger()
            state["readonly_budget_ledger"] = ledger
        return ledger

    def _latch_byte_budget_exhausted(self, state: dict[str, Any]) -> None:
        self._readonly_budget_ledger(state)["byte_budget_exhausted_latched"] = True
        state["stats"]["readonly_budget_exhausted"] = True
        self._readonly_byte_budget_exhausted = True

    def _safe_breaker_send(self, message: Mapping[str, Any]) -> None:
        try:
            self._send_json(message)
        except (AcpTransportError, OSError, ValueError) as exc:
            with (getattr(self, "_breaker_lock", None) or contextlib.nullcontext()):
                if not getattr(self, "_circuit_breaker_send_error", None):
                    self._circuit_breaker_send_error = str(exc)

    def _trip_and_cancel_breaker(self, state: dict[str, Any], reply_payload: Mapping[str, Any]) -> None:
        self._readonly_budget_ledger(state)["circuit_broken_latched"] = True
        state["stats"]["readonly_budget_circuit_broken"] = True
        arm = getattr(self, "_arm_circuit_breaker", None)
        if callable(arm):
            arm(state.get("turn_gen"), float(state.get("cancel_drain_timeout_sec", 1.5)))
        else:
            self._readonly_budget_circuit_broken = True
        self._safe_breaker_send(reply_payload)
        with (getattr(self, "_breaker_lock", None) or contextlib.nullcontext()):
            already = bool(getattr(self, "_circuit_breaker_cancel_sent", False))
            self._circuit_breaker_cancel_sent = True
        if not already:
            sid = state.get("session_id") or getattr(self, "session_id", None)
            if isinstance(sid, str) and sid:
                self._safe_breaker_send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})

    def _is_circuit_broken(self, state: dict[str, Any] | None = None) -> bool:
        if getattr(self, "_readonly_budget_circuit_broken", False):
            return True
        if not isinstance(state, dict):
            return False
        ledger, stats = state.get("readonly_budget_ledger"), state.get("stats")
        return bool((isinstance(ledger, dict) and ledger.get("circuit_broken_latched") is True) or (isinstance(stats, Mapping) and stats.get("readonly_budget_circuit_broken") is True))

    def _settle_fs_read_slot(self, state: dict[str, Any], cid: str | None) -> None:
        ledger = self._readonly_budget_ledger(state)
        if cid and cid in ledger["reserved_permission_ids"]:
            ledger["reserved_permission_ids"].discard(cid)
        ledger["consumed_calls"] += 1
        if cid:
            ledger["settled_ids"].add(cid)
        state["stats"]["readonly_budget_consumed_calls"] = ledger["consumed_calls"] + len(ledger["reserved_permission_ids"])
        state["stats"]["readonly_return_bytes"] = ledger["consumed_bytes"]

    def _reply_permission_request(self, req_id: Any, params: Mapping[str, Any], permission_policy: str) -> None:
        active = isinstance(self._active_turn, dict)
        state = self._reverse_turn_state()
        stats = state["stats"]
        if self._is_circuit_broken(state):
            self._safe_breaker_send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return
        if getattr(self, "_readonly_byte_budget_exhausted", False) and (not active or permission_policy != "allow_readonly"):
            self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return
        raw_tc = params.get("toolCall")
        tool_call = raw_tc if isinstance(raw_tc, Mapping) else {}
        kind = tool_call.get("kind") if isinstance(tool_call.get("kind"), str) else None
        cid = _norm_cid(tool_call)
        state["response_completed_seen"] = state["turn_completed_seen"] = False
        _mark_tool_activity_in_state(state)
        max_calls = normalize_readonly_budget_limit(state.get("max_readonly_tool_calls"))
        max_bytes = normalize_readonly_budget_limit(state.get("max_readonly_return_bytes"))
        ledger = self._readonly_budget_ledger(state)
        byte_latched = bool(ledger["byte_budget_exhausted_latched"] or getattr(self, "_readonly_byte_budget_exhausted", False))
        budget_active = permission_policy == "allow_readonly" and (max_calls is not None or max_bytes is not None or byte_latched)
        eff_calls = ledger["prior_calls"] + ledger["consumed_calls"] + len(ledger["reserved_permission_ids"])
        eff_bytes = ledger["prior_bytes"] + ledger["consumed_bytes"]
        skip_fs = budget_active and (byte_latched or (max_bytes is not None and eff_bytes >= max_bytes) or (max_calls is not None and eff_calls >= max_calls))
        workspace_root = None if skip_fs else self._resolve_workspace_root()
        before_denied = _nonneg_count(stats.get("denied_tool_calls"))
        extra_kw: dict[str, Any] = {
            "max_readonly_tool_calls": max_calls, "max_readonly_return_bytes": max_bytes,
            "used_readonly_tool_calls": eff_calls, "used_readonly_return_bytes": eff_bytes,
            "byte_budget_exhausted": byte_latched, "circuit_broken": False,
        } if budget_active else {}
        outcome = select_permission_outcome(
            params.get("options"), permission_policy, tool_kind=kind, tool_call=tool_call,
            workspace_root=workspace_root, stats=stats, **extra_kw,
        )
        if _nonneg_count(stats.get("denied_tool_calls")) > before_denied:
            self._account_denied_permission_tool(state, tool_call)
            if budget_active and cid and cid not in ledger["reserved_permission_ids"]:
                ledger["settled_ids"].add(cid)
            if budget_active and stats.get("readonly_budget_circuit_broken") is True:
                self._trip_and_cancel_breaker(state, {"jsonrpc": "2.0", "id": req_id, "result": outcome})
                return
        elif budget_active and isinstance(outcome.get("outcome"), Mapping) and outcome["outcome"].get("outcome") == "selected":
            if cid and cid not in ledger["reserved_permission_ids"] and cid not in ledger["settled_ids"]:
                ledger["reserved_permission_ids"].add(cid)
            else:
                ledger["consumed_calls"] += 1
            stats["readonly_budget_consumed_calls"] = ledger["consumed_calls"] + len(ledger["reserved_permission_ids"])
        self._send_json({"jsonrpc": "2.0", "id": req_id, "result": outcome})

    def _reject_fs_read_budget(self, req_id: Any, state: dict[str, Any], cid: str | None, *, msg: str, settle_reserved: bool = True) -> None:
        if settle_reserved and cid and cid in self._readonly_budget_ledger(state)["reserved_permission_ids"]:
            self._settle_fs_read_slot(state, cid)
        if record_readonly_budget_denial_stats(state["stats"], exhausted=True):
            self._trip_and_cancel_breaker(
                state, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "Read denied: readonly_budget_circuit_broken"}},
            )
            return
        self._send_rpc_error(req_id, -32000, msg)

    def _check_fs_read_budget_preflight(
        self, req_id: Any, state: dict[str, Any], cid: str | None, max_calls: int | None, max_bytes: int | None,
    ) -> bool:
        ledger = self._readonly_budget_ledger(state)
        eff_bytes = ledger["prior_bytes"] + ledger["consumed_bytes"]
        byte_latched = bool(ledger["byte_budget_exhausted_latched"] or getattr(self, "_readonly_byte_budget_exhausted", False))
        if byte_latched or (max_bytes is not None and eff_bytes >= max_bytes):
            self._latch_byte_budget_exhausted(state)
            self._reject_fs_read_budget(req_id, state, cid, msg="Read denied: readonly_return_bytes_budget_exceeded")
            return False
        eff_calls = ledger["prior_calls"] + ledger["consumed_calls"] + len(ledger["reserved_permission_ids"])
        check_calls = (eff_calls - 1) if (cid and cid in ledger["reserved_permission_ids"]) else eff_calls
        if max_calls is not None and check_calls >= max_calls:
            self._reject_fs_read_budget(req_id, state, cid, msg="Read denied: readonly_tool_call_budget_exceeded")
            return False
        return True

    def _apply_fs_read_budget_postread(
        self, req_id: Any, state: dict[str, Any], cid: str | None, content: str, max_bytes: int | None,
    ) -> str | None:
        ledger = self._readonly_budget_ledger(state)
        stats = state["stats"]
        if max_bytes is not None:
            remaining = max(0, max_bytes - (ledger["prior_bytes"] + ledger["consumed_bytes"]))
            encoded = content.encode("utf-8", errors="replace")
            if len(encoded) > remaining:
                truncated = encoded[:remaining].decode("utf-8", errors="ignore")
                self._latch_byte_budget_exhausted(state)
                if not truncated:
                    self._settle_fs_read_slot(state, cid)
                    self._reject_fs_read_budget(req_id, state, cid, msg="Read denied: readonly_return_bytes_budget_exceeded", settle_reserved=False)
                    return None
                content = truncated
                stats["readonly_return_truncated"] = True
        ledger["consumed_bytes"] += len(content.encode("utf-8"))
        if max_bytes is not None and (ledger["prior_bytes"] + ledger["consumed_bytes"]) >= max_bytes:
            self._latch_byte_budget_exhausted(state)
        self._settle_fs_read_slot(state, cid)
        stats["consecutive_readonly_budget_denials"] = 0
        return content

    def _reply_fs_read_text_file(self, req_id: Any, params: Mapping[str, Any], permission_policy: str) -> None:
        for cond, err_msg in (
            (not self._valid_session_param(params), "Invalid sessionId"),
            ("line" in params and not _is_positive_int(params.get("line")), "Invalid line"),
            ("limit" in params and not _is_positive_int(params.get("limit")), "Invalid limit"),
        ):
            if cond:
                self._send_rpc_error(req_id, -32602, err_msg)
                return
        active = isinstance(self._active_turn, dict)
        state = self._reverse_turn_state()
        stats = state["stats"]
        self._track_reverse_tool_request(state)
        if self._is_circuit_broken(state):
            self._safe_breaker_send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "Read denied: readonly_budget_circuit_broken"}})
            return
        if getattr(self, "_readonly_byte_budget_exhausted", False) and (not active or permission_policy != "allow_readonly"):
            self._send_rpc_error(req_id, -32000, "Read denied: readonly_return_bytes_budget_exceeded")
            return
        if permission_policy == "deny_all":
            _increment_stat(stats, "denied_tool_calls")
            self._send_rpc_error(req_id, -32000, "Read denied: permission_policy")
            return
        cid = _norm_cid(params)
        max_calls = normalize_readonly_budget_limit(state.get("max_readonly_tool_calls"))
        max_bytes = normalize_readonly_budget_limit(state.get("max_readonly_return_bytes"))
        ledger = self._readonly_budget_ledger(state)
        budget_active = permission_policy == "allow_readonly" and (max_calls is not None or max_bytes is not None or bool(ledger["byte_budget_exhausted_latched"]))
        if budget_active and not self._check_fs_read_budget_preflight(req_id, state, cid, max_calls, max_bytes):
            return
        ws_root = self._resolve_workspace_root()
        raw_path = params.get("path")
        ok_p, reason = is_safe_readonly_path(raw_path, ws_root, allow_directory=False)
        if not ok_p:
            if budget_active and cid and cid in ledger["reserved_permission_ids"]:
                self._settle_fs_read_slot(state, cid)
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
            if budget_active:
                self._settle_fs_read_slot(state, cid)
            self._send_rpc_error(req_id, -32001, "File not found")
            return
        try:
            content = _read_text_file_bounded(target, line=params.get("line") if "line" in params else None, limit=params.get("limit") if "limit" in params else None)
        except OSError:
            if budget_active:
                self._settle_fs_read_slot(state, cid)
            self._send_rpc_error(req_id, -32000, "Read failed")
            return
        if budget_active:
            content = self._apply_fs_read_budget_postread(req_id, state, cid, content, max_bytes)
            if content is None:
                return
        _increment_stat(stats, "readonly_tool_calls")
        self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"content": content}})

    def _deny_mutating_rpc(self, req_id: Any, state: dict[str, Any], tool_call_id: Any, msg: str) -> None:
        _increment_stat(state["stats"], "denied_tool_calls")
        _increment_stat(state["stats"], "denied_mutating_tool_calls")
        _reverse_denied_mutating_tool(state, tool_call_id)
        self._send_rpc_error(req_id, -32000, msg)

    def _reply_fs_write_text_file(self, req_id: Any, params: Mapping[str, Any], permission_policy: str) -> None:
        if not self._valid_session_param(params):
            self._send_rpc_error(req_id, -32602, "Invalid sessionId")
            return
        content = params.get("content")
        try:
            if not isinstance(content, str):
                raise UnicodeEncodeError("utf-8", "", 0, 0, "not str")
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
        state["response_completed_seen"] = state["turn_completed_seen"] = False
        self._track_reverse_tool_request(state)
        ws_root = self._resolve_workspace_root()
        if permission_policy != "allow_all":
            self._deny_mutating_rpc(req_id, state, params.get("toolCallId"), "Write denied: permission_policy")
            return
        raw_path = params.get("path")
        ok_p, reason = is_safe_workspace_write_path(raw_path, ws_root)
        if not ok_p:
            self._deny_mutating_rpc(req_id, state, params.get("toolCallId"), f"Write denied: {reason}")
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

    def _reply_terminal_request(self, req_id: Any, method: str, permission_policy: str, params: Mapping[str, Any] | None = None) -> None:
        state = self._reverse_turn_state()
        state.setdefault("permission_policy", permission_policy)
        state["response_completed_seen"] = state["turn_completed_seen"] = False
        self._track_reverse_tool_request(state)
        if permission_policy != "allow_all":
            self._deny_mutating_rpc(req_id, state, params.get("toolCallId") if isinstance(params, Mapping) else None, "Terminal access denied")
            return
        self._send_rpc_error(req_id, _METHOD_NOT_FOUND, f"Unsupported client method: {method}")

    def _reply_server_request(self, req_id: Any, method: str, params: Mapping[str, Any], permission_policy: str) -> None:
        if method == "session/request_permission":
            self._reply_permission_request(req_id, params, permission_policy)
        elif method == "fs/read_text_file":
            self._reply_fs_read_text_file(req_id, params, permission_policy)
        elif method == "fs/write_text_file":
            self._reply_fs_write_text_file(req_id, params, permission_policy)
        elif isinstance(method, str) and method.startswith("terminal/"):
            self._reply_terminal_request(req_id, method, permission_policy, params)
        elif "question" in method.lower():
            self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": "cancelled"}})
        else:
            self._send_rpc_error(req_id, _METHOD_NOT_FOUND, f"Unsupported client method: {method}")
