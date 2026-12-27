"""受管资源的原 Popen 进程事实记录（B3）。

范围：Store.record_resource_process 的唯一实现。只接收调用者仍持有的原
subprocess.Popen；按 spawn/stop/finish 记录真实 observe_original 观察。不接受
自报 observation/raw/EOF/exit/failure，不重开 PID、不替换句柄、不启动进程。
controller 走 resource_policy.authorize 的准确 file/code 绑定，拒绝换 callback。
维护：本模块是 resource-process-record-request/1、row['process'] 与
qualified_physical_release 的唯一 owner；Store 仅保留薄门（由 A 写）。
状态：候选实现；真实 RED b3-process-first-red（Store 入口缺失）与 b3-capture-red。
来源：父 intake eb1、冻结 43f97、Root f9ac 分解准入。
"""

import copy
import subprocess
from contextlib import contextmanager
from synodx.telemetry.resources.resource_policy import for_item, read_ref
from synodx.storage.store.store import canonical_digest
from synodx.storage.store.store_transactions import _mutate_managed_unlocked

from synodx.telemetry.resources.resource_process_helpers import (
    CAPTURE_SCHEMA,
    PROCESS_SCHEMA,
    _FAILURE_KEYS,
    _authorize,
    _bound_row,
    _capture,
    _charge,
    _context,
    _observed,
    _prior,
    _receipt,
    _request,
    _source,
    _stored_row,
    qualified_physical_release,
    SCHEMA,
    FAILURE_SCHEMA,
    PHASES,
)

