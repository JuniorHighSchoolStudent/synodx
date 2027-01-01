"""Extracted submodule ``acp_client_session`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from synodx.runtime.acp.acp_path_safety import (
    ACP_PROTOCOL_VERSION,
    _COMPLETED_TOOL_STATUSES,
    _METHOD_NOT_FOUND,
    _REVERSIBLE_TOOL_STATUSES,
)
from synodx.runtime.acp.acp_usage_catalog import (
    AcpTransportError,
    AcpUsageAccumulator,
    _increment_stat,
    _new_turn_stats,
    _nonneg_count,
    client_capabilities_for_policy,
    normalize_readonly_budget_limit,
    parse_acp_model_catalog,
)
from synodx.runtime.acp.acp_client_transport import _validate_cancel_drain_timeout
from synodx.runtime.acp.acp_config_events import (
    _extract_config_value,
    _find_config_id,
    _handle_tool_call_event,
    _label_for_config_value,
    _mark_tool_activity_in_state,
    _observed_from_set_model,
    _resolve_model_config_selection,
    _reverse_denied_mutating_tool,
    _sanitize_content_text_fields,
)


class AcpClientSessionMixin:
    """Mixin for AcpStdioClient (acp_client_session)."""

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
        self, session_id: str, prompt_text: str, *,
        permission_policy: str = "deny_all",
        idle_timeout_sec: float = 120.0, wall_timeout_sec: float = 480.0,
        usage_method: str | None = None,
        on_heartbeat: Callable[[float], None] | None = None,
        max_readonly_tool_calls: int | None = None,
        max_readonly_return_bytes: int | None = None,
        prior_readonly_tool_calls: int = 0,
        prior_readonly_return_bytes: int = 0,
        cancel_drain_timeout_sec: float = 1.5,
    ) -> dict[str, Any]:
        max_calls = normalize_readonly_budget_limit(max_readonly_tool_calls)
        max_bytes = normalize_readonly_budget_limit(max_readonly_return_bytes)
        prior_calls = normalize_readonly_budget_limit(prior_readonly_tool_calls)
        prior_bytes = normalize_readonly_budget_limit(prior_readonly_return_bytes)
        if prior_calls is None or prior_bytes is None:
            raise ValueError("invalid_readonly_budget_limit")
        drain_sec = _validate_cancel_drain_timeout(cancel_drain_timeout_sec)
        turn_gen = self._begin_prompt_breaker_generation()
        stats = _new_turn_stats()
        state = self._build_turn_state(stats, session_id, permission_policy)
        self._init_turn_readonly_budget(
            state, permission_policy=permission_policy,
            max_calls=max_calls, max_bytes=max_bytes,
            prior_calls=prior_calls, prior_bytes=prior_bytes,
            turn_gen=turn_gen, cancel_drain_timeout_sec=drain_sec,
        )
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
                cancel_drain_timeout_sec=drain_sec,
                turn_gen=turn_gen,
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
            if stop_reason != "end_turn":
                from synodx.runtime.evidence.provider_errors import terminal_error
                record = terminal_error(response, origin="acp.result")
                if record:
                    result["upstream_error"] = record
            result.update(stats)
            return result
        finally:
            self._active_turn = None
            self.last_turn_stats = stats
