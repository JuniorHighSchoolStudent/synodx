"""stage合法转换唯一归约；技术终态不授予业务接收。"""

from __future__ import annotations

import json
from concurrent.futures import FIRST_COMPLETED, wait
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from pathlib import Path

from synodx.runtime.io_primitives import is_hex64
from synodx.storage.ledgers.store_locked_json import atomic_write_json, locked_file


TECHNICAL_TERMINALS = frozenset({'done', 'superseded', 'withdrawn'})
STAGE_STATUSES = TECHNICAL_TERMINALS | {'pending', 'running', 'failed'}

FEATURE_STEP_STATUSES = frozenset({
    'pending', 'executing', 'review_pending', 'reviewing', 'accepted', 'hold',
})
FEATURE_RUN_STATUSES = frozenset({'running', 'paused', 'accepted', 'hold'})


def all_terminal(steps):
    """调度终态；不表示业务已接收或所有步骤成功。"""
    return all(item['status'] in TECHNICAL_TERMINALS for item in steps)


def _exit_failed(state, entry, payload):
    if (entry['status'] != 'failed' or not isinstance(payload, dict)
            or payload.get('disposition') not in {'superseded', 'withdrawn'}
            or not payload.get('successor_work_refs')
            or not payload.get('evidence_refs')
            or not payload.get('request_digest')):
        raise ValueError('invalid failed work exit')
    entry['failure'] = {'revision': entry['terminal_revision'],
                        'error': state.get('error')}
    entry.update(status=payload['disposition'], accepted=False,
                 successor_work_refs=list(payload['successor_work_refs']),
                 exit_evidence_refs=list(payload['evidence_refs']),
                 exit_request_digest=payload['request_digest'],
                 terminal_revision=state['revision'] + 1)
    state.update(current_step=None, error=None)
    if any(item['status'] == 'failed' for item in state['steps']):
        state['phase'] = 'blocked'
    else:
        state['phase'] = ('complete' if all_terminal(state['steps']) else
                          'paused' if state.get('paused') else 'ready')


def transition(state, name, action, payload=None):
    entry = next((item for item in state['steps'] if item['name'] == name), None)
    if entry is None:
        raise KeyError(f'unknown step {name}')
    if action == 'exit_failed_work':
        _exit_failed(state, entry, payload)
        return
    if action == 'recover_prestart':
        # 受管失败→running：只翻转当前步，保留原失败 revision/事件，不 begin/新 start。
        if entry['status'] != 'failed':
            raise ValueError(f'step {name} is {entry["status"]}, not failed')
        entry['status'] = 'running'
        state.update(current_step=name, phase='running', error=None)
        return
    if action in ('recover_delivery', 'retry_verification'):
        # 受准 consume 的唯一归约：failed→pending，保留原 terminal_revision/历史。
        if entry['status'] != 'failed':
            raise ValueError(f'step {name} is {entry["status"]}, not failed')
        entry['status'] = 'pending'
        state.update(current_step=None,
                     phase='paused' if state.get('paused') else 'ready',
                     error=None)
        return
    if action == 'recover_review_prepared':
        # 受准 prepared consume 的唯一归约：父 failed→pending/ready，保原 terminal 与 held tuple。
        if entry['status'] != 'failed':
            raise ValueError(f'step {name} is {entry["status"]}, not failed')
        entry['status'] = 'pending'
        state.update(current_step=None,
                     phase='paused' if state.get('paused') else 'ready',
                     error=None)
        return
    if action == 'recover_verification_prestart_successor':
        # 新 kind consume：父 V 仅 failed→pending，绝不 done/PASS；原 terminal/旧 kind 保持。
        if entry['status'] != 'failed':
            raise ValueError(f'step {name} is {entry["status"]}, not failed')
        entry['status'] = 'pending'
        state.update(current_step=None,
                     phase='paused' if state.get('paused') else 'ready',
                     error=None)
        return
    if action == 'recover_verification':
        # 受准 consume 的唯一归约：该已停 verification 步 failed→done，清 current/error。
        if entry['status'] != 'failed':
            raise ValueError(f'step {name} is {entry["status"]}, not failed')
        entry['status'] = 'done'
        entry['terminal_revision'] = state['revision'] + 1
        state.update(current_step=None, error=None)
        if all_terminal(state['steps']):
            state['phase'] = 'complete'
        else:
            state['phase'] = 'paused' if state.get('paused') else 'ready'
        return
    expected = 'pending' if action == 'begin' else 'running'
    if entry['status'] != expected:
        raise ValueError(f'step {name} is {entry["status"]}, not {expected}')
    if action == 'begin':
        entry['status'] = 'running'
        state.update(current_step=name, phase='running', error=None)
        return
    if state['current_step'] != name:
        raise ValueError('current_step mismatch; reconcile first')
    if action not in ('finish', 'fail'):
        raise ValueError('unknown stage transition')
    entry['status'] = 'done' if action == 'finish' else 'failed'
    entry['terminal_revision'] = state['revision'] + 1
    state['current_step'] = None
    if action == 'fail':
        state.update(phase='blocked', error=payload)
        return
    data = dict(state.get('data') or {})
    data.update(payload or {})
    state.update(data=data, error=None)
    if all_terminal(state['steps']):
        state['phase'] = 'complete'
    else:
        state['phase'] = 'paused' if state['paused'] else 'ready'


