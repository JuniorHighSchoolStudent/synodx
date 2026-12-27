"""Layer 1: Brand-neutral ACP v1 JSON-RPC 2.0 over stdio transport client.

Pure Python standard library implementation. Handles process spawn, NDJSON
framing, reverse permission/question responses, streaming usage collection,
dual-timer idle/wall timeouts, graceful session/cancel + session/close, and
process-tree termination without binding to any vendor or model brand.
"""

from __future__ import annotations

from synodx.runtime.acp.acp_path_safety import (
    ACP_PROTOCOL_VERSION,
    _MAX_STDERR_TAIL_CHARS,
    _MAX_DENIED_PATH_RECORDS,
    _MAX_READ_SCAN_BYTES,
    _MAX_READ_RETURN_BYTES,
    _MAX_WRITE_BYTES,
    _SENSITIVE_DIRS,
    _SAFE_ENV_TEMPLATES,
    _SENSITIVE_EXACT_FILES,
    _SENSITIVE_PREFIXES,
    _SENSITIVE_SUFFIXES,
    _SEARCH_SENSITIVE_TOKENS,
    _MUTATING_TITLE_MARKERS,
    _WIN_FLAGS,
    _AUTH_MARKERS,
    _AUTH_HTTP_STATUS_RE,
    _CAPACITY_MARKERS,
    _MODEL_FAULT_MARKERS,
    _READONLY_TOOL_KINDS,
    _DIRECTORY_SEARCH_TOOL_KINDS,
    _SEARCH_TOKENS,
    _SEARCH_INPUT_KEYS,
    _PATH_INPUT_KEYS,
    _MUTATING_TOOL_KINDS,
    _REVERSIBLE_TOOL_STATUSES,
    _COMPLETED_TOOL_STATUSES,
    _ANSI_RE,
    _METHOD_NOT_FOUND,
    _is_sensitive_component,
    _has_invalid_raw_path_syntax,
    is_safe_readonly_path,
    is_safe_workspace_write_path,
    _directory_has_sensitive_files,
    _line_has_sensitive_segment,
    redact_sensitive_output_lines,
    _record_sensitive_denied_path,
    _record_outside_denied_path,
    _record_sensitive_path_to_stats,
    _record_outside_path_to_stats,
)
from synodx.runtime.acp.acp_usage_catalog import (
    _new_turn_stats,
    _nonneg_count,
    _increment_stat,
    _decrement_stat,
    _is_positive_int,
    client_capabilities_for_policy,
    AcpTransportError,
    sanitize_diagnostic_tail,
    classify_acp_error,
    _parse_response_usage,
    parse_native_usage,
    AcpUsageAccumulator,
    _extract_effort_ids,
    parse_acp_model_catalog,
    parse_config_options_catalog,
)
from synodx.runtime.acp.acp_tool_policy import (
    _get_raw_input,
    _tool_call_raw_input,
    _append_path_value,
    _append_location_values,
    _extract_paths_from_raw_input,
    _extract_tool_call_paths,
    _extract_search_roots,
    _normalized_tool_kind,
    _title_operation_tokens,
    _tool_call_is_mutating,
    _string_indicates_search,
    _is_search_input_key,
    _raw_input_indicates_search,
    _is_directory_search_tool,
    _value_has_sensitive_search_token,
    _directory_search_is_allowed,
    _readonly_tool_allowed,
    _permission_option,
    _allow_option,
    _reject_option,
    _selected_or_cancelled,
    select_permission_outcome,
)
from synodx.runtime.acp.acp_config_events import (
    _merge_env,
    _find_config_option,
    _extract_config_value,
    _find_config_id,
    _resolve_model_config_selection,
    _label_for_config_value,
    _mark_tool_activity_in_state,
    _reverse_denied_mutating_tool,
    _handle_tool_call_event,
    _sanitize_content_text_fields,
    _resolve_workspace_target,
    _read_text_file_bounded,
    _observed_from_set_model,
)
from synodx.runtime.acp.acp_client_transport import AcpClientTransportMixin
from synodx.runtime.acp.acp_client_requests import AcpClientRequestsMixin
from synodx.runtime.acp.acp_client_session import AcpClientSessionMixin

from synodx.runtime.acp import (
    acp_path_safety as _acp_path_safety,
    acp_usage_catalog as _acp_usage_catalog,
    acp_tool_policy as _acp_tool_policy,
    acp_config_events as _acp_config_events,
    acp_client_transport as _acp_client_transport,
    acp_client_requests as _acp_client_requests,
    acp_client_session as _acp_client_session,
)
from synodx.runtime.facade_bridge import install_facade_bridge


class AcpStdioClient(AcpClientSessionMixin, AcpClientRequestsMixin, AcpClientTransportMixin):
    """Line-delimited JSON-RPC 2.0 ACP v1 stdio client."""


install_facade_bridge(__name__, (_acp_path_safety, _acp_usage_catalog, _acp_tool_policy, _acp_config_events, _acp_client_transport, _acp_client_requests, _acp_client_session))
