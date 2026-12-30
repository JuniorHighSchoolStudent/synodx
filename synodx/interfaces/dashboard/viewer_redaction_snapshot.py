"""Extracted submodule ``viewer_redaction_snapshot`` from ``dashboard_viewer_redaction.py``."""

from __future__ import annotations

import copy

from synodx.interfaces.dashboard.viewer_redaction_primitives import (
    _BOOTSTRAP_SSE_PAYLOAD_MARKERS,
    _SNAPSHOT_SENSITIVE_KEYS,
    _SSE_SENSITIVE_KEYS,
    _TURN_SAFE_FIELDS,
    _anonymize_viewer_identifier,
    _digest,
    _safe_int,
    _strip_sensitive,
    redact_cost_summary_for_viewer,
    redact_dev_execution_telemetry_for_viewer,
    redact_gc_health_for_viewer,
    redact_public_prior_for_viewer,
    redact_runtime_lifecycle_for_viewer,
    redact_token_summary_for_viewer,
)
from synodx.interfaces.dashboard.viewer_redaction_metrics import (
    redact_bootstrap_eval_for_viewer,
    redact_pool_quotas_for_viewer,
    redact_roster_drift_alerts_for_viewer,
    redact_trellis_context_for_viewer,
)


def _redact_config_view_for_viewer(value) -> dict:
    view = value if isinstance(value, dict) else {}
    effective = view.get("effective")
    effective = effective if isinstance(effective, dict) else {}
    return {
        "project_sha256": copy.deepcopy(view.get("project_sha256")),
        "global_sha256": copy.deepcopy(view.get("global_sha256")),
        "effective": {
            "project_id": copy.deepcopy(effective.get("project_id")),
            "mode": copy.deepcopy(effective.get("mode")),
        },
    }


def _redact_pools_for_viewer(value) -> dict:
    if isinstance(value, dict) and "pool_count" in value:
        return {
            "pool_count": _safe_int(value.get("pool_count")),
            "allowed_count": _safe_int(value.get("allowed_count")),
            "blocked_count": _safe_int(value.get("blocked_count")),
            "quota_exhausted_count": _safe_int(value.get("quota_exhausted_count")),
            "status": str(value.get("status") or "unknown"),
        }
    rows = value if isinstance(value, list) else []
    allowed = 0
    blocked = 0
    exhausted = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("allowed") is True:
            allowed += 1
        else:
            blocked += 1
        if row.get("quota_exhausted") is True:
            exhausted += 1
    if not rows:
        status = "unknown"
    elif blocked == 0 and exhausted == 0:
        status = "ok"
    else:
        status = "degraded"
    return {
        "pool_count": len(rows),
        "allowed_count": allowed,
        "blocked_count": blocked,
        "quota_exhausted_count": exhausted,
        "status": status,
    }


def _redact_alert_list_for_viewer(value) -> list[dict]:
    titles = {
        "permission_request": "待确认权限请求（访客只读摘要）",
        "execution_failure": "存在执行异常（访客只读摘要）",
        "pool_blocked": "存在受限源池（访客只读摘要）",
        "executor_failover": "存在执行器切换（访客只读摘要）",
    }
    rows = []
    for item in value or []:
        if isinstance(item, dict):
            rows.append({
                key: copy.deepcopy(item.get(key))
                for key in ("id", "alert_id", "alert_type", "severity", "hideable")
                if key in item
            })
            if "alert_id" in item or "alert_type" in item:
                alert_type = item.get("alert_type")
                rows[-1]["title"] = titles.get(
                    alert_type if isinstance(alert_type, str) else "",
                    "安全警示（访客只读摘要）")
            for key in ("id", "alert_id"):
                if key in rows[-1]:
                    rows[-1][key] = _anonymize_viewer_identifier(
                        rows[-1][key], preserve_safe_prefix=True)
    return rows


