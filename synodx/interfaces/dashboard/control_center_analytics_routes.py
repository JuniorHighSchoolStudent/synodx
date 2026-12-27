"""Extracted submodule ``control_center_analytics_routes`` from ``dashboard_control_center_routes.py``."""

from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import authorize_read
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_cost_quota_observability
from synodx.interfaces.dashboard.dashboard_viewer_redaction import (
    is_viewer_role,
    redact_analytics_for_viewer,
    redact_cost_report_for_viewer,
)
from synodx.storage.analytics.dispatch_analytics import (
    build_execution_cost_report,
    resolve_local_pricing_context,
    summarize_dispatch_analytics,
)
from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    load_effective_config,
    load_public_prior_for_config,
)
from synodx.storage.ledgers.store_cost_quota_ledger import load_cost_quota_policy_file
from synodx.telemetry.trace.trace_lane_registry import build_verified_dispatch_slice_map

from synodx.interfaces.dashboard.control_center_common import (
    _active_cooldowns_list,
    _build_filtered,
    _canonical_project_id,
    _parse_analytics_filters,
    _read_actor_role,
    _safe_analytics_error_code,
    _send_error,
)


def _observability_for_filters(root, cfg, cfg_view, filters, *,
                               project_id: str | None = None,
                               dispatch_slice_map=None) -> dict:
    return build_cost_quota_observability(
        Path(root), window_days=filters['days'], since_ts=filters['since_ts'],
        slice_id=filters['slice_id'], source_kind=filters['source_kind'],
        global_config_path=cfg.get('global_config_path'),
        project_config_path=cfg.get('project_config_path'),
        effective_config=cfg_view['effective'],
        strict_telemetry=True, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map)


_ANALYTICS_TOKEN_KEYS = (
    'input_tokens', 'cached_input_tokens', 'output_tokens',
    'reasoning_tokens', 'total_tokens',
)


_ALIGNED_COST_SUMMARY_KEYS = (
    'known_cost_usd', 'known_count', 'total_count', 'cost_coverage_ratio',
    'usage_source', 'cost_source', 'priced_count', 'free_tier_count',
    'total_tokens_unsplit_count', 'unknown_count', 'known_credit_units',
    'credit_known_count', 'zero_credit_count',
)


def _analytics_pricing_and_slice_context(
    root, effective, project_id, *,
    global_config_path=None, project_config_path=None,
):
    """Load isolated pricing table, public prior, dispatch map, and prior fallback flag."""
    config = effective if isinstance(effective, dict) else {}
    global_dir = Path(global_config_path).parent if global_config_path is not None else None
    try:
        policy_file = load_cost_quota_policy_file(Path(root), global_dir=global_dir)
    except (OSError, ValueError):
        policy_file = None
    pricing_ctx = resolve_local_pricing_context(
        Path(root),
        effective=config,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
        policy_file=policy_file,
    )
    pricing_table = pricing_ctx['pricing_table']
    allow_prior_fallback = pricing_ctx['allow_prior_fallback']
    try:
        prior = load_public_prior_for_config(Path(root), config)
    except (CostQuotaPolicyError, LayeredConfigError, OSError, ValueError):
        prior = None
    public_prior = prior if isinstance(prior, dict) else None
    pid = project_id.strip() if isinstance(project_id, str) else ''
    dispatch_slice_map = (
        build_verified_dispatch_slice_map(Path(root), pid) if pid else {})
    return pricing_table, public_prior, dispatch_slice_map, allow_prior_fallback


def _valid_nonnegative_count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _valid_slice_summary_for_tokens(slice_summary) -> bool:
    if not isinstance(slice_summary, dict):
        return False
    token_totals = slice_summary.get('token_totals')
    breakdown = slice_summary.get('cost_breakdown')
    if not isinstance(token_totals, dict) or not isinstance(breakdown, dict):
        return False
    return _valid_nonnegative_count(breakdown.get('total_count')) is not None


def _empty_mapped_token_summary(total_count: int) -> dict:
    return {
        'tokens': {key: None for key in _ANALYTICS_TOKEN_KEYS},
        'known_count': 0,
        'token_covered_count': 0,
        'total_count': total_count,
        'token_coverage_ratio': None,
        'usage_source': 'unknown',
    }


