"""Extracted submodule ``dispatch_cmd_audit_post_gate`` from ``dispatch_command.py``."""

from collections.abc import Mapping
from synodx.runtime.evidence.capability_evidence_ledger import mark_stale
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.quorum.readonly_drift_attribution_policy import (
    classify_readonly_post_audit_drift,
)
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot,
    snapshots_content_differ,
)
from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    encode_model_key,
    record_project_model_cooldown,
)

from synodx.interfaces.cli.dispatch_cmd_constants import _RECEIPT_SCHEMA
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import _parse_audit_verdict
from synodx.interfaces.cli.dispatch_cmd_holds import _post_invocation_evidence
from synodx.interfaces.cli.dispatch_cmd_local_targets import _repo_rel_if_confined
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import (
    _audit_emit_telemetry,
    _write_wp_audit_receipt,
)
from synodx.interfaces.cli.dispatch_cmd_audit_staging import (
    _audit_evidence_context,
    _audit_execution_diagnostics,
    _audit_mismatch_receipt,
    _audit_raw_output_block_best_effort,
    _audit_ttl_block,
)


def _audit_readonly_gate_receipt(args, fields, telemetry, prompt_sha, exit_code,
                                 status: str, error_code: str, *, outcome_map,
                                 profile, prompt_info, materials, renewal,
                                 invalidation, ttl_block) -> dict:
    family = telemetry['family']
    executed_seat = {
        'role': fields['role'], 'pool': fields['pool'], 'model_id': fields['model'],
        'family': family, 'tier': fields.get('tier', 'tier_s1'),
        'profile_id': encode_model_key(fields['pool'], fields['model']),
    }
    if ADVISORY_ROLE_RE.match(fields['role']):
        executed_seat['voting_weight'] = 0
        executed_seat['advisory_only'] = True
    prompt_record_value = (
        dict(prompt_info) if isinstance(prompt_info, Mapping)
        else {'task_file': str(args.task_file), 'sha256': prompt_sha})
    diag = _audit_execution_diagnostics(outcome_map, profile)
    exec_block = {
        **diag,
        'exit_code': exit_code,
        'semantic_state': status,
        'error_code': error_code,
        'executed_seat': executed_seat,
    }
    if diag.get('error_code') and diag.get('error_code') != error_code:
        exec_block['executor_error_code'] = diag['error_code']
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': status,
        'prompt': prompt_record_value,
        'execution': exec_block,
        'output': None,
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
        'evidence_renewal': renewal,
        'evidence_ttl': ttl_block,
    }
    if invalidation is not None:
        receipt['evidence_invalidation'] = {
            **invalidation, 'pool': fields['pool'], 'model': fields['model']}
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    return receipt


def _audit_working_tree_post_drift_gate(args, root, fields, telemetry, prompt_sha,
                                        outcome_map, *, profile, exit_code, duration_ms,
                                        timed_out, credit_source, prompt_info, materials,
                                        invoked_at, evidence_policy, dispatch_policy,
                                        policy_meta, ttl_seconds, ttl_source):
    wt_anchor = fields.get('working_tree_anchor')
    if fields.get('working_tree') is not True or not isinstance(wt_anchor, Mapping):
        return None
    try:
        after_wt = compute_working_tree_anchor(root, wt_anchor.get('write_set') or ())
        drifted = after_wt.get('working_tree_sha256') != wt_anchor.get('working_tree_sha256')
    except ValueError:
        drifted = True
    if not drifted:
        return None
    raw_policy, _dp, _ttl, _src, _inv_at, _comp_at = _audit_evidence_context(
        args, evidence_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at)
    ttl_block = _audit_ttl_block(args, raw_policy, policy_meta)
    _audit_emit_telemetry(
        args, root, fields, ok=False, semantic_state='working_tree_drifted',
        error_code='audit_code_anchor_mismatch', timed_out=timed_out,
        duration_ms=duration_ms, audit_verdict=None, credit_source=credit_source, **telemetry)
    receipt = _audit_readonly_gate_receipt(
        args, fields, telemetry, prompt_sha, exit_code,
        'working_tree_drifted', 'audit_code_anchor_mismatch',
        outcome_map=outcome_map, profile=profile, prompt_info=prompt_info,
        materials=materials, renewal={'renewed': False, 'reason': 'working_tree_drifted'},
        invalidation=None, ttl_block=ttl_block)
    return receipt, 2


