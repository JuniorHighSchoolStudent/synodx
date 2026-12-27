"""Extracted submodule ``project_pin_reservation_helpers`` from ``project_pin_reservation.py``."""

import copy
from synodx.policy.quorum import goal_scope
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.orchestration.pipeline.lifecycle_axes import (
    digest as _digest,
    mapping as _mapping,
    text as _text,
)
from synodx.runtime.paths import canonical_absolute
from synodx.storage.store.store import canonical_digest


AXIS = 'project_pin_reservation'


REQUEST_SCHEMA = 'project-pin-reservation-request/1'


RESERVE = 'reserve'


RELEASE = 'release'


CLEANUP_SOURCE = 'project_pin:cleanup'


REASONS = frozenset((
    'pin_recorded', 'issue_rejected', 'cancelled', 'authority_revoked',
    'goal_revoked', 'interrupted_pin_only'))


OBSERVATION_KEYS = frozenset((
    'operation', 'authority_record_digest', 'goal_context', 'attempt_id',
    'role_instance_id', 'reservation_record_digest', 'claim_id', 'epoch',
    'reason', 'pin_digest'))


CLAIM_KEY_PREFIX = 'pc-pin:'


EXIT_KEY_PREFIX = 'pc-exit:'


def _revision(value):
    if isinstance(value, bool) or type(value) is not int or value < 0:
        raise ConfigError('type_invalid')
    return value


def _ref(value):
    _mapping(value, frozenset(('path', 'sha256')))
    return {'path': _text(value['path']), 'sha256': _digest(value['sha256'])}


def validate_observation(value):
    """按闭集校验并归一化 reservation observation；纯形状，不做 IO。"""
    _mapping(value, OBSERVATION_KEYS)
    operation = value['operation']
    if operation not in (RESERVE, RELEASE):
        raise ConfigError('type_invalid')
    authority = _digest(value['authority_record_digest'])
    attempt = _text(value['attempt_id'])
    role = _text(value['role_instance_id'])
    if operation == RESERVE:
        return _reserve_observation(value, authority, attempt, role)
    return _release_observation(value, authority, attempt, role)


def _reserve_observation(value, authority, attempt, role):
    if any(value[key] is not None for key in (
            'reservation_record_digest', 'claim_id', 'epoch', 'reason',
            'pin_digest')):
        raise ConfigError('type_invalid')
    context = value['goal_context']
    _mapping(context, goal_scope.CONTEXT_KEYS)
    return {
        'operation': RESERVE, 'authority_record_digest': authority,
        'goal_context': copy.deepcopy(context), 'attempt_id': attempt,
        'role_instance_id': role, 'reservation_record_digest': None,
        'claim_id': None, 'epoch': None, 'reason': None, 'pin_digest': None}


def _release_observation(value, authority, attempt, role):
    if value['goal_context'] is not None:
        raise ConfigError('type_invalid')
    reservation = _digest(value['reservation_record_digest'])
    claim_id = _text(value['claim_id'])
    epoch = _revision(value['epoch'])
    if epoch < 1:
        raise ConfigError('type_invalid')
    reason = value['reason']
    if reason not in REASONS:
        raise ConfigError('type_invalid')
    pin = value['pin_digest']
    if reason == 'pin_recorded':
        pin = _digest(pin)
    elif pin is not None:
        raise ConfigError('type_invalid')
    return {
        'operation': RELEASE, 'authority_record_digest': authority,
        'goal_context': None, 'attempt_id': attempt, 'role_instance_id': role,
        'reservation_record_digest': reservation, 'claim_id': claim_id,
        'epoch': epoch, 'reason': reason, 'pin_digest': pin}


def _reserve(state, next_revision, document, request, controller_check, store):
    from synodx.storage.store.store_claim import _claim_rows, new_pin_claim_row, pin_claim_slot
    _reserve_authority(state, document, request, controller_check, store)
    loaded = _claim_rows(state)
    if loaded is None:
        return 'claim_record_unverifiable'
    data, claims = loaded
    key = CLAIM_KEY_PREFIX + request['idempotency_key']
    slot = pin_claim_slot(claims, key, document['work_ref'])
    if isinstance(slot, str):
        return slot
    claim = new_pin_claim_row(
        canonical_digest(request), document['work_ref'], next_revision, slot,
        key)
    claims.append(claim)
    data['claims'] = claims
    return None


