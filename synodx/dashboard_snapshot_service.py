"""Dashboard snapshot and configuration facade."""
from __future__ import annotations
import copy
import hashlib
import hmac
import importlib
import inspect
import json
from collections.abc import Mapping
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from .bootstrap_optimization_engine import build_hub_bootstrap_job_descriptor
from .collaboration_doc_governance import DocGovernanceError
from .cost_quota_policy import (
    CostQuotaPolicyError,
    resolve_effective_record_cost,
    resolve_public_prior_entry,
    summarize_cost_breakdown,
    summarize_cost_estimates,
)
from .dashboard_simple_mode import build_simple_mode_projection
from .dashboard_viewer_redaction import (
    redact_snapshot_for_viewer,
    redact_sse_envelope_for_viewer,
)
from .device_pairing_policy import (
    default_device_ledger_path,
    is_loopback_host,
    list_paired_devices,
    verify_device_access,
)
from .dispatch_analytics import (
    load_dispatch_telemetry,
    resolve_dispatch_telemetry_path,
    resolve_local_pricing_context,
    summarize_dispatch_analytics,
)
from .doc_truth_auditor import (
    has_repository_roadmap_files,
    load_repository_roadmap_items,
)
from .event_stream_cursor import format_sse_frame
from .layered_config_manager import (
    LayeredConfigError, load_effective_config, load_public_prior_for_config,
)
from .owner_intent_gateway import get_mobile_sync_summary
from .paths import resolve_project_runtime_dir
from .pool_gate_policy import evaluate_pool_gate
from .post_merge_projection_hook import (
    default_derived_projection_paths, verify_derived_status_projection,
)
from .project_capability_matrix import fallback_runtime_paths, load_exhausted_models, sync_project_capability_matrix
from .store_project_capability_matrix import ProjectCapabilityMatrixError, load_project_active_cooldowns, load_project_capability_matrix, load_project_known_quota, resolve_project_matrix_path
from .scheduler_executor_inspector import summarize_scheduler_safety
from .store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    get_bootstrap_summary,
)
from .store_cost_quota_ledger import (
    load_cost_quota_policy_file,
    read_quota_ledger_summary,
)
from .trace_lane_registry import build_verified_dispatch_slice_map
from .trellis_dispatch_context import build_trellis_dispatch_context
from .trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)
from .project_swimlane_topology import build_project_swimlane_topology
from .watchdog_runtime_telemetry import read_dev_execution_telemetry

DASHBOARD_SNAPSHOT_SCHEMA = "synodx-dashboard-snapshot/1"
_PROXY_HEADERS = (
    'X-Forwarded-For', 'X-Real-IP', 'X-Forwarded-Proto', 'X-Forwarded-Host',
    'Forwarded', 'CF-Connecting-IP',
)
def _manager():
    return importlib.import_module('.layered_config_manager', __package__)
def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))
def _candidates(path):
    if path is None or not Path(path).is_file():
        return None
    data = _read_json(path)
    if isinstance(data, dict):
        data = data.get('candidates', [])
    if not isinstance(data, list):
        raise ValueError('candidates_invalid')
    return data

def _projection_keys(data):
    return {key: data.get(key, {}) if key == 'multi_agent_collaboration' else data.get(key, [])
            for key in ('architecture_layers', 'roadmap_projection', 'open_blockers',
                        'multi_agent_collaboration')}


def _refresh_live_roadmap(root, result):
    if not has_repository_roadmap_files(root):
        return
    try:
        items = load_repository_roadmap_items(root)
    except (OSError, DocGovernanceError) as err:
        result['roadmap_projection'] = []
        result['roadmap_error'] = getattr(err, 'code', None) or str(err)
        return
    result['roadmap_projection'] = [dict(item, status='unknown') for item in items]
    result.pop('roadmap_error', None)


def _legacy_projection(root):
    paths_list = list((root / 'coordination' / 'requests').glob(
        '*/product-collab-design-arch-roadmap-projection-*.json'))
    path = max(paths_list, key=lambda item: (item.stat().st_mtime_ns, str(item))) if paths_list else None
    if path is not None and path.is_file():
        data = _read_json(path)
        if not isinstance(data, dict):
            raise ValueError('projection_invalid')
        result = _projection_keys(data)
        _refresh_live_roadmap(root, result)
        return result
    return _fallback_projection(root)


