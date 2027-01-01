"""Layer 6: Zero-arg live self-hosting readiness and pool status inspector."""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.cli.dispatch_cmd_package_select import _advisory_policy_kwargs, select_review_quorum
from synodx.interfaces.dashboard.dashboard_control_center_routes import run_control_center_scan
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint, match_executor_profile,
)
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog, select_seats
from synodx.orchestration.dispatch.seat_catalog_and_targets import (
    _classify_tier, _fallback_mode_profile_allowed,
)
from synodx.orchestration.dispatch.seat_evidence_and_quota import _resolve_cost
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors
from synodx.orchestration.projects.project_capability_matrix import (
    executor_command_ready, fallback_runtime_paths, inspect_model_alignment, sync_project_capability_matrix,
)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.config.layered_config_manager import (
    load_effective_config, load_public_prior_for_config,
)
from synodx.policy.quorum.dispatch_quorum import audit_candidate_filters, resolve_audit_seats
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.policy.routing.selection_audit_and_roles import (
    SelectionPolicyError, resolve_audit_role_min_rank,
)
from synodx.policy.routing.user_selection_policy import (
    UNKNOWN_FAMILY_SENTINELS, apply_user_selection_policy,
    evaluate_pool_role_allowed, normalize_pool_usage_weights,
)
from synodx.runtime.evidence.capability_evidence_ledger import (
    read_merged_evidence_rows, read_valid_evidence,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy, with_dispatch_evidence_defaults,
)
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_active_cooldowns,
    load_project_capability_matrix,
    load_project_known_quota,
    resolve_project_matrix_path,
)

__all__ = ('SELF_HOST_STATUS_SCHEMA', 'build_live_self_host_status', 'render_self_host_status_markdown')

SELF_HOST_STATUS_SCHEMA = 'project-self-host-status/1'


def _count_expiry_unknown(merged_rows: Mapping) -> int:
    return sum(1 for row in merged_rows.values() if isinstance(row, Mapping) and row.get('status') == 'valid' and row.get('expires_at') is None)

def _scan_models_by_pool(scan: Mapping) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    raw_models = scan.get('models')
    c_ver = (raw_models.get('tier_taxonomy_version') if isinstance(raw_models, Mapping) else None) or scan.get('tier_taxonomy_version')
    rows = (raw_models.get('models') if isinstance(raw_models, Mapping) and isinstance(raw_models.get('models'), list)
            else list(raw_models.values()) if isinstance(raw_models, Mapping) else (raw_models or ()))
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        pool = str(row.get('pool') or row.get('backend_pool_id') or '').strip()
        model_id = str(row.get('model_id') or row.get('exact_model_id') or '').strip()
        if pool and model_id:
            item = dict(row, pool=pool, model_id=model_id)
            if c_ver is not None:
                item.setdefault('tier_taxonomy_version', c_ver)
            grouped.setdefault(pool, []).append(item)
    return grouped

def _executors_by_pool(executors) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in executors or ():
        if isinstance(row, Mapping) and (pool := str(row.get('pool') or '').strip()):
            grouped.setdefault(pool, []).append(dict(row))
    return grouped


