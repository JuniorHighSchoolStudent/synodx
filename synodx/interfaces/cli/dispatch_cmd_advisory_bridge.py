"""Extracted submodule ``dispatch_cmd_advisory_bridge`` from ``dispatch_command.py``."""

import hashlib
import re
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_ledger import (
    detect_quota_or_billing_fault,
    is_quota_or_billing_fault_reason,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    pool_gate_allows,
)
from synodx.orchestration.dispatch.dispatch_prompt import (
    build_packaged_repo_context,
    compose_prompt,
    compose_prompt_with_blocks,
    dump_json_bytes,
    evaluate_executor_prompt_budget,
    load_task_prompt,
    prompt_record,
)
from synodx.orchestration.dispatch.working_tree_audit import (
    build_working_tree_packaged_context,
    compute_working_tree_anchor,
)
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog, select_seats
from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest
from synodx.interfaces.governance import dispatch_governance_gate as dgg
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _P1_POLICY_KEYS,
    _audit_required_text,
    _load_pool_deficits,
    _p1_policy_kwargs,
    _relative_path,
    _resolve_probe_budget,
)
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default,
    _load_active_cooldowns,
    _load_executors,
    _parse_audit_verdict,
    _prior_pool_usage,
    _resolve_quota,
    _scan_project,
    _use_global_executor_fallbacks,
    _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_cmd_holds import _accepts_keyword, _load_public_prior
from synodx.interfaces.cli.dispatch_cmd_package_select import (
    _advisory_policy_kwargs,
    _should_eager_background_probe,
)
from synodx.interfaces.cli.dispatch_cmd_plan_draft import _config_view_for_args, _dispatch_root
from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_ext import _audit_request_fields
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _audit_capability_policy
from synodx.interfaces.cli.dispatch_cmd_audit_seats import (
    _atomic_write_file_bytes,
    _publish_with_archive_lock,
)
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import (
    _audit_bridge_seat,
    _audit_credit_multiplier,
    _audit_dispatch_id,
    _audit_emit_telemetry,
    _bridge_dispatch_receipt,
    _bridge_seat_object,
    _read_bridge_nonempty_bytes,
    _save_bridge_raw_output,
)


def _write_bridge_wp_receipt(args, root, fields, family, digest, raw_path,
                             raw_sha, proof_path, proof_sha, host_ref,
                             verdict) -> None:
    receipt_path = getattr(args, 'receipt', None)
    seat_obj = _bridge_seat_object(fields, family, fields.get('tier', 'tier_s1'))
    wp_receipt = {
        'schema': 'wp-audit-receipt/1',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'host_attested_advisory',
        'slice_id': fields['slice_id'], 'wp_id': fields['wp_id'],
        'code_anchor_commit': fields['code_anchor'],
        'effective_policy_digest': digest,
        'seat': seat_obj, 'verdict': verdict, 'open_blockers': 0,
        'raw_receipt_path': _relative_path(raw_path, root),
        'raw_receipt_sha256': raw_sha,
        'audit_dispatch_receipt_path': (
            _relative_path(receipt_path, root)
            if receipt_path is not None else None),
        'tier': 'tier_s1', 'voting_weight': 0, 'advisory_only': True,
        'execution_channel': 'host_native_subagent',
        'attestation_mode': 'host_observational',
        'declared_readonly': True,
        'host_attestation_ref': host_ref,
        'host_attestation_proof_path': str(Path(proof_path).resolve()),
        'host_attestation_proof_sha256': proof_sha,
    }
    wp_path = Path(args.wp_audit_receipt)
    _publish_with_archive_lock(
        root, (wp_path,),
        lambda: _atomic_write_file_bytes(wp_path, dump_json_bytes(wp_receipt)))


def _emit_bridge_telemetry(args, root, fields, family, digest, config_view,
                           now_ts, verdict, prompt_sha, raw_sha) -> None:
    effective = config_view.get('effective') or {}
    prior = _load_public_prior(root, config_view)
    credit = _audit_credit_multiplier(effective, fields, prior)
    dispatch_id = _audit_dispatch_id(
        prompt_sha, fields, now_ts, now_ts, time.time_ns(), raw_sha)
    telemetry = dict(family=family, digest=digest, now_ts=now_ts,
                     token_usage=None, cost_estimate=None,
                     credit_multiplier=credit, config_view=config_view,
                     plan_id=None, plan_anchor_digest=None)
    _audit_emit_telemetry(
        args, root, fields, ok=True, semantic_state='ok', error_code=None,
        timed_out=False, duration_ms=0, audit_verdict=verdict,
        credit_source=None, dispatch_id=dispatch_id, **telemetry)


