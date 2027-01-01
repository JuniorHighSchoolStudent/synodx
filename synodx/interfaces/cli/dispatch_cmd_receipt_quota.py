"""Extracted submodule ``dispatch_cmd_receipt_quota`` from ``dispatch_command.py``."""

import json
import math
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_policy import with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.cost_quota_policy import derive_usage_total_tokens
from synodx.interfaces.dashboard.dashboard_control_center_routes import run_control_center_scan
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.projects.project_capability_matrix import (
    fallback_runtime_paths,
    sync_project_capability_matrix,
)
from synodx.storage.ledgers.store_cost_quota_ledger import record_quota_consumption
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_active_cooldowns,
    load_project_known_quota,
    load_project_pool_usage,
    resolve_project_matrix_path,
)
from synodx.policy.routing.user_selection_policy import normalize_prior_pool_usage
from synodx.policy.quorum.audit_verdict import (
    ADVISORY_VERDICT_PREFIX, VERDICT_PREFIX, first_nonempty_line, match_verdict_line,
)

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _RECEIPT_SCHEMA,
    _normalized_cli_families,
    _roles,
)


_AUDIT_VERDICT_BY_ROLE = {
    'PASS': ('PASS', 'CHANGES_REQUESTED'),
    'SUPPORT': ('SUPPORT', 'BLOCK'),
    'ADVISORY_PASS': ('PASS', 'CLEAR', 'CONCERNS'),
}


def _parse_audit_verdict(reply: str, expected: str) -> str:
    """Return the honest first-line verdict; only an absent/mismatched line fails.

    A rejection verdict (``CHANGES_REQUESTED`` / ``BLOCK``) is a successful
    read-only audit execution: the receipt stays ``dispatched`` and the
    governance gate, not this parser, rejects non-PASS/non-SUPPORT verdicts.
    """
    if not isinstance(reply, str):
        raise ValueError('audit_verdict_invalid')
    if first_nonempty_line(reply) is None:
        raise ValueError('audit_verdict_missing')
    allowed = _AUDIT_VERDICT_BY_ROLE.get(expected)
    if not allowed:
        raise ValueError('audit_verdict_invalid')
    prefix = ADVISORY_VERDICT_PREFIX if expected == 'ADVISORY_PASS' else VERDICT_PREFIX
    verdict = match_verdict_line(reply, prefix, allowed)
    if verdict is None:
        raise ValueError('audit_verdict_invalid')
    return verdict


def _effective_tainted_families(receipt: Mapping, selection: Mapping | None = None) -> list[str]:
    """Sorted union of author, allocation, seats, trace and cumulative exec families."""
    chosen = selection if isinstance(selection, Mapping) else {}
    allocation = chosen.get('allocation')
    if not isinstance(allocation, Mapping):
        allocation = receipt.get('allocation')
    seats = chosen.get('exec_seats')
    if not isinstance(seats, list):
        selected_seats = receipt.get('seats')
        seats = (selected_seats.get('execution')
                 if isinstance(selected_seats, Mapping) else None)
    groups = (
        receipt.get('author_families'),
        allocation.get('tainted_families') if isinstance(allocation, Mapping) else None,
        (chosen.get('allocation') or {}).get('tainted_families')
        if isinstance(chosen.get('allocation'), Mapping) else None,
        (receipt.get('allocation') or {}).get('tainted_families')
        if isinstance(receipt.get('allocation'), Mapping) else None,
        receipt.get('cumulative_exec_families'),
    )
    families = set()
    for group in groups:
        if isinstance(group, str):
            group = [group]
        for item in group or ():
            if isinstance(item, str) and item.strip():
                families.add(item.strip())
    for seat in seats or ():
        if isinstance(seat, Mapping):
            family = seat.get('family')
            if isinstance(family, str) and family.strip():
                families.add(family.strip())
    trace = receipt.get('escalation_trace')
    for entry in trace or ():
        if isinstance(entry, Mapping):
            family = entry.get('origin_family')
            if isinstance(family, str) and family.strip():
                families.add(family.strip())
    return sorted(families)


