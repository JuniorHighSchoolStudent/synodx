"""同Store的受权本地工作树退出；物理回收与独立接收分轴。"""

import copy
import json
from synodx.telemetry.resources import (
    resource_archive as archive,
    resource_git as native,
    resource_review as review,
)
from synodx.telemetry.resources.resource_exit import (
    ALLOCATION,
    reconcile_branch,
    verify_original_tree,
)
from synodx.telemetry.resources.resource_policy import (
    authorize,
    context,
    policy,
    read_ref,
    released,
    for_item,
    for_action,
)
from synodx.storage.store.store import canonical_digest
from synodx.telemetry.resources.resource_control import (
    commit as _commit,
    previous_request as _previous_request,
    action_scope,
)

from synodx.telemetry.resources.resource_reclaim_helpers import (
    _create,
    _created_row,
    _idle,
    _prepare,
    _ready,
    _register,
    _release,
    _remove,
    _request,
    registry,
    SCHEMA,
    ACTIONS,
)

from synodx.telemetry.resources import (
    resource_reclaim_helpers as _resource_reclaim_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def apply(store, request, callback, *, expected_revision, budget_recovery_ref=None):
    _request(request)
    with action_scope(store, allow_foreign=request['action'] == 'bind'):
        state = store.read()
        p = policy(state)
        if p is None:
            raise ValueError('explicit resource policy required')
        previous = next((item for item in registry(state)['requests'].values()
                         if item['key'] == request['idempotency_key']), None)
        if previous is None:
            previous = _previous_request(store, request['idempotency_key'])
        if previous is not None:
            if previous['digest'] != canonical_digest(request):
                raise ValueError('resource idempotency conflict')
            store.publish()
            row = registry(state)['rows'].get(request['resource_id'])
            if row and row.get('creation_id') and not row.get('creation_result'):
                return {'decision': 'reconciliation_required', 'resource': row,
                        'next_action': 'reconcile with resource-create-reconciliation/1 original proof'}
            return row
        if type(expected_revision) is not int or expected_revision != state['revision']:
            raise ValueError('resource revision conflict')
        action, payload, rid = request['action'], request['payload'], request['resource_id']
        if registry(state).get('authority', {}).get('state') == 'retired' and action != 'inventory':
            raise ValueError('resource authority retired; new trusted root required')
        subject = context(state, rid, action, payload)
        if budget_recovery_ref is not None:
            if action not in ('policy_append', 'policy_review', 'policy_accept'):
                raise ValueError('resource expired budget recovery requires an exact policy control')
            subject['payload'] = {**payload, 'expired_control_recovery_ref': budget_recovery_ref}
        chosen = for_action(state, rid, action, payload)
        proof = authorize(state, callback, action, subject, selected=chosen)
        from synodx.telemetry.resources.resource_runtime_budget import _active as active_budget, authorized
        if active_budget(state) is not None or budget_recovery_ref is not None:
            authorized(store, request, chosen, state=state, recovery_ref=budget_recovery_ref,
                       control_proof=proof if budget_recovery_ref is not None else None,
                       control_subject=subject if budget_recovery_ref is not None else None)
        else:
            authorized(store, request, chosen)
        from synodx.telemetry.resources import resource_evolution as evolution, resource_observation as observation
        from synodx.telemetry.resources import resource_retirement as retirement
        if action in evolution.ACTIONS:
            return evolution.perform(store, state, request, callback, proof)
        if action in observation.ACTIONS:
            return observation.perform(store, state, request, callback, proof)
        if action in retirement.ACTIONS:
            return retirement.perform(store, state, request, proof)
        if action in ('register', 'create', 'register_empty_dir', 'archive', 'prepare_remove', 'apply', 'admit'):
            pin = (registry(state)['rows'].get(rid) or {}).get('policy_digest')
            if action in ('register', 'create', 'register_empty_dir'):
                evolution.guard_optional(state)
            elif pin:
                evolution.guard_optional(state, pin)
        row = copy.deepcopy(registry(state)['rows'].get(rid))
        if action == 'create':
            row = _create(store, state, request, proof)
        elif action == 'register':
            row = _register(state, request, proof)
        elif action == 'bind':
            native.bind_owner(store, payload.get('previous_owner'), dry_run=True)
        elif action == 'retire':
            _idle(state)
            if (state['phase'] != 'complete' or proof['actor_id'] == p['author_id'] or any(not item['accepted']
                    for item in registry(state)['rows'].values())
                    or any(step['status'] != 'done' for step in state['steps'])):
                raise ValueError('resource authority still has unclosed scope obligations')
        elif action == 'inventory':
            pass
        elif action == 'register_empty_dir':
            from synodx.telemetry.resources.resource_empty_dir import register as register_empty_dir
            row = register_empty_dir(state, request, proof)
        else:
            if row is None:
                raise ValueError('resource not registered')
            row = _action(store, state, row, request, callback, proof)
        return _commit(store, request, row)


def _action(store, state, row, request, callback, proof):
    action, payload, p = request['action'], request['payload'], for_item(state, row)
    if row.get('kind') == 'branch':
        from synodx.telemetry.resources.resource_branch import apply_row
        return apply_row(store, state, row, request, callback, proof)
    if row.get('kind') == 'owned_empty_dir':
        from synodx.telemetry.resources.resource_empty_dir_effect import LIFECYCLE, apply_row
        if action in LIFECYCLE:
            return apply_row(store, state, row, request, callback, proof)
    if row['state'] == 'reclaimed' and action not in ('review', 'accept', 'admit'):
        raise ValueError('resource terminal physical identity cannot reopen')
    if action == 'release':
        return _release(state, row, payload, proof)
    if action == 'review':
        document = review.verify(state, row, payload.get('evidence'), callback)
        review.replace(state, row, document, payload['evidence'])
        if document['verdict'] == 'CHANGES':
            row.update(accepted=False, reason='unclosed independent CHANGES; original owner resolution required')
    elif action == 'hold':
        reason = payload.get('reason')
        if not isinstance(reason, str) or not reason or len(reason) > 256:
            raise ValueError('resource bounded hold reason required')
        row.update(state='held', reason=reason)
    elif action == 'admit':
        native.capacity(p)
    elif action == 'archive':
        if row['state'] not in ('ready', 'archived'):
            raise ValueError('resource not ready for archive')
        _ready(state, row, proof)
        row.update(archive=archive.create(p, row), state='archived', reason='local archive verified')
    elif action == 'prepare_remove':
        _prepare(state, row, payload, proof, callback)
    elif action == 'apply':
        return _remove(store, state, row, request, proof)
    elif action == 'reconcile':
        return _reconcile(state, row, payload, proof, store, request)
    elif action == 'accept':
        if row['state'] != 'reclaimed' or proof['actor_id'] == p['author_id']:
            raise ValueError('resource nonauthor acceptance requires physical result')
        if row.get('delete_branch') and row.get('branch_state') != 'reclaimed':
            raise ValueError('resource requested branch cleanup remains open')
        review.verify_stored_adoption(p, row, state)
        review.gate(state, row, 'post')
        receipt = {'actor_id': proof['actor_id'], 'store_revision': state['revision'] + 1,
                   'result_digest': row['result_digest']}
        row.setdefault('first_acceptance', receipt)
        row['latest_acceptance'] = receipt
        row.update(accepted=True, accepted_by=proof['actor_id'], reason='independently accepted')
        from synodx.telemetry.resources.resource_retirement import compact
        compact(p, row)
    return row


def _reconcile(state, row, payload, proof, store=None, request=None):
    managed = ALLOCATION in row and row.get('cleanup_id')
    if managed:
        from synodx.telemetry.resources.resource_retirement import check_readers
        review.verify_stored_adoption(for_item(state, row), row, state)
        check_readers(state, row)
        if row['state'] == 'removing':
            row['state'] = 'held'
    document = json.loads(read_ref(payload.get('evidence')))
    if isinstance(document, dict) and document.get('schema') == 'resource-content-reconciliation/1':
        from synodx.telemetry.resources.resource_exit import require_native_budget
        from synodx.telemetry.resources.resource_content_settlement import resume_document
        resume_document(row, document)
        if request is None:
            raise ValueError('content original trusted request required')
        require_native_budget(store, state)
        return _remove(store, state, row, request, proof, resuming=True)
    if isinstance(document, dict) and document.get('schema') == 'resource-create-reconciliation/1':
        if (set(document) != {'schema', 'creation_id', 'execution_ref'}
                or not row.get('creation_id') or row.get('creation_result')
                or document['creation_id'] != row['creation_id'] or not released(row, proof)):
            raise ValueError('resource exact pending creation reconciliation required')
        _idle(state, creation_id=row['creation_id'])
        receipt = native.creation_proof(for_item(state, row), row, document['execution_ref'])
        return _created_row(state, row, receipt, document['execution_ref'])
    if (row['state'] != 'held' or not released(row, proof) or not isinstance(document, dict)
            or set(document) != {'schema', 'cleanup_id', 'object_digest', 'execution_ref', 'native'}
            or document['schema'] != 'resource-reconciliation/1'
            or document['cleanup_id'] != row.get('cleanup_id')
            or document['object_digest'] != row['object_digest']):
        raise ValueError('resource trusted exact reconciliation required')
    original = json.loads(read_ref(document['execution_ref']))
    p = for_item(state, row)
    expected = ['git', '--git-dir', p['common_git_dir'], 'worktree', 'remove', '--', row['identity']['path']]
    if original != document['native'] or original.get('argv') != expected or original.get('exit_code') != 0:
        raise ValueError('resource original successful native result required; absence is insufficient')
    if managed:
        verify_original_tree(row, document['execution_ref'])
    archive.verify(p, row['archive'])
    _idle(state)
    for item in native.inventory(p)['rows']:
        if item['worktree'].replace('\\', '/') == row['identity']['path']:
            raise ValueError('resource path occupied; old outcome remains held')
    from synodx.telemetry.resources.resource_content_settlement import removed_path, finish_result
    removed_path(row)
    branch = reconcile_branch(store, state, p, row, managed=managed)
    row['branch_state'] = 'reclaimed' if row['delete_branch'] else 'not_requested'
    row['result'] = {'schema': 'resource-result/1', 'cleanup_id': row['cleanup_id'],
                     'object_digest': row['object_digest'], 'native': original,
                     'archive': row['archive'], 'reconciliation': payload['evidence'],
                     'branch': branch, 'branch_state': row['branch_state']}
    finish_result(row)
    row.update(state='reclaimed', result_digest=canonical_digest(row['result']),
               reason='physical exit reconciled; post review required')
    return row


def begin(store, mutate):
    if policy(store.read()) is None:
        return store._mutate(mutate)
    with native.lease(store):
        state = store.read()
        from synodx.telemetry.resources.resource_observation import unresolved
        from synodx.telemetry.resources.resource_evolution import guard_optional
        guard_optional(state)
        if unresolved(registry(state)):
            raise ValueError('resource observed held/unknown obligations; reconcile before begin')
        from synodx.telemetry.resources.resource_policy import selected_policy
        active = registry(state).get('active_policy_digest')
        native.capacity(selected_policy(state, active) if active else policy(state))
        if registry(state).get('authority', {}).get('state') == 'retired':
            raise ValueError('resource authority retired')
        if any(row.get('creation_id') and not row.get('creation_result')
               for row in registry(state)['rows'].values()):
            raise ValueError('resource creation outcome unknown; reconcile original execution first')
        if any(row['state'] == 'reclaimed' and not row['accepted']
               for row in registry(state)['rows'].values()):
            raise ValueError('resource acceptance pending')
        return store._mutate_unlocked(mutate)


def safe_progress(before, after):
    old, new = registry(before), registry(after)
    if (old.get('authority', {}).get('state') == 'active'
            and new.get('authority', {}).get('state') == 'retired'):
        return True
    if not old['rows'] or set(old['rows']) != set(new['rows']):
        return False
    if any(new['rows'][rid]['object_digest'] != row['object_digest']
           and not (row['state'] in ('pending', 'held') and row.get('creation_id')
                    and not row.get('creation_result') and new['rows'][rid]['state'] == 'held'
                    and new['rows'][rid].get('creation_result', {}).get('exit_code') == 0
                    and row['identity']['path'] == new['rows'][rid]['identity']['path']
                    and row['identity']['head'] == new['rows'][rid]['identity']['head'])
           for rid, row in old['rows'].items()):
        return False
    changed = [rid for rid in old['rows'] if old['rows'][rid] != new['rows'][rid]]
    if len(changed) != 1 or len(new['requests']) > len(old['requests']) + 1:
        return False
    previous, current = old['rows'][changed[0]], new['rows'][changed[0]]
    if (previous['state'], current['state']) in {
            ('held', 'ready'), ('ready', 'archived'), ('archived', 'removing'),
            ('ready', 'held'), ('archived', 'held'), ('removing', 'held'),
            ('removing', 'reclaimed'), ('held', 'reclaimed')}:
        return True
    if (previous['state'] in ('pending', 'held') and previous.get('creation_id')
            and not previous.get('creation_result') and current['state'] == 'held' and 'creation_result' in current):
        return True
    if (previous['state'] == current['state'] == 'pending' and not previous.get('creation_capture')
            and current.get('creation_capture') and current.get('creation_id') == previous.get('creation_id')):
        return True
    if (not previous.get('cleanup_id') and current.get('cleanup_id')
            or not previous['accepted'] and current['accepted']):
        return True
    prior, recent = previous['reviews'], current['reviews']
    if len(recent) == len(prior) + 1:
        return True
    for slot in prior:
        if prior[slot] != recent.get(slot):
            old_doc = json.loads(read_ref(prior[slot]))
            new_doc = json.loads(read_ref(recent[slot]))
            return (new_doc['verdict'] == 'CHANGES' or
                    old_doc['verdict'] == 'CHANGES' and 'resolution_ref' in new_doc)
    return False


from synodx.telemetry.resources.resource_exit import project
from synodx.telemetry.resources.resource_observation import _inventory, inventory_page


install_facade_bridge(__name__, (_resource_reclaim_helpers,))