def _dispatch_host_native_advisory_bridge(args) -> tuple[dict, int]:
    role = getattr(args, 'audit_exec_seat', None)
    if not isinstance(role, str) or not ADVISORY_ROLE_RE.fullmatch(role.strip()):
        raise ValueError('advisory_bridge_forbidden_for_formal_seat')
    fields = _audit_request_fields(args)
    root = _dispatch_root(args)
    config_view = _audit_config_view(root, args)
    effective = config_view['effective']
    digest = compute_effective_governance_policy_digest(effective)
    now_ts = (int(time.time()) if getattr(args, 'now_ts', None) is None
              else int(args.now_ts))
    family, tier = _audit_bridge_seat(root, config_view, fields)
    fields['tier'] = tier
    host_ref = _audit_required_text(
        getattr(args, 'host_attestation_ref', None),
        'host_attestation_ref_required')
    raw_input = Path(args.advisory_bridge_raw)
    raw_bytes = _read_bridge_nonempty_bytes(
        raw_input, 'advisory_bridge_raw_unreadable')
    try:
        raw_text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError('advisory_bridge_raw_not_utf8') from exc
    verdict = _parse_audit_verdict(raw_text, 'ADVISORY_PASS')
    if getattr(args, 'host_attestation_proof', None) is None:
        raise ValueError('host_attestation_proof_required')
    proof_path = Path(args.host_attestation_proof)
    proof_bytes = _read_bridge_nonempty_bytes(
        proof_path, 'host_attestation_proof_unreadable')
    proof_sha = hashlib.sha256(proof_bytes).hexdigest()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    raw_output = Path(args.raw_output)
    _save_bridge_raw_output(raw_output, raw_input, raw_bytes, root=root)
    task_prompt = load_task_prompt(args.task_file)
    prompt, materials = compose_prompt(
        task_prompt, getattr(args, 'inline_file', []) or [])
    prompt_info = prompt_record(prompt, args.task_file)
    receipt = _bridge_dispatch_receipt(
        fields, family, digest, prompt_info, materials, raw_output,
        raw_bytes, raw_sha, proof_path, proof_sha, host_ref, verdict)
    _write_bridge_wp_receipt(
        args, root, fields, family, digest, raw_output, raw_sha,
        proof_path, proof_sha, host_ref, verdict)
    if fields.get('working_tree') is True and isinstance(wt_a := fields.get('working_tree_anchor'), Mapping):
        if compute_working_tree_anchor(root, wt_a.get('write_set') or ()).get('working_tree_sha256') != wt_a.get('working_tree_sha256'):
            raise ValueError('audit_code_anchor_mismatch')
    _emit_bridge_telemetry(
        args, root, fields, family, digest, config_view, now_ts,
        verdict, prompt_info['sha256'], raw_sha)
    return receipt, 0


def _advisory_role_index(role: str) -> int:
    match = re.search(r'(\d+)$', role or '')
    return max(1, int(match.group(1))) if match else 1


def _capture_seat_competitors(fields, selection):
    allocation = selection.get('allocation') or selection
    fields['_eligible_competing_pools_by_seat'] = allocation.get(
        'eligible_competing_pools_by_seat')


def _audit_deficit_kwargs(args, root, effective) -> dict:
    """Persisted audit deficits + P1 policy kwargs when ``select_seats`` accepts them."""
    if getattr(args, 'prior_pool_usage', None) is not None:
        return {}
    kwargs = {'prior_audit_deficits': _load_pool_deficits(root, 'audit'),
              **_p1_policy_kwargs(effective)}
    for key in ('prior_audit_deficits', *_P1_POLICY_KEYS):
        if key in kwargs and not _accepts_keyword(select_seats, key):
            kwargs.pop(key)
    return kwargs


def _raise_advisory_unavailable(scan, locked_pool, sel, author_ctx) -> None:
    if locked_pool:
        adv_hold = sel.get('advisory_hold') or sel.get('hold')
        if isinstance(adv_hold, Mapping) and adv_hold.get('code') == 'advisory_seat_not_same_origin':
            raise ValueError('advisory_seat_not_same_origin')
        same_fams = {f.strip().lower() for f in author_ctx['same_origin_families'] if isinstance(f, str) and f.strip()}
        if any(p.get('backend_pool_id') == locked_pool and p.get('capability_tier') == 'tier_s1'
               and str(p.get('origin_family') or '').strip().lower() not in same_fams
               for p in build_selection_catalog(scan.get('models'))):
            raise ValueError('advisory_seat_not_same_origin')
    raise ValueError('advisory_seat_unavailable')