def _reserve_authority(state, document, request, controller_check, store):
    from synodx.policy.quorum import goal_authorization
    from synodx.orchestration.pipeline import project_pin_authority
    row = project_pin_authority.current_authority(state)
    if row is None:
        raise ValueError('project pin authority not current')
    observation = row['document']['observation']
    snapshot = observation['authority']
    pin = document['observation']
    if row['record_digest'] != pin['authority_record_digest']:
        raise ValueError('project pin authority digest mismatch')
    if (observation['operation'] != 'adopt'
            or snapshot.get('purpose') != 'readonly_pin_only'):
        raise ValueError('project pin authority is not pin-only')
    context = pin['goal_context']
    if (snapshot['project_id'] != context['project_id']
            or snapshot['binding_digest'] != context['binding_digest']
            or document['work_ref'] not in snapshot['work_refs']
            or pin['role_instance_id'] not in snapshot['role_instance_ids']
            or document['source'] != snapshot['receiver_id']):
        raise ValueError('project pin reservation outside authority snapshot')
    if canonical_absolute(snapshot['root']) != canonical_absolute(store.root):
        raise ValueError('project pin authority root mismatch')
    goal = goal_authorization.require_action(store, state, context)
    _verify_controller(store, state, request, row, goal['goal_record_digest'],
                       controller_check)


def _subject(store, state, request, adoption_row, goal_digest):
    observation = adoption_row['document']['observation']
    snapshot = observation['authority']
    return {
        'axis': AXIS, 'root': canonical_absolute(store.root),
        'project_id': snapshot['project_id'],
        'binding_digest': snapshot['binding_digest'],
        'operation': RESERVE, 'revision': state['revision'],
        'config_digest': state['config_digest'],
        'request_digest': canonical_digest(request),
        'origin_authority_ref': _ref(observation['origin_authority_ref']),
        'authority_ref': _ref(observation['authority_ref']),
        'source_use_ref': _ref(observation['source_use_ref']),
        'grant_ref': _ref(observation['grant_ref']),
        'authority_record_digest': adoption_row['record_digest'],
        'goal_record_digest': goal_digest}


def _verify_controller(store, state, request, adoption_row, goal_digest,
                       controller_check):
    if not callable(controller_check):
        raise ValueError('trusted project pin controller required')
    from synodx.orchestration.pipeline import project_pin_authority
    observation = adoption_row['document']['observation']
    subject = _subject(store, state, request, adoption_row, goal_digest)
    proof = controller_check(AXIS, subject)
    project_pin_authority._verify_proof(
        proof, subject, observation['authority'], observation['authority_ref'],
        observation['origin_authority_ref'], observation['source_use_ref'],
        observation['grant_ref'])


def _find_row(rows, axis, digest):
    for row in rows:
        if row['document']['axis'] == axis and row['record_digest'] == digest:
            return row
    return None


def _has_process_evidence(state, claim):
    """原 reconciliation 或同 WorkRef 的 process LC 任一存在即视为未知进程证据。"""
    data = state.get('data', {})
    rows = data.get('reconciliation_observations', [])
    if not isinstance(rows, list):
        return True
    for row in rows:
        if not isinstance(row, dict):
            return True
        if row.get('claim_id') == claim['claim_id']:
            return True
    receipts = data.get('lifecycle_receipts', [])
    if not isinstance(receipts, list):
        return True
    for row in receipts:
        document = row.get('document') if isinstance(row, dict) else None
        if not isinstance(document, dict):
            return True
        if (document.get('axis') == 'process'
                and document.get('work_ref') == claim.get('work_ref')):
            return True
    return False


def _pin_present(state, claim, digest):
    deployment = state.get('data', {}).get('deployment_state')
    if not isinstance(deployment, dict):
        return False
    pins = deployment.get('attempt_pins')
    if not isinstance(pins, list):
        return False
    for pin in pins:
        if not isinstance(pin, dict):
            continue
        try:
            matched = canonical_digest(pin) == digest
        except (TypeError, ValueError, OverflowError):
            matched = False
        if not matched:
            continue
        provenance = pin.get('dispatch_provenance')
        if (isinstance(provenance, dict)
                and provenance.get('claim_id') == claim['claim_id']
                and provenance.get('lease_epoch') == claim['epoch']):
            return True
    return False