def _verified_pool_candidates(pool: str, pool_models: list[dict],
                              pool_execs: list[dict], valid_ev: Mapping,
                              blocked_models: set[str], selection_policy: Mapping,
                              formal_roles: tuple[str, ...], known_quota: Mapping,
                              multipliers, prior) -> tuple[list[str], list[str], list[str]]:
    overrides = selection_policy.get('model_tier_overrides') or {}
    deselected = {
        str(item).strip()
        for item in (selection_policy.get('deselected_models') or ())
        if isinstance(item, str) and item.strip()
    }
    work_role_ok = any(evaluate_pool_role_allowed(pool, r, selection_policy) for r in ('EXEC-E1', 'EXEC-E2', 'EXEC-E3'))
    roles_to_check = formal_roles or ('REVIEW-1', 'SUP-1')
    try:
        min_ranks = resolve_audit_role_min_rank(roles_to_check, selection_policy.get('audit_role_min_tiers') or selection_policy.get('role_min_tiers'))
    except SelectionPolicyError:
        min_ranks = {}
    allowed_audit_ranks = [min_ranks[r] for r in roles_to_check if r in min_ranks and evaluate_pool_role_allowed(pool, r, selection_policy)]
    verified_work: list[str] = []
    verified_audit: list[str] = []
    verified_audit_fams: set[str] = set()
    for m_row in pool_models:
        if m_row.get('default_auto_call_disabled') is True:
            continue
        cat_rows = build_selection_catalog([dict(m_row, pool=pool)])
        if not cat_rows:
            continue
        prof = cat_rows[0]
        m_id = prof['model_id']
        fam = str(prof.get('origin_family') or '').strip().lower()
        if (not m_id or m_id in blocked_models or m_id in deselected or f'{pool}:{m_id}' in deselected
                or prof.get('available') is not True or not fam or fam in UNKNOWN_FAMILY_SENTINELS):
            continue
        tier = _classify_tier(prof, overrides, prior)
        if tier is None:
            continue
        q_row = known_quota.get((pool, m_id))
        if not (isinstance(q_row, Mapping) and type(q_row.get('quota_exhausted')) is bool):
            continue
        if _resolve_cost(q_row, multipliers, {'pool': pool, 'model': m_id, 'tier': tier}, prior=prior)[0] is None:
            continue
        if work_role_ok and (pool, m_id, 'verified_isolated_write') in valid_ev:
            w_prof = match_executor_profile(pool_execs, pool, m_id, mode='work')
            ev_row = valid_ev.get((pool, m_id, 'verified_isolated_write'))
            ev_fp = ev_row.get('executor_fingerprint') if isinstance(ev_row, Mapping) else None
            if (w_prof is not None and _fallback_mode_profile_allowed(w_prof, 'work')
                    and executor_command_ready(w_prof)
                    and (not ev_fp or ev_fp == compute_executor_fingerprint(w_prof, mode='work'))):
                verified_work.append(m_id)
        if allowed_audit_ranks and AUDIT_RANK.get(tier, 0) >= min(allowed_audit_ranks) and (pool, m_id, 'verified_readonly_invocation') in valid_ev:
            a_prof = match_executor_profile(pool_execs, pool, m_id, mode='ask')
            ev_row = valid_ev.get((pool, m_id, 'verified_readonly_invocation'))
            ev_fp = ev_row.get('executor_fingerprint') if isinstance(ev_row, Mapping) else None
            if (a_prof is not None and _fallback_mode_profile_allowed(a_prof, 'ask')
                    and executor_command_ready(a_prof)
                    and (not ev_fp or ev_fp == compute_executor_fingerprint(a_prof, mode='ask'))):
                verified_audit.append(m_id)
                verified_audit_fams.add(fam)
    return sorted(set(verified_work)), sorted(set(verified_audit)), sorted(verified_audit_fams)