def _mapped_slice_token_summary(slice_summary):
    """Build token_summary from the same single-read slice summary as costs."""
    breakdown = slice_summary.get('cost_breakdown')
    breakdown = breakdown if isinstance(breakdown, dict) else {}
    total_count = _valid_nonnegative_count(breakdown.get('total_count'))
    if total_count is None or total_count == 0:
        return _empty_mapped_token_summary(0)
    token_totals = slice_summary.get('token_totals')
    token_totals = token_totals if isinstance(token_totals, dict) else {}
    tokens = {
        key: _valid_nonnegative_count(token_totals.get(key))
        for key in _ANALYTICS_TOKEN_KEYS}
    total_calls = _valid_nonnegative_count(token_totals.get('total_calls'))
    known_count = _valid_nonnegative_count(
        token_totals.get('token_covered_calls'))
    if (total_calls is None or total_calls != total_count
            or known_count is None or known_count > total_count):
        summary = _empty_mapped_token_summary(total_count)
        summary['tokens'] = tokens
        return summary
    return {
        'tokens': tokens,
        'known_count': known_count,
        'token_covered_count': known_count,
        'total_count': total_count,
        'token_coverage_ratio': round(known_count / total_count, 4),
        'usage_source': 'runtime_reported' if known_count > 0 else 'unknown',
    }


def _align_analytics_cost_and_tokens(
        payload, root, filters, project_id, dispatch_slice_map, observability):
    del root, filters, project_id, dispatch_slice_map
    slice_summary = payload.get('slice_task_summary')
    breakdown = None
    if isinstance(slice_summary, dict):
        candidate = slice_summary.get('cost_breakdown')
        if (isinstance(candidate, dict)
                and _valid_nonnegative_count(candidate.get('total_count')) is not None):
            breakdown = candidate
    if breakdown is not None:
        base_summary = payload.get('cost_summary')
        aligned_summary = dict(base_summary) if isinstance(base_summary, dict) else {}
        for key in _ALIGNED_COST_SUMMARY_KEYS:
            aligned_summary[key] = breakdown.get(key)
        payload['cost_summary'] = aligned_summary
    else:
        breakdown = observability.get('cost_breakdown')
    payload['cost_breakdown'] = breakdown
    token_summary = observability.get('token_summary')
    if _valid_slice_summary_for_tokens(slice_summary):
        token_summary = _mapped_slice_token_summary(slice_summary)
    payload['token_summary'] = token_summary


def get_control_center_analytics(handler, query, selector):
    if not authorize_read(handler):
        return
    try:
        filters = _parse_analytics_filters(query)
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    try:
        root, entry, cfg, _opts = handler._resolve_target(selector)
        cfg_view = load_effective_config(root, **cfg)
    except OSError:
        _send_error(handler, 500, 'config_read_failed')
        return
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
        return
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    project_id = _canonical_project_id(root, entry, cfg_view)
    try:
        ctx = _analytics_pricing_and_slice_context(
            root, cfg_view.get('effective'), project_id,
            global_config_path=cfg.get('global_config_path'),
            project_config_path=cfg.get('project_config_path'))
        if len(ctx) == 4:
            pricing_table, public_prior, dispatch_slice_map, allow_prior_fallback = ctx
        else:
            pricing_table, public_prior, dispatch_slice_map = ctx
            allow_prior_fallback = True
        payload = _build_filtered(
            root, summarize_dispatch_analytics, filters,
            {'window_days': filters['days'],
             'project_id': project_id,
             'pricing_table': pricing_table,
             'public_prior': public_prior,
             'allow_prior_fallback': allow_prior_fallback,
             'global_config_path': cfg.get('global_config_path'),
             'project_config_path': cfg.get('project_config_path'),
             'dispatch_slice_map': dispatch_slice_map})
        if filters['since_ts'] is not None:
            payload['window_days'] = filters['days']
        observability = _observability_for_filters(
            root, cfg, cfg_view, filters, project_id=project_id,
            dispatch_slice_map=dispatch_slice_map)
        payload.update(
            active_cooldowns=_active_cooldowns_list(root),
            project_id=project_id,
            cost_summary=observability['cost_summary'],
            pool_quotas=observability['pool_quotas'],
            roster_drift_alerts=observability['roster_drift_alerts'],
            source_kind=filters['source_kind'], slice_id=filters['slice_id'],
            since_ts=filters['since_ts'],
            cost_breakdown=observability.get('cost_breakdown'),
            token_summary=observability.get('token_summary'),
            public_prior=observability['public_prior'])
        _align_analytics_cost_and_tokens(
            payload, root, filters, project_id, dispatch_slice_map, observability)
        if is_viewer_role(_read_actor_role(handler)):
            payload = redact_analytics_for_viewer(payload)
        handler._json(200, payload)
    except OSError:
        _send_error(handler, 500, 'telemetry_read_failed')
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))