def _base_receipt(args, root, quorum, prompt, materials, policy,
                  policy_meta=None) -> dict:
    author_families = sorted(_normalized_cli_families(getattr(args, 'author_family', None)))
    cli_ttl = getattr(args, 'evidence_ttl_seconds', None)
    if not isinstance(policy_meta, Mapping):
        _, policy_meta = with_dispatch_evidence_defaults(
            policy, cli_ttl_seconds=cli_ttl)
    config_ttl = policy.get('ttl_seconds') if isinstance(policy, Mapping) else None
    return {
        'schema': _RECEIPT_SCHEMA, 'status': 'dispatched', 'project_root': str(root),
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'exec_roles': list(_roles(args.exec_roles)),
        'author_families': author_families,
        'effective_tainted_families': list(author_families),
        'cumulative_exec_families': [],
        'quorum': quorum, 'seats': {'execution': [], 'audit': []},
        'prompt': prompt, 'materials': materials,
        'evidence_ttl': {'cli_arg_seconds': cli_ttl,
                         'config_ttl_seconds': config_ttl,
                         'effective_ttl_seconds': policy_meta.get('effective_ttl_seconds'),
                         'source': policy_meta.get('ttl_source')},
        'retests': [], 'gate_summary': {'deselected': [], 'disabled_pools': []},
        'skipped': {}, 'cost_routing': None, 'execution': None, 'output': None,
        'allocation': None, 'prior_pool_usage': None, 'pool_usage_recorded': None,
        'warnings': [], 'probe_budget': None}


def _use_global_probe_fallbacks(root) -> bool:
    base = resolve_project_runtime_dir(root)
    return (not (base / 'model-probes.json').is_file()
            and not (base / 'discovered-models.json').is_file())


def _use_global_executor_fallbacks(root) -> bool:
    return not (resolve_project_runtime_dir(root) / 'turn-executors.json').is_file()


def _use_global_fallbacks(root) -> bool:
    return _use_global_probe_fallbacks(root)


def _load_executors(args, root, use_fallbacks):
    if args.executors is not None:
        return load_turn_executors(root, executors_path=args.executors)
    fallbacks = fallback_runtime_paths('turn-executors.json', target_root=root) if use_fallbacks else ()
    return load_turn_executors(root, fallback_paths=fallbacks)


def _scan_project(root, effective, use_fallbacks) -> dict:
    probes = fallback_runtime_paths('model-probes.json', target_root=root) if use_fallbacks else ()
    return run_control_center_scan(root, effective_config=effective, fallback_probe_paths=probes)


def _quota_entry(row) -> dict:
    if not isinstance(row, dict):
        raise ValueError('quota_evidence_invalid')
    pool, model = row.get('pool'), row.get('model')
    quota, cost = row.get('quota_exhausted'), row.get('credit_multiplier')
    if (not isinstance(pool, str) or not pool.strip() or not isinstance(model, str)
            or not model.strip() or type(quota) is not bool):
        raise ValueError('quota_evidence_invalid')
    if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))
                             or not math.isfinite(cost) or cost < 0):
        raise ValueError('quota_evidence_invalid')
    return {'quota_exhausted': quota, 'credit_multiplier': cost}


def _quota_evidence(path) -> dict:
    """Parse caller-declared quota/cost rows; missing cost stays None, bad files fail closed."""
    if path is None:
        return {}
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    rows = raw.get('entries') if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError('quota_evidence_invalid')
    evidence = {}
    for row in rows:
        evidence[(str(row['pool']).strip(), str(row['model']).strip())] = _quota_entry(row)
    return evidence


def _resolve_quota(args, root) -> tuple[dict, dict]:
    if args.quota_evidence is not None:
        quota = _quota_evidence(args.quota_evidence)
        return quota, {'file': str(args.quota_evidence), 'declared_entries': len(quota)}
    try:
        raw_quota = load_project_known_quota(
            root, include_credit_metadata=True, include_quota_origin=True,
        )
    except TypeError:
        try:
            raw_quota = load_project_known_quota(root, include_credit_metadata=True)
        except TypeError:
            raw_quota = load_project_known_quota(root)
    quota = {
        key: {**dict(row), 'quota_origin': str(row.get('quota_origin') or 'matrix_persisted')}
        if isinstance(row, Mapping) else row
        for key, row in (raw_quota or {}).items()
    }
    return quota, {'file': str(resolve_project_matrix_path(root)) if quota else None, 'declared_entries': len(quota)}