def _derived_projection(root):
    try:
        derived_path = default_derived_projection_paths(root)[0]
        if not derived_path.is_file():
            return None
    except (OSError, ValueError):
        return None
    try:
        data = _read_json(derived_path)
        check = verify_derived_status_projection(root, data)
    except (OSError, ValueError, TypeError):
        data, check = None, {'valid': False, 'freshness': 'invalid', 'reason': 'unreadable'}
    if check.get('valid') and check.get('freshness') in ('fresh', 'unknown'):
        result = _projection_keys(data)
        result['projection_source'] = 'auto_ssot_derived'
        result['projection_freshness'] = check['freshness']
        result['open_blockers_status'] = data.get('open_blockers_status', 'unknown')
        if 'roadmap_error' in data:
            result['roadmap_error'] = data['roadmap_error']
        _refresh_live_roadmap(root, result)
        return result
    result = _legacy_projection(root)
    result['projection_freshness'] = ('stale' if check.get('freshness') == 'stale'
                                      else 'invalid_fallback')
    result['projection_stale_reason'] = check.get('reason')
    return result


def _projection(root, explicit):
    if explicit is not None:
        path = Path(explicit)
        if path.is_file():
            data = _read_json(path)
            if not isinstance(data, dict):
                raise ValueError('projection_invalid')
            return _projection_keys(data)
        return _fallback_projection(root)
    derived = _derived_projection(root)
    if derived is not None:
        return derived
    return _legacy_projection(root)
def _fallback_projection(root):
    result = {'architecture_layers': [], 'roadmap_projection': [],
              'open_blockers': [], 'multi_agent_collaboration': {}}
    if has_repository_roadmap_files(root):
        _refresh_live_roadmap(root, result)
        return result
    for path in (root / 'coordination' / 'project-snapshot.json',
                 resolve_project_runtime_dir(root) / 'project-snapshot.json'):
        if path.is_file():
            result['project_snapshot'] = _read_json(path)
            break
    return result

def _hist_models(doc, known_quota, pool):
    hist = {m for (p, m) in known_quota if p == pool}
    hist |= {str(r['model_id']).strip() for r in (doc.get('historical_quotas') or {}).values() if isinstance(r, dict) and str(r.get('pool') or '').strip() == pool and isinstance(r.get('model_id'), str) and r['model_id'].strip()}
    pool_row = (doc.get('pools') or {}).get(pool) or {}
    hist |= {m.strip() for m in (pool_row.get('known_models') or ()) if isinstance(m, str) and m.strip()}
    hist |= {m.strip() for m in (((doc or {}).get('historical_models') or {}).get(pool) or ()) if isinstance(m, str) and m.strip()}
    return hist
def _pools(root, effective, *, document=None, corrupt=False):
    gates = effective.get('pool_gates', {})
    weights, limits = effective.get('pool_usage_weights', {}), effective.get('pool_concurrency_limits', {})
    if document is None:
        try:
            document = load_project_capability_matrix(root) or {}
        except ProjectCapabilityMatrixError:
            document, corrupt = {}, True
    doc = document or {}
    try:
        known_quota = load_project_known_quota(root, document=doc)
    except ProjectCapabilityMatrixError:
        doc, known_quota, corrupt = {}, {}, True
    pool_names = sorted(set(gates) | set(weights) | set(limits) | {p for (p, _) in known_quota} | set((doc.get('pools') or {}).keys()))
    if corrupt and not pool_names:
        return [{'backend_pool_id': 'capability-matrix', 'allowed': False, 'gate_status': 'matrix_corrupt', 'reason': 'project_capability_matrix_corrupt', 'configured_enabled': None, 'usage_weight': 1.0, 'concurrency_limit': 0, 'quota_exhausted': False, 'partial_quota_exhausted': False, 'exhausted_models': []}]
    result = []
    for pool in pool_names:
        gate = evaluate_pool_gate(pool, effective)
        row = {'backend_pool_id': pool, 'allowed': gate['allowed'],
               'gate_status': gate['gate_status'], 'reason': gate['reason'],
               'configured_enabled': gate['configured_enabled'],
               'usage_weight': weights.get(pool, 1.0), 'concurrency_limit': limits.get(pool, 4)}
        if corrupt:
            result.append({**row, 'allowed': False, 'gate_status': 'matrix_corrupt', 'reason': 'project_capability_matrix_corrupt',
                           'configured_enabled': None, 'quota_exhausted': False, 'partial_quota_exhausted': False, 'exhausted_models': []})
            continue
        cur_models = {str(r['model_id']).strip() for r in (doc.get('models') or {}).values() if isinstance(r, dict) and str(r.get('pool') or '').strip() == pool and isinstance(r.get('model_id'), str) and r['model_id'].strip()}
        scope_models = cur_models or _hist_models(doc, known_quota, pool)
        hist_ex = sorted(m for (p, m), info in known_quota.items() if p == pool and isinstance(info, dict) and info.get('quota_exhausted') is True)
        ex_models = [m for m in hist_ex if m in scope_models]
        whole_ex = bool(scope_models) and scope_models <= set(ex_models)
        result.append({**row, 'quota_exhausted': whole_ex, 'partial_quota_exhausted': bool(ex_models) and not whole_ex, 'exhausted_models': ex_models})
    return result