from synodx.telemetry.resources import (
    resource_process_helpers as _resource_process_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def record_original(store, request, proc, *, expected_revision, controller_check):
    from synodx.telemetry.resources.resource_control import action_scope

    with action_scope(store):
        return _record_original(store, request, proc, expected_revision, controller_check)


def _record_original(store, request, proc, expected_revision, controller_check):
    """在 Store 事务前/内各重载真实 pin/revision/owned 行与原始输入。"""
    _request(request)
    if not callable(controller_check):
        raise ValueError('resource process trusted controller required')
    if not isinstance(proc, subprocess.Popen):
        raise ValueError('resource original Popen required')
    state = store.read()
    if type(expected_revision) is not int or expected_revision != state['revision']:
        raise ValueError('resource process revision conflict')
    digest = canonical_digest(request)
    previous = _prior(state, request['idempotency_key'])
    if previous is not None:
        if previous['digest'] != digest:
            raise ValueError('resource process idempotency conflict')
        try:
            store.publish()
        except BlockingIOError:
            pass  # 发布锁忙：事件已在 outbox，后继 publish 重放；不重复追加
        return _stored_row(state, request)
    row = _bound_row(state, request)
    _source(state, request, row)
    observed = _observed(request, proc, row)
    context = _context(request, row)
    _authorize(state, controller_check, context, row)
    _charge(store, state, request, row)

    def apply(current, revision):
        if current.get('revision') != expected_revision:
            raise ValueError('resource process revision conflict')
        if _prior(current, request['idempotency_key']) is not None:
            raise ValueError('resource process idempotency conflict')
        stored = _bound_row(current, request)
        _source(current, request, stored)
        _authorize(current, controller_check, _context(request, stored), stored)
        now = _observed(request, proc, stored)
        process = _merge(copy.deepcopy(stored.get('process') or {}), request, now)
        target = copy.deepcopy(stored)
        target['process'] = process
        if process['occupancy'] == 'released' and not qualified_physical_release(target):
            process['occupancy'] = 'held'
        target['reason'] = process.get('reason', target.get('reason'))
        target['recheck_condition'] = 'same original handle/attempt/epoch/argv and typed capture'
        if target == stored:
            return False, _receipt('idempotent', request, revision, None)
        reclaims = current['data']['resource_reclaims']
        reclaims['rows'][request['resource_id']] = target
        reclaims.setdefault('requests', {})['process:' + request['idempotency_key']] = {
            'key': request['idempotency_key'], 'digest': digest}
        return True, _receipt('appended', request, revision, canonical_digest(target))

    return copy.deepcopy(_mutate_managed_unlocked(store, apply))


def _record_capture(store, request, proc, actual, controller_check):
    from synodx.telemetry.resources.resource_control import action_scope

    with action_scope(store):
        return _record_capture_locked(store, request, proc, actual, controller_check)


def _record_capture_locked(store, request, proc, actual, controller_check):
    from synodx.runtime.execution.runtime_capture import is_original_delivery

    if not is_original_delivery(proc, actual):
        raise ValueError('resource process capture lacks original runtime delivery')
    capture = _capture_document(actual)
    if not _capture(capture, require_raw=False):
        raise ValueError('resource process typed capture invalid')
    state = store.read()
    _charge(store, state, request, _bound_row(state, request))

    def apply(current, revision):
        stored = _bound_row(current, request)
        _source(current, request, stored)
        _authorize(current, controller_check, _context(request, stored), stored)
        _observed(request, proc, stored)
        target = copy.deepcopy(stored)
        process = target['process']
        if process.get('capture') is not None:
            if process['capture'] != capture:
                raise ValueError('resource process capture already recorded')
            return False, {'decision': 'unchanged'}
        process['capture'] = capture
        target['reason'] = 'original runtime capture persisted; finish still pending'
        current['data']['resource_reclaims']['rows'][request['resource_id']] = target
        return True, {'decision': 'captured'}

    return _mutate_managed_unlocked(store, apply)


class ResourceCustody:
    """真实资源域 custody：runtime 实际捕获 -> typed capture -> spawn/stop/finish。"""

    def __init__(self, store, request, *, controller_check):
        _request(request)
        self.store = store
        self.request = copy.deepcopy(request)
        self.controller_check = controller_check
        self.proc = None

    @contextmanager
    def start(self, argv):
        from synodx.telemetry.resources.resource_control import action_scope
        from synodx.telemetry.resources.resource_runtime_budget import guard_native_effect

        request = _phase_request(self.request, 'spawn')
        if canonical_digest(list(argv)) != request['argv_digest']:
            raise ValueError('resource process argv digest drift')
        with action_scope(self.store):
            state = self.store.read()
            row = _bound_row(state, request)
            _source(state, request, row)
            _authorize(state, self.controller_check, _context(request, row), row)
            if (row.get('process') or {}).get('spawn') is not None:
                raise ValueError('resource process spawn already recorded')
            _charge(self.store, state, request, row)
            guard_native_effect(self.store, state)
            yield

    def observe(self, kind, proc):
        if kind != 'spawn':
            return
        request = _phase_request(self.request, 'spawn')
        self._record(request, proc)
        self.proc = proc

    def finish(self, proc, actual_capture):
        from synodx.runtime.execution.runtime_capture import is_original_delivery

        if self.proc is not proc or not is_original_delivery(proc, actual_capture):
            raise ValueError('resource custody original Popen and capture required')
        self._record(_phase_request(self.request, 'stop'), proc)
        finish = _phase_request(self.request, 'finish')
        _record_capture(self.store, finish, proc, actual_capture, self.controller_check)
        self._record(finish, proc)

    def _record(self, request, proc):
        record_original(self.store, request, proc,
                        expected_revision=self.store.read()['revision'],
                        controller_check=self.controller_check)


def _capture_document(actual):
    eof = dict(getattr(actual, 'reader_eof', {}) or {})
    drained = bool(getattr(actual, 'drained', False))
    utf8_valid = bool(getattr(actual, 'utf8_valid', False))
    failure = getattr(actual, 'failure', None)
    complete = drained and utf8_valid and eof.get('stdout') is True and eof.get('stderr') is True
    refs = {}
    for stream in ('stdout', 'stderr'):
        ref = getattr(actual, stream + '_ref', None)
        digest = getattr(actual, stream + '_sha256', None)
        refs[stream + '_ref'] = ref if ref and ref['sha256'] == digest else None
    if not all(refs.values()):
        complete = False
        failure = failure or 'original runtime log write or readback failed'
    outcome = 'released' if complete and failure is None else 'released_failed'
    document = {
        'schema': CAPTURE_SCHEMA, 'drained': drained,
        'reader_eof': {'stdout': eof.get('stdout') is True, 'stderr': eof.get('stderr') is True},
        'utf8_valid': utf8_valid, 'outcome': outcome, **refs}
    if outcome == 'released_failed':
        document['failure'] = failure or 'incomplete actual capture'
    return document


def _phase_request(request, phase):
    cloned = copy.deepcopy(request)
    cloned['phase'] = phase
    key = request['idempotency_key']
    suffix = ':' + phase
    cloned['idempotency_key'] = key if key.endswith(suffix) else key + suffix
    return cloned


def accept_failure(state, row, request, proof):
    import json

    payload = request['payload']
    if set(payload) != {'evidence'}:
        raise ValueError('resource failed process acceptance evidence required')
    accepted = json.loads(read_ref(payload['evidence']))
    if not isinstance(accepted, dict) or set(accepted) != _FAILURE_KEYS:
        raise ValueError('resource failed process acceptance fields invalid')
    policy = for_item(state, row)
    if (proof.get('scope_complete') is not True or accepted['actor_id'] != proof['actor_id']
            or accepted['author_id'] != policy['author_id']
            or accepted['idempotency_key'] != request['idempotency_key']):
        raise ValueError('resource failed process acceptance actor or original request mismatch')
    process = row.get('process')
    if not isinstance(process, dict) or process.get('occupancy') != 'held':
        raise ValueError('resource failed process not pending acceptance')
    process['failure_acceptance'] = accepted
    process['occupancy'] = 'released_failed'
    if not qualified_physical_release(row):
        raise ValueError('resource failed process original release proof incomplete')
    row['reason'] = 'independent failure acceptance recorded; business status unchanged'
    return row


def _merge(process, request, observed):
    key = request['idempotency_key']
    if request['phase'] == 'spawn':
        if process.get('spawn') is not None:
            if process.get('idempotency_key') == key:
                return process
            raise ValueError('resource process spawn already recorded')
        process.update({'schema': PROCESS_SCHEMA, 'spawn': observed, 'stop': None,
                        'finish': None, 'occupancy': 'held',
                        'attempt_id': request['attempt_id'],
                        'argv_digest': request['argv_digest'],
                        'source_binding_digest': canonical_digest(request['source_binding']),
                        'idempotency_key': key,
                        'reason': 'original spawn observed while child still running'})
        return process
    if process.get('spawn') is None:
        raise ValueError('resource process stop/finish requires original spawn')
    if (process.get('attempt_id') != request['attempt_id']
            or process.get('argv_digest') != request['argv_digest']
            or process.get('source_binding_digest') != canonical_digest(request['source_binding'])):
        raise ValueError('resource process original attempt binding drift')
    if request['phase'] == 'stop':
        if process.get('stop') not in (None, observed):
            raise ValueError('resource process original stop drift')
        process['stop'] = observed
        process['reason'] = ('original stop observed; EOF/raw capture remains unknown'
                             if process.get('occupancy') not in ('released', 'released_failed')
                             else 'original stop observed')
        return process
    capture = process.get('capture')
    if not _capture(capture, require_raw=False):
        raise ValueError('resource process finish requires typed runtime capture')
    process['finish'] = observed
    process['occupancy'] = 'released' if capture['outcome'] == 'released' else 'held'
    process['reason'] = 'terminal with typed actual capture; business acceptance separate'
    return process


install_facade_bridge(__name__, (_resource_process_helpers,))
