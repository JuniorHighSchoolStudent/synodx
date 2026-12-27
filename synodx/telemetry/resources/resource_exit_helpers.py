"""Extracted submodule ``resource_exit_helpers`` from ``resource_exit.py``."""

import json
import re
from synodx.telemetry.resources.resource_exit_scope import work_resource_status
from synodx.telemetry.resources.resource_policy import authorize, read_ref, selected_policy
from synodx.storage.store.store import canonical_digest


TERMINAL_AXIS = 'work_terminal'


TERMINAL_REQUEST = 'resource-exit-terminal-request/1'


OUTCOMES = frozenset(('accepted', 'superseded', 'withdrawn', 'cancelled'))


ALLOCATION = 'exit_allocation_ref'


COPY_MODE = 'resource_copy_terminal'


def validate_options(policy_value):
    options = policy_value['managed_exit']
    fields = {'schema', 'authority_ref', 'work_refs', 'cold_actors', 'max_actions'}
    if (not isinstance(options, dict) or set(options) not in (fields, fields | {'mode'})
            or ('mode' in options and options['mode'] != COPY_MODE)
            or options['schema'] != 'resource-managed-exit/1'
            or type(options['max_actions']) is not int or options['max_actions'] <= 0):
        raise ValueError('resource managed exit option invalid')
    works = options['work_refs']
    if (not isinstance(works, dict) or not works or len(works) > policy_value['max_observed_worktrees']
            or any(not isinstance(item, str) or not item or len(item) > 128
                   or '\n' in item or '\r' in item
                   for pair in works.items() for item in pair)):
        raise ValueError('resource managed exit exact work scope required')
    if not read_ref(options['authority_ref']):
        raise ValueError('resource managed exit authority missing')
    actors = options['cold_actors']
    if (not isinstance(actors, dict) or set(actors) != set(policy_value['review_roles']['post'])
            or any(not isinstance(actor, str) or not actor or len(actor) > 128
                   or actor == policy_value['author_id'] for actor in actors.values())
            or len(set(actors.values())) != len(actors)):
        raise ValueError('resource managed exit exact independent COLD actors required')


def bind_allocation(state, p, row, ref, proof, origin, *, observation_digest=None):
    options = p.get('managed_exit', {})
    managed = options.get('work_refs', {})
    copy_mode = options.get('mode') == COPY_MODE
    if row.get('copy_terminal') or (row.get('exit_mode') == COPY_MODE and not copy_mode):
        raise ValueError('resource accepted copy allocation cannot be rebound')
    if row['work_ref'] not in managed:
        if ref is not None:
            raise ValueError('resource allocation outside managed exit scope')
        return
    document = json.loads(read_ref(ref))
    expected = {key: row[key] for key in ('resource_id', 'work_ref', 'owner', 'participants', 'policy_digest')}
    expected.update(schema='resource-exit-allocation/1', path=row['identity']['path'], origin=origin,
                    object_digest=None if origin == 'create' else row['object_digest'])
    if observation_digest is not None:
        expected['observation_digest'] = observation_digest
    if (not isinstance(document, dict) or set(document) != set(expected) | {'basis_ref', 'claim_id', 'attempt_id'}
            or any(document[key] != item for key, item in expected.items())
            or managed[row['work_ref']] != row['owner']
            or proof.get('allocation_digest') != canonical_digest(document)):
        raise ValueError('resource managed allocation identity/authority unproven')
    _check_attempt(state, document, proof)
    if copy_mode:
        if document['claim_id'] is not None or document['attempt_id'] is not None:
            raise ValueError('resource copy allocation cannot bind a stage claim or attempt')
        row['exit_mode'] = COPY_MODE
    if not read_ref(document['basis_ref']):
        raise ValueError('resource managed allocation original missing')
    row[ALLOCATION] = ref


