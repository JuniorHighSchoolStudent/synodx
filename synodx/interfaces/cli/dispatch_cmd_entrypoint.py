"""Extracted submodule ``dispatch_cmd_entrypoint`` from ``dispatch_command.py``."""

import copy
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes, load_task_prompt
from synodx.orchestration.dispatch.working_tree_audit import reject_working_tree_output_collision
from synodx.interfaces.cli.cli_dispatch_parser import (
    _parse_cli_write_set,
    _validate_execution_claim_args,
)
from synodx.interfaces.cli.dispatch_cmd_constants import (
    _ERRORS,
    _RECEIPT_SCHEMA,
    _extract_packaged_write_set,
)
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.watchdog.dispatch_diagnostics_offload import (
    SchedulingEvidenceBudgetError,
    compact_dispatch_receipt_diagnostics,
)
from synodx.interfaces.cli.dispatch_cmd_plan_binding import _scheduling_decision
from synodx.interfaces.cli.dispatch_cmd_local_targets import (
    _merged_dispatch_materials,
    _repo_rel_if_confined,
    _resolve_actual_read_path,
    _resolve_safe_local_target,
)
from synodx.interfaces.cli.dispatch_cmd_plan_draft import _run_plan_draft_command
from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_core import _dispatch
from synodx.interfaces.cli.dispatch_working_tree_runner import (
    run_working_tree_audit_quorum,
)
from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_ext import _audit_request_fields
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import (
    _audit_author_context,
    _audit_capability_policy,
    _audit_overflow_budget,
    _audit_seat_tier,
)
from synodx.interfaces.cli.dispatch_cmd_audit_seats import (
    _atomic_write_file_bytes,
    _audit_seat_requirement,
    _retry_context,
    _publish_with_archive_lock,
)
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import (
    _audit_pricing_bundle,
    _audit_telemetry_setup,
    _emit_audit_raw_output_write_failed,
)
from synodx.interfaces.cli.dispatch_cmd_advisory_bridge import (
    _audit_can_failover,
    _audit_config_view,
    _dispatch_host_native_advisory_bridge,
)
from synodx.interfaces.cli.dispatch_cmd_audit_staging import (
    _audit_first_attempt_index,
    _audit_stable_attempt_id,
    _audit_staged_args,
    _publish_staged_audit_files,
    _record_audit_failover,
    quota_replacement, reserve_retry_family,
    _stamp_staged_wp_audit_receipt,
)
from synodx.interfaces.cli.dispatch_cmd_audit_runner import (
    _attach_audit_receipt_metadata,
    _resolve_audit_attempt_context,
    _run_audit_single_attempt,
)
from synodx.interfaces.cli.dispatch_working_tree_promotion import _OVERFLOW_POLICY_BLOCKED_CODES


class _TriStateSpawnLatch:
    """Monotonic tri-state spawn witness across failover attempts in one seat dispatch."""

    def __init__(self, audit_state: dict | None = None) -> None:
        self._any_true = False
        self._all_false = True
        self._audit_state = audit_state

    def observe(self, val: object) -> bool | None:
        if val is True:
            self._any_true, self._all_false = True, False
        elif val is not False:
            self._all_false = False
        eff = True if self._any_true else (False if self._all_false else None)
        if isinstance(self._audit_state, dict):
            self._audit_state['process_spawned'] = eff
        return eff

    def value(self) -> bool | None:
        return True if self._any_true else (False if self._all_false else None)

    def stamp_error(self, err: Exception, *, default_val: bool | None = None) -> Exception:
        raw = getattr(err, '_process_spawned', default_val)
        err._process_spawned = self.observe(raw if type(raw) is bool else default_val)
        return err


def _prepare_attempt_staging(
    args, root: Path, config_view, effective, fields, family, digest,
    attempt_start_ts: int, staging_dir: Path | None, attempt_idx: int, frozen_pricing_bundle,
):
    try:
        _resolve_safe_local_target(args.raw_output)
    except OSError:
        telemetry, credit_source, _ = _audit_telemetry_setup(
            root, args, config_view, effective, fields, family, digest,
            attempt_start_ts, pricing_bundle=frozen_pricing_bundle)
        _emit_audit_raw_output_write_failed(
            args, root, fields, telemetry, credit_source, timed_out=False, duration_ms=0)
        raise
    return _audit_staged_args(args, staging_dir, attempt_idx)