def _prior_pool_usage(args, root) -> tuple[dict, dict, str]:
    if args.prior_pool_usage is not None:
        raw = json.loads(Path(args.prior_pool_usage).read_text(encoding='utf-8'))
        return normalize_prior_pool_usage(raw), {}, 'explicit'
    return (load_project_pool_usage(root, kind='exec'),
            load_project_pool_usage(root, kind='audit'), 'persisted')


def _enforce_default(policy) -> bool:
    """Dispatch path default: exec tier must not exceed audit tier."""
    return policy.get('enforce_exec_le_audit') is None


def _enforce_audit_evidence(policy) -> dict:
    """Declared config switch vs effective boolean and its source, kept visible."""
    declared = policy.get('enforce_exec_le_audit')
    effective = True if _enforce_default(policy) else bool(declared)
    return {'declared': None if _enforce_default(policy) else declared, 'effective': effective,
            'source': 'dispatch_default' if _enforce_default(policy) else 'config'}


def _quorum_hold(receipt, quorum) -> tuple[dict, int]:
    return {**receipt, 'status': 'hold',
            'hold': {'code': 'quorum_undeclared',
                     'message': 'quorum fields missing from effective config',
                     'gaps': quorum.get('gaps', ['quorum_undeclared'])}}, 1


def _receipt_extras(receipt, policy, quota_info) -> None:
    enforce = _enforce_audit_evidence(policy)
    receipt['enforce_exec_le_audit_declared'] = enforce['declared']
    receipt['enforce_exec_le_audit_effective'] = enforce['effective']
    receipt['enforce_exec_le_audit_source'] = enforce['source']
    receipt['quota_evidence'] = quota_info


def _sync_cli_matrix(root: Path) -> None:
    try:
        sync_project_capability_matrix(root, use_global_fallbacks=True, verify_live_config=True)
    except ProjectCapabilityMatrixError as exc:
        if exc.code != 'stale_config_digest':
            raise


def _load_active_cooldowns(root, now_ts) -> dict:
    """Active cooldowns for seat filtering; storage errors degrade to no filter."""
    try:
        return load_project_active_cooldowns(root, now_ts=now_ts)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return {}


def _seat_credit_multiplier(exec_seat, allocation, role):
    """Prefer the seat's own cost, falling back to its allocation row (0.0 kept)."""
    val = exec_seat.get('credit_multiplier') if isinstance(exec_seat, Mapping) else None
    if val is None:
        assignments = allocation.get('exec_assignments') if isinstance(allocation, Mapping) else None
        row = assignments.get(role) if isinstance(assignments, Mapping) else None
        val = row.get('credit_multiplier') if isinstance(row, Mapping) else None
    if isinstance(val, bool):
        return None
    return val


def _valid_delta(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _quota_delta(pool_cfg, token_usage, cost_estimate, credit_multiplier) -> float | None:
    unit = pool_cfg.get('period_unit') if isinstance(pool_cfg, Mapping) else None
    if unit == 'requests':
        raw = 1.0
    elif unit == 'credits':
        raw = credit_multiplier
    elif unit == 'usd':
        raw = (cost_estimate or {}).get('cost_usd')
    elif unit == 'tokens':
        raw = derive_usage_total_tokens(token_usage if isinstance(token_usage, Mapping) else {})
    else:
        raw = None
    return _valid_delta(raw)


def _maybe_record_quota(root, args, policy_bundle, exec_seat, allocation, role,
                        dispatch_id, attempt_index, finish_ts, token_usage,
                        cost_estimate) -> None:
    if getattr(args, 'no_record_usage', False):
        return
    if not isinstance(policy_bundle, Mapping) or policy_bundle.get('loaded') is not True:
        return
    policies = (policy_bundle.get('policy') or {}).get('pool_quota_policies') or {}
    pool_cfg = policies.get(exec_seat.get('pool'))
    if not isinstance(pool_cfg, Mapping):
        return
    credit_multiplier = _seat_credit_multiplier(exec_seat, allocation, role)
    delta = _quota_delta(pool_cfg, token_usage, cost_estimate, credit_multiplier)
    if delta is None:
        return
    period_key = time.strftime('%Y-%m', time.gmtime(finish_ts))
    try:
        record_quota_consumption(
            root, pool=exec_seat['pool'], account_id=pool_cfg.get('account_id') or 'default',
            period_key=period_key, dispatch_id=dispatch_id, attempt_index=attempt_index,
            delta=float(delta))
    except (OSError, ValueError):
        pass