def _build_pool_row(pool: str, effective: Mapping, selection_policy: Mapping,
                    formal_roles: tuple[str, ...], weights: Mapping,
                    models_by_pool: Mapping, execs_by_pool: Mapping,
                    valid_ev: Mapping, known_quota: Mapping,
                    cooldowns: Mapping, policy_blocked: set[str],
                    prior) -> dict:
    gate = evaluate_pool_gate(pool, effective)
    pool_models = models_by_pool.get(pool) or []
    pool_execs = execs_by_pool.get(pool) or []
    modes = sorted({
        str(m).strip() for entry in pool_execs
        for m in (entry.get('modes') or ()) if isinstance(m, str) and m.strip()
    })
    has_ro_ask = any(
        'ask' in (e.get('modes') or ()) and e.get('declared_readonly') is True
        and executor_command_ready(e) for e in pool_execs
    )
    has_work = any(
        'work' in (e.get('modes') or ()) and e.get('declared_readonly') is not True
        and executor_command_ready(e) for e in pool_execs
    )
    families = sorted({
        str(m.get('origin_family') or '').strip().lower()
        for m in pool_models if isinstance(m.get('origin_family'), str)
        and str(m.get('origin_family')).strip().lower() not in UNKNOWN_FAMILY_SENTINELS
        and str(m.get('origin_family')).strip()
    })
    valid_ro = sorted({
        m for (p, m, tier) in valid_ev
        if p == pool and tier == 'verified_readonly_invocation'
    })
    valid_wr = sorted({
        m for (p, m, tier) in valid_ev
        if p == pool and tier == 'verified_isolated_write'
    })
    exhausted = sorted(
        m for (p, m), info in known_quota.items()
        if p == pool and isinstance(info, Mapping) and info.get('quota_exhausted') is True
    )
    cooled_models = {
        key[1] for key in cooldowns
        if isinstance(key, tuple) and len(key) >= 2 and key[0] == pool and isinstance(key[1], str)
    }
    cd_count = sum(1 for key in cooldowns if isinstance(key, tuple) and len(key) >= 2 and key[0] == pool)
    blocked_models = set(exhausted) | cooled_models | policy_blocked
    healthy_models = [m for m in pool_models if str(m.get('model_id') or '').strip() not in blocked_models]
    v_work, v_audit, v_audit_fams = _verified_pool_candidates(
        pool, pool_models, pool_execs, valid_ev, blocked_models, selection_policy,
        formal_roles, known_quota, effective.get('model_credit_multipliers'), prior)
    enabled = bool(gate.get('allowed'))
    return {
        'pool': pool,
        'enabled': enabled,
        'gate_reason': None if enabled else gate.get('reason'),
        'usage_weight': float(weights.get(pool, 1.0)),
        'executor_configured': bool(pool_execs),
        'executor_ready': bool(pool_execs) and any(executor_command_ready(e) for e in pool_execs),
        'ready_for_work': enabled and bool(v_work),
        'ready_for_readonly_audit': enabled and bool(v_audit),
        'probeable_for_work': enabled and has_work and bool(healthy_models),
        'probeable_for_readonly_audit': enabled and has_ro_ask and bool(healthy_models),
        'modes': modes,
        'families': families,
        'verified_audit_families': v_audit_fams,
        'discovered_model_count': len(pool_models),
        'valid_write_models': valid_wr,
        'valid_readonly_models': valid_ro,
        'quota_exhausted_models': exhausted,
        'active_cooldown_count': cd_count,
    }