def _degraded_cost_report(filters) -> dict:
    """Fail-closed cost report skeleton when the prior reader raises."""
    return {
        'schema': 'execution-cost-report/1', 'generated_at': None,
        'since_ts': filters['since_ts'], 'slice_id': filters['slice_id'],
        'window_days': filters['days'], 'record_count': 0,
        'config': {'public_prior_loaded': False,
                   'public_prior_status': 'load_error', 'enabled_pools': []},
        'cost_summary': {}, 'strata': {}, 'audit_verdicts': {},
        'runtime_failures': {}, 'audit_rejections': 0, 'by_seat': [],
    }


def _viewer_report_counts(report: dict, observability: dict, *, degraded: bool):
    """Three-branch exact (cost_counts, token_counts) selector for viewer redaction."""
    if degraded:
        return (0, 0), (0, 0)
    cs = report.get('cost_summary') if isinstance(report.get('cost_summary'), dict) else {}
    obs_cost = observability.get('cost_summary') if isinstance(observability.get('cost_summary'), dict) else {}
    obs_tok = observability.get('token_summary') if isinstance(observability.get('token_summary'), dict) else {}
    cost_known = _valid_nonnegative_count(cs.get('known_count'))
    cost_total = _valid_nonnegative_count(cs.get('total_count'))
    tok_covered = _valid_nonnegative_count(cs.get('token_covered_count'))
    total_calls = _valid_nonnegative_count(cs.get('total_calls'))
    cost_counts = (cost_known, cost_total) if (cost_known is not None and cost_total is not None) else None
    token_counts = (tok_covered, total_calls) if (tok_covered is not None and total_calls is not None) else None
    if total_calls is not None and total_calls > 0:
        if cost_counts is None:
            ok = _valid_nonnegative_count(obs_cost.get('known_count'))
            ot = _valid_nonnegative_count(obs_cost.get('total_count'))
            if ok is not None and ot == total_calls:
                cost_counts = (ok, ot)
        if token_counts is None:
            tk = _valid_nonnegative_count(obs_tok.get('known_count'))
            tt = _valid_nonnegative_count(obs_tok.get('total_count'))
            if tk is not None and tt == total_calls:
                token_counts = (tk, tt)
    return cost_counts, token_counts


def get_control_center_cost_report(handler, query, selector):
    """Read-only stratified cost report with unified filters and role redaction."""
    if not authorize_read(handler):
        return
    try:
        filters = _parse_analytics_filters(query)
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    try:
        root, entry, cfg, _opts = handler._resolve_target(selector)
        cfg_view = load_effective_config(root, **cfg)
    except OSError:
        _send_error(handler, 500, 'config_read_failed')
        return
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
        return
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    project_id = _canonical_project_id(root, entry, cfg_view)
    try:
        pid = project_id.strip() if isinstance(project_id, str) else ''
        dispatch_slice_map = (
            build_verified_dispatch_slice_map(Path(root), pid) if pid else {})
        native = {
            'window_days': filters['days'],
            'global_config_path': cfg.get('global_config_path'),
            'project_config_path': cfg.get('project_config_path'),
            'project_id': project_id,
            'dispatch_slice_map': dispatch_slice_map,
        }
        degraded = False
        try:
            report = _build_filtered(
                root, build_execution_cost_report, filters, native)
        except CostQuotaPolicyError:
            # Only a genuine public-prior load failure degrades to a skeleton;
            # telemetry/config read failures must surface as real errors.
            report = _degraded_cost_report(filters)
            degraded = True
        observability = _observability_for_filters(
            root, cfg, cfg_view, filters, project_id=project_id,
            dispatch_slice_map=dispatch_slice_map)
        report.update(
            project_id=project_id,
            source_kind=filters['source_kind'],
            public_prior=observability['public_prior'])
        if is_viewer_role(_read_actor_role(handler)):
            cost_counts, token_counts = _viewer_report_counts(
                report, observability, degraded=degraded)
            report = redact_cost_report_for_viewer(
                report,
                cost_counts=cost_counts,
                token_counts=token_counts)
        handler._json(200, report)
    except OSError:
        _send_error(handler, 500, 'telemetry_read_failed')
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
