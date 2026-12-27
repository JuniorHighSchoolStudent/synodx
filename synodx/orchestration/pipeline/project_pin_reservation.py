"""PC-1 pin-only reservation owner：预留、安全释放与一次有界中断退出。
claim/1 构造/签名归 store_claim，LC 信封归 store_lifecycle，本模块不复制算法。
共享接线：lifecycle_axes 注册本轴且不派生 work_fact；store_lifecycle 分派本模块
validate_observation/apply_receipt；project_pin 追加 pin 后同 CAS 调 close_after_pin；
Runner 每轮先调一次 advance_exit。状态：候选实现，未测，不声称通过。
"""

from synodx.policy.quorum.authority_guard import ConfigError
from synodx.orchestration.pipeline.lifecycle_axes import digest as _digest, text as _text
from synodx.storage.store.store import canonical_digest

from synodx.orchestration.pipeline.project_pin_reservation_helpers import (
    AXIS,
    CLAIM_KEY_PREFIX,
    CLEANUP_SOURCE,
    EXIT_KEY_PREFIX,
    RELEASE,
    REQUEST_SCHEMA,
    RESERVE,
    _find_row,
    _has_process_evidence,
    _pin_present,
    _reserve,
    validate_observation,
    REASONS,
    OBSERVATION_KEYS,
)