def _summarize_quorum_and_readiness(root: Path, pools: list[dict], config_view: Mapping,
                                    effective: Mapping, scan: Mapping, executors,
                                    known_quota: Mapping, cooldowns: Mapping,
                                    merged_ev: Mapping, stamp: int, prior=None) -> tuple[dict, dict]:
    audit_roles, quorum = resolve_audit_seats(config_view)
    formal_roles = tuple(r for r in audit_roles if not ADVISORY_ROLE_RE.fullmatch(r))
    min_rev = quorum.get('reviewers', effective.get('quorum_min_reviewers'))
    min_sup = quorum.get('supervisors', effective.get('quorum_min_supervisors'))
    shortage = effective.get('audit_quorum_shortage_strategy')
    flexible = shortage in ('advisory_plus_1r1s', 'advisory_plus_2r1s_degraded')
    req_formal = 2 if flexible else max(1, len(formal_roles))
    ready_exec = [p['pool'] for p in pools if p['ready_for_work'] and p['usage_weight'] > 0]
    ready_audit = [p['pool'] for p in pools if p['ready_for_readonly_audit'] and p['usage_weight'] > 0]
    probeable_audit = [p['pool'] for p in pools if p['probeable_for_readonly_audit'] and p['usage_weight'] > 0]
    audit_families = sorted({
        fam for p in pools if p['pool'] in ready_audit
        for fam in p.get('verified_audit_families', ())
    })
    alloc_ok = False
    if formal_roles and len(ready_audit) >= req_formal and len(audit_families) >= req_formal:
        try:
            ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
            options = dict(
                models=scan.get('models'),
                selection_policy=config_view.get('selection_policy') or {},
                executors=executors, exec_roles=(), audit_roles=formal_roles,
                author_families=(), now_ts=stamp, refresh_stale=False,
                evidence_policy=ev_policy, quota_evidence=known_quota,
                model_credit_multipliers=effective.get('model_credit_multipliers'),
                public_prior=prior, active_cooldowns=cooldowns, pool_coverage_probe=True,
                ondemand_probe=True, eager_background_probe=False,
                probe_budget=0, prober=lambda *_a, **_k: [],
                **_advisory_policy_kwargs(effective),
            )
            if quorum.get('s1_review_mode'):
                sel, roles, _ = select_review_quorum(select_seats, root, effective, options)
                if sel.get('ok'):
                    audit_roles, min_rev = roles, len(roles)
            else:
                sel = select_seats(root, **options)
            alloc_ok = sel.get('ok') is True
        except Exception:
            alloc_ok = False
    quorum_block = {
        'audit_roles': list(audit_roles), 'min_reviewers': min_rev,
        'min_supervisors': min_sup, 'shortage_strategy': shortage,
        'advisory_seats_enabled': effective.get('advisory_seats_enabled'),
    }
    readiness_block = {
        'ready_exec_pools': ready_exec,
        'ready_readonly_audit_pools': ready_audit,
        'probeable_readonly_audit_pools': probeable_audit,
        'ready_audit_families': audit_families,
        'cross_family_audit_ready': alloc_ok,
        'expiry_unknown_evidence_count': _count_expiry_unknown(merged_ev),
        'recommended_commands': [
            'python -m synodx dispatch --working-tree-audit --task-file <task.md> --author-family <host_family> --write-set <paths>',
            'python -m synodx dispatch --ephemeral-worktree --task-file <task.md> --write-set <paths> --verify-cmd "<cmd>"',
            'python -m synodx verify --changed',
        ],
    }
    return quorum_block, readiness_block


def build_live_self_host_status(project_root: Path, *, sync: bool = False,
                                now_ts: int | None = None,
                                global_config_path: Path | None = None,
                                project_config_path: Path | None = None,
                                use_global_fallbacks: bool = True) -> dict:
    """Inspect live self-hosting readiness, pools, quotas, cooldowns and quorum."""
    root = Path(project_root).resolve()
    stamp = int(time.time()) if now_ts is None else int(now_ts)
    config_view = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path)
    effective = config_view['effective']
    probe_fb = (fallback_runtime_paths(
        'model-probes.json', global_config_path=global_config_path, target_root=root)
        if use_global_fallbacks else ())
    exec_fb = (fallback_runtime_paths(
        'turn-executors.json', global_config_path=global_config_path, target_root=root)
        if use_global_fallbacks else ())
    scan = run_control_center_scan(
        root, effective_config=effective, fallback_probe_paths=probe_fb)
    matrix_synced = False
    if sync:
        sync_project_capability_matrix(
            root, effective_config=config_view,
            global_config_path=global_config_path,
            project_config_path=project_config_path,
            allow_live_probe=False,
            use_global_fallbacks=use_global_fallbacks, now_ts=stamp,
            scanned_models=scan.get('models'),
            scanned_probes=scan.get('probes'))
        matrix_synced = True
    matrix_path = resolve_project_matrix_path(root)
    matrix_doc = (load_project_capability_matrix(root)
                  if matrix_path.is_file() else None) or {}
    executors = load_turn_executors(root, fallback_paths=exec_fb)
    merged_ev = read_merged_evidence_rows(root)
    valid_ev = read_valid_evidence(root, now_ts=stamp)
    try:
        known_quota = (load_project_known_quota(root, include_credit_metadata=True)
                       if matrix_path.is_file() else {})
    except TypeError:
        known_quota = load_project_known_quota(root) if matrix_path.is_file() else {}
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        known_quota = {}
    try:
        cooldowns = (load_project_active_cooldowns(root, now_ts=stamp)
                     if matrix_path.is_file() else {})
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        cooldowns = {}
    models_by_pool = _scan_models_by_pool(scan)
    execs_by_pool = _executors_by_pool(executors)
    weights = normalize_pool_usage_weights(effective.get('pool_usage_weights') or {})
    pool_names = sorted({
        *models_by_pool, *execs_by_pool, *weights,
        *(effective.get('pool_gates') or {}), *(matrix_doc.get('pools') or {}),
    })
    formal_roles, selection_policy = audit_candidate_filters(config_view)
    catalog = build_selection_catalog(scan.get('models'))
    policy_desel = apply_user_selection_policy(catalog, selection_policy).get('deselected_profiles') or ()
    blocked_by_pool: dict[str, set[str]] = {}
    for row in policy_desel:
        if isinstance(row, Mapping):
            bp = str(row.get('backend_pool_id') or '').strip()
            bm = str(row.get('model_id') or '').strip()
            if bp and bm:
                blocked_by_pool.setdefault(bp, set()).add(bm)
    prior = load_public_prior_for_config(root, effective)
    pools = [
        _build_pool_row(
            name, effective, selection_policy, formal_roles, weights,
            models_by_pool, execs_by_pool, valid_ev, known_quota, cooldowns,
            blocked_by_pool.get(name, set()), prior,
        )
        for name in pool_names if isinstance(name, str) and name.strip()
    ]
    quorum_block, readiness_block = _summarize_quorum_and_readiness(
        root, pools, config_view, effective, scan, executors, known_quota,
        cooldowns, merged_ev, stamp, prior=prior)
    return {
        'schema': SELF_HOST_STATUS_SCHEMA,
        'status': 'ok',
        'project_root': str(root),
        'project_id': str(effective.get('project_id') or root.name),
        'recorded_at': stamp,
        'matrix_present': matrix_path.is_file(),
        'matrix_synced': matrix_synced,
        'model_alignment': inspect_model_alignment(matrix_doc, config_view, scan.get('models'), prior=prior),
        'matrix_model_count': len(matrix_doc.get('models') or {}),
        'quorum': quorum_block,
        'pools': pools,
        'self_host_readiness': readiness_block,
    }