def _redact_simple_mode_for_viewer(value) -> dict:
    view = value if isinstance(value, dict) else {}
    active = [
        {key: copy.deepcopy(item.get(key))
         for key in ("id", "status", "detail") if key in item}
        for item in (view.get("in_progress") or []) if isinstance(item, dict)
    ]
    for item in active:
        if "id" in item:
            item["id"] = _anonymize_viewer_identifier(item["id"])
    results = [
        {key: copy.deepcopy(item.get(key))
         for key in ("id", "status", "source", "raw_status") if key in item}
        for item in (view.get("recent_results") or []) if isinstance(item, dict)
    ]
    for item in results:
        if "id" in item:
            item["id"] = _anonymize_viewer_identifier(item["id"])
    return {
        "schema": copy.deepcopy(view.get("schema")),
        "ui_mode": copy.deepcopy(view.get("ui_mode")),
        "alerts_state": copy.deepcopy(view.get("alerts_state")),
        "governance_jargon_hidden": copy.deepcopy(view.get("governance_jargon_hidden")),
        "hidden_governance_panels": copy.deepcopy(view.get("hidden_governance_panels") or []),
        "non_hideable_alert_types": copy.deepcopy(view.get("non_hideable_alert_types") or []),
        "non_hideable_enforced": copy.deepcopy(view.get("non_hideable_enforced")),
        "safety_alerts": _redact_alert_list_for_viewer(view.get("safety_alerts")),
        "safety_alert_counts": copy.deepcopy(view.get("safety_alert_counts") or {}),
        "needs_me": _redact_alert_list_for_viewer(view.get("needs_me")),
        "in_progress": active,
        "recent_results": results,
    }


def redact_snapshot_for_viewer(snapshot: dict) -> dict:
    data = copy.deepcopy(snapshot) if isinstance(snapshot, dict) else {}
    data.pop("snapshot_revision_digest", None)
    data.pop("project_root", None)
    data.pop("candidates", None)
    data.pop("project_snapshot", None)
    data.pop("roadmap_error", None)
    data.pop("cost_breakdown", None)
    data.pop("slice_task_summary", None)
    data["config_view"] = _redact_config_view_for_viewer(data.get("config_view"))
    data["pools"] = _redact_pools_for_viewer(data.get("pools"))
    data["active_cooldowns"] = []
    data["cost_summary"] = redact_cost_summary_for_viewer(data.get("cost_summary"))
    data["pool_quotas"] = redact_pool_quotas_for_viewer(data.get("pool_quotas"))
    data["roster_drift_alerts"] = redact_roster_drift_alerts_for_viewer(
        data.get("roster_drift_alerts"))
    if "dev_execution_telemetry" in data:
        data["dev_execution_telemetry"] = redact_dev_execution_telemetry_for_viewer(
            data.get("dev_execution_telemetry"))
    for field in ("scheduler_safety", "mobile_sync",
                  "bound_project", "registered_projects", "open_blockers",
                  "swimlane_topology", "roadmap_projection", "architecture_layers",
                  "multi_agent_collaboration", "doc_audit"):
        if field in data:
            data[field] = _strip_sensitive(data[field], _SNAPSHOT_SENSITIVE_KEYS)
    data["token_summary"] = redact_token_summary_for_viewer(data.get("token_summary"))
    data["public_prior"] = redact_public_prior_for_viewer(data.get("public_prior"))
    data["gc_health"] = redact_gc_health_for_viewer(data.get("gc_health"))
    if "runtime_lifecycle" in data:
        data["runtime_lifecycle"] = redact_runtime_lifecycle_for_viewer(
            data["runtime_lifecycle"])
    if "simple_mode_view" in data:
        data["simple_mode_view"] = _redact_simple_mode_for_viewer(
            data["simple_mode_view"])
    data["bootstrap_eval"] = redact_bootstrap_eval_for_viewer(
        data.get("bootstrap_eval"))
    data["trellis_context"] = redact_trellis_context_for_viewer(
        data.get("trellis_context"))
    if isinstance(data.get("lookback_summary"), dict):
        lb = data["lookback_summary"]
        data["lookback_summary"] = {
            "schema": copy.deepcopy(lb.get("schema")),
            "status": copy.deepcopy(lb.get("status")),
            "mode": copy.deepcopy(lb.get("mode")),
            "principle_alignment": copy.deepcopy(
                (lb.get("principle_alignment") or {}).get("overall")
                if isinstance(lb.get("principle_alignment"), dict) else None
            ),
            "finding_count": len(lb.get("findings") or ()),
        }
    data["viewer"] = True
    data["redacted"] = True
    data["snapshot_revision_digest"] = _digest(data)
    return data


def _is_bootstrap_sse_event(env: dict, payload: dict) -> bool:
    for source in (payload, env):
        if not isinstance(source, dict):
            continue
        for key in ("event_type", "kind", "type"):
            value = source.get(key)
            if isinstance(value, str) and value.strip().lower().startswith("bootstrap"):
                return True
    return any(marker in payload for marker in _BOOTSTRAP_SSE_PAYLOAD_MARKERS)


