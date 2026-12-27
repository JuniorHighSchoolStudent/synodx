"""Extracted submodule ``resource_branch_helpers`` from ``resource_branch.py``."""

import json
import re
from synodx.telemetry.resources.resource_exit import ALLOCATION
from synodx.telemetry.resources.resource_policy import read_ref, released
from synodx.storage.store.store import canonical_digest


_OBJECT_ID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')


_QUALIFIED_ANCHORS = ('cleanup_id', 'result', 'branch_terminal', 'retirement_basis')


_CONSUMER_FIELDS = {'consumer_id', 'branch', 'head', 'disposition', 'replacement', 'receipt_ref'}


def _read_document(ref):
    return json.loads(read_ref(ref))


def _branch_subject(row):
    subject = {key: row[key] for key in ('resource_id', 'work_ref', 'owner', 'participants',
                                         'epoch', 'policy_digest', 'object_digest', 'observation_digest')}
    subject.update(branch=row['identity']['branch'], head=row['identity']['head'])
    return subject


def _participants(fields):
    if (any(not isinstance(fields.get(key), str) or not fields.get(key) or len(fields.get(key)) > 128
            for key in ('owner', 'work_ref'))
            or not isinstance(fields.get('participants'), list) or not fields['participants']
            or any(not isinstance(item, str) or not item for item in fields['participants'])
            or len(set(fields['participants'])) != len(fields['participants'])
            or fields['owner'] not in fields['participants']):
        raise ValueError('resource branch participants/owner invalid')


def _bind_allocation(state, p, row, ref, proof, observation_digest):
    managed = p.get('branch_exit', {}).get('work_refs', {})
    if row['work_ref'] not in managed:
        if ref is not None:
            raise ValueError('resource branch allocation outside managed exit scope')
        return
    document = _read_document(ref)
    expected = {key: row[key] for key in ('resource_id', 'work_ref', 'owner', 'participants', 'policy_digest')}
    expected.update(schema='resource-exit-allocation/1', branch=row['identity']['branch'],
                    head=row['identity']['head'], origin='promote', object_digest=row['object_digest'],
                    observation_digest=observation_digest)
    if (not isinstance(document, dict) or set(document) != set(expected) | {'basis_ref', 'claim_id', 'attempt_id'}
            or any(document[key] != item for key, item in expected.items())
            or managed[row['work_ref']] != row['owner']
            or proof.get('allocation_digest') != canonical_digest(document)
            or document['claim_id'] is not None or document['attempt_id'] is not None
            or not read_ref(document['basis_ref'])):
        raise ValueError('resource branch managed allocation identity/authority unproven')
    row[ALLOCATION] = ref


def promote(state, value, request, proof):
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources.resource_branch_policy import BRANCH_EXIT_SCHEMA
    from synodx.telemetry.resources.resource_evolution import guard_optional
    from synodx.telemetry.resources.resource_observation import capacity, scope_items
    from synodx.telemetry.resources.resource_policy import for_action
    from synodx.telemetry.resources.resource_reclaim import _registered_row
    payload = request['payload']
    if set(payload) - {'allocation_ref'} != {'observation_digest', 'policy_digest', 'participants', 'owner', 'work_ref'}:
        raise ValueError('resource branch promotion fields invalid')
    guard_optional(state, payload['policy_digest'])
    p = for_action(state, request['resource_id'], request['action'], payload)
    branch_exit = p.get('branch_exit')
    if (not isinstance(branch_exit, dict) or branch_exit.get('schema') != BRANCH_EXIT_SCHEMA
            or payload['work_ref'] not in branch_exit.get('work_refs', {})
            or payload.get('allocation_ref') is None):
        raise ValueError('resource branch promotion requires exact exit opt-in scope/allocation')
    capacity(state, p)
    observed = value.get('observations', {}).get(request['resource_id'])
    if not observed or observed['kind'] != 'branch' or observed['observation_digest'] != payload['observation_digest']:
        raise ValueError('resource exact branch observation required')
    entry = value['policy_revisions'][payload['policy_digest']]
    scope = scope_items(entry['document']['scope_ref'])
    if scope.get(request['resource_id']) != {key: observed[key] for key in ('resource_id', 'kind', 'locator')}:
        raise ValueError('resource branch promotion observation policy/scope mismatch')
    guard_optional(state, observed['policy_digest'])
    if observed['row_id'] or request['resource_id'] in value['rows']:
        raise ValueError('resource observation already linked/full')
    fields = {key: payload[key] for key in ('owner', 'work_ref', 'participants')}
    _participants(fields)
    identity = branch_native.branch_identity(p, observed['locator'])
    if identity['branch'] != observed['native']['ref'] or identity['head'] != observed['native']['oid']:
        raise ValueError('resource branch observation ref/OID drift; recapture exact generation')
    row = _registered_row(request['resource_id'], fields, identity)
    row['kind'] = 'branch'
    row['policy_digest'] = payload['policy_digest']
    row['observation_digest'] = payload['observation_digest']
    _bind_allocation(state, p, row, payload.get('allocation_ref'), proof, observed['observation_digest'])
    if not released(row, proof):
        raise ValueError('resource branch promotion participants not released/cooperative')
    value['rows'][request['resource_id']] = row
    observed['row_id'] = request['resource_id']
    observed['linked_object_digest'] = row['object_digest']
    return {'decision': 'promoted_held; fresh release/pre required'}