def render_self_host_status_markdown(payload: Mapping) -> str:
    readiness = payload.get('self_host_readiness') or {}
    alignment = payload.get("model_alignment") or {}
    lines = [
        f"# SynodX Self-Host Status: {payload.get('project_id')}",
        '',
        f"- Matrix models: `{payload.get('matrix_model_count')}` (synced: `{payload.get('matrix_synced')}`)",
        f"- Model alignment: `{alignment.get('aligned')}` (policy changed: {alignment.get('config_changed')}, "
        f"missing: {len(alignment.get('missing', []))}, not observed: {len(alignment.get('not_observed', []))}, "
        f"changed: {len(alignment.get('changed', {}))}, unresolved: {len(alignment.get('unresolved', {}))})",
        f"- Ready exec pools ({len(readiness.get('ready_exec_pools') or ())}): `{', '.join(readiness.get('ready_exec_pools') or ()) or 'none'}`",
        f"- Ready readonly audit pools ({len(readiness.get('ready_readonly_audit_pools') or ())}): `{', '.join(readiness.get('ready_readonly_audit_pools') or ()) or 'none'}`",
        f"- Ready audit families: `{', '.join(readiness.get('ready_audit_families') or ()) or 'none'}`",
        f"- Cross-family audit ready: `{readiness.get('cross_family_audit_ready')}`",
        '',
        '| Pool | Enabled | Work | Readonly Audit | Families | Exhausted | Cooldowns |',
        '|---|---|---|---|---|---|---|',
    ]
    for row in payload.get('pools') or ():
        lines.append(
            f"| `{row['pool']}` | `{row['enabled']}` | `{row['ready_for_work']}` "
            f"| `{row['ready_for_readonly_audit']}` | `{','.join(row['families']) or '-'}` "
            f"| `{','.join(row['quota_exhausted_models']) or '-'}` | `{row['active_cooldown_count']}` |"
        )
    return '\n'.join(lines) + '\n'