def _can_reassign(args, mode, outcome, receipt, code, policy, fields, effective, attempt_args):
    if mode == 'explicit' and not getattr(args, '_auto_preallocated_pool', False):
        return None
    if not _audit_can_failover(receipt, code, outcome, 'auto', policy):
        return None
    from synodx.runtime.evidence.capability_evidence_ledger import detect_quota_or_billing_fault
    if detect_quota_or_billing_fault(outcome):
        if mode != 'auto' and not getattr(args, '_auto_preallocated_pool', False):
            return None
        return quota_replacement(args, fields, outcome, receipt, effective, attempt_args)
    return args if mode != 'explicit' else None


def _dispatch_audit(args) -> tuple[dict, int]:
    if getattr(args, 'advisory_bridge_raw', None) is not None:
        return _dispatch_host_native_advisory_bridge(args)
    root, base_fields, view, auth, requirement, policy, mode, retries = _audit_setup(args)
    return _run_audit_attempts(args, root, base_fields, view, auth, requirement, policy, mode, retries)


def _audit_setup(args):
    root = (Path(args.project_root).resolve() if Path(args.project_root).exists()
            else Path(args.project_root))
    base_fields = _audit_request_fields(args)
    for key in ('logical_audit_id', 'wave_id'):
        value = getattr(args, key, None)
        if value:
            base_fields[key] = value
    config_view = _audit_config_view(root, args)
    effective = config_view['effective']
    author_ctx = _audit_author_context(args)
    seat_req = _audit_seat_requirement(args, effective, base_fields)
    tier_mode = _audit_seat_tier(base_fields)
    audit_policy = _audit_capability_policy(effective)
    max_retries = (int(audit_policy.get('audit_max_failover_attempts', 1))
                   if ((tier_mode != 'explicit' or getattr(args, '_auto_preallocated_pool', False))
                       and audit_policy.get('audit_auto_failover_enabled', True))
                   else 0)
    return root, base_fields, config_view, author_ctx, seat_req, audit_policy, tier_mode, max_retries


def _attempt_clock(args):
    started_ms = int(time.time() * 1000)
    supplied = getattr(args, "now_ts", None)
    return started_ms, int(supplied) if supplied is not None else started_ms // 1000


