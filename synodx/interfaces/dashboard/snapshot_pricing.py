"""Extracted submodule ``snapshot_pricing`` from ``dashboard_snapshot_service.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.routing.cost_quota_policy import (
    CostQuotaPolicyError,
    resolve_effective_record_cost,
    resolve_public_prior_entry,
)
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    load_public_prior_for_config,
)


def _extract_effective_pricing_table(effective: dict, policy: dict | None = None) -> dict | None:
    if isinstance(effective, dict):
        for key in ('model_pricing_table', 'model_pricing', 'pricing_table', 'pricing'):
            value = effective.get(key)
            if isinstance(value, dict) and value:
                return value
        cfg_policy = effective.get('cost_quota_policy')
        if isinstance(cfg_policy, dict):
            for key in ('model_pricing_table', 'model_pricing', 'pricing'):
                value = cfg_policy.get(key)
                if isinstance(value, dict) and value:
                    return value
    if isinstance(policy, dict):
        table = policy.get('model_pricing_table')
        if isinstance(table, dict) and table:
            return table
    return None


def _load_public_prior_once(root: Path, effective: dict) -> tuple[dict | None, Exception | None]:
    config = effective if isinstance(effective, dict) else {}
    raw_path = config.get('public_prior_path')
    if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
        return None, None
    try:
        prior = load_public_prior_for_config(root, config)
    except (CostQuotaPolicyError, LayeredConfigError, OSError, ValueError) as err:
        return None, err
    return (prior if isinstance(prior, dict) else None), None


def _collect_cost_estimates(
    records: list,
    pricing_table: dict | None = None,
    public_prior: dict | None = None,
    allow_prior_fallback: bool = True,
) -> list[dict]:
    """One estimate per filtered telemetry record; missing cost stays unknown.

    Every eligible record must be counted in the coverage denominator even
    when it carries no ``cost_estimate`` (e.g. a failed audit invocation), so
    analytics and cost-report agree with the viewer's coverage bucket.
    """
    estimates = []
    for record in records:
        if not isinstance(record, dict):
            continue
        if (
            'cost_estimate' not in record
            and 'token_usage' not in record
            and 'model' not in record
            and ('cost_usd' in record or 'usage_source' in record)
        ):
            resolved = resolve_effective_record_cost(
                {'cost_estimate': record},
                pricing_table=pricing_table,
                prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
        else:
            resolved = resolve_effective_record_cost(
                record,
                pricing_table=pricing_table,
                prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
        estimates.append(resolved)
    return estimates


def _collect_roster_drift_alerts(records: list) -> list[dict]:
    alerts = []
    seen = set()
    for record in reversed(records):
        if not isinstance(record, dict):
            continue
        decision = record.get('scheduling_decision')
        if not isinstance(decision, dict):
            continue
        raw = decision.get('roster_drift_alerts')
        if not isinstance(raw, list):
            continue
        for alert in raw:
            if not isinstance(alert, dict):
                continue
            key = (alert.get('pool'), alert.get('model'), alert.get('code'))
            if key in seen:
                continue
            seen.add(key)
            alerts.append(copy.deepcopy(alert))
    return alerts


_TOKEN_TOTAL_KEYS = (
    'input_tokens', 'cached_input_tokens', 'output_tokens',
    'reasoning_tokens', 'total_tokens',
)


def _telemetry_matches(record, since_ts, slice_id, source_kind,
                       dispatch_slice_map=None) -> bool:
    """Apply the unified read-only filter to one telemetry record."""
    if not isinstance(record, dict):
        return False
    if since_ts is not None:
        try:
            if int(record.get('ts', 0)) < since_ts:
                return False
        except (TypeError, ValueError):
            return False
    if slice_id is not None:
        raw_slice = record.get('slice_id')
        resolved_slice = (
            raw_slice.strip() if isinstance(raw_slice, str) and raw_slice.strip() else None
        )
        if resolved_slice is None and isinstance(dispatch_slice_map, Mapping):
            raw_did = record.get('dispatch_id')
            did = raw_did.strip() if isinstance(raw_did, str) and raw_did.strip() else None
            mapped = dispatch_slice_map.get(did) if did is not None else None
            if isinstance(mapped, str) and mapped.strip():
                resolved_slice = mapped.strip()
        if resolved_slice != slice_id:
            return False
    if source_kind not in (None, 'all'):
        if (record.get('source_kind') or 'cli_dispatch') != source_kind:
            return False
    return True


def _load_filtered_telemetry(root, window_days, since_ts, slice_id, source_kind,
                             *, strict_telemetry: bool = False,
                             project_id: str | None = None,
                             project_id_aliases=None,
                             dispatch_slice_map=None) -> list:
    """Load telemetry then filter locally for cross-branch compatibility."""
    try:
        records, _corrupt_lines = load_dispatch_telemetry(
            root, window_days=None if since_ts is not None else window_days,
            include_watched_exec=(source_kind == "watched_exec"),
            project_id=project_id, project_id_aliases=project_id_aliases)
    except OSError:
        if strict_telemetry:
            raise
        return []
    except ValueError:
        return []
    if since_ts is None and slice_id is None and source_kind in (None, 'all'):
        return records
    return [record for record in records
            if _telemetry_matches(record, since_ts, slice_id, source_kind,
                                  dispatch_slice_map=dispatch_slice_map)]


def _build_token_summary(records: list) -> dict:
    """Aggregate runtime-reported token totals, keeping unknown values as None."""
    totals = {key: None for key in _TOKEN_TOTAL_KEYS}
    covered = 0
    total = len(records)
    for record in records:
        usage = record.get('token_usage') if isinstance(record, dict) else None
        if not isinstance(usage, dict):
            continue
        reported = (record.get('usage_source') == 'runtime_reported'
                    or usage.get('usage_source') == 'runtime_reported')
        if not reported:
            continue
        covered += 1
        for key in _TOKEN_TOTAL_KEYS:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                totals[key] = value if totals[key] is None else totals[key] + value
    return {
        'tokens': totals,
        'known_count': covered,
        'token_covered_count': covered,
        'total_count': total,
        'token_coverage_ratio': None if total == 0 else round(covered / total, 4),
        'usage_source': 'runtime_reported' if covered > 0 else 'unknown',
    }


def _public_prior_not_configured() -> dict:
    return {
        'status': 'not_configured', 'loaded': False, 'prior_version': None,
        'published_at': None, 'source_url': None, 'prior_sha256': None,
        'entry_count': 0, 'error_code': None, 'comparisons': [],
    }


def _public_prior_error(err) -> dict:
    result = _public_prior_not_configured()
    result['status'] = 'load_error'
    result['error_code'] = getattr(err, 'code', None) or 'public_prior_load_error'
    return result


def _build_prior_comparisons(records: list, effective: dict, prior: dict) -> list:
    """Read-only citation-only comparisons; never a local measurement substitute."""
    models = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        pool = str(record.get('pool') or '').strip()
        model = str(record.get('model') or '').strip()
        if pool and model and model != 'unknown':
            models.add((pool, model))
    for field in ('pool_include_models', 'pool_exclude_models', 'pool_preferred_models'):
        mapping = effective.get(field)
        if not isinstance(mapping, dict):
            continue
        for pool, values in mapping.items():
            for model in (values if isinstance(values, list) else [values]):
                if isinstance(model, str) and model.strip():
                    models.add((str(pool), model.strip()))
    comparisons = []
    for pool, model in sorted(models):
        # A legitimate empty-dict entry is a valid (deliberately empty) prior
        # and must not be overwritten by a broader wildcard fallback.
        entry = resolve_public_prior_entry(prior, model, pool=pool)
        if not isinstance(entry, dict):
            continue
        group = [record for record in records if isinstance(record, dict)
                 and str(record.get('pool') or '') == pool
                 and str(record.get('model') or '') == model]
        attempts = len(group)
        successes = sum(1 for record in group if record.get('ok') is True)
        comparisons.append({
            'pool': pool, 'model': model,
            'prior_tier': entry.get('prior_tier'),
            'prior_credit': entry.get('credit_multiplier'),
            'free_tier': entry.get('free_tier'),
            'observed_attempts': attempts,
            'observed_success_rate': None if not attempts else round(successes / attempts, 4),
            'citation_only': True,
        })
    return comparisons


def _build_public_prior(
    root, effective, records: list, *, preloaded_prior=None, load_error=None,
) -> dict:
    """Three-state public prior projection with fail-closed load degradation."""
    config = effective if isinstance(effective, dict) else {}
    raw_path = config.get('public_prior_path')
    if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
        return _public_prior_not_configured()
    if load_error is not None:
        return _public_prior_error(load_error)
    if preloaded_prior is not None:
        prior = preloaded_prior
    else:
        try:
            prior = load_public_prior_for_config(root, config)
        except (CostQuotaPolicyError, LayeredConfigError, OSError, ValueError) as err:
            return _public_prior_error(err)
    if not isinstance(prior, dict):
        return _public_prior_not_configured()
    entries = prior.get('entries')
    return {
        'status': 'loaded', 'loaded': True,
        'prior_version': prior.get('prior_version'),
        'published_at': prior.get('published_at'),
        'source_url': prior.get('source_url'),
        'prior_sha256': prior.get('prior_sha256'),
        'entry_count': len(entries) if isinstance(entries, dict) else 0,
        'error_code': None,
        'comparisons': _build_prior_comparisons(records, config, prior),
    }