def _validate_feature_packages(packages):
    if not isinstance(packages, list) or not packages:
        raise ValueError('feature_packages_invalid')
    package_by_id = {}
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError('feature_packages_invalid')
        wp_id = package.get('wp_id')
        needs = package.get('needs')
        if (not isinstance(wp_id, str) or not wp_id
                or wp_id in package_by_id):
            raise ValueError('feature_packages_invalid')
        if not isinstance(needs, (list, tuple)) or any(
                not isinstance(dep, str) for dep in needs):
            raise ValueError('feature_package_needs_invalid')
        package_by_id[wp_id] = package
    for wp_id, package in package_by_id.items():
        if any(dep not in package_by_id or dep == wp_id
               for dep in package['needs']):
            raise ValueError('feature_package_needs_invalid')
    return package_by_id


def _initial_feature_state(identity, package_by_id):
    return {
        'identity': identity,
        'status': 'running',
        'steps': {
            wp_id: {'status': 'pending', 'revision': 0, 'code': None}
            for wp_id in package_by_id
        },
    }


def _validate_feature_state(raw, package_by_id, identity, max_repairs):
    if not isinstance(raw, dict) or set(raw) != {'identity', 'status', 'steps'}:
        raise ValueError('feature_state_corrupt')
    if raw['identity'] != identity:
        raise ValueError('feature_state_identity_mismatch')
    if raw['status'] not in FEATURE_RUN_STATUSES:
        raise ValueError('feature_state_corrupt')
    steps = raw['steps']
    if not isinstance(steps, dict) or set(steps) != set(package_by_id):
        raise ValueError('feature_state_corrupt')
    for entry in steps.values():
        if (not isinstance(entry, dict)
                or set(entry) != {'status', 'revision', 'code'}):
            raise ValueError('feature_state_corrupt')
        if entry['status'] not in FEATURE_STEP_STATUSES:
            raise ValueError('feature_state_corrupt')
        revision = entry['revision']
        if (not isinstance(revision, int) or isinstance(revision, bool)
                or revision < 0 or revision > max_repairs):
            raise ValueError('feature_state_corrupt')
        code = entry['code']
        if code is not None and not isinstance(
                code, (str, int, float, bool)):
            raise ValueError('feature_state_corrupt')
    statuses = [entry['status'] for entry in steps.values()]
    if raw['status'] == 'accepted' and any(
            status != 'accepted' for status in statuses):
        raise ValueError('feature_state_corrupt')
    if raw['status'] in ('accepted', 'hold') and any(
            status in ('executing', 'reviewing') for status in statuses):
        raise ValueError('feature_state_corrupt')
    if raw['status'] == 'hold' and 'hold' not in statuses:
        raise ValueError('feature_state_corrupt')
    return raw


