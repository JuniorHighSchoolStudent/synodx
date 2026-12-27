"""Extracted submodule ``resource_process_helpers`` from ``resource_process.py``."""

import copy
import re
from pathlib import Path
from synodx.runtime.process_observation import observe_original, producer_identity
from synodx.orchestration.pipeline.reconciliation import _valid_observation
from synodx.telemetry.resources.resource_policy import authorize, for_item, read_ref
from synodx.storage.store.store import canonical_digest


SCHEMA = 'resource-process-record-request/1'


PROCESS_SCHEMA = 'resource-process-observation/1'


CAPTURE_SCHEMA = 'resource-process-capture/1'


FAILURE_SCHEMA = 'resource-process-failure-acceptance/1'


PHASES = ('spawn', 'stop', 'finish')


_KEYS = frozenset((
    'schema', 'phase', 'resource_id', 'work_ref', 'owner', 'policy_digest',
    'attempt_id', 'epoch', 'argv_digest', 'source_binding', 'idempotency_key'))


_PRODUCER = frozenset((
    'source_path', 'source_sha256', 'python_implementation', 'python_version',
    'handle_source', 'runtime_ref'))


_FAILURE_KEYS = frozenset((
    'schema', 'idempotency_key', 'capture_digest', 'failure', 'actor_id',
    'author_id', 'scope_complete'))


def qualified_physical_release(row):
    """release/apply/reconcile 共用的原进程物理释放最后重核；未知一律 False。"""
    process = row.get('process') if isinstance(row, dict) else None
    if not isinstance(process, dict):
        return False
    occupancy = process.get('occupancy')
    if occupancy not in ('released', 'released_failed'):
        return False
    spawn, stop, finish = process.get('spawn'), process.get('stop'), process.get('finish')
    for observed in (spawn, stop, finish):
        if (not isinstance(observed, dict) or not _valid_observation(observed)
                or observed.get('creation_time_status') != 'observed'):
            return False
    if spawn.get('exit_code') != 259:
        return False
    if stop.get('exit_code') == 259 or stop.get('exit_code') != finish.get('exit_code'):
        return False
    for left, right in ((spawn, stop), (stop, finish)):
        if (left.get('pid'), left.get('pid_creation_time')) != (right.get('pid'), right.get('pid_creation_time')):
            return False
    capture = process.get('capture')
    if not _capture(capture) or capture.get('outcome') != occupancy:
        return False
    eof = capture.get('reader_eof') or {}
    if eof.get('stdout') is not True or eof.get('stderr') is not True:
        return False
    if occupancy == 'released_failed' and not _failure_accepted(process, capture):
        return False
    return True


def _failure_accepted(process, capture):
    """released_failed 只认精确 typed 新 key 的非作者 failure 承接。"""
    accepted = process.get('failure_acceptance')
    if not isinstance(accepted, dict) or set(accepted) != _FAILURE_KEYS:
        return False
    return (accepted['schema'] == FAILURE_SCHEMA
            and isinstance(accepted['idempotency_key'], str) and accepted['idempotency_key']
            and accepted['capture_digest'] == canonical_digest(capture)
            and accepted['failure'] == capture.get('failure')
            and accepted['scope_complete'] is True
            and isinstance(accepted['actor_id'], str) and accepted['actor_id']
            and isinstance(accepted['author_id'], str) and accepted['author_id']
            and accepted['actor_id'] != accepted['author_id'])


def _charge(store, state, request, row):
    from synodx.telemetry.resources.resource_runtime_budget import authorized

    event = {'action': 'record_resource_process', 'resource_id': row['resource_id'],
             'payload': request}
    authorized(store, event, for_item(state, row), state=state)


def _receipt(decision, request, revision, record_digest):
    return {'schema': 'resource-process-record-receipt/1', 'decision': decision,
            'phase': request['phase'], 'resource_id': request['resource_id'],
            'store_revision': revision, 'record_digest': record_digest}


def _prior(state, key):
    requests = state.get('data', {}).get('resource_reclaims', {}).get('requests', {})
    for item in requests.values():
        if item.get('key') == key:
            return item
    return None


def _stored_row(state, request):
    row = state.get('data', {}).get('resource_reclaims', {}).get('rows', {}).get(request['resource_id'])
    if not isinstance(row, dict):
        raise ValueError('resource process owned row required')
    return copy.deepcopy(row)


def _request(request):
    if (not isinstance(request, dict) or set(request) != _KEYS
            or request.get('schema') != SCHEMA):
        raise ValueError('resource process request fields invalid')
    if request['phase'] not in PHASES:
        raise ValueError('resource process phase invalid')
    for key in ('resource_id', 'work_ref', 'owner', 'attempt_id'):
        if not isinstance(request[key], str) or not request[key] or len(request[key]) > 128:
            raise ValueError('resource process identity invalid')
    if type(request['epoch']) is not int or request['epoch'] < 1:
        raise ValueError('resource process epoch invalid')
    if (not isinstance(request['policy_digest'], str)
            or not re.fullmatch('[0-9a-f]{64}', request['policy_digest'])
            or not isinstance(request['argv_digest'], str)
            or not re.fullmatch('[0-9a-f]{64}', request['argv_digest'])
            or not isinstance(request['idempotency_key'], str)
            or not re.fullmatch(r'[A-Za-z0-9:._-]{1,128}', request['idempotency_key'])):
        raise ValueError('resource process request digest/key invalid')


