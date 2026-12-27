"""Extracted submodule ``snapshot_observability`` from ``dashboard_snapshot_service.py``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from synodx.policy.routing.cost_quota_policy import (
    summarize_cost_breakdown,
    summarize_cost_estimates,
)
from synodx.storage.analytics.dispatch_analytics import resolve_local_pricing_context
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.storage.ledgers.store_cost_quota_ledger import (
    load_cost_quota_policy_file,
    read_quota_ledger_summary,
)
from synodx.telemetry.trace.trace_lane_registry import build_verified_dispatch_slice_map

from synodx.interfaces.dashboard.snapshot_pricing import (
    _build_public_prior,
    _build_token_summary,
    _collect_cost_estimates,
    _collect_roster_drift_alerts,
    _load_filtered_telemetry,
    _load_public_prior_once,
)


def _effective_for_observability(root, effective_config, global_config_path,
                                 project_config_path) -> dict:
    if isinstance(effective_config, dict):
        return effective_config
    try:
        view = load_effective_config(
            root, global_config_path=global_config_path,
            project_config_path=project_config_path)
    except (LayeredConfigError, OSError, ValueError):
        return {}
    effective = view.get('effective') if isinstance(view, dict) else None
    return effective if isinstance(effective, dict) else {}


_COST_SUMMARY_BREAKDOWN_KEYS = (
    'priced_count', 'free_tier_count', 'total_tokens_unsplit_count',
    'unknown_count', 'known_credit_units', 'credit_known_count',
    'zero_credit_count',
)


def _build_observability_with_pricing(
    project_root: Path,
    *,
    window_days: int = 30,
    since_ts: int | None = None,
    slice_id: str | None = None,
    source_kind: str = 'all',
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    effective_config: dict | None = None,
    strict_telemetry: bool = False,
    project_id: str | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
) -> tuple[dict, dict, dict | None, bool]:
    root = Path(project_root)
    global_dir = Path(global_config_path).parent if global_config_path is not None else None
    try:
        policy_file = load_cost_quota_policy_file(root, global_dir=global_dir)
    except (OSError, ValueError):
        policy_file = {'loaded': False, 'source': 'corrupt', 'policy': None,
                       'policy_digest': None}
    policy = policy_file.get('policy') if isinstance(policy_file, dict) else None
    try:
        quotas = read_quota_ledger_summary(root, policy=policy)
    except (OSError, ValueError):
        quotas = {'schema': 'cost-quota-ledger/1', 'ledger_present': False,
                  'ledger_corrupt': True, 'pools': {}, 'quota_low_pools': [],
                  'quota_exhausted_pools': []}
    slice_map = dispatch_slice_map
    if slice_id is not None and slice_map is None and project_id:
        pid = str(project_id).strip()
        if pid:
            slice_map = build_verified_dispatch_slice_map(root, pid)
    records = _load_filtered_telemetry(
        root, window_days, since_ts, slice_id, source_kind,
        strict_telemetry=strict_telemetry, project_id=project_id,
        dispatch_slice_map=slice_map)
    effective = _effective_for_observability(
        root, effective_config, global_config_path, project_config_path)
    pricing_ctx = resolve_local_pricing_context(
        root,
        effective=effective,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
        policy_file=policy_file,
    )
    pricing_table = pricing_ctx['pricing_table']
    allow_prior_fallback = pricing_ctx['allow_prior_fallback']
    loaded_prior, prior_err = _load_public_prior_once(root, effective)
    estimates = _collect_cost_estimates(
        records, pricing_table=pricing_table, public_prior=loaded_prior,
        allow_prior_fallback=allow_prior_fallback)
    try:
        cost_summary = summarize_cost_estimates(estimates)
    except (TypeError, ValueError):
        cost_summary = {'cost_source': 'unknown', 'usage_source': 'unknown',
                        'known_cost_usd': None, 'known_count': 0, 'total_count': 0,
                        'cost_coverage_ratio': None}
    dict_records = [rec for rec in records if isinstance(rec, dict)]
    breakdown_rows = [
        {**rec, 'cost_estimate': est}
        for rec, est in zip(dict_records, estimates)
    ]
    try:
        cost_breakdown = summarize_cost_breakdown(breakdown_rows)
    except (TypeError, ValueError):
        cost_breakdown = summarize_cost_breakdown([])
    cost_summary = dict(cost_summary)
    for key in _COST_SUMMARY_BREAKDOWN_KEYS:
        cost_summary[key] = cost_breakdown.get(key)
    observability = {
        'cost_summary': cost_summary,
        'cost_breakdown': cost_breakdown,
        'pool_quotas': quotas,
        'roster_drift_alerts': _collect_roster_drift_alerts(records),
        'cost_quota_policy_source': (
            policy_file.get('source') if isinstance(policy_file, dict) else 'corrupt'),
        'cost_quota_policy_digest': (
            policy_file.get('policy_digest') if isinstance(policy_file, dict) else None),
        'token_summary': _build_token_summary(records),
        'public_prior': _build_public_prior(
            root, effective, records,
            preloaded_prior=loaded_prior, load_error=prior_err),
    }
    return observability, pricing_table, loaded_prior, allow_prior_fallback


def build_cost_quota_observability(
    project_root: Path,
    *,
    window_days: int = 30,
    since_ts: int | None = None,
    slice_id: str | None = None,
    source_kind: str = 'all',
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    effective_config: dict | None = None,
    strict_telemetry: bool = False,
    project_id: str | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
) -> dict:
    observability, _pricing_table, _prior, _allow = _build_observability_with_pricing(
        project_root,
        window_days=window_days,
        since_ts=since_ts,
        slice_id=slice_id,
        source_kind=source_kind,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
        effective_config=effective_config,
        strict_telemetry=strict_telemetry,
        project_id=project_id,
        dispatch_slice_map=dispatch_slice_map,
    )
    return observability
