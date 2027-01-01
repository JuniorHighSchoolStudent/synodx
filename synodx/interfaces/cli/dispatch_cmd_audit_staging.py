"""Extracted submodule ``dispatch_cmd_audit_staging`` from ``dispatch_command.py``."""

import copy
import hashlib
import json
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_effective_dispatch_ttl,
    with_dispatch_evidence_defaults,
)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError,
    resolve_sensitive_read_isolation,
    validate_readonly_tool_access,
)
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes, write_reply
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    encode_model_key,
    record_project_model_cooldown,
)

from synodx.interfaces.cli.dispatch_cmd_constants import _RECEIPT_SCHEMA, _relative_path
from synodx.interfaces.cli.dispatch_cmd_holds import _effective_ts
from synodx.interfaces.cli.dispatch_cmd_local_targets import (
    _repo_rel_if_confined,
    _resolve_safe_local_target,
)
from synodx.interfaces.cli.dispatch_cmd_audit_seats import (
    _atomic_write_file_bytes,
    _publish_with_archive_lock,
)
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_timed_out


def _audit_failover_record(attempt_idx: int, dispatch_id: str | None, fields,
                           family: str, profile, receipt, error_code: str | None) -> dict:
    diag = _audit_profile_diagnostics(profile)
    rec = receipt if isinstance(receipt, Mapping) else {}
    out = rec.get('output') if isinstance(rec, Mapping) else None
    out_sha = out.get('sha256') if isinstance(out, Mapping) else None
    execution = rec.get('execution') if isinstance(rec, Mapping) else None
    duration_ms = (execution.get('duration_ms')
                   if isinstance(execution, Mapping) else None)
    status = (receipt.get('status') if isinstance(receipt, Mapping) else None) or 'failed'
    if status == 'dispatched':
        status = 'failed'
    return {
        'attempt': attempt_idx, 'attempt_index': attempt_idx,
        'dispatch_id': dispatch_id,
        'pool': fields['pool'], 'model': fields['model'],
        'model_id': fields['model'], 'family': family,
        'tool_access': diag.get('tool_access'), 'error_code': error_code,
        'duration_ms': duration_ms,
        'output_sha256': out_sha, 'status': status,
        **{k: execution[k] for k in ('upstream_error', 'fault_kind', 'stop_reason',
                                      'qualified_stop_proven', 'quota_isolation')
           if isinstance(execution, Mapping) and k in execution},
    }


def _audit_staged_args(args, staging_dir: Path | None, attempt_idx: int):
    if staging_dir is None:
        return args, None, None
    staged = copy.copy(args)
    staged_raw = staging_dir / f'attempt-{attempt_idx}.raw.txt'
    staged_wp = staging_dir / f'attempt-{attempt_idx}.wp.json'
    staged.raw_output = staged_raw
    staged.wp_audit_receipt = staged_wp
    return staged, staged_raw, staged_wp


def _publish_staged_audit_files(args, root: Path, staged_raw: Path | None,
                                staged_wp: Path | None, receipt: dict) -> None:
    _publish_with_archive_lock(
        root,
        (getattr(args, 'raw_output', None), getattr(args, 'wp_audit_receipt', None),
         getattr(args, 'receipt', None)),
        lambda: _publish_staged_audit_files_locked(args, root, staged_raw, staged_wp, receipt))