def _mark_readonly_workspace_mutated(root, fields, completed_at) -> dict:
    try:
        res = mark_stale(
            root, pool=fields['pool'], model=fields['model'],
            reason='audit_workspace_mutated', now_ts=completed_at,
            evidence_tier='verified_readonly_invocation')
        return {
            'invalidated': True, 'attempted': True,
            'reason': 'audit_workspace_mutated',
            'marked_at': res.get('marked_at', completed_at),
            'evidence_tier': 'verified_readonly_invocation',
        }
    except (OSError, ValueError, TypeError) as err:
        return {
            'invalidated': False, 'attempted': True,
            'reason': 'audit_workspace_mutated',
            'marked_at': None, 'error': f'{type(err).__name__}:{err}',
        }


def _emit_readonly_gate_failure(
    args, root, fields, telemetry, prompt_sha, exit_code, status: str, error_code: str,
    *, outcome_map, profile, duration_ms, timed_out, credit_source, prompt_info,
    materials, renewal_reason: str, invalidation, ttl_block,
) -> tuple[dict, int]:
    _audit_emit_telemetry(
        args, root, fields, ok=False, semantic_state=status, error_code=error_code,
        timed_out=timed_out, duration_ms=duration_ms, audit_verdict=None,
        credit_source=credit_source, **telemetry)
    receipt = _audit_readonly_gate_receipt(
        args, fields, telemetry, prompt_sha, exit_code, status, error_code,
        outcome_map=outcome_map, profile=profile, prompt_info=prompt_info,
        materials=materials, renewal={'renewed': False, 'reason': renewal_reason},
        invalidation=invalidation, ttl_block=ttl_block)
    return receipt, 2


def _audit_readonly_post_gate(args, root, fields, telemetry, prompt_sha,
                              outcome_map, *, profile, exit_code, duration_ms,
                              timed_out, credit_source, prompt_info, materials,
                              invoked_at, evidence_policy, dispatch_policy,
                              policy_meta, ttl_seconds, ttl_source):
    if fields.get('_req_ro') is not True:
        return None
    before_snap = fields.get('_before_snap')
    excludes = fields.get('_audit_excludes') or ()
    after_snap = capture_git_workspace_snapshot(root, exclude_rel_paths=excludes)
    mutated_tool = (outcome_map.get('mutating_tool_calls') or 0) > 0
    acp_incomplete = (
        isinstance(profile, Mapping)
        and profile.get('output_mode') == 'acp_envelope'
        and (outcome_map.get('tool_telemetry_source') != 'acp_client'
             or outcome_map.get('telemetry_complete') is not True)
    )
    missing_post_reply = (
        (outcome_map.get('tool_calls_count') or 0) > 0
        and outcome_map.get('post_tool_reply_present') is False
    )
    snap_diff = snapshots_content_differ(before_snap, after_snap)
    acp_verified_clean = (
        isinstance(profile, Mapping) and profile.get('output_mode') == 'acp_envelope'
        and not acp_incomplete and not mutated_tool and after_snap.get('is_git') is True
    )
    boundary = profile.get('capability_boundary') if isinstance(profile, Mapping) else None
    dec_ta = boundary.get('tool_access') if isinstance(boundary, Mapping) else None
    scratch_cwd = (
        isinstance(profile, Mapping)
        and profile.get('cwd_mode') in ('isolated_empty_temp', 'outside_repo_temp', 'temp_empty')
    )
    drift = classify_readonly_post_audit_drift(
        mutated_tool=mutated_tool,
        snap_diff=snap_diff,
        acp_verified_clean=acp_verified_clean,
        working_tree=bool(fields.get('working_tree') is True),
        readonly_fs_mediation=str(fields.get('_readonly_fs_mediation') or 'unmediated_readonly'),
        declared_tool_access=dec_ta if isinstance(dec_ta, str) else None,
        outside_repo_scratch_cwd=scratch_cwd,
    )
    raw_policy, _dp, _ttl, _src, _inv_at, completed_at = _audit_evidence_context(
        args, evidence_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at)
    common = dict(
        outcome_map=outcome_map, profile=profile, duration_ms=duration_ms,
        timed_out=timed_out, credit_source=credit_source, prompt_info=prompt_info,
        materials=materials, ttl_block=_audit_ttl_block(args, raw_policy, policy_meta),
    )
    if drift['attribution'] != 'clean':
        inv = None
        if drift['invalidate_evidence']:
            inv = _mark_readonly_workspace_mutated(root, fields, completed_at)
        elif drift['record_scoped_cooldown']:
            try:
                record_project_model_cooldown(
                    root, fields['pool'], fields['model'], reason='probe_failed',
                    now_ts=completed_at, evidence_tier='verified_readonly_invocation',
                    fingerprint=fields.get('_executor_fingerprint'),
                )
            except (ProjectCapabilityMatrixError, OSError, ValueError):
                pass
        return _emit_readonly_gate_failure(
            args, root, fields, telemetry, prompt_sha, exit_code,
            drift['status'], drift['error_code'],
            renewal_reason=drift['renewal_reason'], invalidation=inv, **common)
    if after_snap.get('ok') is not True:
        return _emit_readonly_gate_failure(
            args, root, fields, telemetry, prompt_sha, exit_code,
            'readonly_snapshot_unavailable', 'readonly_snapshot_unavailable',
            renewal_reason='readonly_snapshot_unavailable', invalidation=None, **common)
    if acp_incomplete or missing_post_reply:
        if outcome_map.get('ok') is not True:
            return None
        return _emit_readonly_gate_failure(
            args, root, fields, telemetry, prompt_sha, exit_code,
            'acp_telemetry_incomplete', 'acp_telemetry_incomplete',
            renewal_reason='acp_telemetry_incomplete', invalidation=None, **common)
    return None