def _run_audit_attempts(args, root, base_fields, config_view, author_ctx, seat_req,
                        audit_policy, tier_mode, max_retries):
    effective = config_view['effective']
    overflow_budget = _audit_overflow_budget(args, effective)
    digest = compute_effective_governance_policy_digest(effective)
    actual_task = (_resolve_actual_read_path(args.task_file, root)
                   if args.task_file is not None else None)
    task_label = (_repo_rel_if_confined(actual_task, root)
                  if actual_task is not None else None)
    exclude_profiles: set[str] = set()
    failover_attempts: list[dict] = []
    tmp_ctx = tempfile.TemporaryDirectory(prefix='coop-audit-attempts-') if max_retries > 0 else None
    staging_dir = Path(tmp_ctx.name) if tmp_ctx is not None else None
    start_attempt_index = _audit_first_attempt_index(args)
    spawn_latch = _TriStateSpawnLatch(getattr(args, '_audit_execution_state', None))
    try:
        frozen_pricing_bundle = _audit_pricing_bundle(root, config_view)
        args = copy.copy(args)
        args._audit_public_prior = (frozen_pricing_bundle or {}).get("public_prior")
        previous = None
        for local_idx in range(1, max_retries + 2):
            attempt_idx = start_attempt_index + local_idx - 1
            attempt_started_at_ms, attempt_start_ts = _attempt_clock(args)
            task_prompt = load_task_prompt(actual_task) if actual_task is not None else ''
            merged_materials = _merged_dispatch_materials(
                getattr(args, 'inline_file', []) or [], root, ())
            def select(authors):
                row = _resolve_audit_attempt_context(
                    root, args, config_view, effective, base_fields, seat_req,
                    authors, tier_mode, attempt_start_ts, exclude_profiles,
                    task_prompt, merged_materials, overflow_budget)
                if previous:
                    _retry_context(args, row[0], row[2], base_fields.get('working_tree_anchor'), root, config_view)
                return row

            try:
                guard = getattr(args, '_retry_families', None) if previous else None
                fields, eff_req, family, profile, prompt, materials, pkg_summary, rerouted = (
                    reserve_retry_family(guard, author_ctx, select, overflow_budget))
            except Exception as sel_err:
                if previous is not None:
                    original, old, status, raw, wp, old_req, package, route = previous
                    _publish_staged_audit_files(original, root, raw, wp, old)
                    _attach_audit_receipt_metadata(old, old_req, author_ctx, package, failover_attempts, route)
                    old['replacement_hold'] = getattr(sel_err, 'code', None) or type(sel_err).__name__
                    old['used_failover_attempts'] = local_idx - 2
                    return old, status
                raise spawn_latch.stamp_error(sel_err) from None
            seat_req = eff_req
            ov_key = fields.get('_overflow_budget_key')
            try:
                attempt_args, staged_raw, staged_wp = _prepare_attempt_staging(
                    args, root, config_view, effective, fields, family, digest,
                    attempt_start_ts, staging_dir, attempt_idx, frozen_pricing_bundle)
            except Exception as pre_err:
                if ov_key:
                    overflow_budget.release(ov_key)
                raise spawn_latch.stamp_error(pre_err, default_val=False) from None
            receipt, code, outcome_map, launch_err, disp_id = _run_audit_single_attempt(
                attempt_args, root, config_view, effective, digest, fields, family,
                profile, prompt, materials, task_label, attempt_start_ts,
                attempt_idx=attempt_idx, attempt_started_at_ms=attempt_started_at_ms,
                logical_audit_id=fields.get('logical_audit_id'),
                wave_id=fields.get('wave_id'),
                pricing_bundle=frozen_pricing_bundle)
            raw_ps = outcome_map.get('process_spawned') if isinstance(outcome_map, dict) else None
            spawn_latch.observe(raw_ps if type(raw_ps) is bool else (True if code == 0 and launch_err is None else None))
            # Attempt numbers identify physical runs; the local budget counts switches.
            retry = (_can_reassign(args, tier_mode, outcome_map, receipt, code, audit_policy,
                                   fields, effective, attempt_args) if local_idx <= max_retries else None)
            if retry is not None:
                _record_audit_failover(
                    root, fields, family, profile, receipt, outcome_map,
                    launch_err, exclude_profiles, failover_attempts,
                    attempt_idx, disp_id)
                if retry is not args:
                    previous = (args, receipt, code, staged_raw, staged_wp, seat_req, pkg_summary, rerouted)
                    args, tier_mode = retry, 'auto'
                    base_fields = dict(base_fields, pool=None, model=None)
                continue
            if launch_err is not None:
                launch_err._process_spawned = spawn_latch.value()
                raise launch_err
            _stamp_staged_wp_audit_receipt(
                staged_wp, dispatch_id=disp_id, attempt_index=attempt_idx,
                logical_audit_id=fields.get('logical_audit_id'),
                wave_id=fields.get('wave_id'),
                failover_attempts=failover_attempts)
            _publish_staged_audit_files(args, root, staged_raw, staged_wp, receipt)
            _attach_audit_receipt_metadata(
                receipt, seat_req, author_ctx, pkg_summary, failover_attempts, rerouted)
            if isinstance(receipt, dict):
                receipt['process_spawned'] = spawn_latch.value()
                if failover_attempts:
                    receipt['used_failover_attempts'] = len(failover_attempts)
            return receipt, code
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    raise spawn_latch.stamp_error(ValueError('audit_seat_unavailable'))


