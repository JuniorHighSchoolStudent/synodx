"""Store 受管边界守卫与受管变更事务：递归拒绝 payload 中的受管字段与 schema、
受管写入分类、attempt-pin 签发请求的形状校验，以及原子签发事务。
Store 仅保留薄门面。"""

import copy
import sqlite3
from synodx.policy.quorum.authority_guard import ConfigError

from synodx.storage.store.store_transaction_helpers import (
    ATTEMPT_PIN_ISSUANCE_SCHEMA,
    WRITE_RESULT_SCHEMA,
    _NoWriteResult,
    _canonical_digest,
    _carrier_views,
    _validate_attempt_pin_context,
    MANAGED_PARENT_KEYS,
    MANAGED_SCHEMAS,
    ATTEMPT_PIN_ISSUE_REQUEST_SCHEMA,
    ATTEMPT_PIN_ISSUE_REQUEST_KEYS,
    ATTEMPT_PIN_CONTEXT_KEYS,
    ATTEMPT_REGISTRY_KEYS,
    guard_managed_payload,
    classify_managed_write,
    validate_attempt_pin_issue_request,
)

from synodx.storage.store import (
    store_transaction_helpers as _store_transaction_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _match_issuance(issuances, idempotency_key):
    """按 idempotency_key 精确匹配；多于一条命中时 fail closed。"""
    matches = []
    for issuance in issuances:
        if not isinstance(issuance, dict):
            raise ValueError('invalid carrier: attempt_pin_issuances')
        if issuance.get('idempotency_key') == idempotency_key:
            matches.append(issuance)
    if len(matches) > 1:
        raise ValueError('duplicate idempotency_key: attempt_pin_issuances')
    return matches[0] if matches else None


def _match_attempt_pin(pins, project_id, attempt_id):
    """按 (project_id, attempt_id) 精确匹配；非 dict 或多于一条时 fail closed。"""
    matches = []
    for pin in pins:
        if not isinstance(pin, dict):
            raise ValueError('invalid carrier: attempt_pins')
        if (pin.get('project_id') == project_id
                and pin.get('attempt_id') == attempt_id):
            matches.append(pin)
    if len(matches) > 1:
        raise ValueError('duplicate attempt identity: attempt_pins')
    return matches[0] if matches else None


def _guard_new_attempt_pin(state, deployment, issuances, request,
                           request_digest, expected_revision):
    """幂等键、revision、identity 前置；命中即 no-write，不改状态。"""
    matched = _match_issuance(issuances, request['idempotency_key'])
    if matched is not None:
        if matched['request_digest'] == request_digest:
            raise _NoWriteResult(_replay_result(matched))
        raise _NoWriteResult(
            _digest_conflict_result(
                matched, request_digest, state['revision']))
    if state['revision'] != expected_revision:
        raise _NoWriteResult(
            _write_result(
                'conflict', 'revision_conflict', None, request_digest,
                state['revision']))
    existing = _match_attempt_pin(
        deployment['attempt_pins'], request['project_id'],
        request['attempt_id'])
    if existing is not None:
        raise _NoWriteResult(
            _write_result(
                'conflict', 'identity_conflict',
                _canonical_digest(existing), request_digest,
                state['revision']))


def _decision_reevaluation_key(decision):
    if not isinstance(decision, dict):
        raise ValueError('invalid carrier: selection_decisions')
    return decision.get('consumed_observation_reevaluation_key')


def _reuse_or_append_decision(decisions, incoming):
    """同 reevaluation key 的相同 SelectionDecision 复用；digest 不同则冲突。"""
    key = _decision_reevaluation_key(incoming)
    existing = None
    for decision in decisions:
        if _decision_reevaluation_key(decision) != key:
            continue
        if existing is not None:
            raise ValueError('duplicate reevaluation key: selection_decisions')
        existing = decision
    if existing is None:
        decisions.append(incoming)
        return incoming
    if _canonical_digest(existing) == _canonical_digest(incoming):
        return existing
    raise _NoWriteResult(_write_result(
        'conflict', 'selection_decision_conflict',
        _canonical_digest(existing), None, None))


def _write_result(decision, code, item_digest, request_digest,
                  store_revision):
    return {
        'schema': WRITE_RESULT_SCHEMA,
        'decision': decision,
        'code': code,
        'collection': 'attempt_pins',
        'item_digest': item_digest,
        'request_digest': request_digest,
        'store_revision': store_revision,
    }


def _replay_result(issuance):
    return _write_result(
        'idempotent', 'idempotent_same_digest', issuance['pin_digest'],
        issuance['request_digest'], issuance['store_revision'])


def _digest_conflict_result(issuance, request_digest, store_revision):
    return _write_result(
        'conflict', 'digest_conflict', issuance['pin_digest'],
        request_digest, store_revision)


def _build_issuance(request, pin_digest, decision_digest, store_revision,
                    request_digest):
    issuance = {
        'schema': ATTEMPT_PIN_ISSUANCE_SCHEMA,
        'idempotency_key': request['idempotency_key'],
        'request_digest': request_digest,
        'pin_digest': pin_digest,
        'project_id': request['project_id'],
        'attempt_id': request['attempt_id'],
        'binding_digest': request['binding_digest'],
        'selection_decision_digest': decision_digest,
        'store_revision': store_revision,
    }
    issuance['issuance_digest'] = _canonical_digest(issuance)
    return issuance


def issue_attempt_pin_transaction(store, request, *, expected_revision,
                                  controller_check=None):
    def apply(state, next_revision):
        try:
            deployment, registry, decisions, initialized = _carrier_views(
                state.get('data'))
            request_digest = _canonical_digest(request)
            _guard_new_attempt_pin(
                state, deployment, registry['attempt_pin_issuances'],
                request, request_digest, expected_revision)
            from synodx.orchestration.pipeline import lifecycle_axes
            context, pc_context = lifecycle_axes.pin_source_context(
                store, state, request, controller_check, initialized)
            _validate_attempt_pin_context(context)
            decision = copy.deepcopy(context['selection_decision'])
            pin = copy.deepcopy(context['pin'])
            pin_digest = _canonical_digest(pin)
            try:
                stored = _reuse_or_append_decision(decisions, decision)
            except _NoWriteResult as conflict:
                conflict.result['request_digest'] = request_digest
                conflict.result['store_revision'] = state['revision']
                raise
            decision_digest = _canonical_digest(stored)
            issuance = _build_issuance(
                request, pin_digest, decision_digest, next_revision,
                request_digest)
            deployment['attempt_pins'].append(pin)
            registry['attempt_pin_issuances'].append(issuance)
            if initialized or not pc_context:
                data = state.setdefault('data', {})
                data['deployment_state'] = deployment
                data['attempt_registry'] = registry
                data['selection_decisions'] = decisions
            if pc_context:
                from synodx.orchestration.pipeline import project_pin_reservation
                exit_request = project_pin_reservation.pin_exit_request(
                    state, request, pin_digest)
                if exit_request is not None:
                    project_pin_reservation.close_after_pin(
                        store, state, next_revision, exit_request, pin_digest)
            return True, _write_result(
                'appended', 'attempt_pin_appended', pin_digest,
                request_digest, next_revision)
        except _NoWriteResult as no_write:
            return False, no_write.result

    return copy.deepcopy(store._mutate_managed(apply))


def mutate_managed_transaction(store, apply, publish=True, *, existing_only=False):
    from synodx.telemetry.resources.resource_control import mutation_scope
    if existing_only:
        _require_existing_store(store)
    with mutation_scope(store):
        return _mutate_managed_unlocked(
            store, apply, publish, existing_only=existing_only)


def _require_existing_store(store):
    """existing_only 前置只读探测：缺库不重建、未初始化/异库不改写，仅映射固定 code。"""
    if not store.db_path.exists():
        raise ConfigError('store_missing')
    try:
        conn = store._connect(create=False)
    except sqlite3.OperationalError:
        raise ConfigError('store_missing')
    try:
        try:
            row = conn.execute(
                'SELECT snapshot FROM state WHERE id = 1').fetchone()
        except sqlite3.OperationalError:
            raise ConfigError('store_uninitialized')
    finally:
        conn.close()
    if row is None:
        raise ConfigError('store_uninitialized')


def _mutate_managed_unlocked(store, apply, publish=True, *, existing_only=False):
    """受管变更事务：dirty 时一次 revision 与一个 event 同事务提交，提交后才 publish。"""
    conn = store._connect(create=not existing_only)
    committed = False
    try:
        if not existing_only:
            store._ensure_schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        try:
            state = store._load_state(conn)
        except (sqlite3.OperationalError, RuntimeError):
            if existing_only:
                raise ConfigError('store_uninitialized')
            raise
        next_revision = state['revision'] + 1
        dirty, result = apply(state, next_revision)
        if type(dirty) is bool:
            if dirty:
                state['revision'] = next_revision
                store._record(conn, state)
                conn.execute('COMMIT')
                committed = True
            else:
                conn.execute('ROLLBACK')
        else:
            raise ConfigError('type_invalid')
    except BaseException:
        store._rollback(conn)
        raise
    finally:
        conn.close()
    if committed and publish:
        try:
            store.publish()
        except BlockingIOError:
            pass  # 发布锁忙：仅受控延后，事件已落 events outbox，后续 publish 重放
    return result


install_facade_bridge(__name__, (_store_transaction_helpers,))