def _mobile_sync(root, snapshot):
    devices = list_paired_devices(default_device_ledger_path(root))
    active = snapshot['dev_execution_telemetry'].get('active_count', 0)
    summary = get_mobile_sync_summary(root, active_task_count=active)
    alive = sum(1 for item in devices if not item.get('revoked'))
    return {'paired_devices_total': len(devices), 'active_paired_devices': alive, **summary}
def _scheduler_safety(root: Path, effective_config: dict | None = None, *,
                      global_config_path: Path | None = None,
                      primary_root: Path | None = None) -> dict:
    """委托 Layer 5 全量安全摘要：待批、隔离与按同会话同任务解决后的阻断。"""
    use_fallbacks = global_config_path is not None or primary_root is not None or (root / '.git').exists()
    fallbacks = (fallback_runtime_paths(
        'turn-executors.json', global_config_path=global_config_path,
        primary_root=primary_root, target_root=root) if use_fallbacks else ())
    return summarize_scheduler_safety(root, effective_config, fallback_executor_paths=fallbacks)
def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()

def _active_cooldowns(root: Path, *, document=None) -> list[dict]:
    try:
        doc = load_project_capability_matrix(root) if document is None else document
        active = load_project_active_cooldowns(root, document=doc or {})
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return []
    return sorted(active.values(), key=lambda row: (str(row.get('pool') or ''), str(row.get('model_id') or '')))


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


def build_gc_health_projection(lifecycle_summary: dict | None) -> dict:
    """Map a lifecycle summary onto honest GC health counts (None stays None)."""
    summary = lifecycle_summary if isinstance(lifecycle_summary, dict) else {}
    resumable_items = list(summary.get('resumable_items') or [])
    health = summary.get('runtime_health') or {}
    health = health if isinstance(health, dict) else {}
    return {
        'metrics_status': health.get('metrics_status') or 'unknown',
        'resumable_count': health.get('resumable_count'),
        'gc_candidate_count': health.get('reclaimable_count'),
        'reclaimable_bytes': health.get('reclaimable_bytes'),
        'bloat_warning': health.get('bloat_warning'),
        'fast_mode': bool(health.get('fast_mode', True)),
        'deep_scan_skipped': bool(health.get('deep_scan_skipped', False)),
        'resumable_items': resumable_items,
    }


def _request_host(raw: str) -> str:
    if raw.startswith('['):
        end = raw.find(']')
        return raw[:end + 1] if end > 0 else raw
    return raw.split(':', 1)[0] if raw.count(':') == 1 else raw


def _is_direct_loopback(handler) -> bool:
    peer = is_loopback_host(handler.client_address[0])
    raw = (handler.headers.get('Host') or '').strip()
    host_ok = not raw or is_loopback_host(_request_host(raw))
    proxied = any(handler.headers.get(name) for name in _PROXY_HEADERS)
    return bool(peer and host_ok and not proxied)


def _cookie_value(handler, name: str) -> str | None:
    jar = SimpleCookie()
    try:
        jar.load(handler.headers.get('Cookie') or '')
    except CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None and morsel.value else None


def _tunnel_active(handler) -> bool:
    state = handler.server.coop_state
    manager = state.get('tunnel_manager')
    return bool(manager is not None and manager.status().get('active'))