from synodx.orchestration.pipeline import (
    project_pin_reservation_helpers as _project_pin_reservation_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def apply_receipt(state, next_revision, document, request, controller_check,
                  *, store):
    """原 LC proceed 后的受权执行；返回冲突码或 None（None 放行信封追加）。"""
    if document.get('axis') != AXIS or request.get('schema') != REQUEST_SCHEMA:
        raise ConfigError('type_invalid')
    observation = document['observation']
    if observation['operation'] == RESERVE:
        return _reserve(state, next_revision, document, request,
                        controller_check, store)
    if document['source'] != CLEANUP_SOURCE:
        return 'release_source_unproven'
    if observation['reason'] == 'pin_recorded':
        key = (EXIT_KEY_PREFIX + observation['claim_id'] + ':pin:'
               + observation['pin_digest'])
        if (request.get('idempotency_key') != key
                or document['receipt_id'] != key):
            return 'pin_exit_key_mismatch'
    return _release_claim(state, next_revision, document)


def _release_claim(state, next_revision, document):
    from synodx.orchestration.pipeline import project_pin_authority
    from synodx.storage.store.store_claim import _claim_rows, _release_in_reconciliation, held_pin_claim
    from synodx.storage.store.store_lifecycle import _load_rows
    observation = document['observation']
    try:
        rows = _load_rows(state)[1]
    except (ConfigError, ValueError, KeyError, TypeError):
        return 'reservation_record_unverifiable'
    adoption = _find_row(
        rows, project_pin_authority.AXIS, observation['authority_record_digest'])
    reservation = _find_row(
        rows, AXIS, observation['reservation_record_digest'])
    if adoption is None or reservation is None:
        return 'reservation_record_unverifiable'
    adopted = adoption['document']['observation']
    snapshot = adopted['authority']
    if (adopted['operation'] != 'adopt'
            or snapshot.get('purpose') != 'readonly_pin_only'):
        return 'authority_scope_unproven'
    reserve = reservation['document']['observation']
    if (reserve['operation'] != RESERVE
            or reservation['document']['work_ref'] != document['work_ref']
            or reserve['authority_record_digest']
            != observation['authority_record_digest']
            or reserve['attempt_id'] != observation['attempt_id']
            or reserve['role_instance_id'] != observation['role_instance_id']):
        return 'reservation_identity_conflict'
    loaded = _claim_rows(state)
    if loaded is None:
        return 'claim_record_unverifiable'
    claim = next((row for row in loaded[1]
                  if row['claim_id'] == observation['claim_id']), None)
    if claim is None:
        return 'claim_unproven'
    if (claim['epoch'] != observation['epoch']
            or claim['work_ref'] != document['work_ref']
            or claim['idempotency_key']
            != CLAIM_KEY_PREFIX + reservation['idempotency_key']
            or claim['request_digest'] != reservation['request_digest']):
        return 'claim_unproven'
    if held_pin_claim(loaded[1], claim['claim_id']) is None:
        return 'claim_started'
    if _has_process_evidence(state, claim):
        return 'unknown_process'
    if observation['reason'] == 'pin_recorded' and not _pin_present(
            state, claim, observation['pin_digest']):
        return 'pin_record_unproven'
    _release_in_reconciliation(claim, next_revision)
    return None


def _request_document(request):
    from synodx.storage.store.store_lifecycle import REQUEST_KEYS
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
        raise ConfigError('type_invalid')
    if request['schema'] != REQUEST_SCHEMA or request['axis'] != AXIS:
        raise ConfigError('schema_unknown')
    document = {key: request[key] for key in REQUEST_KEYS
                if key not in ('schema', 'idempotency_key')}
    _text(document['receipt_id'])
    _text(document['work_ref'])
    _text(document['source'])
    if document['parent_work_ref'] is not None:
        raise ConfigError('type_invalid')
    if (document['evidence_refs'] is not None
            and not isinstance(document['evidence_refs'], list)):
        raise ConfigError('type_invalid')
    document['observation'] = validate_observation(document['observation'])
    return document


def _append_envelope(state, next_revision, document, request):
    from synodx.storage.store.store_lifecycle import _envelope
    data = state.get('data')
    if not isinstance(data, dict):
        raise ConfigError('type_invalid')
    rows = data.setdefault('lifecycle_receipts', [])
    if not isinstance(rows, list):
        raise ConfigError('type_invalid')
    key = request['idempotency_key']
    if any(isinstance(row, dict) and row.get('idempotency_key') == key
           for row in rows):
        raise ValueError('identity_conflict')
    envelope = _envelope(document, key, canonical_digest(request),
                         next_revision)
    rows.append(envelope)
    return envelope['record_digest']


def pin_exit_request(state, issue_request, pin_digest):
    """由真实 pin-only held claim 构造 pin_recorded 退出 request；无则 None。

    仅复用原 reservation/claim 行，不改旧 stage/resource-exit claim 语义。
    """
    from synodx.storage.store.store_claim import _claim_rows, held_pin_claim
    from synodx.storage.store.store_lifecycle import _load_rows
    digest = _digest(pin_digest)
    provenance = issue_request['dispatch_provenance']
    loaded = _claim_rows(state)
    if loaded is None:
        raise ValueError('claim_record_unverifiable')
    claim = held_pin_claim(loaded[1], provenance['claim_id'])
    if claim is None or claim['epoch'] != provenance['lease_epoch']:
        return None
    reservation = _reservation_row(
        _load_rows(state)[1],
        claim['idempotency_key'][len(CLAIM_KEY_PREFIX):], claim)
    if reservation is None:
        raise ValueError('project pin reservation unavailable')
    observation = reservation['document']['observation']
    key = EXIT_KEY_PREFIX + claim['claim_id'] + ':pin:' + digest
    released = validate_observation({
        'operation': RELEASE,
        'authority_record_digest': observation['authority_record_digest'],
        'goal_context': None, 'attempt_id': observation['attempt_id'],
        'role_instance_id': observation['role_instance_id'],
        'reservation_record_digest': reservation['record_digest'],
        'claim_id': claim['claim_id'], 'epoch': claim['epoch'],
        'reason': 'pin_recorded', 'pin_digest': digest})
    document = {
        'receipt_id': key, 'work_ref': reservation['document']['work_ref'],
        'axis': AXIS, 'source': CLEANUP_SOURCE, 'parent_work_ref': None,
        'evidence_refs': [], 'observation': released}
    return {'schema': REQUEST_SCHEMA, 'idempotency_key': key, **document}


def close_after_pin(store, state, next_revision, request, pin_digest):
    """同签发 CAS 内释放原 claim 并追加 pin_recorded LC；失败抛错以整体回滚。"""
    document = _request_document(request)
    observation = document['observation']
    if observation['operation'] != RELEASE or observation['reason'] != 'pin_recorded':
        raise ValueError('pin_recorded release required')
    if observation['pin_digest'] != _digest(pin_digest):
        raise ValueError('pin digest mismatch')
    key = (EXIT_KEY_PREFIX + observation['claim_id'] + ':pin:'
           + observation['pin_digest'])
    if request['idempotency_key'] != key or document['receipt_id'] != key:
        raise ValueError('pin exit key mismatch')
    if document['source'] != CLEANUP_SOURCE:
        raise ValueError('pin release source unproven')
    code = _release_claim(state, next_revision, document)
    if code is not None:
        raise ValueError(code)
    return _append_envelope(state, next_revision, document, request)


def _reservation_row(rows, key, claim):
    for row in rows:
        document = row['document']
        observation = document['observation']
        if (document['axis'] == AXIS and observation['operation'] == RESERVE
                and row['idempotency_key'] == key
                and row['request_digest'] == claim['request_digest']
                and document['work_ref'] == claim['work_ref']):
            return row
    return None


def _interrupted_reservation(state, claim_id=None):
    from synodx.storage.store.store_claim import _claim_rows, held_pin_claim
    from synodx.storage.store.store_lifecycle import _load_rows
    try:
        rows = _load_rows(state)[1]
        loaded = _claim_rows(state)
    except (ConfigError, ValueError, KeyError, TypeError):
        return None
    if loaded is None:
        return None
    if claim_id is None:
        held = [row for row in loaded[1] if row['occupancy'] == 'held']
        if len(held) != 1:
            return None
        claim = held_pin_claim(held, held[0]['claim_id'])
    else:
        claim = held_pin_claim(loaded[1], claim_id)
    if claim is None:
        return None
    key = claim['idempotency_key'][len(CLAIM_KEY_PREFIX):]
    reservation = _reservation_row(rows, key, claim)
    if reservation is None or _has_process_evidence(state, claim):
        return None
    return reservation, claim


def _pin_exists_for(state, reservation, claim):
    deployment = state.get('data', {}).get('deployment_state')
    if deployment is None:
        return False
    if not isinstance(deployment, dict):
        return True
    pins = deployment.get('attempt_pins')
    if pins is None:
        return False
    if not isinstance(pins, list):
        return True
    attempt = reservation['document']['observation']['attempt_id']
    return any(
        not isinstance(pin, dict)
        or (isinstance(pin.get('dispatch_provenance'), dict)
            and pin['dispatch_provenance'].get('claim_id') == claim['claim_id'])
        or pin.get('attempt_id') == attempt
        for pin in pins)


def _interrupted_release(reservation, claim, reason='interrupted_pin_only'):
    source = reservation['document']
    observation = source['observation']
    key = EXIT_KEY_PREFIX + claim['claim_id'] + ':' + reason
    released = validate_observation({
        'operation': RELEASE,
        'authority_record_digest': observation['authority_record_digest'],
        'goal_context': None,
        'attempt_id': observation['attempt_id'],
        'role_instance_id': observation['role_instance_id'],
        'reservation_record_digest': reservation['record_digest'],
        'claim_id': claim['claim_id'],
        'epoch': claim['epoch'],
        'reason': reason,
        'pin_digest': None})
    document = {
        'receipt_id': key, 'work_ref': source['work_ref'], 'axis': AXIS,
        'source': CLEANUP_SOURCE, 'parent_work_ref': None,
        'evidence_refs': [], 'observation': released}
    request = {'schema': REQUEST_SCHEMA, 'idempotency_key': key, **document}
    return document, request


def advance_exit(store, state, *, reason='interrupted_pin_only', claim_id=None):
    """Runner 单步对账：无 pin 的 pin-only held 释放；issue 可指定精确 claim。

    返回 True 仅表示本次恰好推进一项；False 覆盖无工作、HOLD 与损坏。pin 已存在
    的 held 视为原子性损坏，保持 HOLD 不释放；不重签 pin，不触碰生产 claim。
    """
    found = _interrupted_reservation(state, claim_id)
    if found is None or _pin_exists_for(state, *found):
        return False
    document, request = _interrupted_release(*found, reason=reason)
    from synodx.storage.store.store_transactions import mutate_managed_transaction

    def apply(current, next_revision):
        fresh = _interrupted_reservation(current, claim_id)
        if fresh is None or fresh[1]['claim_id'] != found[1]['claim_id']:
            return False, False
        if _pin_exists_for(current, *fresh):
            return False, False
        if _release_claim(current, next_revision, document) is not None:
            return False, False
        _append_envelope(current, next_revision, document, request)
        return True, True

    return mutate_managed_transaction(store, apply) is True


install_facade_bridge(__name__, (_project_pin_reservation_helpers,))
