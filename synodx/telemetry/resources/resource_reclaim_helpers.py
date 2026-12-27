"""Extracted submodule ``resource_reclaim_helpers`` from ``resource_reclaim.py``."""

import copy
import json
import re
from synodx.telemetry.resources import (
    resource_archive as archive,
    resource_git as native,
    resource_review as review,
)
from synodx.telemetry.resources.resource_exit import ALLOCATION, bind_allocation, terminal_reference
from synodx.telemetry.resources.resource_policy import (
    read_ref,
    released,
    for_item,
    for_action,
    renewal_window,
)
from synodx.storage.store.store import canonical_digest
from synodx.telemetry.resources.resource_control import commit as _commit
from synodx.runtime.paths import canonical_absolute


SCHEMA = 'resource-intent/1'


ACTIONS = frozenset(('register register_empty_dir release release_failed review archive prepare_remove apply reconcile '
                     'accept hold inventory admit create bind retire policy_append policy_review '
                     'policy_accept observe_batch participant_adopt promote classify_batch qualify_retirement').split())


def registry(state):
    return state.get('data', {}).get('resource_reclaims',
                                     {'rows': {}, 'requests': {}, 'inventory': {}})


def _request(request):
    if (not isinstance(request, dict) or set(request) !=
            {'schema', 'action', 'resource_id', 'idempotency_key', 'payload'}):
        raise ValueError('resource intent fields invalid')
    if (request['schema'] != SCHEMA or not isinstance(request['action'], str)
            or request['action'] not in ACTIONS):
        raise ValueError('resource intent action invalid')
    if not isinstance(request['payload'], dict):
        raise ValueError('resource payload object required')
    native.validate_resource_id(request['resource_id'])
    key = request['idempotency_key']
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9:._-]{1,128}', key):
        raise ValueError('resource idempotency identity invalid')


def _register(state, request, proof):
    p, payload = for_action(state, request['resource_id'], 'register', request['payload']), dict(request['payload'])
    pin = payload.pop('policy_digest', None)
    allocation = payload.pop('allocation_ref', None)
    rows = registry(state)['rows']
    if request['resource_id'] in rows or (not pin and len(rows) >= p['max_registered']):
        raise ValueError('resource registration capacity/identity conflict')
    _registration_payload(payload)
    identity = native.inspect(p, payload['path'])
    if any(row.get('kind') != 'branch' and row['identity']['path'] == identity['path']
           for row in rows.values()):
        raise ValueError('resource path already registered')
    result = _registered_row(request['resource_id'], payload, identity)
    if pin:
        from synodx.telemetry.resources.resource_observation import capacity
        capacity(state, p)
        result['policy_digest'] = pin
    bind_allocation(state, p, result, allocation, proof, 'register')
    return result


def _registered_row(resource_id, payload, identity):
    return {'resource_id': resource_id, 'identity': identity,
            'object_digest': canonical_digest(identity), 'owner': payload['owner'],
            'work_ref': payload['work_ref'], 'participants': payload['participants'],
            'epoch': 1, 'state': 'held', 'accepted': False, 'reviews': {},
            'reason': 'owner/consumer release and independent review required',
            'recheck_condition': '准确原件与参与者释放后重新核验'}


def _registration_payload(payload):
    from pathlib import Path
    if set(payload) != {'path', 'owner', 'work_ref', 'participants'}:
        raise ValueError('resource registration fields invalid')
    if not isinstance(payload['path'], str) or not Path(payload['path']).is_absolute():
        raise ValueError('resource absolute target path required')
    if (any(not isinstance(payload[key], str) or not payload[key] or len(payload[key]) > 128
            for key in ('owner', 'work_ref')) or not isinstance(payload['participants'], list)
            or not payload['participants'] or any(not isinstance(item, str) or not item
            for item in payload['participants'])
            or len(set(payload['participants'])) != len(payload['participants'])):
        raise ValueError('resource participants/owner invalid')
    if payload['owner'] not in payload['participants']:
        raise ValueError('resource owner must participate in exclusive release')


def _create(store, state, request, proof):
    p = for_action(state, request['resource_id'], 'create', request['payload'])
    payload = dict(request['payload'])
    pin = payload.pop('policy_digest', None)
    allocation = payload.pop('allocation_ref', None)
    _registration_payload(payload)
    native.capacity(p, 1)
    if (set(payload) != {'path', 'owner', 'work_ref', 'participants'}
            or request['resource_id'] in registry(state)['rows']
            or not pin and len(registry(state)['rows']) >= p['max_registered']):
        raise ValueError('resource create identity/capacity invalid')
    target = native.allowed(p, payload['path'])
    if target.exists() or proof.get('scope_complete') is not True:
        raise ValueError('resource create scope/path unproven')
    row = {'resource_id': request['resource_id'], 'identity': {'path': canonical_absolute(target),
           'head': p['accepted_head']}, 'object_digest': canonical_digest(payload),
           'owner': payload['owner'], 'work_ref': payload['work_ref'],
           'participants': payload['participants'], 'epoch': 1, 'state': 'pending',
           'accepted': False, 'reviews': {}, 'reason': 'create outcome pending; do not redispatch',
           'recheck_condition': 'reconcile原执行捕获；缺原件或身份不明保持unknown'}
    row.update(creation_id=canonical_digest({'request': request, 'config': state['config_digest'],
               'root': canonical_absolute(store.root), 'revision': state['revision'] + 1}),
               creation_request_digest=canonical_digest(request), creation_config_digest=state['config_digest'],
               creation_revision=state['revision'] + 1)
    if pin:
        from synodx.telemetry.resources.resource_observation import capacity
        capacity(state, p)
        row['policy_digest'] = pin
    bind_allocation(state, p, row, allocation, proof, 'create')
    # 普通增长配额在原生副作用之前原子检查；后继只允许必要结果收口。
    _commit(store, request, row, final=False)
    receipt, ref = native.create(p, row)
    row['creation_capture'] = {'execution_ref': ref, 'identity_digest': canonical_digest(receipt['identity'])}
    _commit(store, request, row, final=False)
    return _created_row(state, row, receipt, ref)