def _select_audit_seat_auto(root, args, config_view, fields, seat_req,
                            author_ctx, now_ts, *,
                            exclude_profiles=frozenset()) -> tuple[str, str, bool]:
    """Select an audit or advisory seat via dispatch_seats for auto/locked-pool tiers."""
    effective = config_view['effective']
    selection_policy = config_view.get('selection_policy') or {}
    role = fields['role']
    is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
    locked_pool = fields.get('pool')
    if locked_pool:
        if not pool_gate_allows(
                locked_pool, pool_gates=selection_policy.get('pool_gates'),
                default_pool_enabled=selection_policy.get('default_pool_enabled', True),
                enforce_pool_gates=selection_policy.get('enforce_pool_gates', True)):
            raise ValueError('audit_seat_pool_disabled')
        if not evaluate_pool_role_allowed(locked_pool, role, selection_policy):
            raise ValueError('audit_seat_pool_role_disallowed')
    if is_adv:
        if not author_ctx['same_origin_families']:
            raise ValueError('audit_same_origin_family_required')
        authors = tuple(sorted(author_ctx['effective_tainted']))
    else:
        if not author_ctx['effective_tainted']:
            raise ValueError('audit_author_family_required')
        authors = tuple(sorted(author_ctx['formal_exclude_families']))
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    scan_models = scan.get('models')
    prior = args._audit_public_prior if hasattr(args, '_audit_public_prior') else _load_public_prior(root, config_view)
    if not is_adv and (getattr(args, '_filter_scoped_review_models', False) or getattr(args, '_prevent_routine_s1_spillover', False)):
        from synodx.interfaces.cli.dispatch_working_tree_scope import filter_routine_s1_spillover_models
        scan_models = filter_routine_s1_spillover_models(
            scan_models, selection_policy, effective, scope=getattr(args, '_effective_review_scope', 'routine'), prior=prior)
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    from synodx.interfaces.cli.dispatch_cmd_audit_staging import retry_selection_view
    selection_policy, executors = retry_selection_view(args, config_view, executors)
    evidence_policy, _ = with_dispatch_evidence_defaults(
        resolve_evidence_policy(effective), cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    prior_pool, prior_audit, _ = _prior_pool_usage(args, root)
    quota = _resolve_quota(args, root)[0]
    adv_kw = dict(_advisory_policy_kwargs(effective))
    req_for_select = dict(seat_req)
    if is_adv:
        adv_kw['advisory_seats_enabled'] = True
        adv_kw['advisory_seat_count'] = max(int(adv_kw.get('advisory_seat_count') or 1), _advisory_role_index(role))
        req_for_select['_explicit_advisory_target'] = True
    sel = select_seats(
        root, models=scan_models, selection_policy=selection_policy,
        executors=executors, exec_roles=(),
        audit_roles=() if is_adv else (role,),
        author_families=authors,
        formal_audit_families=frozenset(author_ctx['formal_seat_families']),
        now_ts=now_ts, refresh_stale=bool(getattr(args, 'refresh_stale', False)),
        ttl_seconds=getattr(args, 'evidence_ttl_seconds', None),
        evidence_policy=evidence_policy, quota_evidence=quota,
        prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
        enforce_exec_le_audit_default=_enforce_default(evidence_policy),
        pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        max_credit_multiplier=getattr(args, 'max_credit_multiplier', None),
        active_cooldowns=_load_active_cooldowns(root, now_ts),
        pool_coverage_probe=True,
        eager_background_probe=_should_eager_background_probe(args, effective),
        probe_budget=_resolve_probe_budget(args, effective),
        probe_budget_state=getattr(args, '_probe_budget_state', None),
        public_prior=prior,
        explicit_now_ts=getattr(args, 'now_ts', None) is not None,
        restrict_pools=frozenset({locked_pool}) if locked_pool else None,
        exclude_profiles=frozenset(exclude_profiles),
        audit_role_requirements={role: req_for_select},
        required_tool_access=seat_req['required_tool_access'],
        advisory_required_tool_access=seat_req['required_tool_access'],
        require_sensitive_read_isolation=seat_req['require_sensitive_read_isolation'],
        audit_purpose=seat_req.get('audit_purpose'), online_calibration_policy=effective.get('online_calibration_policy'),
        **adv_kw, **_audit_deficit_kwargs(args, root, effective))
    _capture_seat_competitors(fields, sel)
    if is_adv:
        adv_seats = sel.get('advisory_seats') or ()
        chosen = next((s for s in adv_seats if s.get('role') == role), None)
        if not isinstance(chosen, Mapping):
            _raise_advisory_unavailable(scan, locked_pool, sel, author_ctx)
        return str(chosen['pool']), str(chosen.get('model') or chosen['model_id']), False
    audit_seats = sel.get('audit_seats') or ()
    chosen = next((s for s in audit_seats if s.get('role') == role), None)
    if not sel.get('ok') or not isinstance(chosen, Mapping):
        hold = sel.get('hold')
        if isinstance(hold, Mapping):
            raise ValueError(str(hold.get('code') or 'audit_seat_unavailable'))
        raise ValueError(str(hold or 'audit_seat_unavailable'))
    qsr = sel.get('quorum_shortage_resolution')
    degraded = bool(isinstance(qsr, Mapping) and qsr.get('triggered') is True)
    return str(chosen['pool']), str(chosen.get('model') or chosen['model_id']), degraded


def _prepare_audit_prompt(root, args, fields, seat_req, profile, effective,
                          task_prompt, merged_materials):
    """Build prompt text/materials and verify executor budget; returns (prompt, mats, summary, err, overflow, unsup)."""
    audit_policy = _audit_capability_policy(effective)
    allow_offload = bool(audit_policy.get('allow_attachment_offload', True))
    if getattr(args, "_review_delta", None) and seat_req.get("effective_context_mode") != "packaged_repo":
        return ("", [], None, "incremental_packaged_context_required", False, True)
    if seat_req.get('effective_context_mode') == 'packaged_repo':
        base_commit = getattr(args, 'base_commit', None)
        if base_commit is not None:
            if not isinstance(base_commit, str) or re.fullmatch(r'[0-9a-f]{40}', base_commit.strip()) is None:
                raise ValueError('invalid_base_commit')
            base_commit = base_commit.strip()
        from synodx.orchestration.dispatch.working_tree_diff import review_context_options
        ws = _parse_cli_write_set(args) or dgg._extract_write_set(task_prompt) or None
        if fields.get('working_tree') is True:
            pkg = build_working_tree_packaged_context(
                root, write_set=ws, code_anchor=fields['code_anchor'],
                max_bytes=int(audit_policy['packaged_context_max_bytes']),
                **review_context_options(args),
                max_files=int(audit_policy['packaged_context_max_files']))
        else:
            pkg = build_packaged_repo_context(
                root, code_anchor=fields['code_anchor'], base_commit=base_commit,
                write_set=ws,
                max_bytes=int(audit_policy['packaged_context_max_bytes']),
                max_files=int(audit_policy['packaged_context_max_files']))
        if not pkg.get('ok'):
            return ('', [], None, str(pkg.get('reason') or 'packaged_context_failed'),
                    bool(pkg.get('overflow')), bool(pkg.get('unsupported_object')))
        prompt, materials = compose_prompt_with_blocks(
            task_prompt, merged_materials, pkg['blocks'])
        budget = evaluate_executor_prompt_budget(
            profile, prompt, int(audit_policy['packaged_context_max_bytes']),
            allow_attachment_offload=allow_offload)
        if not budget['fits']:
            return ('', [], None, str(budget['reason'] or 'packaged_context_exceeds_executor_limit'),
                    True, False)
        summary = {**dict(pkg['summary']), 'delivery_channel': budget['delivery_channel']}
        return prompt, materials, summary, None, False, False
    prompt, materials = compose_prompt(task_prompt, merged_materials)
    budget = evaluate_executor_prompt_budget(
        profile, prompt, None, allow_attachment_offload=allow_offload)
    if not budget['fits']:
        return ('', [], None, str(budget['reason'] or 'packaged_context_exceeds_executor_limit'),
                True, False)
    return prompt, materials, None, None, False, False


_TRANSIENT_FAILOVER_ERROR_CODES = frozenset({
    'timeout', 'timed_out', 'wall_timeout', 'idle_timeout',
    'executor_timeout', 'executor_idle_timeout',
    'rate_limited', 'quota_exceeded', 'capacity_exhausted',
    'transient_network_error', 'executor_transient_error', 'upstream_5xx',
    'process_crashed', 'nonzero_exit', 'executor_failed', 'stop_refusal',
})


def _audit_can_failover(receipt, code, outcome_map, tier_mode, audit_policy) -> bool:
    if tier_mode == 'explicit' or not audit_policy.get('audit_auto_failover_enabled', True):
        return False
    if code == 0:
        return False
    status = receipt.get('status') if isinstance(receipt, Mapping) else None
    if status in ('observed_model_mismatch', 'readonly_violation',
                  'readonly_snapshot_unavailable', 'acp_telemetry_incomplete',
                  'working_tree_drifted'):
        return False
    if not isinstance(outcome_map, Mapping):
        return False
    if (outcome_map.get('cancelled') is True
            or outcome_map.get('error_code') == 'cancelled_by_user'):
        return False
    if outcome_map.get('qualified_stop_proven') is not True:
        return False
    err_code = str(outcome_map.get('error_code') or '').strip().lower()
    if err_code in _TRANSIENT_FAILOVER_ERROR_CODES:
        return True
    inv = (receipt.get('evidence_invalidation')
           if isinstance(receipt, Mapping) else None)
    inv_reason = inv.get('reason') if isinstance(inv, Mapping) else None
    return (is_quota_or_billing_fault_reason(inv_reason)
            or detect_quota_or_billing_fault(outcome_map) is not None)


def _audit_config_view(root, args):
    return _config_view_for_args(root, args)