def _load_or_init_feature_state(path, package_by_id, identity, max_repairs):
    if not path.exists():
        state = _initial_feature_state(identity, package_by_id)
        atomic_write_json(path, state)
        return state
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('feature_state_corrupt') from exc
    return _validate_feature_state(raw, package_by_id, identity, max_repairs)


def _recover_feature_inflight(state, path, resume_reviews=False):
    changed = False
    for entry in state['steps'].values():
        if resume_reviews and entry['status'] == 'reviewing':
            entry.update(status='review_pending', code='recover_review')
            changed = True
        elif entry['status'] in ('executing', 'reviewing'):
            entry['status'] = 'hold'
            entry['code'] = 'interrupted'
            changed = True
    if changed:
        state['status'] = 'running'
        atomic_write_json(path, state)


def _invoke_feature_action(invoke, package, action, revision):
    try:
        result = invoke(package, action, revision)
    except Exception as exc:
        return {'ok': False, 'code': f'invoke_error:{type(exc).__name__}'}
    return {'ok': True, 'result': result}


def _normalize_feature_code(code):
    if code is None or isinstance(code, (str, int, float, bool)):
        return code
    return str(code)


def _apply_feature_outcome(state, wp_id, action, outcome, max_repairs):
    entry = state['steps'][wp_id]
    if not outcome['ok']:
        entry.update(status='hold', code=outcome['code'])
        return
    result = outcome['result']
    if not isinstance(result, dict):
        entry.update(status='hold', code='invalid_result')
        return
    status = result.get('status')
    code = _normalize_feature_code(result.get('code'))
    if action == 'execute':
        if status == 'verified':
            entry.update(status='review_pending', code=code)
        else:
            entry.update(
                status='hold',
                code=code if code is not None else 'invalid_execute_status')
        return
    if status == 'accepted':
        entry.update(status='accepted', code=code)
    elif status == 'repair' and entry['revision'] < max_repairs:
        entry.update(status='pending', revision=entry['revision'] + 1,
                     code=code)
    else:
        marker = ('repair_limit_exceeded' if status == 'repair'
                  else 'invalid_review_status')
        entry.update(status='hold',
                     code=code if code is not None else marker)


def _next_feature_action(state, package_by_id, batch=False):
    for wp_id, package in package_by_id.items():
        entry = state['steps'][wp_id]
        if not batch and entry['status'] == 'review_pending':
            return wp_id, 'review'
        if entry['status'] == 'pending' and all(
                state['steps'][dep]['status'] == 'accepted'
                for dep in package['needs']):
            return wp_id, 'execute'
    return None


def _feature_final_status(state, stopped):
    statuses = [entry['status'] for entry in state['steps'].values()]
    if all(status == 'accepted' for status in statuses):
        return 'accepted'
    if stopped:
        return 'paused'
    return 'hold'