def _resolve_handler_role(handler) -> str:
    try:
        state = handler.server.coop_state
        direct = _is_direct_loopback(handler)
        if direct and not state.get('enable_device_pairing') and not _tunnel_active(handler):
            return 'owner'
        if direct:
            supplied = (handler.headers.get('X-Synodx-Session-Token', '')
                        or _cookie_value(handler, 'synodx_loopback_session') or '')
            expected = str(state.get('token') or '')
            if supplied and expected and hmac.compare_digest(
                    supplied.encode('utf-8'), expected.encode('utf-8')):
                return 'owner'
        header = handler.headers.get('Authorization', '')
        token = (header[7:].strip() if header.lower().startswith('bearer ')
                 and header[7:].strip() else _cookie_value(handler, 'synodx_device_token'))
        if not token:
            return 'viewer'
        raw_ledger = state.get('device_ledger_path')
        ledger = (Path(raw_ledger) if raw_ledger is not None
                  else default_device_ledger_path(state['root']))
        record = verify_device_access(ledger, token, required_role='viewer')
        role = record.get('role') if isinstance(record, dict) else None
        return str(role).strip().lower() if role else 'viewer'
    except Exception:
        return 'viewer'


def _bootstrap_eval_snapshot(root: Path) -> dict:
    """Read-only zero-create projection of bootstrap eval state."""
    try:
        summary = get_bootstrap_summary(root)
        hub_job = build_hub_bootstrap_job_descriptor(root)
    except BootstrapLedgerCorruptError:
        return {
            'schema': 'bootstrap-eval-status/1',
            'status': 'ledger_corrupt',
            'ledger_corrupt': True,
            'error_code': 'bootstrap_ledger_corrupt',
        }
    except (OSError, ValueError) as error:
        return {
            'schema': 'bootstrap-eval-status/1',
            'status': 'error',
            'ledger_corrupt': False,
            'error_code': getattr(error, 'code', None) or 'bootstrap_eval_unavailable',
        }
    return {
        'schema': 'bootstrap-eval-status/1',
        'status': 'ok',
        'ledger_corrupt': False,
        'summary': summary,
        'hub_job': hub_job,
    }


def _trellis_context_snapshot(root: Path, effective: dict) -> dict:
    """Read-only zero-create Trellis dispatch context with safe fallback."""
    try:
        context = build_trellis_dispatch_context(
            root, effective, role_kind='all')
    except (OSError, ValueError):
        context = None
    if not isinstance(context, dict):
        context = {
            'schema': 'trellis-dispatch-context/1',
            'plugin_state': 'unknown',
            'active': False,
            'material_paths': [],
            'refs': [],
            'spec_count': 0,
            'task_info': None,
            'citation_only': True,
            'diagnostics': [],
        }
    context = dict(context)
    context.setdefault('plugin_id', TRELLIS_PLUGIN_ID)
    try:
        state = resolve_trellis_plugin_state(effective)
        index = index_trellis_workspace(root, enabled=(state == 'enabled'))
        task_count = len(index.get('tasks') or [])
    except (OSError, ValueError):
        task_count = 0
    context['task_count'] = task_count
    return context


