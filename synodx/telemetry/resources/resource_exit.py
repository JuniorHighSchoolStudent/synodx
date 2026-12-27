"""受管资源退出的分配、终态连接与同 revision 投影。"""

import json
from synodx.telemetry.resources import resource_empty_dir as owned
from synodx.telemetry.resources.resource_exit_scope import terminal_links as _terminal_links
from synodx.telemetry.resources.resource_policy import authorize, policy, read_ref, selected_policy
from synodx.storage.store.store import canonical_digest
from synodx.orchestration.dispatch.work_fact import apply_fact

from synodx.telemetry.resources.resource_exit_helpers import (
    ALLOCATION,
    COPY_MODE,
    _branch_next_action,
    _review_or,
    terminal_reference,
    TERMINAL_AXIS,
    TERMINAL_REQUEST,
    OUTCOMES,
    validate_options,
    bind_allocation,
    authorize_terminal,
    terminal_fact,
)

from synodx.telemetry.resources import (
    resource_exit_helpers as _resource_exit_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _project_row(state, rid, row):
    accepted = row['accepted']
    fact = {'work_ref': 'resource:' + rid, 'semantic_key': 'acceptance',
            'disposition': 'completed' if accepted else 'open_obligation',
            'owner': row['owner'], 'finding_id': 'resource:' + rid + ':acceptance',
            'closed': accepted, 'next_action': row['reason'],
            'recheck_condition': row['recheck_condition']}
    if ALLOCATION in row:
        fact['parent_work_ref'] = row['work_ref']
        fact['evidence_refs'] = [row[ALLOCATION]]
        terminal = row.get('copy_terminal') or row.get('work_terminal') or row.get('branch_terminal')
        if terminal is not None:
            fact['evidence_refs'].append(terminal['ref'])
        if not accepted:
            action, phase, _ = next_action(state, row)
            fact['next_action'] = f'{phase}: {action or "blocked"}'
    if accepted:
        fact['accepted_by'] = row['accepted_by']
    apply_fact(state, fact, terminal_revision=state['revision'])


def _pending_exit(row):
    if row.get('kind') == 'branch':
        return not row['accepted'] and ALLOCATION in row
    return not row['accepted'] and bool(row.get('copy_terminal') or row.get('work_terminal'))


def _pending_actions(state):
    from synodx.telemetry.resources.resource_reclaim import registry
    if state['phase'] == 'reconciliation_required':
        return
    failed = state['phase'] == 'blocked'
    if failed and not any(step['status'] == 'failed' for step in state['steps']):
        return
    for rid, row in registry(state)['rows'].items():
        if failed:
            if owned.failed_cleanup_eligible(state, row):
                yield rid, row
        elif _pending_exit(row) or owned.pending(row):
            yield rid, row


def should_advance(state):
    return state['phase'] == 'closing' or next(_pending_actions(state), None) is not None


def project(state):
    from synodx.telemetry.resources.resource_reclaim import _inventory, registry
    from synodx.telemetry.resources.resource_observation import _project_inventory, project as observed_project
    p = policy(state)
    if p is None:
        return
    if 'resource_reclaims' not in state['data']:
        state['data']['resource_reclaims'] = {'rows': {}, 'requests': {}, 'inventory': _inventory(state, {})}
    value = registry(state)
    rows = value['rows']
    unbound = _terminal_links(state, rows)
    _project_inventory(state, p, value)
    for rid, row in rows.items():
        _project_row(state, rid, row)
    if state['phase'] not in ('blocked', 'reconciliation_required', 'running'):
        if unbound or any(_pending_exit(row) for row in rows.values()):
            state['phase'] = 'closing'
        elif rows and all(step['status'] == 'done' for step in state['steps']):
            state['phase'] = 'closing' if any(not row['accepted'] for row in rows.values()) else 'complete'
        elif state['phase'] == 'closing' and any(step['status'] == 'pending' for step in state['steps']):
            state['phase'] = 'paused' if state['paused'] else 'ready'
    observed_project(state)


def reconciliation_requires_pre(row):
    from synodx.telemetry.resources import resource_git as native
    if not native.execution_evidence(row).is_file():
        return True
    branch = row['delete_branch'] and row['identity']['branch'] != 'HEAD'
    return branch and not native.branch_evidence(row).is_file()


def verify_original_tree(row, ref):
    from synodx.telemetry.resources import resource_git as native
    from synodx.runtime.paths import canonical_absolute
    if canonical_absolute(ref['path']) != canonical_absolute(native.execution_evidence(row)):
        raise ValueError('resource managed reconciliation requires exact original native path')


def require_native_budget(store, state):
    from synodx.telemetry.resources.resource_runtime_budget import _active as active_budget
    if active_budget(state) is not None:
        from synodx.telemetry.resources.resource_runtime_budget import guard_native_effect
        guard_native_effect(store, state)


def reconcile_branch(store, state, p, row, *, managed):
    from synodx.telemetry.resources import resource_git as native, resource_review as review
    from synodx.telemetry.resources.resource_policy import renewal_window
    if not reconciliation_requires_pre(row):
        return native.finish_branch(p, row, existing_only=True)
    require_native_budget(store, state)
    if managed:
        renewal_window(state, row)
        review.gate(state, row, 'pre')
    return native.finish_branch(p, row)


def authorize_dispatch(state, ref, controller):
    """旧 public 入口兼容；唯一实现迁至 resource_exit_dispatch。"""
    from synodx.telemetry.resources.resource_exit_dispatch import authorize_dispatch as _authorize
    return _authorize(state, ref, controller)


def next_action(state, row):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    if row.get('kind') == 'branch':
        return _branch_next_action(state, row)
    if row.get('kind') == 'owned_empty_dir':
        return owned.next_action(state, row)
    if not (row.get('copy_terminal') or row.get('work_terminal')):
        return None, 'copy_terminal_pending' if row.get('exit_mode') == COPY_MODE else 'work_terminal_pending', []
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
        if not reconciliation_requires_pre(row):
            return 'reconcile', 'original_native_result', []
        return _review_or(state, row, 'pre', 'reconcile', 'original_native_reconciliation')
    if 'retirement_basis' not in row:
        return 'qualify_retirement', 'reader_handoff', []
    if 'release' not in row or status == 'held':
        return 'release', 'participant_release', []
    if status == 'ready':
        return _review_or(state, row, 'pre', 'archive', 'archive')
    if status == 'archived':
        action, phase = ('apply', 'native') if 'cleanup_id' in row else ('prepare_remove', 'archive_adoption')
        return _review_or(state, row, 'pre', action, phase)
    return None, 'resource_identity_pending', []


def _proposal(state, row, controller, p, action, phase, roles):
    if row.get('kind') == 'owned_empty_dir':
        return owned.proposal(state, row, controller, p, action, phase, roles)
    if row.get('kind') == 'branch':
        return _branch_proposal(state, row, controller, p, action, phase, roles)
    subject = {key: row[key] for key in ('resource_id', 'work_ref', 'object_digest', 'policy_digest', 'epoch')}
    subject.update(revision=state['revision'], phase=phase, action=action,
                   source_digest=canonical_digest(p['source_refs']),
                   authority_ref=p['managed_exit']['authority_ref'],
                   missing_roles=roles)
    copy_mode = row.get('exit_mode') == COPY_MODE
    if copy_mode:
        subject.update(mode=COPY_MODE, terminal_digest=terminal_reference(state, row)['digest'])
    proof = authorize(state, controller, 'resource_exit_next', subject, selected=p)
    proposal = proof.get('proposal')
    dispatch = proof.get('dispatch_ref')
    if dispatch is not None:
        if copy_mode:
            raise ValueError('resource copy exit forbids stage dispatch')
        if proposal is not None:
            raise ValueError('resource closing must choose a single next action')
        return None, dispatch
    if proposal is None:
        return None, None
    if (not isinstance(proposal, dict) or set(proposal) != {'action', 'payload'}
            or proposal['action'] != action or not isinstance(proposal['payload'], dict)):
        raise ValueError('resource closing proposal differs from next action')
    payload = proposal['payload']
    if action == 'review':
        receipt = json.loads(read_ref(payload.get('evidence')))
        if receipt.get('phase') != phase or receipt.get('role') not in subject['missing_roles']:
            raise ValueError('resource closing review differs from required slot')
    identity = {key: value for key, value in subject.items() if key != 'revision'}
    request = {'schema': 'resource-intent/1', 'action': action, 'resource_id': row['resource_id'],
               'idempotency_key': 'managed-exit:' + canonical_digest({'subject': identity, 'payload': payload}),
               'payload': payload}
    return request, None


def _branch_proposal(state, row, controller, p, action, phase, roles):
    terminal = row.get('branch_terminal')
    subject = {key: row[key] for key in ('resource_id', 'work_ref', 'object_digest', 'policy_digest', 'epoch')}
    subject.update(revision=state['revision'], phase=phase, action=action, mode='branch_terminal',
                   terminal_digest=terminal['digest'] if terminal else None,
                   ref=row['identity']['branch'], head=row['identity']['head'],
                   source_digest=canonical_digest(p['source_refs']),
                   authority_ref=p['branch_exit']['authority_ref'], missing_roles=roles)
    proof = authorize(state, controller, 'resource_exit_next', subject, selected=p)
    if proof.get('dispatch_ref') is not None:
        raise ValueError('resource branch exit forbids stage dispatch')
    proposal = proof.get('proposal')
    if proposal is None:
        return None, None
    if (not isinstance(proposal, dict) or set(proposal) != {'action', 'payload'}
            or proposal['action'] != action or not isinstance(proposal['payload'], dict)):
        raise ValueError('resource closing proposal differs from next action')
    payload = proposal['payload']
    if action == 'review':
        receipt = json.loads(read_ref(payload.get('evidence')))
        if receipt.get('phase') != phase or receipt.get('role') not in subject['missing_roles']:
            raise ValueError('resource closing review differs from required slot')
    identity = {key: value for key, value in subject.items() if key != 'revision'}
    request = {'schema': 'resource-intent/1', 'action': action, 'resource_id': row['resource_id'],
               'idempotency_key': 'managed-exit:' + canonical_digest({'subject': identity, 'payload': payload}),
               'payload': payload}
    return request, None


def advance(store, state, controller, steps):
    from synodx.telemetry.resources.resource_exit_dispatch import _launch_dispatch
    from synodx.interfaces.views.publication import publication_of
    if controller is None or publication_of(store.root, state['revision']) != 'ok':
        return False
    for rid, row in sorted(_pending_actions(state)):
        action, phase, roles = next_action(state, row)
        if action is None:
            continue
        p = selected_policy(state, row['policy_digest'])
        if row.get('kind') == 'branch':
            max_actions = p['branch_exit']['max_actions']
        elif row.get('kind') == 'owned_empty_dir':
            max_actions = p['max_active']
        else:
            max_actions = p['managed_exit']['max_actions']
        if steps >= max_actions:
            continue
        request, dispatch = _proposal(state, row, controller, p, action, phase, roles)
        if dispatch is not None and _launch_dispatch(store, state, controller, rid, dispatch):
            return True
        if request is not None:
            if rid != request['resource_id']:
                raise ValueError('resource closing registry identity conflict')
            store.apply_resource_intent(request, controller, expected_revision=state['revision'])
            return store.read()['revision'] != state['revision']
    return False


install_facade_bridge(__name__, (_resource_exit_helpers,))
