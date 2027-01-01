"""Bounded pre-launch evidence retries for a single working-tree audit seat."""
from collections.abc import Callable, Mapping
from pathlib import Path

from synodx.interfaces.cli.dispatch_cmd_audit_seats import _atomic_write_file_bytes
from synodx.interfaces.cli.dispatch_working_tree_scope import _probed_used
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError


_COLD_START_SELECTION_ERRORS = frozenset({
    'audit_seat_unavailable', 'no_eligible_audit_candidate', 'insufficient_cross_family_audit_pool',
    'audit_readonly_evidence_missing', 'audit_readonly_repo_evidence_missing',
})


def _invoke_seat_with_cold_start_retry(seat_args, dispatch_audit_fn: Callable, *, max_probe_rounds: int = 3) -> tuple[dict, int]:
    last_err: Exception | None = None
    pb_state = getattr(seat_args, '_probe_budget_state', None)
    any_true, all_false = False, True
    for _round in range(max_probe_rounds):
        if isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
            seat_args.probe_budget = max(0, int(pb_state['remaining']))
        before_cnt = len(pb_state.get('probed_keys') or ()) if isinstance(pb_state, dict) else 0
        try:
            rec, code = dispatch_audit_fn(seat_args)
            rec_ps = rec.get('process_spawned') if isinstance(rec, Mapping) else None
            if rec_ps is True or code == 0:
                any_true, all_false = True, False
            elif rec_ps is not False:
                all_false = False
            if isinstance(pb_state, dict) and pb_state.get('remaining') is not None and isinstance(rec, Mapping):
                after_cnt = len(pb_state.get('probed_keys') or ())
                if after_cnt == before_cnt:
                    used = _probed_used(((rec.get('scheduling_decision') or {}).get('probe_budget') or {}))
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - used)
            rec_out = dict(rec) if isinstance(rec, Mapping) else rec
            if isinstance(rec_out, dict):
                rec_out['process_spawned'] = True if any_true else (False if all_false else None)
            rec_target = getattr(seat_args, 'receipt', None)
            if rec_target is not None and isinstance(rec_out, Mapping):
                _atomic_write_file_bytes(Path(rec_target), dump_json_bytes(dict(rec_out)))
            return rec_out, code
        except (ValueError, DispatchProfileError) as err:
            last_err = err
            err_ps = getattr(err, '_process_spawned', None)
            if err_ps is True:
                any_true, all_false = True, False
            elif err_ps is not False:
                all_false = False
            err_s = str(err)
            if err_s in _COLD_START_SELECTION_ERRORS and isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
                if len(pb_state.get('probed_keys') or ()) == before_cnt and int(pb_state['remaining']) > 0:
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - 1)
            if err_s not in _COLD_START_SELECTION_ERRORS and not (_round == 0 and err_s in ('audit_verdict_invalid', 'audit_verdict_missing')):
                break
    code_str = (getattr(last_err, 'code', None) or str(last_err)) if last_err is not None else 'audit_seat_failed'
    is_hold = code_str in _COLD_START_SELECTION_ERRORS or code_str in (
        'overflow_to_readonly_repo_blocked', 'overflow_unmediated_readonly_blocked',
    )
    agg_ps = True if any_true else (False if all_false else None)
    return {'status': 'hold' if is_hold else 'failed', 'code': code_str, 'process_spawned': agg_ps}, (1 if is_hold else 2)
