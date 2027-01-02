"""Extracted submodule ``snapshot_sections`` from ``dashboard_snapshot_service.py``."""

from __future__ import annotations

import importlib
import inspect
from pathlib import Path
from synodx.telemetry.bootstrap.bootstrap_optimization_engine import (
    build_hub_bootstrap_job_descriptor,
)
from synodx.interfaces.dashboard.dashboard_simple_mode import build_simple_mode_projection
from synodx.interfaces.governance.live_collaboration_summary import (
    summarize_live_multi_agent_collaboration,
)
from synodx.storage.analytics.dispatch_analytics import (
    load_dispatch_telemetry,
    resolve_local_pricing_context,
    summarize_dispatch_analytics,
)
from synodx.policy.config.config_impact_analysis import build_config_impact_analysis
from synodx.orchestration.projects.project_capability_matrix import (
    load_exhausted_models,
    sync_project_capability_matrix,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_capability_matrix,
    resolve_project_matrix_path,
)
from synodx.storage.ledgers.store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    get_bootstrap_summary,
)
from synodx.telemetry.trace.trace_lane_registry import build_verified_dispatch_slice_map
from synodx.telemetry.bootstrap.trellis_dispatch_context import build_trellis_dispatch_context
from synodx.telemetry.bootstrap.trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)
from synodx.orchestration.projects.project_swimlane_topology import build_project_swimlane_topology
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import read_dev_execution_telemetry

