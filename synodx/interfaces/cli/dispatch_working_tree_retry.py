"""Bounded pre-launch retries and confirmed-exit recovery for a working-tree audit seat."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

from synodx.interfaces.cli.dispatch_cmd_audit_seats import _atomic_write_file_bytes
from synodx.interfaces.cli.dispatch_working_tree_scope import _probed_used
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.policy.config.layered_config_manager import load_effective_config

_COLD_START_SELECTION_ERRORS = frozenset({'audit_seat_unavailable', 'no_eligible_audit_candidate', 'insufficient_cross_family_audit_pool', 'audit_readonly_evidence_missing', 'audit_readonly_repo_evidence_missing'})
_RECOVERY_MARKER_SCHEMA = 'audit-seat-exit-recovery-marker/1'
_SAFE_TOKEN_RE = re.compile(r'[^A-Za-z0-9_.-]+')
_VERDICT_KEYS = frozenset({'verdict', 'audit_verdict', 'vote', 'votes', 'veto', 'conclusion', 'decision_verdict'})
_GOVERNANCE_TOKENS = ('readonly_violation', 'audit_workspace_mutated', 'observed_model_mismatch', 'model_identity_mismatch', 'working_tree_drifted', 'readonly_snapshot_unavailable', 'acp_telemetry_incomplete', 'audit_code_anchor_mismatch', 'isolation_violation', 'governance_violation', 'content_drift', 'model_mismatch')
_RAW_VERDICT_RE = re.compile(r'^(?:ADVISORY_)?VERDICT\s*:\s*(?:PASS|CLEAR|CONCERNS|SUPPORT|BLOCK|CHANGES_REQUESTED)\b', re.IGNORECASE)

def _safe_token(text: object, fallback: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub('-', str(text or '').strip()).strip('-')
    return cleaned[:48] if cleaned else fallback

def _role_of_args(seat_args) -> str | None:
    for attr in ('audit_exec_seat', 'role'):
        value = getattr(seat_args, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None

def _recovery_paths(seat_args) -> tuple[Path, str, Path] | None:
    role = _role_of_args(seat_args)
    if not role:
        return None
    raw_paths = (getattr(seat_args, attr, None) for attr in ('receipt', 'raw_output', 'wp_audit_receipt'))
    parents = [Path(raw).parent for raw in raw_paths if isinstance(raw, (str, Path)) and str(raw).strip()]
    if not parents:
        return None
    try:
        resolved = {parent.resolve() for parent in parents}
    except OSError:
        return None
    if len(resolved) != 1:
        return None
    run_dir = next(iter(resolved))
    if not run_dir.is_dir():
        return None
    return run_dir, role, run_dir / f'{_safe_token(role, "seat")}-exit-recovery.marker.json'

def _has_meaningful_value(value: object) -> bool:
    if value is None or value is False or (isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0):
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip().lower() not in ('none', 'null')
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True

def _mapping_has_key_value(mapping: object, keys: frozenset[str] | set[str], depth: int = 0) -> bool:
    if not isinstance(mapping, Mapping) or depth > 6:
        return False
    for key, value in mapping.items():
        if isinstance(key, str) and key.strip().lower() in keys and _has_meaningful_value(value):
            return True
        if isinstance(value, Mapping) and _mapping_has_key_value(value, keys, depth + 1):
            return True
    return False

def _collect_strings(mapping: object, depth: int = 0) -> list[str]:
    if not isinstance(mapping, Mapping) or depth > 6:
        return []
    found, keys = [], {'status', 'error_code', 'reason', 'semantic_state', 'executor_error_code', 'stop_reason', 'hold', 'code'}
    for key, value in mapping.items():
        if isinstance(key, str) and key.strip().lower() in keys and isinstance(value, str):
            found.append(value.lower())
        if key == 'evidence_invalidation' and isinstance(value, Mapping) and isinstance(value.get('reason'), str):
            found.append(value['reason'].lower())
        if isinstance(value, Mapping):
            found.extend(_collect_strings(value, depth + 1))
    return found

def _auxiliary_has_verdict(seat_args) -> bool:
    wp = getattr(seat_args, 'wp_audit_receipt', None)
    if isinstance(wp, (str, Path)) and str(wp).strip() and Path(wp).is_file():
        try:
            payload = json.loads(Path(wp).read_text(encoding='utf-8'))
            if isinstance(payload, Mapping) and _has_meaningful_value(payload.get('verdict')):
                return True
        except (OSError, ValueError):
            pass
    raw = getattr(seat_args, 'raw_output', None)
    if not isinstance(raw, (str, Path)) or not str(raw).strip() or not Path(raw).is_file():
        return False
    try:
        with Path(raw).open('r', encoding='utf-8', errors='replace') as stream:
            return any(_RAW_VERDICT_RE.match(line.strip()) for line in stream)
    except OSError:
        return False

def _has_governance_violation(rec: Mapping, seat_args) -> bool:
    if any(marker in token for token in _collect_strings(rec) for marker in _GOVERNANCE_TOKENS):
        return True
    if _mapping_has_key_value(rec, {'isolation_violation', 'readonly_violation', 'audit_workspace_mutated', 'model_mismatch', 'observed_model_mismatch'}):
        return True
    execution = rec.get('execution') if isinstance(rec.get('execution'), Mapping) else {}
    if any(type(value) is int and value > 0 for value in (rec.get('mutating_tool_calls'), execution.get('mutating_tool_calls'))):
        return True
    expected = getattr(seat_args, 'audit_seat_model', None)
    for container in (rec, execution):
        observed = container.get('observed_model_id')
        seat_model = (container.get('executed_seat') or {}).get('model_id') or (container.get('executed_seat') or {}).get('model') if isinstance(container.get('executed_seat'), Mapping) else None
        for model_value in (observed, seat_model):
            if isinstance(model_value, str) and model_value.strip() and model_value.strip() != expected:
                return True
    return False

def _nonzero_exit(rec: Mapping, execution: Mapping) -> bool:
    values = [value for value in (execution.get('exit_code'), rec.get('exit_code')) if value is not None]
    return bool(values) and all(type(value) is int and value != 0 for value in values)

def _is_exit_recovery_candidate(seat_args, rec: object, code: int) -> bool:
    if not isinstance(rec, Mapping) or code == 0:
        return False
    model = getattr(seat_args, 'audit_seat_model', None)
    if not isinstance(model, str) or not model.strip():
        return False
    if (getattr(seat_args, 'working_tree', False) is not True
            or getattr(seat_args, '_auto_preallocated_pool', False) is not True
            or getattr(seat_args, '_review_only', False) is not True or not _role_of_args(seat_args)):
        return False
    for attr in ('wave_id', 'logical_audit_id'):
        value = getattr(seat_args, attr, None)
        if not isinstance(value, str) or not value.strip():
            return False
    execution = rec.get('execution')
    if rec.get('status') != 'dispatched' or not isinstance(execution, Mapping):
        return False
    if execution.get('error_code') != 'process_exited' or not _nonzero_exit(rec, execution):
        return False
    if execution.get('qualified_stop_proven') is not True:
        return False
    if _mapping_has_key_value(rec, {'cancelled', 'canceled', 'cancel_requested', 'cancel_reason', 'failover_attempts', 'failover_attempt_records'}):
        return False
    if any('cancel' in token for token in _collect_strings(rec)):
        return False
    if _mapping_has_key_value(rec, _VERDICT_KEYS) or _auxiliary_has_verdict(seat_args):
        return False
    return not _has_governance_violation(rec, seat_args)

def _verify_exit_recovery_preconditions(seat_args) -> Mapping | None:
    raw_root = getattr(seat_args, 'project_root', None)
    if not isinstance(raw_root, (str, Path)) or not str(raw_root).strip():
        return None
    root = Path(raw_root)
    if not root.exists() or not root.is_dir():
        return None
    root = root.resolve()
    try:
        view = load_effective_config(root)
    except Exception:
        return None
    effective = view.get('effective') if isinstance(view, Mapping) else None
    policy = effective.get('audit_capability_policy') if isinstance(effective, Mapping) else None
    if not isinstance(policy, Mapping) or policy.get('audit_auto_failover_enabled') is not True:
        return None
    max_attempts = policy.get('audit_max_failover_attempts')
    if type(max_attempts) is not int or max_attempts < 1:
        return None
    code_anchor, write_set = getattr(seat_args, 'code_anchor', None), getattr(seat_args, 'write_set', None)
    if not isinstance(code_anchor, str) or not code_anchor.strip() or not isinstance(write_set, (list, tuple)) or not write_set:
        return None
    try:
        anchor = compute_working_tree_anchor(root, list(write_set))
    except Exception:
        return None
    computed = anchor.get('code_anchor') if isinstance(anchor, Mapping) else None
    if not isinstance(computed, str) or computed.strip().lower() != code_anchor.strip().lower():
        return None
    return anchor if isinstance(anchor.get('working_tree_sha256'), str) else None

def _old_attempt_token(seat_args, rec: Mapping) -> str:
    candidates = (
        getattr(seat_args, '_audit_attempt_id', None), getattr(seat_args, 'attempt_id', None),
        rec.get('attempt_id'), rec.get('dispatch_id'),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return _safe_token(candidate, 'attempt')
    return uuid.uuid4().hex

def _archive_first_attempt(seat_args, run_dir: Path, archive_dir: Path, rec: Mapping, failure_path: Path) -> bool:
    try:
        archive_dir.mkdir(parents=False, exist_ok=False)
    except OSError:
        return False
    sources = (('raw_output', 'raw_output'), ('wp_audit_receipt', 'wp_audit_receipt'), ('dispatch_receipt', 'receipt'))
    used: set[str] = set()
    resolved_run_dir = run_dir.resolve()
    for label, attr in sources:
        raw_path = getattr(seat_args, attr, None)
        if raw_path is None or not str(raw_path).strip() or not Path(raw_path).exists():
            continue
        source = Path(raw_path)
        try:
            if not source.is_file() or source.parent.resolve() != resolved_run_dir:
                return False
            data = source.read_bytes()
        except OSError:
            return False
        name = source.name if source.name not in used else f'{label}-{source.name}'
        used.add(name)
        target = archive_dir / name
        if target.exists():
            return False
        try:
            _atomic_write_file_bytes(target, data)
            if target.read_bytes() != data:
                return False
        except OSError:
            return False
    try:
        if failure_path.exists():
            return False
        payload = dump_json_bytes(dict(rec))
        _atomic_write_file_bytes(failure_path, payload)
        return failure_path.read_bytes() == payload
    except (OSError, ValueError, TypeError):
        return False

def _reset_retry_identity(seat_args) -> bool:
    try:
        setattr(seat_args, '_audit_attempt_id', None)
        setattr(seat_args, 'attempt_id', None)
        old_index = getattr(seat_args, 'attempt_index', None)
        setattr(seat_args, 'attempt_index', old_index + 1 if type(old_index) is int and old_index >= 1 else 2)
    except (AttributeError, TypeError):
        return False
    return True

def _prepare_exit_recovery(seat_args, rec: Mapping, code: int, anchor: Mapping) -> bool:
    paths = _recovery_paths(seat_args)
    if paths is None:
        return False
    run_dir, role, marker_path = paths
    try:
        if marker_path.exists() or marker_path.is_symlink():
            return False
        old_token = _old_attempt_token(seat_args, rec)
        role_slug = _safe_token(role, 'seat')
        archive_name, failure_name = f'{role_slug}-first-attempt-{old_token}', f'{role_slug}-failed-dispatch-{old_token}.json'
        archive_dir, failure_path = run_dir / archive_name, run_dir / failure_name
        if archive_dir.exists() or failure_path.exists():
            return False
        marker_payload = {
            'schema': _RECOVERY_MARKER_SCHEMA, 'role': role,
            'wave_id': getattr(seat_args, 'wave_id', None),
            'logical_audit_id': getattr(seat_args, 'logical_audit_id', None),
            'code_anchor': getattr(seat_args, 'code_anchor', None),
            'working_tree_sha256': anchor.get('working_tree_sha256'),
            'first_attempt_id': getattr(seat_args, '_audit_attempt_id', None) or getattr(seat_args, 'attempt_id', None),
            'first_dispatch_id': rec.get('dispatch_id'),
            'failure_record': failure_name, 'archive_dir': archive_name,
            'original_code': int(code), 'created_at_ms': int(time.time() * 1000),
        }
        try:
            fd = os.open(str(marker_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            return False
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(dump_json_bytes(marker_payload))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            return False
        if not _archive_first_attempt(seat_args, run_dir, archive_dir, rec, failure_path):
            return False
    except (OSError, ValueError, TypeError):
        return False
    return _reset_retry_identity(seat_args)

def _recovery_failure(code: str) -> tuple[dict, int]:
    return {'status': 'failed', 'code': code, 'process_spawned': True}, 2

def _read_existing_recovery(seat_args) -> tuple[dict, int] | None:
    paths = _recovery_paths(seat_args)
    if paths is None:
        return None
    run_dir, role, marker_path = paths
    if not marker_path.exists() and not marker_path.is_symlink():
        return None
    try:
        marker = json.loads(marker_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return _recovery_failure('audit_seat_exit_recovery_marker_unreadable')
    if not isinstance(marker, Mapping) or marker.get('role') != role:
        return _recovery_failure('audit_seat_exit_recovery_marker_invalid')
    for key in ('wave_id', 'logical_audit_id', 'code_anchor'):
        if marker.get(key) != getattr(seat_args, key, None):
            return _recovery_failure('audit_seat_exit_recovery_binding_mismatch')
    failure_name = marker.get('failure_record')
    if not isinstance(failure_name, str) or not failure_name.strip() or Path(failure_name).name != failure_name:
        return _recovery_failure('audit_seat_exit_recovery_record_invalid')
    try:
        recovered = json.loads((run_dir / failure_name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return _recovery_failure('audit_seat_exit_recovery_record_missing')
    if not isinstance(recovered, Mapping):
        return _recovery_failure('audit_seat_exit_recovery_record_invalid')
    rec_out = dict(recovered)
    if rec_out.get('process_spawned') is not True:
        rec_out['process_spawned'] = True
    original_code = marker.get('original_code')
    return rec_out, original_code if type(original_code) is int and original_code != 0 else 2

def _error_counts_as_launch(err: Exception, err_s: str) -> bool:
    err_ps = getattr(err, '_process_spawned', None)
    if err_ps is False:
        return False
    if err_ps is True:
        return True
    return err_s not in _COLD_START_SELECTION_ERRORS

def _finish_receipt(seat_args, rec_out: object, any_true: bool, all_false: bool) -> object:
    if isinstance(rec_out, dict):
        rec_out['process_spawned'] = True if any_true else (False if all_false else None)
    rec_target = getattr(seat_args, 'receipt', None)
    if rec_target is not None and isinstance(rec_out, Mapping):
        _atomic_write_file_bytes(Path(rec_target), dump_json_bytes(dict(rec_out)))
    return rec_out

def _invoke_seat_with_cold_start_retry(seat_args, dispatch_audit_fn: Callable, *, max_probe_rounds: int = 3) -> tuple[dict, int]:
    existing = _read_existing_recovery(seat_args)
    if existing is not None:
        return existing
    last_err: Exception | None = None
    pb_state = getattr(seat_args, '_probe_budget_state', None)
    any_true, all_false = False, True
    launch_count, recovery_attempted = 0, False
    for _round in range(max_probe_rounds):
        if launch_count >= 2:
            break
        if isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
            seat_args.probe_budget = max(0, int(pb_state['remaining']))
        before_cnt = len(pb_state.get('probed_keys') or ()) if isinstance(pb_state, dict) else 0
        try:
            rec, code = dispatch_audit_fn(seat_args)
            rec_ps = rec.get('process_spawned') if isinstance(rec, Mapping) else None
            if not (isinstance(rec, Mapping) and rec_ps is False):
                launch_count += 1
            if rec_ps is True or code == 0:
                any_true, all_false = True, False
            elif rec_ps is not False:
                all_false = False
            if isinstance(pb_state, dict) and pb_state.get('remaining') is not None and isinstance(rec, Mapping):
                if len(pb_state.get('probed_keys') or ()) == before_cnt:
                    used = _probed_used(((rec.get('scheduling_decision') or {}).get('probe_budget') or {}))
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - used)
            if not recovery_attempted and launch_count < 2 and _round + 1 < max_probe_rounds and _is_exit_recovery_candidate(seat_args, rec, code):
                any_true, all_false = True, False
                anchor = _verify_exit_recovery_preconditions(seat_args)
                if anchor is not None:
                    if _prepare_exit_recovery(seat_args, rec, code, anchor):
                        recovery_attempted = True
                        continue
                    rec_out = dict(rec)
                    rec_out['process_spawned'] = True if any_true else (False if all_false else None)
                    return rec_out, code
            rec_out = _finish_receipt(seat_args, dict(rec) if isinstance(rec, Mapping) else rec, any_true, all_false)
            return rec_out, code
        except (ValueError, DispatchProfileError) as err:
            last_err = err
            err_ps = getattr(err, '_process_spawned', None)
            if err_ps is True:
                any_true, all_false = True, False
            elif err_ps is not False:
                all_false = False
            err_s = str(err)
            if _error_counts_as_launch(err, err_s):
                launch_count += 1
            if err_s in _COLD_START_SELECTION_ERRORS and isinstance(pb_state, dict) and pb_state.get('remaining') is not None:
                if len(pb_state.get('probed_keys') or ()) == before_cnt and int(pb_state['remaining']) > 0:
                    pb_state['remaining'] = max(0, int(pb_state['remaining']) - 1)
            if recovery_attempted or launch_count >= 2:
                break
            if err_s not in _COLD_START_SELECTION_ERRORS and not (_round == 0 and err_s in ('audit_verdict_invalid', 'audit_verdict_missing')):
                break
    code_str = (getattr(last_err, 'code', None) or str(last_err)) if last_err is not None else 'audit_seat_failed'
    is_hold = code_str in _COLD_START_SELECTION_ERRORS or code_str in (
        'overflow_to_readonly_repo_blocked', 'overflow_unmediated_readonly_blocked',
    )
    agg_ps = True if any_true else (False if all_false else None)
    return {'status': 'hold' if is_hold else 'failed', 'code': code_str, 'process_spawned': agg_ps}, (1 if is_hold else 2)
