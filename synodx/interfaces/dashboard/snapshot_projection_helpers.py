"""Extracted submodule ``snapshot_projection_helpers`` from ``dashboard_snapshot_service.py``."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.policy.lifecycle.device_pairing_policy import (
    default_device_ledger_path,
    is_loopback_host,
    list_paired_devices,
    verify_device_access,
)
from synodx.interfaces.governance.doc_truth_auditor import (
    has_repository_roadmap_files,
    load_repository_roadmap_items,
)
from synodx.orchestration.scheduler.owner_intent_gateway import get_mobile_sync_summary
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.interfaces.governance.post_merge_projection_hook import (
    default_derived_projection_paths,
    verify_derived_status_projection,
)
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_active_cooldowns,
    load_project_capability_matrix,
    load_project_known_quota,
)
from synodx.telemetry.watchdog.scheduler_executor_inspector import summarize_scheduler_safety


DASHBOARD_SNAPSHOT_SCHEMA = "synodx-dashboard-snapshot/1"


_PROXY_HEADERS = (
    'X-Forwarded-For', 'X-Real-IP', 'X-Forwarded-Proto', 'X-Forwarded-Host',
    'Forwarded', 'CF-Connecting-IP',
)


def _manager():
    return importlib.import_module('synodx.policy.config.layered_config_manager')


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