def _check_attempt(state, document, proof):
    from synodx.orchestration.pipeline.reconciliation import _registry
    for key in ('claim_id', 'attempt_id'):
        value = document[key]
        if value is not None and (not isinstance(value, str) or not value or len(value) > 128
                                  or proof.get(key) != value):
            raise ValueError('resource managed allocation exact claim/attempt proof missing')
    claim_id = document['claim_id']
    if claim_id is not None:
        loaded = _registry(state)
        if loaded is None or not any(row['claim_id'] == claim_id and row['work_ref'] == document['work_ref']
                                     for row in loaded[0]):
            raise ValueError('resource managed allocation claim is not bound to work')


def authorize_terminal(state, document, callback):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    from synodx.telemetry.resources.resource_evolution import guard_optional
    observation = document['observation']
    pin = observation['policy_digest']
    work = document['work_ref']
    scope = state['config'].get('authority_scope')
    if scope != 'stage_store' and 'authority_scope' in state['config']:
        raise ValueError('resource work terminal requires active managed scope')
    if state['data'].get('resource_reclaims', {}).get('active_policy_digest') != pin:
        raise ValueError('resource work terminal requires active managed scope')
    guard_optional(state, pin)
    p = selected_policy(state, pin)
    options = p.get('managed_exit', {})
    if options.get('mode') == COPY_MODE or options.get('work_refs', {}).get(work) != observation['owner']:
        raise ValueError('resource work terminal outside approved work scope')
    if scope != 'stage_store':
        _require_resource_only_scope(state, p, observation, pin, work)
    original = _terminal_original(document)
    subject = {'document': document, 'authority_ref': options['authority_ref'], 'revision': state['revision']}
    proof = authorize(state, callback, TERMINAL_AXIS, subject, selected=p)
    if (proof['actor_id'] != document['source'] or proof.get('scope_complete') is not True
            or proof.get('work_terminal_digest') != canonical_digest(original)
            or (observation['disposition'] == 'accepted' and proof['actor_id'] == p['author_id'])):
        raise ValueError('resource work terminal actor not authorized')
    if observation['disposition'] == 'cancelled' and (
            proof.get('stop_confirmed') is not True or writer_verdict(state) != 'unbound'):
        raise ValueError('resource cancellation stop or never-started proof missing')


def _require_resource_only_scope(state, p, observation, pin, work):
    """缺 authority_scope 键的 resource-only 前置：本代 owned 收据、清单与行精确闭合。"""
    from synodx.telemetry.resources.resource_reclaim import registry
    from synodx.orchestration.dispatch.work_item import _receipt
    declared = (p.get('work_resources') or {}).get(work)
    receipt = _receipt(state, work)
    if (p.get('schema') != 'resource-reclaim-policy/4'
            or not isinstance(p.get('owned_empty_dirs'), dict)
            or not isinstance(declared, list) or receipt is None):
        raise ValueError('resource work terminal outside approved work scope')
    obs = receipt['observation']
    if (obs['owner'] != observation['owner'] or obs['policy_digest'] != pin
            or list(obs['work_resources']) != declared):
        raise ValueError('resource work terminal outside approved work scope')
    status = work_resource_status(state, work, observation['owner'], pin)
    if not isinstance(status, dict) or status.get('scope_complete') is not True:
        raise ValueError('resource work terminal outside approved work scope')
    rows = registry(state)['rows']
    if any(rows[rid].get('kind') != 'owned_empty_dir' or rows[rid].get('work_ref') != work
           or rows[rid].get('owner') != observation['owner']
           or rows[rid].get('policy_digest') != pin for rid in status['resource_ids']):
        raise ValueError('resource work terminal outside approved work scope')