def _audit_handle_model_mismatch(args, root, fields, telemetry, prompt_sha,
                                 outcome_map, *, semantic_state, exit_code,
                                 duration_ms, timed_out, observed, reply,
                                 credit_source=None, prompt_info=None,
                                 materials=None, invoked_at=None,
                                 executor_fingerprint=None,
                                 evidence_policy=None, dispatch_policy=None,
                                 policy_meta=None, ttl_seconds=None,
                                 ttl_source=None) -> tuple[dict, int]:
    raw_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at, completed_at = (
        _audit_evidence_context(args, evidence_policy, dispatch_policy,
                                ttl_seconds, ttl_source, invoked_at))
    renewal, invalidation = _post_invocation_evidence(
        root, pool=fields['pool'], model=fields['model'],
        tier='verified_readonly_invocation', outcome=outcome_map,
        semantic_state=semantic_state, verdict_ok=False,
        policy=raw_policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=executor_fingerprint)
    output_block = _audit_raw_output_block_best_effort(args, reply, root=root)
    _audit_emit_telemetry(
        args, root, fields, ok=False, semantic_state='observed_model_mismatch',
        error_code='observed_model_mismatch', timed_out=timed_out,
        duration_ms=duration_ms, audit_verdict=None,
        credit_source=credit_source, **telemetry)
    receipt = _audit_mismatch_receipt(
        args, fields, telemetry, prompt_sha, exit_code, renewal, invalidation,
        output_block, prompt_info=prompt_info, materials=materials,
        outcome_map=outcome_map)
    receipt['evidence_ttl'] = _audit_ttl_block(args, raw_policy, policy_meta)
    return receipt, 2


def _audit_evidence_result(args, root, fields, outcome_map, *, semantic_state,
                           verdict_ok, evidence_policy, dispatch_policy,
                           policy_meta, ttl_seconds, ttl_source, invoked_at,
                           executor_fingerprint):
    """Run post-invocation evidence handling and return receipt fields."""
    raw_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at, completed_at = (
        _audit_evidence_context(args, evidence_policy, dispatch_policy,
                                ttl_seconds, ttl_source, invoked_at))
    renewal, invalidation = _post_invocation_evidence(
        root, pool=fields['pool'], model=fields['model'],
        tier='verified_readonly_invocation', outcome=outcome_map,
        semantic_state=semantic_state, verdict_ok=verdict_ok,
        policy=raw_policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=executor_fingerprint)
    return renewal, invalidation, _audit_ttl_block(args, raw_policy, policy_meta)


