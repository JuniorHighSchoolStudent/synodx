"""Extracted submodule ``cli_commands_helpers_ext`` from ``cli_commands.py``."""

import time
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import (
    AllocationHoldError,
    allocate_diverse_topology,
)
from synodx.policy.allocator.capability_evidence_allocation_options import (
    allocation_options_from_effective,
)
from synodx.interfaces.cli.cli_docs_commands import _resolve_cli_root
from synodx.interfaces.cli.cli_pool_gate_commands import load_effective_selection_policy
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.cli.cli_json_and_parsers import _emit_json, _read_json, _roles
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.policy.config.model_selection_config_helper import resolve_effective_pool_model_controls
from synodx.policy.routing.user_selection_policy import (
    SelectionPolicyError,
    apply_user_selection_policy,
    normalize_pool_usage_weights,
    normalize_prior_pool_usage,
)

from synodx.interfaces.cli.cli_commands_helpers_core import (
    _P1_ALLOCATION_KEYS,
    _allocate_audit_seats,
    _policy_error,
    _selection,
)


def _allocate_options(args, view, audit_roles, selection, effective_policy=None):
    """Allocator options from effective config; explicit CLI overrides win.

    Weights, concurrency limits, and audit floors come from the layered
    effective config; a ``--selection-policy`` file and ``--pool-weights`` /
    ``--pool-limits`` flags override them. Nothing defaults silently.
    """
    effective = view['effective']
    weights = dict(selection['pool_usage_weights']) if selection is not None else {}
    if not weights:
        weights = dict(effective.get('pool_usage_weights') or {})
    if getattr(args, 'pool_weights', None) is not None:
        weights.update(normalize_pool_usage_weights(_read_json(args.pool_weights)))
    explicit = {}
    if weights:
        explicit['pool_usage_weights'] = weights
    if selection is not None:
        policy_value = selection.get('pool_gate_policy')
        if policy_value:
            explicit['pool_gate_policy'] = policy_value
        copy_audit_floor = (
            effective_policy is None
            or (isinstance(effective_policy, Mapping)
                and 'audit_role_min_tiers' in effective_policy))
        value = selection.get('audit_role_min_rank')
        if copy_audit_floor and value:
            explicit['audit_role_min_rank'] = value
    if selection is not None and (
            selection.get('explicit_pool_allowed_roles')
            or selection.get('pool_allowed_roles')):
        pool_allowed_roles = selection.get('pool_allowed_roles') or {}
    else:
        pool_allowed_roles = effective.get('pool_allowed_roles') or {}
    if selection is not None and selection.get('explicit_cost_balance_mode'):
        cost_balance_mode = selection.get('cost_balance_mode')
    elif (selection is not None
          and selection.get('cost_balance_mode') != 'weighted_then_cost'
          and selection.get('explicit_cost_balance_mode') is not False):
        cost_balance_mode = selection.get('cost_balance_mode')
    else:
        cost_balance_mode = effective.get('cost_balance_mode')
    for key, value in (('pool_allowed_roles', pool_allowed_roles),
                       ('cost_balance_mode', cost_balance_mode)):
        if value:
            explicit[key] = value
    if selection is not None and (
            selection.get('explicit_cost_balance_mode') is True
            or (isinstance(effective_policy, Mapping)
                and 'cost_balance_mode' in effective_policy)):
        explicit['explicit_cost_balance_mode'] = True
    explicit_bindings = (
        selection is not None
        and isinstance(effective_policy, Mapping)
        and 'role_model_bindings' in effective_policy)
    if selection is not None and (
            explicit_bindings or selection.get('role_model_bindings')):
        role_model_bindings = dict(selection.get('role_model_bindings') or {})
    else:
        role_model_bindings = dict(effective.get('role_model_bindings') or {})
    if role_model_bindings or explicit_bindings:
        explicit['role_model_bindings'] = role_model_bindings
    for key in _P1_ALLOCATION_KEYS:
        if (selection is not None
                and isinstance(effective_policy, Mapping)
                and key in effective_policy
                and selection.get(key) is not None):
            explicit[key] = selection[key]
        elif effective.get(key) is not None:
            explicit[key] = effective[key]
    options = allocation_options_from_effective(
        effective, audit_roles=audit_roles or None, explicit=explicit)
    options.pop('audit_roles', None)
    if getattr(args, 'pool_limits', None) is not None:
        merged = dict(options.get('pool_concurrency_limits') or {})
        merged.update(dict(_read_json(args.pool_limits)))
        options['pool_concurrency_limits'] = merged
    return options


