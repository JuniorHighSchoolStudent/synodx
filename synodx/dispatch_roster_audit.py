"""Layer 2: pure dispatch preferred-roster skip attribution and drift audit.

Stdlib only, no filesystem or network IO, and no Layer >= 3 imports.
Facts are preserved even when provenance is unknown, while owner-only drift alerts
never fire on unknown or non-owner declarations.
"""

from __future__ import annotations

from collections.abc import Mapping

from .policy.roster_audit_diagnostics import (
    _add_reason,
    _collect_filtered_reasons,
    _collect_pair_reason_values,
    _collect_pool_reason_values,
    _collect_pool_string_value,
    _entry_inactive,
    _is_reason_bucketed,
    _iter_diagnostic_entries,
    _merge_metadata,
    _pool_value_active,
)
from .policy.roster_audit_gates import (
    _GATE_ALLOWED,
    _GATE_BLOCKED,
    _PAIR_REASON_KEYS,
    _POOL_REASON_KEYS,
    _add_tainted_pair,
    _collect_diagnostics,
    _collect_family_map,
    _collect_pool_gate_states,
    _collect_pool_gates,
    _gate_row_state,
    _index_metadata,
    _parse_tainted_families,
    _parse_tainted_mapping,
    _strip_reason_key_suffix,
    _tainted_raw_is_false,
)
from .policy.roster_audit_preferred import (
    _META_KEYS,
    _collect_preferred_entries,
    _config_provenance_is_owner,
    _entry_declared_by,
    _entry_declared_by_from_row,
    _entry_from_model_item,
    _entry_from_pair_string,
    _is_owner_marker,
    _ordered_reasons,
    _parse_preferred_container,
    _parse_preferred_pool_value,
    _reasons_for_preferred,
    _selected_pairs,
)
from .policy.roster_audit_primitives import (
    DispatchRosterAuditError,
    SKIP_REASONS,
    _COST_KEYS,
    _COST_TIER_KEYS,
    _FAMILY_KEYS,
    _LOW_FLAG_KEYS,
    _MODEL_KEYS,
    _POOL_KEYS,
    _REASON_ALIASES,
    _REASON_ORDER,
    _decode_pair_key,
    _first_sequence_field,
    _first_text,
    _is_finite_number,
    _normalize_skip_reason,
    _row_family,
    _row_pair,
    _row_reasons,
    _text,
    _walk_mappings,
)
from .policy.roster_audit_utilization import (
    _NON_DISPATCHED_STATUSES,
    _collect_dispatches,
    _extract_credit,
    _first_cost_in_row,
    _identity_matches,
    _is_low_cost,
    _is_non_exec_telemetry,
    _lookup_cost_table,
    _record_is_dispatched,
    _record_ts,
    _utilization_summary,
    _window_hits,
)


DISPATCH_ROSTER_AUDIT_SCHEMA = "dispatch-roster-audit/1"


DEFAULT_ROSTER_DRIFT_POLICY = {
    "enabled": True,
    "zero_hit_window": 3,
    "max_low_cost_credit": 0.1,
}

_DRIFT_POLICY_KEYS = frozenset(DEFAULT_ROSTER_DRIFT_POLICY)


def normalize_roster_drift_policy(raw=None) -> dict:
    """Validate drift thresholds, failing closed on malformed input."""
    if raw is None:
        return dict(DEFAULT_ROSTER_DRIFT_POLICY)
    if not isinstance(raw, Mapping):
        raise DispatchRosterAuditError("roster_drift_policy_invalid")
    if set(raw) - _DRIFT_POLICY_KEYS:
        raise DispatchRosterAuditError("roster_drift_policy_unknown_field")
    enabled = raw.get("enabled", DEFAULT_ROSTER_DRIFT_POLICY["enabled"])
    if type(enabled) is not bool:
        raise DispatchRosterAuditError("roster_drift_policy_invalid")
    window = raw.get("zero_hit_window",
                     DEFAULT_ROSTER_DRIFT_POLICY["zero_hit_window"])
    if type(window) is not int or window <= 0:
        raise DispatchRosterAuditError("roster_drift_policy_invalid")
    max_low = raw.get("max_low_cost_credit",
                      DEFAULT_ROSTER_DRIFT_POLICY["max_low_cost_credit"])
    if not _is_finite_number(max_low) or max_low < 0:
        raise DispatchRosterAuditError("roster_drift_policy_invalid")
    return {
        "enabled": enabled,
        "zero_hit_window": window,
        "max_low_cost_credit": float(max_low),
    }


def audit_preferred_roster_skips(selection_diagnostics: dict,
                                 effective_config: dict, *,
                                 selected_profiles: list[dict],
                                 anchor_intent: dict | None = None,
                                 recent_telemetry: list[dict] = (),
                                 project_id: str | None = None,
                                 anchor_id: str | None = None,
                                 drift_policy: dict | None = None) -> dict:
    """Attribute preferred roster skips and report owner-only drift alerts."""
    drift = normalize_roster_drift_policy(drift_policy)
    diagnostics = selection_diagnostics if isinstance(selection_diagnostics, Mapping) else {}
    config = effective_config if isinstance(effective_config, Mapping) else {}
    state = _collect_diagnostics(diagnostics, config, selected_profiles)
    profile_map = state["profile_map"]
    selected = _selected_pairs(selected_profiles, profile_map)
    preferred = _collect_preferred_entries(config, anchor_intent, profile_map)
    skipped = []
    for entry in preferred:
        pool = entry["pool"]
        model = entry["model"]
        if (pool, model) in selected:
            continue
        skipped.append({
            "pool": pool,
            "model": model,
            "declared_by": entry["declared_by"],
            "reasons": _reasons_for_preferred(pool, model, entry, state),
        })
    dispatch_stats = _collect_dispatches(recent_telemetry, project_id, anchor_id)
    window, hits = _window_hits(
        dispatch_stats["ordered"], drift["zero_hit_window"])
    alerts = []
    if drift["enabled"] is True and len(window) > 0:
        for entry in preferred:
            if entry["declared_by"] != "owner":
                continue
            pool = entry["pool"]
            model = entry["model"]
            if not _is_low_cost(entry, pool, model, state, config,
                                diagnostics, drift):
                continue
            if hits.get((pool, model), 0) != 0:
                continue
            alerts.append({
                "code": "preferred_roster_underutilized",
                "pool": pool,
                "model": model,
                "declared_by": "owner",
                "window_dispatches": len(window),
                "reasons": _reasons_for_preferred(pool, model, entry, state),
                "recommended_action": "inspect_skip_reasons_and_confirm_owner_preferences",
            })
    return {
        "schema": DISPATCH_ROSTER_AUDIT_SCHEMA,
        "skipped_preferred_models": skipped,
        "roster_drift_alerts": alerts,
        "utilization_window": _utilization_summary(
            drift, project_id, anchor_id, dispatch_stats, window, hits),
    }
