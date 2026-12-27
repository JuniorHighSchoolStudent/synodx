"""Extracted submodule ``project_execution_read_helpers`` from ``project_execution_read.py``."""

import copy
import json
from synodx.orchestration.pipeline import reconciliation, project_execution_contracts as contracts
from synodx.telemetry.resources import resource_policy
from synodx.storage.store import store_claim
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest


AXIS = 'project_execution'


ENVELOPE_SCHEMA = 'lifecycle-receipt-store-record/1'


ENVELOPE_KEYS = frozenset({
    'schema', 'record_digest', 'idempotency_key', 'request_digest',
    'store_revision', 'document'})


STOP_OPERATIONS = frozenset({'stop', 'reconcile'})


REVIEW_CATEGORIES = ('candidate_source', 'input_bundle', 'delivery',
                     'verification')


_ARTIFACTS = ('executable', 'entry', 'package', 'config', 'agent_artifact')


_ADAPTERS = ('codebuddy', 'kimi')


def read_json_ref(ref):
    try:
        data = resource_policy.read_ref(contracts._ref(ref))
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('file_ref_unavailable') from exc

    def reject(value):
        raise ValueError('non-finite number rejected')

    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError('duplicate key rejected')
            result[key] = item
        return result

    try:
        return json.loads(data, parse_constant=reject, object_pairs_hook=pairs)
    except (ValueError, TypeError) as exc:
        raise ConfigError('json_invalid') from exc


def envelopes(state):
    rows = (state.get('data') or {}).get('lifecycle_receipts', [])
    if not isinstance(rows, list):
        raise ConfigError('lifecycle_invalid')
    return rows


def document(row):
    value = row.get('document') if isinstance(row, dict) else None
    if not isinstance(value, dict):
        raise ConfigError('execution_receipt_unproven')
    return value


def signed_envelope(row):
    if not isinstance(row, dict) or set(row) != ENVELOPE_KEYS:
        raise ConfigError('execution_receipt_unproven')
    if row.get('schema') != ENVELOPE_SCHEMA:
        raise ConfigError('execution_receipt_unproven')
    contracts._revision(row.get('store_revision'))
    body = {key: value for key, value in row.items()
            if key != 'record_digest'}
    if row.get('record_digest') != canonical_digest(body):
        raise ConfigError('execution_receipt_unproven')
    return row


def by_digest(state, digest):
    matches = [row for row in envelopes(state)
               if isinstance(row, dict) and row.get('record_digest') == digest]
    if len(matches) != 1:
        raise ConfigError('execution_receipt_unproven')
    return matches[0]


def project_rows(state, operation):
    found = []
    for row in envelopes(state):
        value = row.get('document') if isinstance(row, dict) else None
        if not isinstance(value, dict) or value.get('axis') != AXIS:
            continue
        observation = value.get('observation')
        if isinstance(observation, dict) and observation.get('operation') == operation:
            found.append(row)
    return sorted(found, key=lambda item: item.get('store_revision') or 0)


def execution_op(state, digest, operation):
    row = by_digest(state, digest)
    value = document(row)
    observation = value.get('observation')
    if (value.get('axis') != AXIS or not isinstance(observation, dict)
            or observation.get('operation') != operation):
        raise ConfigError('execution_receipt_unproven')
    return row


def claim(state, claim_id):
    loaded = store_claim._claim_rows(state)
    if loaded is None:
        raise ConfigError('claim_record_unverifiable')
    matches = [row for row in loaded[1] if row.get('claim_id') == claim_id]
    if len(matches) != 1:
        raise ConfigError('claim_unproven')
    return matches[0]


def native_stop(state, digest, pending_revision=None):
    """只读 native stop；pending_revision 仅供同 managed 事务已生成 old+1 行。"""
    view = state
    if pending_revision is not None:
        if pending_revision != state.get('revision', -1) + 1:
            raise ConfigError('pending_revision_invalid')
        view = dict(state)
        view['revision'] = pending_revision
    loaded = reconciliation._registry(view)
    if loaded is None:
        raise ConfigError('native_stop_unproven')
    for row in loaded[1]:
        stop = row.get('stop')
        if isinstance(stop, dict) and stop.get('record_digest') == digest:
            return stop
    raise ConfigError('native_stop_unproven')


def validated(ref, validator, code):
    value = validator(read_json_ref(ref))
    if not isinstance(value, dict):
        raise ConfigError(code)
    return value