def _slice_task_summary_snapshot(
    root: Path,
    project_id: str,
    effective: dict,
    *,
    pricing_table=None,
    public_prior=None,
    allow_prior_fallback: bool | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict | None:
    pid = str(project_id).strip() if isinstance(project_id, str) else ''
    dispatch_slice_map = build_verified_dispatch_slice_map(root, pid) if pid else None
    if pricing_table is None:
        pricing_ctx = resolve_local_pricing_context(
            root,
            effective=effective,
            global_config_path=global_config_path,
            project_config_path=project_config_path,
        )
        resolved_pricing = pricing_ctx['pricing_table']
        resolved_allow = (
            pricing_ctx['allow_prior_fallback']
            if allow_prior_fallback is None else bool(allow_prior_fallback)
        )
    else:
        resolved_pricing = pricing_table
        resolved_allow = True if allow_prior_fallback is None else bool(allow_prior_fallback)
    if public_prior is None and pricing_table is None:
        loaded_prior, _err = _load_public_prior_once(root, effective)
    else:
        loaded_prior = public_prior
    try:
        analytics = summarize_dispatch_analytics(
            root,
            project_id=pid or None,
            pricing_table=resolved_pricing,
            public_prior=loaded_prior,
            allow_prior_fallback=resolved_allow,
            dispatch_slice_map=dispatch_slice_map,
            global_config_path=global_config_path,
            project_config_path=project_config_path,
        )
    except (OSError, ValueError, TypeError):
        return None
    summary = analytics.get('slice_task_summary') if isinstance(analytics, dict) else None
    return summary if isinstance(summary, dict) else None


def build_dashboard_snapshot(project_root: Path, *, global_config_path: Path | None = None,
                             project_config_path: Path | None = None,
                             candidates_path: Path | None = None,
                             status_projection_path: Path | None = None,
                             run_doc_audit: bool = False,
                             primary_root: Path | None = None) -> dict:
    root = Path(project_root)
    view = _manager().load_effective_config(
        root, global_config_path=global_config_path, project_config_path=project_config_path)
    try:
        matrix_doc = load_project_capability_matrix(root) or {}
        matrix_corrupt = False
    except ProjectCapabilityMatrixError:
        matrix_doc, matrix_corrupt = {}, True
    snapshot = {'schema': DASHBOARD_SNAPSHOT_SCHEMA, 'config_view': view,
                'project_id': view['effective'].get('project_id') or root.name,
                'pools': _pools(root, view['effective'], document=matrix_doc, corrupt=matrix_corrupt),
                'candidates': _candidates(candidates_path)}
    snapshot.update(_projection(root, status_projection_path))
    if run_doc_audit and (root / 'docs' / 'roadmap.md').is_file():
        from .verification import run_repository_doc_audit
        snapshot['doc_audit'] = run_repository_doc_audit(root)
    else:
        snapshot['doc_audit'] = {'available': (root / '.synodx' / 'doc-governance-policy.json').is_file() or (root / 'coordination' / 'doc-governance-policy.json').is_file()}
    snapshot['swimlane_topology'] = build_project_swimlane_topology(root, snapshot)
    snapshot['monitor_service'] = {
        'role': 'independent_monitoring_service', 'decoupled_from_dev_tasks': True}
    snapshot['dev_execution_telemetry'] = read_dev_execution_telemetry(project_root=root)
    snapshot['mobile_sync'] = _mobile_sync(root, snapshot)
    snapshot['scheduler_safety'] = _scheduler_safety(
        root, view['effective'], global_config_path=global_config_path, primary_root=primary_root)
    lifecycle_summary = importlib.import_module(
        '.runtime_lifecycle_scanner', __package__).summarize_runtime_lifecycle(
        root, policy=view['effective'].get('runtime_gc_policy'), fast_mode=True)
    snapshot['runtime_lifecycle'] = {
        key: value for key, value in lifecycle_summary.items() if key != 'scanned_at'}
    snapshot['active_cooldowns'] = _active_cooldowns(root, document=matrix_doc)
    observability, pricing_table, loaded_prior, allow_prior_fallback = (
        _build_observability_with_pricing(
            root, global_config_path=global_config_path,
            project_config_path=project_config_path,
            effective_config=view['effective'])
    )
    snapshot['cost_summary'] = observability['cost_summary']
    snapshot['cost_breakdown'] = observability['cost_breakdown']
    snapshot['pool_quotas'] = observability['pool_quotas']
    snapshot['roster_drift_alerts'] = observability['roster_drift_alerts']
    snapshot['token_summary'] = observability['token_summary']
    snapshot['public_prior'] = observability['public_prior']
    snapshot['slice_task_summary'] = _slice_task_summary_snapshot(
        root, snapshot['project_id'], view['effective'],
        pricing_table=pricing_table,
        public_prior=loaded_prior,
        allow_prior_fallback=allow_prior_fallback,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
    )
    snapshot['gc_health'] = build_gc_health_projection(lifecycle_summary)
    snapshot['bootstrap_eval'] = _bootstrap_eval_snapshot(root)
    snapshot['trellis_context'] = _trellis_context_snapshot(
        root, view['effective'])
    snapshot['simple_mode_view'] = build_simple_mode_projection(snapshot)
    snapshot['snapshot_revision_digest'] = _digest(snapshot)
    return snapshot

def _preview_hold(err):
    return {'ok': False, 'allocation': None, 'hold_reason': getattr(err, 'code', None) or 'project_capability_matrix_corrupt', 'quota_status': 'unverifiable'}

def _attach_alignment_preview(result, root: Path, effective, audit_roles, models=None):
    result['config_alignment_preview'] = _manager().build_config_alignment_preview(
        root, effective, audit_roles=audit_roles, models=models)
    return result


def preview_dashboard_config(project_root, patch, *, target_scope='project',
                             global_config_path=None, project_config_path=None,
                             candidates_path=None):
    from .dashboard_preview_candidates import build_preview_candidates, preview_audit_roles
    root = Path(project_root)
    kw = {'target_scope': target_scope, 'global_config_path': global_config_path, 'project_config_path': project_config_path}
    base = _manager().preview_config_patch(root, patch, **kw)
    next_effective = base['next_effective']
    audit_roles = preview_audit_roles(next_effective)
    if candidates_path is not None:
        cands = _candidates(candidates_path)
    else:
        try:
            cands = build_preview_candidates(
                root, next_effective, global_config_path=global_config_path)
        except ProjectCapabilityMatrixError as err:
            base['allocation_preview'] = _preview_hold(err)
            return _attach_alignment_preview(base, root, next_effective, audit_roles)
    try:
        exhausted = load_exhausted_models(root)
    except ProjectCapabilityMatrixError as err:
        base['allocation_preview'] = _preview_hold(err)
        return _attach_alignment_preview(base, root, next_effective, audit_roles)
    if candidates_path is not None and cands is None:
        return _attach_alignment_preview(base, root, next_effective, audit_roles)
    if cands is None:
        return _attach_alignment_preview(base, root, next_effective, audit_roles)
    if candidates_path is not None:
        for row in cands:
            if ((row.get('backend_pool_id'), row.get('model_id')) in exhausted
                    and row.get('quota_exhausted') is not True):
                row['quota_exhausted'] = True
        catalog = list(cands)
    else:
        catalog = getattr(cands, 'catalog_candidates', None)
    models = catalog if catalog else list(cands)
    res = _manager().attach_preview_allocation(
        base, cands, audit_roles=audit_roles, catalog_candidates=catalog)
    res = _attach_alignment_preview(res, root, next_effective, audit_roles, models)
    if (not (res.get('allocation_preview') or {}).get('ok')
            and (fb := getattr(cands, 'fallback_candidates', None))):
        alt = _manager().attach_preview_allocation(
            dict(base), fb, audit_roles=audit_roles, catalog_candidates=catalog)
        if (alt.get('allocation_preview') or {}).get('ok'):
            return _attach_alignment_preview(alt, root, next_effective, audit_roles, models)
    return res
def _sync_matrix_on_apply(project_root, applied, global_config_path, project_config_path,
                          primary_root=None) -> dict:
    root = Path(project_root)
    has_ctx = (primary_root is not None or (root / '.git').exists() or resolve_project_matrix_path(root).is_file()
               or (global_config_path is None and project_config_path is None))
    if not has_ctx:
        return {'status': 'skipped'}
    use_fallbacks = global_config_path is not None or primary_root is not None or (root / '.git').exists()
    eff = applied.get('effective_config') if isinstance(applied.get('effective_config'), dict) else {}
    kw = {'verify_live_config': True} if 'verify_live_config' in inspect.signature(sync_project_capability_matrix).parameters else {}
    try:
        doc = sync_project_capability_matrix(
            root, effective_config=applied.get('effective_config'), global_config_path=global_config_path,
            project_config_path=project_config_path, primary_root=primary_root, force_probe=False,
            allow_live_probe=False, use_global_fallbacks=use_fallbacks, **kw)
        return {'status': 'synced', 'updated_at': doc.get('updated_at'), 'config_digest': doc.get('config_digest'), 'project_sha256': eff.get('project_sha256'), 'global_sha256': eff.get('global_sha256')}
    except (ProjectCapabilityMatrixError, OSError, ValueError) as exc:
        status = 'stale_config_superseded' if getattr(exc, 'code', '') == 'stale_config_digest' else 'failed'
        return {'status': status, 'error': str(getattr(exc, 'code', exc))}
def apply_dashboard_config(project_root, patch, *, target_scope='project', expected_sha256=None,
                           expected_effective_digest=None,
                           global_config_path=None, project_config_path=None, primary_root=None):
    applied = _manager().apply_config_patch(
        project_root, patch, target_scope=target_scope, expected_sha256=expected_sha256,
        expected_effective_digest=expected_effective_digest,
        global_config_path=global_config_path, project_config_path=project_config_path)
    applied['matrix_sync'] = _sync_matrix_on_apply(
        project_root, applied, global_config_path, project_config_path, primary_root=primary_root)
    return applied
def write_cached_snapshot(handler, query, selector):
    snap = handler._snapshot(query.get('doc_audit') == ['1'], selector)
    if _resolve_handler_role(handler) == 'viewer':
        snap = redact_snapshot_for_viewer(snap)
        snap.pop('snapshot_revision_digest', None)
        snap['snapshot_revision_digest'] = _digest(snap)
    etag = '"' + snap['snapshot_revision_digest'] + '"'
    if handler.headers.get('If-None-Match') == etag:
        handler.send_response(304)
        handler.send_header('ETag', etag)
        handler.send_header('Content-Length', '0')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        return
    handler._send(200, snap, extra=(('ETag', etag),))
def _cursor_requested(handler, query, once):
    if handler.headers.get('Last-Event-ID') is not None:
        return True
    return 'since_cursor' in query or query.get('cursor') == ['1'] or not once
def _resume_id(handler, query):
    header = handler.headers.get('Last-Event-ID')
    since = query.get('since_cursor', [None])[0]
    cursor = query.get('cursor', [None])[0]
    return header or since or (cursor if cursor and cursor != '1' else None)
def _emit_sse(handler, payload):
    handler.wfile.write(payload)
    handler.wfile.flush()
def write_legacy_events(handler, selector):
    snap = handler._snapshot(selector=selector)
    if _resolve_handler_role(handler) == 'viewer':
        snap = redact_snapshot_for_viewer(snap)
    data = json.dumps(snap, ensure_ascii=False, separators=(',', ':'))
    cursor = handler.server.coop_state['cursor_buffer'].latest_cursor()
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
    handler.send_header('Cache-Control', 'no-cache')
    handler.send_header('X-Synodx-Event-Cursor', cursor)
    handler.end_headers()
    _emit_sse(handler, ('event: snapshot\ndata: ' + data + '\n\n').encode('utf-8'))
def _open_sse(handler):
    cursor = handler.server.coop_state['cursor_buffer'].latest_cursor()
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
    handler.send_header('Cache-Control', 'no-cache')
    handler.send_header('X-Synodx-Event-Cursor', cursor)
    handler.end_headers()
def _write_resume(handler, resume, snap, *, viewer=False):
    latest = handler.server.coop_state['cursor_buffer'].latest_cursor()
    mode = resume['mode']
    if mode == 'delta_replay':
        for env in resume['events']:
            event = redact_sse_envelope_for_viewer(env) if viewer else env
            handler.wfile.write(format_sse_frame(
                'delta', event, cursor_id=event['cursor_id']))
        return
    if viewer and not snap.get('redacted'):
        snap = redact_snapshot_for_viewer(snap)
    if mode == 'resync_required':
        payload = {'reason': resume['reason'], 'snapshot': snap}
        handler.wfile.write(format_sse_frame('resync_required', payload, cursor_id=latest))
        return
    if mode == 'initial_snapshot':
        handler.wfile.write(format_sse_frame('snapshot', snap, cursor_id=latest))
        return
    handler.wfile.write(format_sse_frame('caught_up', {'cursor_id': latest}, cursor_id=latest))
def _dashboard_state(handler):
    server = getattr(handler, "server", None)
    state = getattr(server, "coop_state", None)
    if not isinstance(state, dict):
        state = getattr(server, "state", None)
    return state if isinstance(state, dict) else {}


def _plan_ledger_path(root: Path) -> Path:
    primary = resolve_project_runtime_dir(root) / "plan-cross-review-ledger.json"
    fallback = Path(root) / ".synodx" / "plan-cross-review-ledger.json"
    if primary.is_file():
        return primary
    if fallback.is_file():
        return fallback
    return primary


def _fingerprint_paths(root: Path) -> list[tuple[Path, Path]]:
    root_path = Path(root)
    try:
        root_real = root_path.resolve(strict=True)
    except (OSError, RuntimeError):
        root_real = root_path.absolute()
    runtime = resolve_project_runtime_dir(root_path)
    try:
        runtime_real = runtime.resolve()
    except (OSError, RuntimeError):
        runtime_real = runtime.absolute()
    ledger_path = _plan_ledger_path(root_path)
    ledger_boundary = (
        runtime_real
        if _resolved_within(ledger_path, runtime_real)
        else root_real
    )
    try:
        ledger_parent = ledger_path.parent.resolve()
    except (OSError, RuntimeError):
        ledger_parent = ledger_path.parent.absolute()
    entries = [
        (resolve_dispatch_telemetry_path(root_path), runtime_real),
        (ledger_path, ledger_boundary),
        (ledger_parent / "plan-approval-receipt.json", ledger_boundary),
        (runtime / "plan-approval-receipt.json", runtime_real),
    ]
    requests_dir = root_path / "coordination" / "requests"
    try:
        children = sorted(requests_dir.glob("*")) if requests_dir.is_dir() else []
    except OSError:
        children = []
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if not _resolved_within(child, root_real):
            continue
        entries.append((child / "plan-review-ledger.json", root_real))
        entries.append((child / "plan-approval-receipt.json", root_real))
    return entries


def _resolved_within(path: Path, boundary: Path) -> bool:
    try:
        return path.resolve().is_relative_to(boundary)
    except (OSError, RuntimeError, ValueError):
        return False


def _fingerprint_row(boundary_real: Path, path: Path):
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        if not resolved.is_relative_to(boundary_real) or not resolved.is_file():
            return None
        stat = resolved.stat()
        relative = resolved.relative_to(boundary_real).as_posix()
        return (relative, int(stat.st_mtime_ns), int(stat.st_size))
    except (OSError, ValueError):
        return None


def _telemetry_and_plan_fingerprint(root: Path) -> str:
    root_path = Path(root)
    rows = {}
    for path, boundary in _fingerprint_paths(root_path):
        row = _fingerprint_row(boundary, path)
        if row is not None:
            rows[row[0]] = row
    digest = hashlib.sha256()
    for key in sorted(rows):
        relative, mtime_ns, size = rows[key]
        digest.update(
            f"{relative}\0{mtime_ns}\0{size}\n".encode("utf-8"))
    return digest.hexdigest()


def _sse_poll_interval(handler) -> float:
    options = _dashboard_state(handler).get("snapshot_options")
    raw = options.get("telemetry_poll_sec", 1.5) if isinstance(options, dict) else 1.5
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.5
    if value != value:
        return 1.5
    return max(0.1, min(2.0, value))


def _stream_target(handler, selector) -> tuple[Path, str]:
    resolve = getattr(handler, "_resolve_target", None)
    if callable(resolve):
        try:
            root, entry, _cfg, _opts = resolve(selector)
        except (OSError, ValueError, KeyError, TypeError):
            root, entry = None, None
        if root is not None:
            entry = entry if isinstance(entry, dict) else {}
            project_id = str(entry.get("project_id") or Path(root).name)
            return Path(root), project_id
    state = _dashboard_state(handler)
    raw_root = state.get("root")
    root = Path(raw_root) if raw_root else Path(".")
    return root, root.name


def _pump_cursor(handler, seq, *, viewer=False, root=None, project_id=None):
    buf = handler.server.coop_state['cursor_buffer']
    poll_sec = _sse_poll_interval(handler)
    if root is None:
        root_path, default_id = _stream_target(handler, None)
    else:
        root_path = Path(root)
        default_id = root_path.name
    project_id = str(project_id) if project_id else default_id
    last_fp = _telemetry_and_plan_fingerprint(root_path)
    try:
        while True:
            events = buf.wait_for_after(seq, timeout=poll_sec)
            for env in events:
                event = redact_sse_envelope_for_viewer(env) if viewer else env
                handler.wfile.write(format_sse_frame(
                    'delta', event, cursor_id=event['cursor_id']))
                seq = env['seq']
            new_fp = _telemetry_and_plan_fingerprint(root_path)
            if new_fp != last_fp:
                payload = {
                    "event_type": "telemetry_updated",
                    "project_id": project_id,
                    "revision": new_fp[:16],
                }
                handler.wfile.write(format_sse_frame('delta', payload))
                last_fp = new_fp
            elif not events:
                handler.wfile.write(b': heartbeat\n\n')
            handler.wfile.flush()
    except OSError:
        return


def send_event_stream(handler, query, selector):
    once = query.get('once') == ['1']
    if not _cursor_requested(handler, query, once):
        write_legacy_events(handler, selector)
        return
    viewer = _resolve_handler_role(handler) == 'viewer'
    snap = handler._snapshot(selector=selector)
    if viewer:
        snap = redact_snapshot_for_viewer(snap)
    buf = handler.server.coop_state['cursor_buffer']
    resume = buf.resume_from_cursor(_resume_id(handler, query))
    _open_sse(handler)
    _write_resume(handler, resume, snap, viewer=viewer)
    handler.wfile.flush()
    if not once:
        root, project_id = _stream_target(handler, selector)
        _pump_cursor(handler, int(str(resume['latest_cursor']).rsplit(':', 1)[1]),
                     viewer=viewer, root=root, project_id=project_id)