def _created_row(state, row, receipt, ref):
    review.guard_identity_refinement(state, row)
    result = _registered_row(row['resource_id'], row, receipt['identity'])
    result.update({key: value for key, value in row.items() if key.startswith('creation_')})
    if 'policy_digest' in row:
        result['policy_digest'] = row['policy_digest']
    if ALLOCATION in row:
        result[ALLOCATION] = row[ALLOCATION]
    result.update(creation_result=receipt['native'], creation_execution=ref)
    return result


def _release(state, row, payload, proof):
    document = json.loads(read_ref(payload.get('evidence')))
    if (not isinstance(document, dict) or set(document) !=
            {'schema', 'object_digest', 'work_ref', 'hold', 'terminal_ref'}
            or document['schema'] != 'resource-release/1'
            or document['object_digest'] != row['object_digest']
            or document['work_ref'] != row['work_ref'] or document['hold'] is not False):
        raise ValueError('resource release identity/hold invalid')
    read_ref(document['terminal_ref'])
    terminal = terminal_reference(state, row)
    if terminal is not None and (document['terminal_ref'] != terminal['ref']
                                 or 'retirement_basis' not in row):
        raise ValueError('resource managed release lacks exact terminal and reader handoff')
    row['release'] = payload['evidence']
    if released(row, proof):
        _idle(state)
        native.same(for_item(state, row), row)
        row.update(state='ready', reason='qualified release; independent pre-review still required')
    else:
        row.update(state='held', reason='unknown/unreleased/noncooperative participant scope')
    return row


def _idle(state, *, creation_id=None):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    if (state.get('current_step') is not None or any(step['status'] == 'running' for step in state['steps'])
            or writer_verdict(state) != 'unbound'):
        raise ValueError('resource active/unknown writer; reconcile first')
    if any(row.get('creation_id') and not row.get('creation_result')
           and row['creation_id'] != creation_id for row in registry(state)['rows'].values()):
        raise ValueError('resource creation outcome unknown; reconcile original execution first')


def _ready(state, row, proof):
    from synodx.telemetry.resources.resource_retirement import check_readers
    if not released(row, proof) or 'release' not in row:
        raise ValueError('resource exclusive released scope unproven')
    _idle(state)
    check_readers(state, row)
    if renewal_window(state, row):
        archive.verify(for_item(state, row), row['archive'])
        native.same(for_item(state, row), row)
    _release(state, copy.deepcopy(row), {'evidence': row['release']}, proof)
    review.gate(state, row, 'pre')


def _prepare(state, row, payload, proof, callback):
    from synodx.telemetry.resources.resource_content_settlement import prepare_remove
    if ALLOCATION in row and row['state'] == 'archived':
        from synodx.telemetry.resources.resource_retirement import check_readers
        payload = dict(payload)
        ref = payload.pop('archive_adoption_ref', None)
        digest = review.archive_adoption(for_item(state, row), row, ref, proof, state=state, controller=callback)
        row['archive_adoption'] = {'ref': ref, 'digest': digest}
        check_readers(state, row)
        prepare_remove(state, row, payload, proof)
        return
    prepare_remove(state, row, payload, proof)


def _remove(store, state, row, request, proof, *, resuming=False):
    if row['state'] in ('removing', 'held') and 'cleanup_id' in row and not resuming:
        row.update(state='held', reason='removal_outcome_unknown; trusted exact reconciliation required')
        return row
    if (row['state'] != 'archived' and not resuming) or 'cleanup_id' not in row:
        raise ValueError('resource exact prepared cleanup required')
    _ready(state, row, proof)
    p = for_item(state, row)
    review.verify_stored_adoption(p, row, state)
    archive.verify(p, row['archive'])
    native.same(p, row)
    if row['delete_branch']:
        native.branch_ready(p, row)
    native.receipt_paths_ready(row)
    if row.get('content_settlement'):
        row['content_settlement_started'] = True
    row.update(state='removing', reason='native remove in progress; crash requires reconciliation')
    _commit(store, request, row, final=False)
    result = native.remove(p, row)
    branch = native.finish_branch(p, row)
    row['branch_state'] = 'reclaimed' if row['delete_branch'] else 'not_requested'
    row['result'] = {'schema': 'resource-result/1', 'cleanup_id': row['cleanup_id'],
                     'object_digest': row['object_digest'], 'native': result,
                     'archive': row['archive'], 'branch': branch, 'branch_state': row['branch_state']}
    from synodx.telemetry.resources.resource_content_settlement import finish_result
    finish_result(row)
    row.update(result_digest=canonical_digest(row['result']), state='reclaimed',
               reason='physical reclaimed; post review and nonauthor reception required')
    return row
