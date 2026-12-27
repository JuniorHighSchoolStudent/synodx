"""PC2/C4 原进程 custody：host/Popen 边界、capture/snapshot 与 stop 生产。

范围：ProjectExecutionCustody.start/observe/finish 与 record_original_stop/reconcile。
stop 只在原 runtime_capture.deliver 内采同一 Popen/ActualCapture；一次
Store._mutate_managed 回调先 native reducer、再 LC reducer、最后完整 release 归约，
同 state/同 next_revision 提交。capture 不足只落 native stop 并 HOLD，不丢事实。
"""

from contextlib import contextmanager
from synodx.runtime import process_observation
from synodx.orchestration.pipeline import (
    reconciliation,
    project_execution_contracts as contracts,
    project_execution_read as reader,
)
from synodx.runtime.execution import runtime_capture
from synodx.storage.store import store_lifecycle
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest

from synodx.orchestration.pipeline.project_execution_custody_helpers import (
    AXIS,
    _parent_of,
    capture_complete,
    host_binding,
    native_request,
    snapshot_for,
    stop_observation,
    verify_git_root,
    verify_pre_head,
    git_toplevel,
    git_identity,
    source_refs,
    artifact_refs,
    input_digest,
    capture_value,
    verify_raw,
)

from synodx.orchestration.pipeline import (
    project_execution_custody_helpers as _project_execution_custody_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _envelope(ctx, operation, observation, capture):
    key = 'project-execution:%s:%s:%s' % (
        operation, ctx['permit_record']['record_digest'],
        observation['stop_observation_digest'])
    return {
        'schema': contracts.EXECUTION_SCHEMA, 'idempotency_key': key,
        'receipt_id': key, 'work_ref': ctx['work_ref'], 'axis': AXIS,
        'source': contracts._text(
            reader.document(ctx['permit_record']).get('source')),
        'parent_work_ref': _parent_of(ctx),
        'evidence_refs': [ref for ref in (
            capture['stdout_ref'], capture['stderr_ref']) if ref is not None],
        'observation': observation}


def release_request(ctx, execution_receipt_digest):
    key = 'project-execution:release:' + execution_receipt_digest
    return {
        'schema': contracts.EXECUTION_SCHEMA, 'idempotency_key': key,
        'receipt_id': key, 'work_ref': ctx['work_ref'], 'axis': AXIS,
        'source': contracts._text(
            reader.document(ctx['permit_record']).get('source')),
        'parent_work_ref': _parent_of(ctx), 'evidence_refs': [],
        'observation': {
            'operation': 'release',
            'permit_record_digest': ctx['permit_record']['record_digest'],
            'claim_id': ctx['claim_id'], 'epoch': ctx['epoch'],
            'attempt_id': ctx['attempt_id'],
            'execution_receipt_digest': execution_receipt_digest,
            'reason': 'original_process_stopped'}}


def _previous_stop(state, digest, claim_id):
    if digest is None:
        raise ConfigError('previous_stop_unproven')
    value = reader.document(reader.by_digest(state, digest))
    observation = value.get('observation')
    if (value.get('axis') != AXIS or not isinstance(observation, dict)
            or observation.get('operation') not in reader.STOP_OPERATIONS
            or observation.get('claim_id') != claim_id):
        raise ConfigError('previous_stop_unproven')
    return observation


def _apply_stop(store, state, next_revision, proc, ctx, operation, capture,
                snapshot, producer, permit_digest, previous, hold):
    if operation == 'stop':
        native = reconciliation.apply_original_stop(
            store, state, next_revision, proc, claim_id=ctx['claim_id'],
            epoch=ctx['epoch'])
        stop_digest = contracts._digest(native['native_stop']['record_digest'])
    else:
        observation = _previous_stop(state, previous, ctx['claim_id'])
        stop_digest = contracts._digest(observation.get('stop_observation_digest'))
        reader.native_stop(state, stop_digest)
    observation = stop_observation(
        ctx, operation, stop_digest, capture, snapshot, producer,
        permit_digest, previous)
    request = _envelope(ctx, operation, observation, capture)
    dirty, result = store_lifecycle.apply_receipt_in_state(
        store, state, next_revision, request)
    if not dirty or result.get('decision') not in ('appended', 'idempotent'):
        return False, result
    if capture_complete(capture):
        release = release_request(ctx, result['item_digest'])
        dirty_release, release_result = store_lifecycle.apply_receipt_in_state(
            store, state, next_revision, release)
        if not dirty_release or release_result.get('decision') not in (
                'appended', 'idempotent'):
            hold['release'] = release_result
    return True, result


def _record_stop(store, proc, actual, operation, producer,
                 permit_record_digest, previous_stop_record_digest,
                 expected_revision):
    if isinstance(expected_revision, bool) or type(expected_revision) is not int:
        raise ConfigError('type_invalid')
    if not runtime_capture.is_original_delivery(proc, actual):
        raise ConfigError('capture_not_original_delivery')
    state = store.read()
    if state.get('revision') != expected_revision:
        raise ConfigError('revision_conflict')
    ctx = reader.permit_context(store, state, permit_record_digest, True)
    manifest = ctx['launch_manifest']
    if operation == 'stop':
        if previous_stop_record_digest is not None:
            raise ConfigError('stop_predecessor_forbidden')
    else:
        _previous_stop(state, previous_stop_record_digest, ctx['claim_id'])
    verify_git_root(store, state, ctx['work_spec'], manifest['cwd'])
    verify_pre_head(manifest)
    capture, snapshot = snapshot_for(ctx, actual)
    if (not capture_complete(capture)
            and (capture['stdout_ref'] is None
                 or capture['stderr_ref'] is None)):
        _native_only(store, proc, ctx, expected_revision)
        raise ConfigError('capture_incomplete')

    hold = {'release': None}

    def apply(current, next_revision):
        return _apply_stop(
            store, current, next_revision, proc, ctx, operation, capture,
            snapshot, producer, permit_record_digest,
            previous_stop_record_digest, hold)

    result = store._mutate_managed(apply)
    if hold['release'] is not None:
        raise ConfigError(
            'release_hold: %s' % hold['release'].get('code'))
    return result


def _native_only(store, proc, ctx, expected_revision):
    def apply(state, next_revision):
        reconciliation.apply_original_stop(
            store, state, next_revision, proc, claim_id=ctx['claim_id'],
            epoch=ctx['epoch'])
        return True, {'decision': 'appended'}

    store._mutate_managed(apply)


def record_original_stop(store, proc, actual, *, permit_record_digest,
                         expected_revision):
    """只在原 runtime_capture.deliver 内消费同一 Popen/ActualCapture 记录 stop。"""
    return _record_stop(
        store, proc, actual, 'stop', record_original_stop,
        permit_record_digest, None, expected_revision)


def record_original_reconcile(store, proc, actual, *, permit_record_digest,
                              previous_stop_record_digest, expected_revision):
    """同 stop 因果；previous_stop_record_digest 指准确前次 stop/reconcile。"""
    return _record_stop(
        store, proc, actual, 'reconcile', record_original_reconcile,
        permit_record_digest, previous_stop_record_digest, expected_revision)


class ProjectExecutionCustody:
    """一次正式 permit 与同一原进程的对账边界；start/observe/finish 沿原接口。"""

    def __init__(self, store, permit_record_digest):
        self.store = store
        self.permit_record_digest = permit_record_digest
        self._started = False
        self._claim = None

    @contextmanager
    def start(self, argv):
        from synodx.policy.quorum import goal_authorization
        if not process_observation._supported_runtime():
            raise ConfigError('runtime_unsupported')
        state = self.store.read()
        ctx = reader.permit_context(
            self.store, state, self.permit_record_digest, False)
        from synodx.orchestration.pipeline.project_execution import require_current_mode
        require_current_mode(self.store, state, ctx['work_ref'])
        manifest = ctx['launch_manifest']
        host_binding(manifest)
        verify_git_root(self.store, state, ctx['work_spec'], manifest['cwd'])
        verify_pre_head(manifest)
        if canonical_digest(list(argv)) != canonical_digest(manifest.get('argv')):
            raise ConfigError('launch_argv_mismatch')
        claim = reader.claim(state, ctx['claim_id'])
        if (claim.get('occupancy') != 'held'
                or claim.get('epoch') != ctx['epoch']):
            raise ConfigError('permit_not_current')
        context = reader.document(ctx['permit_record'])['observation'].get(
            'goal_context')
        if not isinstance(context, dict) or not isinstance(
                context.get('goal_id'), str):
            raise ConfigError('goal_context_missing')
        if goal_authorization.currentness(
                state, self.store.root, context['goal_id']) != 'ok':
            raise ConfigError('goal_source_not_current')
        self._started = True
        self._claim = claim
        yield

    def observe(self, kind, proc):
        if not self._started:
            raise ConfigError('custody_not_started')
        if kind == 'spawn':
            request = native_request(self._claim, 'spawn')
            for attempt in (0, 1):
                request['expected_revision'] = self.store.read()['revision']
                result = self.store.record_spawn(request, proc)
                if (result.get('decision') == 'conflict'
                        and result.get('code') == 'revision_conflict'
                        and attempt == 0):
                    continue
                break
            if result.get('decision') not in ('appended', 'idempotent'):
                raise ConfigError('native_spawn_unproven')
            return None
        if kind == 'stop':
            process_observation.observe_original(proc)
            return None
        raise ConfigError('observe_kind_invalid')

    def finish(self, proc, actual):
        if not self._started:
            raise ConfigError('custody_not_started')
        return record_original_stop(
            self.store, proc, actual,
            permit_record_digest=self.permit_record_digest,
            expected_revision=self.store.read()['revision'])


__all__ = [
    'ProjectExecutionCustody', 'host_binding', 'git_identity', 'source_refs',
    'artifact_refs', 'input_digest', 'capture_value', 'capture_complete',
    'verify_raw', 'snapshot_for', 'record_original_stop',
    'record_original_reconcile']


install_facade_bridge(__name__, (_project_execution_custody_helpers,))