def _terminal_original(document):
    observation = document['observation']
    kind, actor = observation['disposition'], document['source']
    original = json.loads(read_ref(observation['terminal_ref']))
    expected = {'schema': 'resource-exit-terminal/1', 'work_ref': document['work_ref'],
                'disposition': kind, 'actor_id': actor, 'successor': observation['successor']}
    keys = set(expected) | {'evidence_ref'}
    if kind == 'accepted':
        keys.update(('candidate_head', 'author_id'))
    elif kind == 'withdrawn':
        keys.add('initiator_id')
    if (not isinstance(original, dict) or set(original) != keys
            or any(original[key] != item for key, item in expected.items())
            or not read_ref(original['evidence_ref'])):
        raise ValueError('resource exact work terminal original required')
    if kind == 'accepted':
        head, author = original['candidate_head'], original['author_id']
        if (not isinstance(head, str) or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', head)
                or not isinstance(author, str) or not author or actor == author):
            raise ValueError('resource work acceptance requires exact candidate and nonauthor')
    elif kind == 'withdrawn' and original['initiator_id'] != actor:
        raise ValueError('resource work withdrawal requires original initiator')
    return original


def terminal_fact(document):
    obs = document['observation']
    disposition = obs['disposition']
    fact = {'work_ref': document['work_ref'], 'semantic_key': 'work',
            'disposition': 'completed' if disposition == 'accepted' else disposition,
            'owner': obs['owner'], 'evidence_refs': [obs['terminal_ref']],
            'accepted_by': document['source'], 'freshness': 'recorded'}
    if obs['successor'] is not None:
        fact['superseded_by'] = obs['successor']
    return fact


def terminal_reference(state, row):
    if row.get('kind') == 'branch':
        terminal = row.get('branch_terminal')
        if terminal is None:
            raise ValueError('resource exact branch terminal missing')
        return terminal
    if ALLOCATION not in row:
        return None
    if row.get('exit_mode') == COPY_MODE:
        copy_terminal = row.get('copy_terminal')
        if copy_terminal is None:
            raise ValueError('resource exact copy terminal missing')
        if canonical_digest(json.loads(read_ref(copy_terminal['ref']))) != copy_terminal['digest']:
            raise ValueError('resource copy terminal generation drift')
        return copy_terminal
    terminal = row.get('work_terminal')
    if terminal is not None:
        return terminal
    for record in state['data'].get('lifecycle_receipts', ()):
        doc = record['document']
        obs = doc['observation']
        if (doc['axis'] == TERMINAL_AXIS and doc['work_ref'] == row['work_ref']
                and obs['policy_digest'] == row['policy_digest']):
            return {'record_digest': record['record_digest'], 'ref': obs['terminal_ref'],
                    'disposition': obs['disposition'], 'successor': obs['successor']}
    raise ValueError('resource exact work terminal missing')


def _review_or(state, row, phase, action, next_phase):
    from synodx.telemetry.resources.resource_review import missing_current_roles
    try:
        roles = missing_current_roles(state, row, phase)
    except (OSError, ValueError) as exc:
        reason = 'opinion_blocking' if str(exc) == 'resource unclosed independent CHANGES' else 'review_evidence_unverifiable'
        return None, reason, []
    if roles:
        return 'review', phase, roles
    return action, next_phase, []


def _branch_next_action(state, row):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    if state['paused']:
        return None, 'project_paused', []
    if writer_verdict(state) != 'unbound':
        return None, 'unknown_writer', []
    if row['reason'].startswith('unclosed independent CHANGES'):
        return None, 'opinion_blocking', []
    status = row['state']
    if status == 'reclaimed':
        return _review_or(state, row, 'post', 'accept', 'owner')
    if status == 'removing' or (status == 'held' and row.get('cleanup_id')):
        return 'reconcile', 'original_native_result', []
    if 'branch_terminal' not in row:
        return 'qualify_retirement', 'branch_terminal_evidence', []
    if 'release' not in row or status == 'held':
        return 'release', 'participant_release', []
    if status == 'ready':
        return _review_or(state, row, 'pre', 'archive', 'archive')
    if status == 'archived':
        if 'cleanup_id' in row:
            return _review_or(state, row, 'pre', 'apply', 'native')
        return 'prepare_remove', 'archive_adoption', []
    return None, 'resource_identity_pending', []