def run_feature_steps(packages, *, path, identity, max_workers, max_repairs,
                      invoke, can_start, can_recheck=None, repair_rejection=None, missing_review=None,
                      reviewed_repair=None, review_batch=None, resume_batch=None):
    """持久化多包执行/审核循环；锁覆盖全程，崩溃在途转 hold。"""
    package_by_id = _validate_feature_packages(packages)
    if not is_hex64(identity, allow_upper=True):
        raise ValueError('feature_identity_invalid')
    if (not isinstance(max_workers, int) or isinstance(max_workers, bool)
            or not 1 <= max_workers <= 16):
        raise ValueError('feature_max_workers_invalid')
    if (not isinstance(max_repairs, int) or isinstance(max_repairs, bool)
            or not 0 <= max_repairs <= 3):
        raise ValueError('feature_max_repairs_invalid')
    if not callable(invoke) or not callable(can_start):
        raise TypeError('feature_callbacks_not_callable')
    state_path = Path(path)
    lock_error = lambda: TimeoutError('feature_steps_lock_timeout')
    with locked_file(state_path, lock_error_factory=lock_error,
                     timeout_sec=2.0):
        state = _load_or_init_feature_state(
            state_path, package_by_id, identity, max_repairs)
        recovering = state['status'] == 'hold'
        if recovering and reviewed_repair is not None and can_start() is True:
            for key, entry in state['steps'].items():
                if entry['status'] == 'hold' and reviewed_repair(
                        package_by_id[key], entry['revision'], entry['code']) is True:
                    entry.update(status='accepted', code='independent_repair_verified')
                    state['status'] = 'running'
        if recovering and can_recheck is not None:
            for key, entry in state['steps'].items():
                if (entry['status'] == 'hold' and entry['code'] == 'feature_review_unproven'
                        and can_recheck(package_by_id[key], entry['revision'])):
                    entry.update(status='review_pending', code='review_snapshot_invalidated')
                    state['status'] = 'running'
                elif (entry['status'] == 'hold' and str(entry['code']).startswith('invoke_error:')
                      and missing_review and missing_review(package_by_id[key], entry['revision'])):
                    entry.update(status='review_pending', code='review_not_started')
                    state['status'] = 'running'
        if recovering and repair_rejection:
            for key, entry in state['steps'].items():
                if (entry['status'] == 'hold' and entry['revision'] < max_repairs
                        and repair_rejection(package_by_id[key], entry['revision'], entry['code']) is True):
                    entry.update(status='pending', revision=entry['revision'] + 1, code='rejected_output')
                    state['status'] = 'running'
        if state['status'] in ('accepted', 'hold'):
            return state
        _recover_feature_inflight(state, state_path, bool(review_batch and resume_batch))
        stopped = False
        with ContextPropagatingPool(max_workers=max_workers) as pool:
            in_flight = {}
            while True:
                while not stopped and len(in_flight) < max_workers:
                    ready = _next_feature_action(state, package_by_id, review_batch is not None)
                    if ready is None:
                        break
                    wp_id, action = ready
                    if can_start() is not True:
                        stopped = True
                        break
                    entry = state['steps'][wp_id]
                    entry['status'] = (
                        'executing' if action == 'execute' else 'reviewing')
                    state['status'] = 'running'
                    atomic_write_json(state_path, state)
                    future = pool.submit(
                        _invoke_feature_action, invoke,
                        package_by_id[wp_id], action, entry['revision'])
                    in_flight[future] = (wp_id, action)
                if not in_flight:
                    from synodx.orchestration.pipeline.frontier_review import _review_ready
                    if not stopped and review_batch:
                        if can_start() is not True:
                            stopped = True
                        elif _review_ready(state, state_path, package_by_id, review_batch, max_repairs, resume_batch):
                            continue
                    break
                done, _ = wait(tuple(in_flight),
                               return_when=FIRST_COMPLETED)
                for future in done:
                    wp_id, action = in_flight.pop(future)
                    _apply_feature_outcome(
                        state, wp_id, action, future.result(), max_repairs)
                    entry = state['steps'][wp_id]
                    if (action == 'execute' and entry['status'] == 'hold' and repair_rejection
                            and entry['revision'] < max_repairs
                            and repair_rejection(package_by_id[wp_id], entry['revision'], entry['code']) is True):
                        entry.update(status='pending', revision=entry['revision'] + 1, code='rejected_output')
                    state['status'] = 'running'
                    atomic_write_json(state_path, state)
        state['status'] = _feature_final_status(state, stopped)
        atomic_write_json(state_path, state)
        return state