def _publish_staged_audit_files_locked(args, root: Path, staged_raw: Path | None,
                                       staged_wp: Path | None, receipt: dict) -> None:
    if staged_raw is None:
        return
    raw_data: bytes | None = None
    final_raw = Path(args.raw_output)
    if staged_raw.is_file():
        raw_data = staged_raw.read_bytes()
        _atomic_write_file_bytes(final_raw, raw_data)
        if isinstance(receipt.get('output'), dict):
            receipt['output']['file'] = _repo_rel_if_confined(final_raw, root)
    if staged_wp is not None and staged_wp.is_file():
        wp_data = json.loads(staged_wp.read_text(encoding='utf-8'))
        if isinstance(wp_data, dict):
            wp_data['raw_receipt_path'] = _relative_path(final_raw, root)
            if raw_data is not None:
                wp_data['raw_receipt_sha256'] = hashlib.sha256(raw_data).hexdigest()
            receipt_path = getattr(args, 'receipt', None)
            wp_data['audit_dispatch_receipt_path'] = (
                _relative_path(receipt_path, root) if receipt_path is not None else None)
            _atomic_write_file_bytes(Path(args.wp_audit_receipt), dump_json_bytes(wp_data))
        else:
            _atomic_write_file_bytes(Path(args.wp_audit_receipt), staged_wp.read_bytes())


def _audit_stable_attempt_id(attempt_args) -> str:
    """Return a stable attempt id, caching first generation for replay dedup."""
    cached = getattr(attempt_args, '_audit_attempt_id', None)
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    caller = getattr(attempt_args, 'attempt_id', None)
    attempt_id = (caller.strip() if isinstance(caller, str) and caller.strip()
                  else str(uuid.uuid4()))
    try:
        setattr(attempt_args, '_audit_attempt_id', attempt_id)
    except (AttributeError, TypeError):
        pass
    return attempt_id


def _audit_finish_ms(started_at_ms):
    if started_at_ms is None:
        return None
    return max(started_at_ms, int(time.time() * 1000))


def _stamp_audit_receipt_identity(receipt, telemetry):
    if not isinstance(receipt, dict):
        return receipt
    for key in ('dispatch_id', 'attempt_index'):
        value = telemetry.get(key)
        if value is not None:
            receipt[key] = value
    for key in ('logical_audit_id', 'wave_id'):
        value = telemetry.get(key)
        if value:
            receipt[key] = value
    return receipt