def _propagate_candidates_taxonomy_version(data):
    """Propagate container tier_taxonomy_version to candidates lacking one."""
    top_ver = data.get('tier_taxonomy_version') if isinstance(data, dict) else None
    candidates = data['candidates'] if isinstance(data, dict) else data
    if top_ver is None or not isinstance(candidates, list):
        return candidates
    result = []
    for item in candidates:
        if isinstance(item, dict) and item.get('tier_taxonomy_version') is None:
            enriched = dict(item)
            enriched['tier_taxonomy_version'] = top_ver
            result.append(enriched)
        else:
            result.append(item)
    return result


def _allocate(args):
    try:
        view = load_effective_config(Path(args.project_root))
        audit_roles, quorum = _allocate_audit_seats(view, args)
        effective_policy = load_effective_selection_policy(args)
        data = _read_json(args.candidates)
        candidates = _propagate_candidates_taxonomy_version(data)
        now_ts = int(time.time()) if args.now_ts is None else args.now_ts
        selection = _selection(args, candidates, effective_policy, audit_roles=audit_roles)
        if selection is not None:
            candidates = selection['selected_profiles']
        options = _allocate_options(
            args, view, audit_roles, selection, effective_policy=effective_policy)
        controls = resolve_effective_pool_model_controls(view['effective'])
        excluded = view['effective'].get('exclude_models') or []
        if controls or excluded:
            normalized_controls = {
                pool: {key: row[key] for key in
                       ('denied_models', 'allowed_models', 'default_auto_call')}
                for pool, row in controls.items()}
            layered_policy = {'pool_model_controls': normalized_controls,
                              'exclude_models': excluded,
                              'role_model_bindings': options.get('role_model_bindings', {})}
            candidates = apply_user_selection_policy(
                candidates, layered_policy, audit_roles=audit_roles)['selected_profiles']
        prior = (normalize_prior_pool_usage(_read_json(args.prior_pool_usage))
                 if getattr(args, 'prior_pool_usage', None) is not None else {})
        if prior:
            options['prior_pool_usage'] = prior
        prefer = (selection['prefer_higher_capability'] if selection is not None
                  else view['effective'].get('ranking_preference') == 'capability_first')
        result = allocate_diverse_topology(
            candidates, exec_roles=_roles(args.exec_roles), audit_roles=audit_roles,
            now_ts=now_ts, max_credit_multiplier=args.max_credit_multiplier,
            pool_concurrency_limits=options.pop('pool_concurrency_limits', None),
            prior_tainted_families=frozenset(_roles(args.prior_tainted)),
            prefer_higher_capability=prefer, **options)
    except LayeredConfigError as error:
        _emit_json({'status': 'invalid_config', 'code': error.code,
                    'message': str(error)}, args.output)
        return 2
    except SelectionPolicyError as error:
        return _policy_error(args, error)
    except AllocationHoldError as error:
        _emit_json({'status': 'hold', 'code': error.code, 'message': str(error),
                    'quorum': quorum}, args.output)
        return 1
    output = {'status': 'allocated', 'allocation': result, 'quorum': quorum}
    if selection is not None:
        output.update(selection_policy_digest=selection['selection_policy_digest'],
                      deselected_profiles=selection['deselected_profiles'])
    _emit_json(output, args.output)
    return 0


_PROJECTION_INPUT_FIELDS = frozenset({
    'project_id', 'recorded_at', 'capabilities', 'roadmap_items', 'doc_refs',
    'active_pins', 'staged_successors', 'pool_states', 'watchdog_invocations',
    'open_blockers',
})


def _project_status_root(args):
    return _resolve_cli_root(getattr(args, 'project_root', None))


def _validated_projection_input(path):
    payload = _read_json(path)
    if not isinstance(payload, Mapping):
        raise DocGovernanceError('invalid_projection_input')
    if any(key not in _PROJECTION_INPUT_FIELDS for key in payload):
        raise DocGovernanceError('invalid_projection_input')
    return payload