from synodx.interfaces.dashboard.snapshot_projection_helpers import (
    DASHBOARD_SNAPSHOT_SCHEMA,
    _active_cooldowns,
    _candidates,
    _digest,
    _manager,
    _mobile_sync,
    _pools,
    _projection,
    _scheduler_safety,
    build_gc_health_projection,
)
from synodx.interfaces.dashboard.snapshot_pricing import _load_public_prior_once
from synodx.interfaces.dashboard.snapshot_observability import _build_observability_with_pricing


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
    cur_collab = snapshot.get('multi_agent_collaboration')
    if not isinstance(cur_collab, dict) or not cur_collab or cur_collab.get('source') == 'auto_ssot_derived':
        live_collab = summarize_live_multi_agent_collaboration(root)
        if live_collab.get('status') != 'unknown' or not cur_collab:
            snapshot['multi_agent_collaboration'] = live_collab
    if run_doc_audit and (root / 'docs' / 'roadmap.md').is_file():
        from synodx.interfaces.governance.verification import run_repository_doc_audit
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
        'synodx.telemetry.gc.runtime_lifecycle_scanner').summarize_runtime_lifecycle(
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
    from synodx.telemetry.bootstrap.lookback_plugin import load_latest_lookback_report
    snapshot['lookback_summary'] = load_latest_lookback_report(root)
    snapshot['simple_mode_view'] = build_simple_mode_projection(snapshot)
    snapshot['snapshot_revision_digest'] = _digest(snapshot)
    return snapshot


def _preview_hold(err):
    return {'ok': False, 'allocation': None, 'hold_reason': getattr(err, 'code', None) or 'project_capability_matrix_corrupt', 'quota_status': 'unverifiable'}


def _attach_alignment_preview(result, root: Path, effective, audit_roles, models=None):
    result['config_alignment_preview'] = _manager().build_config_alignment_preview(
        root, effective, audit_roles=audit_roles, models=models)
    return result


def _base_effective_from_preview(preview: dict) -> dict:
    """Reconstruct base effective config from a single-snapshot preview without re-reading disk."""
    base_eff = dict(preview['next_effective'])
    for item in preview.get('changed_fields') or ():
        if isinstance(item, dict) and 'field' in item and 'old_value' in item:
            if item['old_value'] is None and item['field'] == 'advisory_seats_explicit':
                base_eff.pop('advisory_seats_explicit', None)
            else:
                base_eff[item['field']] = item['old_value']
    return base_eff


def _attach_impact_preview(result, root: Path, *, base_effective, next_effective,
                           base_allocation=None, next_allocation=None,
                           candidates=None, global_config_path=None,
                           project_config_path=None):
    try:
        pricing_ctx = resolve_local_pricing_context(
            root, effective=next_effective,
            global_config_path=global_config_path,
            project_config_path=project_config_path)
    except Exception:
        pricing_ctx = None
    try:
        pid = str(next_effective.get('project_id') or '').strip() or None
        records, _corrupt = load_dispatch_telemetry(
            root, window_days=30, project_id=pid)
        if len(records) > 30:
            records = records[-30:]
    except Exception:
        records = ()
    prior, _err = _load_public_prior_once(root, next_effective)
    result['impact_analysis'] = build_config_impact_analysis(
        base_effective, next_effective,
        base_allocation=base_allocation, next_allocation=next_allocation,
        candidates=candidates, telemetry_records=records,
        pricing_context=pricing_ctx, public_prior=prior)
    return result


def preview_dashboard_config(project_root, patch, *, target_scope='project',
                             global_config_path=None, project_config_path=None,
                             candidates_path=None):
    from synodx.interfaces.dashboard.dashboard_preview_candidates import build_preview_candidates, preview_audit_roles
    root = Path(project_root)
    kw = {'target_scope': target_scope, 'global_config_path': global_config_path, 'project_config_path': project_config_path}
    base = _manager().preview_config_patch(root, patch, **kw)
    next_effective = base['next_effective']
    base_effective = _base_effective_from_preview(base)
    audit_roles = preview_audit_roles(next_effective)
    def _finish(payload, *, base_alloc=None, cand_models=None):
        payload = _attach_alignment_preview(payload, root, next_effective, audit_roles, cand_models)
        return _attach_impact_preview(
            payload, root, base_effective=base_effective, next_effective=next_effective,
            base_allocation=base_alloc, next_allocation=payload.get('allocation_preview'),
            candidates=cand_models, global_config_path=global_config_path,
            project_config_path=project_config_path)
    if candidates_path is not None:
        cands = _candidates(candidates_path)
    else:
        try:
            cands = build_preview_candidates(
                root, next_effective, global_config_path=global_config_path)
        except ProjectCapabilityMatrixError as err:
            base['allocation_preview'] = _preview_hold(err)
            return _finish(base)
    try:
        exhausted = load_exhausted_models(root)
    except ProjectCapabilityMatrixError as err:
        base['allocation_preview'] = _preview_hold(err)
        return _finish(base)
    if cands is None:
        return _finish(base)
    if candidates_path is not None:
        for row in cands:
            if ((row.get('backend_pool_id'), row.get('model_id')) in exhausted
                    and row.get('quota_exhausted') is not True):
                row['quota_exhausted'] = True
        catalog = list(cands)
    else:
        catalog = getattr(cands, 'catalog_candidates', None)
    models = catalog if catalog else list(cands)
    base_stub = {'selection_policy': _manager()._selection_policy(base_effective), 'next_effective': base_effective}
    base_alloc = _manager().attach_preview_allocation(
        base_stub, cands, audit_roles=preview_audit_roles(base_effective),
        catalog_candidates=catalog).get('allocation_preview')
    res = _manager().attach_preview_allocation(
        base, cands, audit_roles=audit_roles, catalog_candidates=catalog)
    if (not (res.get('allocation_preview') or {}).get('ok')
            and (fb := getattr(cands, 'fallback_candidates', None))):
        alt = _manager().attach_preview_allocation(
            dict(base), fb, audit_roles=audit_roles, catalog_candidates=catalog)
        if (alt.get('allocation_preview') or {}).get('ok'):
            return _finish(alt, base_alloc=base_alloc, cand_models=models)
    return _finish(res, base_alloc=base_alloc, cand_models=models)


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
                           global_config_path=None, project_config_path=None, primary_root=None,
                           owner_proof=None, owner_key_path=None):
    applied = _manager().apply_config_patch(
        project_root, patch, target_scope=target_scope, expected_sha256=expected_sha256,
        expected_effective_digest=expected_effective_digest,
        global_config_path=global_config_path, project_config_path=project_config_path,
        owner_proof=owner_proof, owner_key_path=owner_key_path)
    applied['matrix_sync'] = _sync_matrix_on_apply(
        project_root, applied, global_config_path, project_config_path, primary_root=primary_root)
    return applied