def _audit_first_attempt_index(args) -> int:
    raw = getattr(args, 'attempt_index', None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return 1


def _record_audit_failover(root, fields, family, profile, receipt,
                           outcome_map, launch_err, exclude_profiles,
                           failover_attempts, attempt_idx, dispatch_id) -> None:
    exclude_profiles.add(encode_model_key(fields['pool'], fields['model']))
    err_code = (type(launch_err).__name__ if launch_err is not None
                else outcome_map.get('error_code'))
    try:
        record_project_model_cooldown(
            root, fields['pool'], fields['model'],
            reason='timeout' if _audit_timed_out(outcome_map) else 'consecutive_failures',
            now_ts=int(time.time()))
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        pass
    failover_attempts.append(_audit_failover_record(
        attempt_idx, dispatch_id, fields, family, profile, receipt, err_code))


def _stamp_staged_wp_audit_receipt(staged_wp, *, dispatch_id, attempt_index,
                                   logical_audit_id, wave_id,
                                   failover_attempts) -> None:
    if staged_wp is None or not staged_wp.is_file():
        return
    try:
        data = json.loads(staged_wp.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    data['dispatch_id'] = dispatch_id
    data['attempt_index'] = attempt_index
    if logical_audit_id:
        data['logical_audit_id'] = logical_audit_id
    if wave_id:
        data['wave_id'] = wave_id
    if failover_attempts:
        data['failover_attempts'] = list(failover_attempts)
    _atomic_write_file_bytes(staged_wp, dump_json_bytes(data))


def _attach_audit_physical_identity(exc: BaseException, telemetry: Mapping) -> None:
    """Carry the emitted telemetry identity on a re-raised executor exception."""
    try:
        exc._audit_physical_identity = {
            'dispatch_id': telemetry.get('dispatch_id'),
            'attempt_index': telemetry.get('attempt_index'),
            'attempt_started_ts_ms': telemetry.get('started_at_ms'),
            'attempt_finished_ts_ms': telemetry.get('finished_at_ms'),
        }
    except (AttributeError, TypeError):
        pass


def _audit_evidence_context(args, evidence_policy, dispatch_policy, ttl_seconds,
                            ttl_source, invoked_at):
    raw_policy = evidence_policy if isinstance(evidence_policy, Mapping) else None
    if not isinstance(dispatch_policy, Mapping):
        dispatch_policy, _meta = with_dispatch_evidence_defaults(
            raw_policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    if ttl_seconds is None or ttl_source is None:
        ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
            getattr(args, 'evidence_ttl_seconds', None), raw_policy or {},
            'verified_readonly_invocation')
    if invoked_at is None:
        invoked_at = _effective_ts(args)
    completed_at = _effective_ts(args, min_ts=invoked_at)
    return (raw_policy, dispatch_policy, ttl_seconds, ttl_source,
            invoked_at, completed_at)


def _audit_ttl_block(args, raw_policy, policy_meta) -> dict:
    meta = policy_meta if isinstance(policy_meta, Mapping) else {}
    if not meta:
        _, meta = with_dispatch_evidence_defaults(
            raw_policy or {},
            cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    return {
        'cli_arg_seconds': getattr(args, 'evidence_ttl_seconds', None),
        'config_ttl_seconds': (raw_policy.get('ttl_seconds')
                               if isinstance(raw_policy, Mapping) else None),
        'effective_ttl_seconds': meta.get('effective_ttl_seconds'),
        'source': meta.get('ttl_source'),
    }


def _audit_raw_output_block_best_effort(args, reply, root=None) -> dict | None:
    try:
        raw_path, raw_bytes, raw_sha = _save_audit_raw_output(args, reply)
    except OSError:
        return None
    eff_root = root if root is not None else getattr(args, 'project_root', None)
    file_label = (_repo_rel_if_confined(raw_path, eff_root)
                  if eff_root is not None else str(raw_path))
    return {'file': file_label, 'bytes': len(raw_bytes), 'sha256': raw_sha}


def _audit_profile_diagnostics(profile: Mapping | None) -> dict:
    if not isinstance(profile, Mapping):
        return {}
    diag = {}
    try:
        diag['tool_access'] = validate_readonly_tool_access(profile)
    except DispatchProfileError:
        diag['tool_access'] = 'invalid'
    try:
        diag['sensitive_read_isolation'] = resolve_sensitive_read_isolation(profile)
    except DispatchProfileError:
        diag['sensitive_read_isolation'] = 'invalid'
    return diag


def _audit_execution_diagnostics(outcome_map: Mapping | None,
                                 profile: Mapping | None = None) -> dict:
    """Extract non-null diagnostic fields from an audit outcome for receipts."""
    diag = _audit_profile_diagnostics(profile)
    if not isinstance(outcome_map, Mapping):
        return diag
    fields = (
        'error_code', 'duration_ms', 'stderr_excerpt', 'stall_reason',
        'liveness_mode', 'killed_tree', 'qualified_stop_proven',
        'last_activity_age_sec', 'observed_model_id', 'fault_kind',
        'retryable', 'stop_reason', 'upstream_error', 'quota_isolation',
    )
    for key in fields:
        if key in outcome_map and outcome_map[key] is not None:
            diag[key] = outcome_map[key]
    return diag


def _audit_mismatch_receipt(args, fields, telemetry, prompt_sha, exit_code,
                            renewal, invalidation, output_block, *,
                            prompt_info=None, materials=None,
                            outcome_map=None) -> dict:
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
    diag = _audit_execution_diagnostics(outcome_map)
    exec_block = {
        **diag,
        'exit_code': exit_code,
        'semantic_state': 'observed_model_mismatch',
        'error_code': 'observed_model_mismatch',
        'executed_seat': executed_seat,
    }
    if diag.get('error_code') and diag.get('error_code') != 'observed_model_mismatch':
        exec_block['executor_error_code'] = diag['error_code']
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'observed_model_mismatch',
        'prompt': prompt_record_value,
        'execution': exec_block,
        'output': output_block,
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
        'evidence_renewal': renewal,
    }
    if invalidation is not None:
        receipt['evidence_invalidation'] = {
            **invalidation, 'pool': fields['pool'], 'model': fields['model']}
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    return receipt


def _save_audit_raw_output(args, reply: str) -> tuple[Path, bytes, str]:
    _resolve_safe_local_target(args.raw_output)
    raw_path = Path(args.raw_output)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    _publish_with_archive_lock(
        getattr(args, 'project_root', None), (raw_path,),
        lambda: write_reply(raw_path, reply))
    raw_bytes = raw_path.read_bytes()
    return raw_path, raw_bytes, hashlib.sha256(raw_bytes).hexdigest()


def quota_replacement(args, fields, outcome, receipt, effective, staged_args):
    """Return a new auto-selection request only for an unpublished, stopped read-only failure."""
    from synodx.interfaces.cli.dispatch_working_tree_retry import _auxiliary_has_verdict, _has_governance_violation
    from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_credit_multiplier
    from synodx.orchestration.dispatch.dispatch_plan_draft import quota_retry_limit

    if (not isinstance(outcome, Mapping) or not isinstance(receipt, Mapping)
            or receipt.get('status') in ('model_identity_mismatch', 'readonly_violation', 'governance_violation')
            or outcome.get('qualified_stop_proven') is not True or outcome.get('cancelled')
            or outcome.get('mutating_tool_calls') or outcome.get('ok') is True
            or outcome.get('telemetry_complete') is False
            or outcome.get('denied_mutating_tool_calls') or outcome.get('denied_sensitive_read_calls')
            or (receipt.get('execution') or {}).get('semantic_state') == 'observed_model_mismatch'
            or outcome.get('error_code') in ('acp_telemetry_invalid', 'acp_telemetry_incomplete')
            or _has_governance_violation(receipt, args) or _auxiliary_has_verdict(staged_args)
            or (outcome.get('quota_isolation') or {}).get('state') == 'persistence_failed'):
        return None
    retry = copy.copy(args)
    retry.audit_seat_model = retry.audit_seat_pool = None
    retry._failed_audit_pools = set(getattr(args, '_failed_audit_pools', ())) | {fields['pool']}
    retry._audit_attempt_id = retry.attempt_id = None
    cost = _audit_credit_multiplier(effective, fields, getattr(args, "_audit_public_prior", None))
    limit = getattr(args, 'max_credit_multiplier', None)
    retry.max_credit_multiplier = quota_retry_limit(cost, limit)
    return retry


def retry_selection_view(args, config_view, executors):
    """Filter before probing. Existing role, capability and author exclusions still apply."""
    failed = getattr(args, '_failed_audit_pools', None)
    selection = config_view.get('selection_policy') or {}
    if not failed:
        return selection, executors
    tiers = getattr(args, '_effective_audit_role_min_tiers', None)
    if tiers:
        selection = dict(selection, audit_role_min_tiers=dict(tiers))
    return selection, [row for row in executors if row.get('pool') and row['pool'] not in failed]

def reserve_retry_family(guard, authors, select, budget):
    """Reserve only a unique family; no I/O under the lock or repeated physical execution."""
    if not guard:
        return select(authors)
    lock, used = guard
    with lock:
        reserved = set(used)
    while True:
        exclusions = set(authors['formal_exclude_families']) | reserved
        row = select(dict(authors, formal_exclude_families=exclusions))
        fields, _, family = row[:3]
        with lock:
            if family not in used and family not in exclusions:
                used.add(family)
                return row
            new = used.difference(reserved)
        if budget is not None and (key := fields.get('_overflow_budget_key')):
            budget.release(key)
        if not new or family in exclusions:
            raise ValueError('audit_retry_family_conflict')
        reserved.update(new)
