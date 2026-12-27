"""Extracted submodule ``acp_client_requests`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.runtime.acp.acp_path_safety import (
    _MAX_WRITE_BYTES,
    _METHOD_NOT_FOUND,
    _record_outside_path_to_stats,
    _record_sensitive_path_to_stats,
    is_safe_readonly_path,
    is_safe_workspace_write_path,
)
from synodx.runtime.acp.acp_usage_catalog import (
    _decrement_stat,
    _increment_stat,
    _is_positive_int,
    _nonneg_count,
)
from synodx.runtime.acp.acp_tool_policy import select_permission_outcome
from synodx.runtime.acp.acp_config_events import (
    _mark_tool_activity_in_state,
    _read_text_file_bounded,
    _resolve_workspace_target,
    _reverse_denied_mutating_tool,
)


class AcpClientRequestsMixin:
    """Mixin for AcpStdioClient (acp_client_requests)."""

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