def _scope_document(scope_ref, subject):
    raise ValueError('resource branch consumer scope requires the row git dir')


def _first_qualification(row):
    if row.get('kind') != 'branch' or row.get('state') != 'held':
        raise ValueError('resource branch retirement requires exact held branch scope')
    if any(key in row for key in _QUALIFIED_ANCHORS):
        raise ValueError('resource branch qualification anchor already established')
    if type(row.get('epoch')) is not int or row['epoch'] <= 0:
        raise ValueError('resource branch qualification epoch invalid')


def _same_document(left, right):
    return canonical_digest(left) == canonical_digest(right)


def _verify_consumer_scope(scope_ref, subject, git_dir, *, verify_live=True):
    """qualify 与冻结 scope 读回共用；空消费者闭集允许，条目与回执逐份 canonical。"""
    scope = _read_document(scope_ref)
    fields = {'schema', 'subject', 'current_writer', 'consumer_scope_complete', 'consumers', 'evidence_refs'}
    if (not isinstance(scope, dict) or set(scope) != fields
            or scope['schema'] != 'resource-branch-consumer-scope/1'
            or not _same_document(scope.get('subject'), subject)
            or scope['current_writer'] != 'unbound' or scope['consumer_scope_complete'] is not True
            or not isinstance(scope['consumers'], list)
            or not isinstance(scope['evidence_refs'], list) or not scope['evidence_refs']):
        raise ValueError('resource branch consumer scope incomplete/invalid')
    for ref in scope['evidence_refs']:
        read_ref(ref)
    seen = set()
    for entry in scope['consumers']:
        _consumer_entry(entry, subject, git_dir, seen, verify_live=verify_live)
    return scope


def _consumer_entry(entry, subject, git_dir, seen, *, verify_live=True):
    if not isinstance(entry, dict) or set(entry) != _CONSUMER_FIELDS:
        raise ValueError('resource branch consumer entry invalid')
    consumer_id = entry['consumer_id']
    if not isinstance(consumer_id, str) or not consumer_id or consumer_id in seen:
        raise ValueError('resource branch consumer id invalid')
    seen.add(consumer_id)
    if entry['branch'] != subject['branch'] or entry['head'] != subject['head']:
        raise ValueError('resource branch consumer subject mismatch')
    disposition = entry['disposition']
    if disposition == 'released':
        if entry['replacement'] is not None:
            raise ValueError('resource branch released consumer replacement invalid')
    elif disposition == 'migrated':
        _consumer_replacement(entry['replacement'], subject, git_dir, verify_live=verify_live)
    else:
        raise ValueError('resource branch consumer disposition invalid')
    _consumer_receipt(entry, subject)


def _consumer_replacement(replacement, subject, git_dir, *, verify_live=True):
    from synodx.telemetry.resources import resource_git as native
    if not isinstance(replacement, dict) or set(replacement) != {'ref', 'oid'}:
        raise ValueError('resource branch consumer replacement invalid')
    ref, oid = replacement['ref'], replacement['oid']
    if (not isinstance(ref, str) or not ref.startswith('refs/') or ref == subject['branch']
            or not isinstance(oid, str) or _OBJECT_ID.fullmatch(oid) is None):
        raise ValueError('resource branch consumer replacement invalid')
    native.run(['git', 'check-ref-format', ref])
    if verify_live:
        result = native.run(['git', '--git-dir', git_dir, 'rev-parse', '--verify', ref])
        if (type(result.get('exit_code')) is not int or result['exit_code'] != 0
                or result.get('stdout', '').strip() != oid):
            raise ValueError('resource branch consumer replacement ref unverified')


def _consumer_receipt(entry, subject):
    receipt = _read_document(entry['receipt_ref'])
    expected = {'schema': 'resource-branch-consumer-receipt/1', 'resource_id': subject['resource_id'],
                'work_ref': subject['work_ref'], 'object_digest': subject['object_digest'],
                'consumer_id': entry['consumer_id'], 'branch': subject['branch'], 'head': subject['head'],
                'disposition': entry['disposition'], 'replacement': entry['replacement'], 'accepted': True}
    if (not isinstance(receipt, dict) or set(receipt) != set(expected)
            or not _same_document(receipt, expected) or receipt.get('accepted') is not True):
        raise ValueError('resource branch consumer receipt invalid')