def _audit_emit_outcome(args, root, fields, telemetry, outcome_map, reply, *,
                        semantic_state, exit_code, duration_ms, timed_out,
                        credit_source):
    """Parse the verdict for ok runs and emit exactly one outcome telemetry row."""
    verdict = None
    if exit_code == 0 and semantic_state == 'ok':
        try:
            verdict = _parse_audit_verdict(reply, fields['expected'])
        except (ValueError, TypeError):
            _audit_emit_telemetry(
                args, root, fields, ok=False, semantic_state='verdict_parse_error',
                error_code='audit_verdict_parse_failed', timed_out=timed_out,
                duration_ms=duration_ms, audit_verdict=None,
                credit_source=credit_source, **telemetry)
            raise
        _audit_emit_telemetry(
            args, root, fields, ok=True, semantic_state='ok', error_code=None,
            timed_out=timed_out, duration_ms=duration_ms, audit_verdict=verdict,
            credit_source=credit_source, **telemetry)
    else:
        code = outcome_map.get('error_code') or (
            'non_zero_exit' if exit_code not in (0, None) else 'semantic_state_not_ok')
        _audit_emit_telemetry(
            args, root, fields, ok=False, semantic_state=semantic_state,
            error_code=code, timed_out=timed_out, duration_ms=duration_ms,
            audit_verdict=None, credit_source=credit_source, **telemetry)
    return verdict


def _audit_finish_receipt(args, root, fields, telemetry, prompt_sha, outcome_map,
                          semantic_state, exit_code, reply, verdict,
                          raw_path, raw_bytes, raw_sha, *,
                          prompt_info=None, materials=None,
                          evidence_renewal=None, evidence_invalidation=None,
                          profile=None) -> tuple[dict, int]:
    family = telemetry['family']
    executed_seat = {
        'role': fields['role'], 'pool': fields['pool'], 'model_id': fields['model'],
        'family': family, 'tier': fields.get('tier', 'tier_s1'),
        'profile_id': encode_model_key(fields['pool'], fields['model']),
    }
    if ADVISORY_ROLE_RE.match(fields['role']):
        executed_seat['voting_weight'] = 0
        executed_seat['advisory_only'] = True
    prompt_record_value = (
        dict(prompt_info) if isinstance(prompt_info, Mapping)
        else {'task_file': str(args.task_file), 'sha256': prompt_sha})
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'dispatched',
        'prompt': prompt_record_value,
        'execution': {'exit_code': exit_code, 'semantic_state': semantic_state,
                      'executed_seat': executed_seat,
                      **_audit_execution_diagnostics(outcome_map, profile)},
        'output': {'file': _repo_rel_if_confined(raw_path, root), 'bytes': len(raw_bytes), 'sha256': raw_sha},
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
    }
    if isinstance(evidence_renewal, Mapping):
        receipt['evidence_renewal'] = dict(evidence_renewal)
    if isinstance(evidence_invalidation, Mapping):
        receipt['evidence_invalidation'] = dict(evidence_invalidation)
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    try:
        _write_wp_audit_receipt(
            args, root, fields, family, telemetry['digest'],
            prompt_sha, raw_path, raw_sha, executed_seat, verdict,
            dispatch_id=telemetry.get('dispatch_id'),
            attempt_index=telemetry.get('attempt_index', 1),
            logical_audit_id=telemetry.get('logical_audit_id'),
            wave_id=telemetry.get('wave_id'))
    except OSError as err:
        if isinstance(receipt.get('evidence_renewal'), Mapping):
            setattr(err, 'evidence_renewal', dict(receipt['evidence_renewal']))
        if isinstance(receipt.get('evidence_invalidation'), Mapping):
            setattr(err, 'evidence_invalidation',
                    dict(receipt['evidence_invalidation']))
        raise
    return receipt, 0 if (semantic_state == 'ok' and exit_code == 0) else 2