def permit_context(store, state, permit_record_digest, require_start):
    permit = execution_op(state, permit_record_digest, 'permit')
    value = document(permit)
    observation = value['observation']
    reserve = execution_op(
        state, observation.get('reservation_record_digest'), 'reserve')
    reserved = document(reserve)['observation']
    work_spec = validated(reserved.get('work_spec_ref'),
                          contracts.validate_work_spec, 'work_spec_invalid')
    manifest = validated(observation.get('launch_manifest_ref'),
                         contracts.validate_launch_manifest,
                         'launch_manifest_invalid')
    claim_row = claim(state, observation.get('claim_id'))
    if claim_row.get('epoch') != observation.get('epoch'):
        raise ConfigError('claim_epoch_mismatch')
    work_ref = contracts._text(value.get('work_ref'))
    starts = [
        row for row in project_rows(state, 'start')
        if document(row)['observation'].get('permit_record_digest')
        == permit_record_digest]
    if require_start and len(starts) != 1:
        raise ConfigError('start_receipt_unproven')
    return {
        'permit_record': permit, 'launch_manifest': manifest,
        'work_spec': work_spec, 'claim': claim_row,
        'claim_id': observation.get('claim_id'),
        'epoch': observation.get('epoch'),
        'attempt_id': reserved.get('attempt_id'), 'work_ref': work_ref,
        'start_record_digest': starts[0]['record_digest'] if starts else None}


def read_execution_receipt(store, execution_receipt_digest):
    """按准确摘要复算并返回原六键 LC envelope；不执行历史、不从 latest 补证。"""
    row = signed_envelope(by_digest(store.read(), execution_receipt_digest))
    value = document(row)
    if value.get('axis') != AXIS:
        raise ConfigError('execution_receipt_unproven')
    request = {'schema': contracts.EXECUTION_SCHEMA,
               'idempotency_key': row['idempotency_key'], **value}
    normalized = contracts.validate_execution_request(request)
    if canonical_digest(normalized) != row['request_digest']:
        raise ConfigError('execution_receipt_unproven')
    if normalized['observation']['operation'] not in STOP_OPERATIONS:
        raise ConfigError('execution_receipt_unproven')
    return copy.deepcopy(row)


def read_native_stop(store, execution_receipt_digest):
    """返回已核 native nested stop wrapper.observation 原 payload。"""
    receipt = read_execution_receipt(store, execution_receipt_digest)
    digest = receipt['document']['observation']['stop_observation_digest']
    stop = native_stop(store.read(), contracts._digest(digest))
    return copy.deepcopy(stop['observation'])


def read_permit(store, permit_record_digest):
    """读回已核 permit：恰 permit_record/launch_manifest/work_spec。"""
    permit = permit_context(store, store.read(), permit_record_digest, False)
    return {
        'permit_record': copy.deepcopy(permit['permit_record']),
        'launch_manifest': copy.deepcopy(permit['launch_manifest']),
        'work_spec': copy.deepcopy(permit['work_spec'])}


def read_pipeline_policy(store, permit_record_digest):
    """经 reserve→register 唯一 LC 读回准确 R policy 字节；绝不取 acceptance_ref。"""
    state = store.read()
    permit = execution_op(state, permit_record_digest, 'permit')
    observation = document(permit)['observation']
    reserve = execution_op(
        state, observation.get('reservation_record_digest'), 'reserve')
    reserved = document(reserve)['observation']
    register = signed_envelope(by_digest(
        state, reserved.get('registration_record_digest')))
    value = document(register)
    if value.get('axis') != 'work_dispatch':
        raise ConfigError('registration_unproven')
    request = {'schema': contracts.REGISTRATION_SCHEMA,
               'idempotency_key': register['idempotency_key'], **value}
    normalized = contracts.validate_registration_request(request)
    if canonical_digest(normalized) != register['request_digest']:
        raise ConfigError('registration_unproven')
    claim_row = claim(state, observation.get('claim_id'))
    if claim_row.get('epoch') != observation.get('epoch'):
        raise ConfigError('claim_epoch_mismatch')
    return read_json_ref(normalized['observation']['pipeline_policy_ref'])


def find_pin(state, digest):
    pins = ((state.get('data') or {}).get('deployment_state') or {}).get(
        'attempt_pins')
    if not isinstance(pins, list):
        raise ConfigError('pin_unproven')
    matches = [pin for pin in pins
               if isinstance(pin, dict) and canonical_digest(pin) == digest]
    if len(matches) != 1:
        raise ConfigError('pin_unproven')
    return matches[0]


def current_bundle(store, state, work_spec):
    root = work_spec.get('execution_root_ref')
    if not isinstance(root, dict):
        raise ConfigError('binding_unproven')
    try:
        readback = store.read_admitted_binding_bundle(
            project_id=work_spec.get('project_id'),
            binding_digest=root.get('binding_digest'))
    except (ValueError, ConfigError, OSError, RuntimeError) as exc:
        raise ConfigError('binding_unproven') from exc
    if readback.get('observed_revision') != state['revision']:
        raise ConfigError('binding_not_current')
    bundle = readback.get('bundle')
    if not isinstance(bundle, dict):
        raise ConfigError('binding_unproven')
    return bundle