def _bound_row(state, request):
    rows = state.get('data', {}).get('resource_reclaims', {}).get('rows', {})
    row = rows.get(request['resource_id'])
    if not isinstance(row, dict) or row.get('kind') != 'owned_empty_dir':
        raise ValueError('resource process owned row required')
    if row.get('state') == 'reclaimed':
        raise ValueError('resource process physical identity cannot reopen')
    for key in ('work_ref', 'owner', 'policy_digest', 'epoch'):
        if row.get(key) != request[key]:
            raise ValueError('resource process row binding drift')
    return row


def _source(state, request, row):
    policy = for_item(state, row)
    if policy is None:
        raise ValueError('resource process explicit accepted policy required')
    _binding(request['source_binding'], policy)


def _binding(binding, policy):
    if not isinstance(binding, dict) or set(binding) != _PRODUCER:
        raise ValueError('resource process source binding fields invalid')
    producer = producer_identity()
    if any(binding.get(key) != producer[key] for key in producer):
        raise ValueError('resource process producer identity drift')
    runtime_ref = binding['runtime_ref']
    read_ref(runtime_ref)
    required = ((Path(producer['source_path']).resolve(), producer['source_sha256']),
                (Path(runtime_ref['path']).resolve(), runtime_ref['sha256']))
    sources = {(Path(ref['path']).resolve(), ref['sha256']) for ref in policy['source_refs']}
    if not set(required) <= sources:
        raise ValueError('resource process source references not approved by policy')
    from synodx.runtime.execution import runtime as runtime_module
    if Path(binding['runtime_ref']['path']).resolve() != Path(runtime_module.__file__).resolve():
        raise ValueError('resource process runtime source binding drift')


def _observed(request, proc, row):
    if canonical_digest(list(getattr(proc, 'args', ()))) != request['argv_digest']:
        raise ValueError('resource process argv digest drift')
    observed = observe_original(proc).payload()
    if not _valid_observation(observed) or observed['creation_time_status'] != 'observed':
        raise ValueError('resource process original observation unproven')
    if request['phase'] == 'spawn':
        if observed['exit_code'] != 259:
            raise ValueError('resource process spawn requires live original child')
    elif observed['exit_code'] == 259:
        raise ValueError('resource process stop requires real terminal exit')
    if request['phase'] in ('stop', 'finish'):
        spawn = (row.get('process') or {}).get('spawn')
        if not isinstance(spawn, dict):
            raise ValueError('resource process stop requires original spawn')
        if any(observed[key] != spawn[key] for key in ('pid', 'pid_creation_time')):
            raise ValueError('resource process original handle/PID drift')
        if request['phase'] == 'finish' and (row.get('process') or {}).get('stop') is None:
            raise ValueError('resource process finish requires original stop')
    return observed


def _context(request, row):
    return {'input_digest': canonical_digest(request), 'request': request,
            'phase': request['phase'],
            'row': {key: row.get(key) for key in
                    ('resource_id', 'work_ref', 'owner', 'policy_digest', 'epoch',
                     'participants', 'object_digest')}}


def _authorize(state, callback, context, row):
    policy = for_item(state, row)
    if policy is None:
        raise ValueError('resource process explicit accepted policy required')
    proof = authorize(state, callback, 'record_resource_process', context, selected=policy)
    if proof.get('input_digest') != context['input_digest']:
        raise ValueError('resource process approved input digest missing')
    if any(proof.get(key) != value for key, value in context['request'].items()):
        raise ValueError('resource process approved input differs from exact request')
    return proof


def _capture(value, *, require_raw=True):
    if not isinstance(value, dict) or value.get('schema') != CAPTURE_SCHEMA:
        return False
    if value.get('outcome') not in ('released', 'released_failed'):
        return False
    if value.get('drained') is not True and value.get('outcome') != 'released_failed':
        return False
    if value.get('outcome') == 'released' and value.get('utf8_valid') is not True:
        return False
    if value.get('outcome') == 'released_failed' and not isinstance(value.get('failure'), str):
        return False
    for key in ('stdout_ref', 'stderr_ref'):
        ref = value.get(key)
        if ref is None and not require_raw and value['outcome'] == 'released_failed':
            continue
        if not isinstance(ref, dict) or set(ref) != {'path', 'sha256'}:
            return False
        try:
            read_ref(ref)
        except (OSError, ValueError):
            return False
    return True