def _bootstrap_sse_event_type(env: dict, payload: dict) -> str | None:
    for source in (payload, env):
        if not isinstance(source, dict):
            continue
        for key in ("event_type", "kind", "type"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _bootstrap_sse_whitelist(env: dict, payload: dict) -> dict:
    safe = {"redacted": True}
    event_type = _bootstrap_sse_event_type(env, payload)
    if event_type:
        safe["event_type"] = event_type
    for key in ("project_id", "status", "kind"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            safe[key] = value if key == "project_id" else value.strip()
    pending = payload.get("has_pending_evidence")
    if isinstance(pending, bool):
        safe["has_pending_evidence"] = pending
    return safe


_TURN_SSE_WHITELIST_FIELDS = _TURN_SAFE_FIELDS + (
    "event_type", "attempt_count", "attempt_index", "attempt_started_at",
    "error_code", "isolation_triggered", "qualified_stop_proven",
    "auto_approved_by_grant",
)


_TURN_SSE_PAYLOAD_MARKERS = ("turn_id", "selected_pool", "attempt_policy_snapshot")


def _is_mobile_turn_sse_event(env: dict, payload: dict) -> bool:
    """Detect mobile turn SSE envelopes and delta_replay payloads."""
    for source in (env, payload):
        if not isinstance(source, dict):
            continue
        for key in ("event", "event_type"):
            value = source.get(key)
            if (isinstance(value, str)
                    and value.strip().lower().startswith("turn_")):
                return True
    if isinstance(payload, dict):
        return any(marker in payload for marker in _TURN_SSE_PAYLOAD_MARKERS)
    return False


def _mobile_turn_sse_whitelist(payload: dict) -> dict:
    """Strict scalar whitelist for mobile turn SSE payloads; never pass through."""
    safe = {"redacted": True}
    source = payload if isinstance(payload, dict) else {}
    for key in _TURN_SSE_WHITELIST_FIELDS:
        if key not in source:
            continue
        value = source.get(key)
        if value is None or isinstance(value, (str, int, float, bool)):
            safe[key] = value
    return safe


def redact_sse_envelope_for_viewer(envelope: dict) -> dict:
    env = copy.deepcopy(envelope) if isinstance(envelope, dict) else {}
    raw_payload = env.get("payload")
    payload_in = raw_payload if isinstance(raw_payload, dict) else {}
    if _is_bootstrap_sse_event(env, payload_in):
        env["payload"] = _bootstrap_sse_whitelist(env, payload_in)
        return env
    if _is_mobile_turn_sse_event(env, payload_in):
        env["payload"] = _mobile_turn_sse_whitelist(payload_in)
        return env
    payload = _strip_sensitive(raw_payload, _SSE_SENSITIVE_KEYS) \
        if isinstance(raw_payload, dict) else {}
    payload.pop("cost_breakdown", None)
    payload.pop("slice_task_summary", None)
    for field, helper in (
        ("token_summary", redact_token_summary_for_viewer),
        ("public_prior", redact_public_prior_for_viewer),
        ("gc_health", redact_gc_health_for_viewer),
        ("runtime_lifecycle", redact_runtime_lifecycle_for_viewer),
        ("dev_execution_telemetry", redact_dev_execution_telemetry_for_viewer),
    ):
        if field in payload_in:
            payload[field] = helper(payload_in.get(field))
    if "trellis_context" in payload:
        payload["trellis_context"] = redact_trellis_context_for_viewer(
            payload.get("trellis_context"))
    payload["redacted"] = True
    env["payload"] = payload
    return env


def _redact_turn_row_for_viewer(row):
    if not isinstance(row, dict):
        return copy.deepcopy(row)
    safe = {key: copy.deepcopy(row.get(key))
            for key in _TURN_SAFE_FIELDS if key in row}
    safe["redacted"] = True
    return safe


def redact_turns_payload_for_viewer(payload: dict) -> dict:
    data = copy.deepcopy(payload) if isinstance(payload, dict) else {}
    for collection in ("turns", "pending_approvals"):
        raw = data.get(collection)
        if isinstance(raw, list):
            data[collection] = [
                _redact_turn_row_for_viewer(item) if isinstance(item, dict)
                else copy.deepcopy(item)
                for item in raw
            ]
    key_lookup = data.get("key_lookup")
    if isinstance(key_lookup, dict):
        data["key_lookup"] = {
            key: _redact_turn_row_for_viewer(value) if isinstance(value, dict)
            else copy.deepcopy(value)
            for key, value in key_lookup.items()
        }
    bridge = data.get("bridge")
    data["bridge"] = _strip_sensitive(bridge, _SNAPSHOT_SENSITIVE_KEYS) \
        if isinstance(bridge, dict) else {}
    data["viewer"] = True
    data["redacted"] = True
    return data