def execute_dispatch_subcommand(args) -> int:
    audit_state = None
    if getattr(args, 'audit_exec_seat', None) is not None:
        audit_state = {'attempt_id': _audit_stable_attempt_id(copy.copy(args)),
                       'process_spawned': None}
        args._audit_execution_state = audit_state
    suppress_receipt = False
    has_ws_scope = bool(getattr(args, 'working_tree_audit', False) or getattr(args, 'working_tree', False)
                        or getattr(args, 'ephemeral_worktree', False) or getattr(args, 'write_set', None))
    collision_checked = not has_ws_scope
    try:
        if has_ws_scope:
            raw_root = getattr(args, 'project_root', '.') or '.'
            e_root = Path(raw_root).resolve() if Path(raw_root).exists() else Path(raw_root)
            raw_toks = ([t.strip().replace('\\', '/') for t in (getattr(args, 'write_set', None) or ()) if isinstance(t, str) and t.strip()]
                        if getattr(args, '_structured_write_set', False)
                        else [t.strip().replace('\\', '/') for item in (getattr(args, 'write_set', None) or ())
                              if isinstance(item, str) for t in item.split(',') if t.strip()])
            if raw_toks:
                reject_working_tree_output_collision(
                    e_root, raw_toks, getattr(args, 'receipt', None), getattr(args, 'output', None),
                    getattr(args, 'raw_output', None), getattr(args, 'wp_audit_receipt', None))
            e_ws = _parse_cli_write_set(args)
            if not e_ws and getattr(args, 'task_file', None) is not None and Path(args.task_file).is_file():
                e_ws = _extract_packaged_write_set(load_task_prompt(Path(args.task_file)))
            if e_ws:
                reject_working_tree_output_collision(
                    e_root, e_ws, getattr(args, 'receipt', None), getattr(args, 'output', None),
                    getattr(args, 'raw_output', None), getattr(args, 'wp_audit_receipt', None))
            collision_checked = True
        _validate_execution_claim_args(args)
        if getattr(args, 'wave_manifest', None) is not None:
            from synodx.interfaces.cli.dispatch_wave_manifest import run_wave_manifest_dispatch
            receipt, code = run_wave_manifest_dispatch(args)
            collision_checked = True
        elif getattr(args, 'working_tree_audit', False):
            receipt, code = run_working_tree_audit_quorum(args, _dispatch_audit)
        elif getattr(args, 'plan_draft', False):
            receipt, code = _run_plan_draft_command(args)
        elif getattr(args, 'audit_exec_seat', None) is not None or getattr(args, 'working_tree', False):
            receipt, code = _dispatch_audit(args)
        else:
            receipt, code = _dispatch(args)
    except _ERRORS as error:
        suppress_receipt = (
            bool(getattr(error, 'suppress_receipt_write', False))
            or bool(getattr(args, 'wave_dry_run', False))
            or not collision_checked
        )
        err_code = getattr(error, 'code', None) or str(error)[:200]
        raw_err_ps = getattr(error, '_process_spawned', None)
        state_ps = audit_state['process_spawned'] if isinstance(audit_state, Mapping) else None
        eff_ps = (
            True if (state_ps is True or raw_err_ps is True)
            else False if raw_err_ps is False
            else state_ps if type(state_ps) is bool else None
        )
        is_overflow_hold = err_code in _OVERFLOW_POLICY_BLOCKED_CODES and eff_ps is False
        status_val = 'hold' if is_overflow_hold else 'invalid_dispatch_request'
        receipt = {
            'schema': _RECEIPT_SCHEMA, 'status': status_val,
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
            'code': err_code, 'message': str(error)[:400],
            'scheduling_decision': _scheduling_decision(status_val, {}, None),
        }
        if audit_state is not None or type(eff_ps) is bool:
            receipt['process_spawned'] = eff_ps
        renewal = getattr(error, 'evidence_renewal', None)
        if isinstance(renewal, Mapping):
            receipt['evidence_renewal'] = dict(renewal)
        invalidation = getattr(error, 'evidence_invalidation', None)
        if isinstance(invalidation, Mapping):
            receipt['evidence_invalidation'] = dict(invalidation)
        if getattr(error, 'packaged_context_overflow', False):
            receipt['packaged_context_overflow'] = True
        code = 1 if is_overflow_hold else 2
    if audit_state is not None:
        receipt.setdefault('attempt_id', audit_state['attempt_id'])
        receipt.setdefault('process_spawned', audit_state['process_spawned'])
    try:
        receipt = _compact_receipt_diagnostics(receipt, getattr(args, 'project_root', None))
    except SchedulingEvidenceBudgetError as exc:
        receipt['scheduling_evidence_error'] = str(exc)
        receipt['status'] = 'failed'
        code = 2 if code == 0 else code
    _emit(receipt, None if suppress_receipt else args.receipt, root=getattr(args, 'project_root', None))
    return code


def _compact_receipt_diagnostics(receipt, root):
    """在 ``_emit`` 前治理等价分流大回执；非法 id/不可解析 root 保持原样内联。"""
    dispatch_id = receipt.get('dispatch_id') if isinstance(receipt, Mapping) else None
    if not isinstance(dispatch_id, str) or not dispatch_id.strip() or root is None:
        return receipt
    try:
        runtime_root = resolve_project_runtime_dir(root)
        return compact_dispatch_receipt_diagnostics(
            receipt, runtime_root=runtime_root, decision_id=dispatch_id,
            inline_threshold_bytes=16384)
    except SchedulingEvidenceBudgetError:
        raise
    except (OSError, ValueError):
        return receipt


def _emit(receipt, receipt_path, root=None) -> None:
    payload = dump_json_bytes(receipt)
    if receipt_path is not None:
        target = Path(receipt_path)
        _publish_with_archive_lock(root, (target,),
                                   lambda: _atomic_write_file_bytes(target, payload))
    stream = getattr(sys.stdout, 'buffer', None)
    if stream is not None:
        stream.write(payload)
        stream.flush()
    else:
        sys.stdout.write(payload.decode('utf-8'))
