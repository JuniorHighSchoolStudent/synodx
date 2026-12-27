"""同registry的有界原生观察与full退出项承接；观察从不授删除权。"""

import json
from synodx.telemetry.resources import resource_git as native
from synodx.telemetry.resources.resource_policy import for_action, policy, read_ref
from synodx.storage.store.store import canonical_digest
from synodx.runtime.paths import canonical_absolute

from synodx.telemetry.resources.resource_observation_helpers import (
    _branch_matches,
    _inventory,
    _observe,
    capacity,
    scope_items,
    ACTIONS,
    SCOPE_CACHE_MAX_ENTRIES,
    is_branch_row,
    inventory_page,
    native_snapshot,
    active_count,
)

from synodx.telemetry.resources import (
    resource_observation_helpers as _resource_observation_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def perform(store, state, request, callback, proof):
    from synodx.telemetry.resources.resource_control import commit
    def extension(current, value):
        if request['action'] == 'observe_batch':
            return _observe(current, value, request)
        if request['action'] == 'participant_adopt':
            return _adopt(current, value, request, proof)
        return _promote(current, value, request, proof)
    return commit(store, request, extension=extension)


def _adopt(state, value, request, proof):
    from synodx.telemetry.resources.resource_evolution import guard_optional
    from synodx.telemetry.resources.resource_exit import ALLOCATION, bind_allocation
    from synodx.telemetry.resources.resource_policy import selected_policy
    from synodx.telemetry.resources.resource_review import guard_identity_refinement
    payload = request['payload']
    if set(payload) - {ALLOCATION} != {
            'expected_row_digest', 'allocation_ref', 'participants', 'owner', 'policy_digest'}:
        raise ValueError('resource participant adoption fields invalid')
    guard_optional(state, payload['policy_digest'])
    row = value['rows'].get(request['resource_id'])
    if row is None or row['state'] != 'held' or canonical_digest(row) != payload['expected_row_digest']:
        raise ValueError('resource participant adoption exact held row required')
    if ALLOCATION in row and ('work_terminal' in row or ALLOCATION not in payload):
        raise ValueError('resource managed allocation requires an exact successor before readoption')
    if row.get('policy_digest'):
        guard_optional(state, row['policy_digest'])
    guard_identity_refinement(state, row)  # 必须在改变pin之前消费旧权限/未闭反对。
    allocation = json.loads(read_ref(payload['allocation_ref']))
    if (not isinstance(allocation, dict) or allocation.get('schema') != 'ROOT-resource-allocator-adoption/1'
            or allocation.get('resource_id') != row['resource_id']
            or canonical_absolute(allocation.get('path', '')) != row['identity']['path']
            or allocation.get('head') != row['identity']['head']
            or allocation.get('branch') != row['identity']['branch']):
        raise ValueError('resource allocator original identity mismatch')
    adoption = allocation.get('adoption')
    if (not isinstance(adoption, dict) or adoption.get('previous_participants') != row['participants']
            or adoption.get('new_controlled_participants') != payload['participants']
            or adoption.get('new_resource_owner') != payload['owner']
            or adoption.get('current_resource_allocator') != proof['actor_id']
            or any(adoption.get(key) is not True for key in
                   ('current_consumer_release', 'cooperative_scope_complete', 'live_copy_released'))):
        raise ValueError('resource allocator precise participant/permission transfer unproven')
    for original in allocation.get('basis', []):
        read_ref(original)
    if (not isinstance(payload['participants'], list) or not payload['participants']
            or any(not isinstance(actor, str) or not actor for actor in payload['participants'])
            or payload['owner'] not in payload['participants']):
        raise ValueError('resource allocator participants invalid')
    row.update(participants=payload['participants'], owner=payload['owner'],
               policy_digest=payload['policy_digest'], adoption_digest=canonical_digest(payload),
               allocation_ref=payload['allocation_ref'], reason='allocator adopted; fresh release/pre required')
    p = selected_policy(state, payload['policy_digest'])
    bind_allocation(state, p, row, payload.get(ALLOCATION), proof, 'adopt')
    row.pop('release', None)
    return {'decision': 'participant_adopted'}


def _promote(state, value, request, proof):
    from synodx.telemetry.resources.resource_evolution import guard_optional
    from synodx.telemetry.resources.resource_reclaim import _registered_row, _registration_payload
    from synodx.telemetry.resources.resource_exit import ALLOCATION, COPY_MODE, bind_allocation
    from synodx.telemetry.resources.resource_policy import released
    payload = request['payload']
    if set(payload) - {'retirement_ref', 'allocation_ref'} != {
            'observation_digest', 'policy_digest', 'participants', 'owner', 'work_ref'}:
        raise ValueError('resource promotion fields invalid')
    guard_optional(state, payload['policy_digest'])
    p = for_action(state, request['resource_id'], request['action'], payload)
    capacity(state, p)
    observed = value.get('observations', {}).get(request['resource_id'])
    if observed and observed.get('kind') == 'branch':
        from synodx.telemetry.resources.resource_branch import promote
        return promote(state, value, request, proof)
    if not observed or observed['kind'] != 'worktree' or observed['observation_digest'] != payload['observation_digest']:
        raise ValueError('resource exact worktree observation required')
    entry = value['policy_revisions'][payload['policy_digest']]
    scope = scope_items(entry['document']['scope_ref'])
    expected = {key: observed[key] for key in ('resource_id', 'kind', 'locator')}
    if scope.get(request['resource_id']) != expected:
        raise ValueError('resource promotion observation policy/scope mismatch')
    guard_optional(state, observed['policy_digest'])
    if observed['row_id'] or request['resource_id'] in value['rows']:
        raise ValueError('resource observation already linked/full')
    fields = {key: payload[key] for key in ('owner', 'work_ref', 'participants')}
    fields['path'] = observed['locator']
    _registration_payload(fields)
    identity = native.inspect(p, observed['locator'])
    if observed['directory_identity'] != {key: identity[key] for key in ('path', 'device', 'inode')}:
        raise ValueError('resource observation object replaced; recapture required')
    if (identity['head'] != observed['native'].get('HEAD')
            or identity['branch'] != observed['native'].get('branch', 'HEAD')):
        raise ValueError('resource observation HEAD/branch drift; recapture exact generation')
    row = _registered_row(request['resource_id'], fields, identity)
    row['policy_digest'] = payload['policy_digest']
    bind_allocation(state, p, row, payload.get('allocation_ref'), proof, 'promote',
                    observation_digest=observed['observation_digest'])
    if 'retirement_ref' in payload:
        from synodx.telemetry.resources.resource_retirement import qualify
        qualify(state, p, row, payload['retirement_ref'], proof)
    marked = (row.get('exit_mode') == COPY_MODE and ALLOCATION in row
              and row.get('state') == 'held' and 'retirement_ref' not in payload)
    if marked:
        native.same(p, row, registration_only=True)
    else:
        native.same(p, row)
    if not released(row, proof):
        raise ValueError('resource promotion participants not released/cooperative')
    value['rows'][request['resource_id']] = row
    observed['row_id'] = request['resource_id']
    observed['linked_object_digest'] = row['object_digest']
    for branch in value.get('observations', {}).values():
        if branch['kind'] == 'branch' and not branch['row_id'] and _branch_matches(branch, row):
            branch.update(row_id=request['resource_id'], linked_object_digest=row['object_digest'])
    return {'decision': 'promoted_held; fresh release/pre required'}


def declared_scope(value):
    result = {}
    for entry in value.get('policy_revisions', {}).values():
        if not entry.get('ever_accepted'):
            continue
        for rid, item in scope_items(entry['document']['scope_ref']).items():
            if rid in result and result[rid] != item:
                raise ValueError('resource scope identity conflicts across accepted generations')
            result[rid] = item
    return result


def page(state, offset=0, limit=16, *, view=None):
    from synodx.telemetry.resources.resource_retirement import classification_counts
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 16:
        raise ValueError('resource observation page invalid')
    if view not in (None, 'all', 'current'):
        raise ValueError('resource observation view invalid')
    value = state['data']['resource_reclaims']
    current = view == 'current'
    observed = _pending_observations(value) if current else value.get('observations', {})
    rows = [_page_observation(value, rid, row, view) for rid, row in observed.items()]
    for item in _missing_observations(value).values():
        pending = dict(item, state='unknown', owner=policy(state)['controller_id'],
                       recheck_condition='accepted scope not yet observed; exact native capture required')
        if view is not None:
            pending['resolved'] = False
        rows.append(pending)
    counts = classification_counts(value, observation_ids=observed if current else None)
    return {'revision': state['revision'], 'total': len(rows), 'classification_counts': counts,
            'items': rows[offset:offset + limit],
            'next_offset': offset + limit if offset + limit < len(rows) else None}


def _page_observation(value, rid, row, view):
    if rid in value.get('classifications', {}):
        row = dict(row, classification=value['classifications'][rid])
    if view is None:
        return row
    return dict(row, resolved=view == 'all' and resolved(row, value))


def _pending_observations(value):
    return {rid: row for rid, row in value.get('observations', {}).items() if not resolved(row, value)}


def _missing_observations(value):
    observed = value.get('observations', {})
    return {rid: item for rid, item in declared_scope(value).items() if rid not in observed}


def unresolved(value):
    return len(_missing_observations(value)) + len(_pending_observations(value))


def resolved(observed, value):
    row = value['rows'].get(observed.get('row_id'))
    if (not row or row['state'] != 'reclaimed' or not row['accepted']
            or observed.get('linked_object_digest') != row['object_digest']):
        return False
    return (observed['kind'] == 'worktree' or
            _branch_matches(observed, row) and row.get('branch_state') == 'reclaimed')


def _project_inventory(state, p, value):
    """legacy 全量原生清单：仅作准入基线，unmanaged 逐项保留，不授删除。"""
    from synodx.orchestration.dispatch.work_fact import apply_fact
    inventory = _inventory(state, value['rows'])
    value['inventory'] = inventory
    unmanaged = inventory['unmanaged']
    apply_fact(state, {
        'work_ref': 'resource:inventory', 'semantic_key': 'inventory',
        'disposition': 'retained_constraint' if unmanaged else 'completed',
        'constraint_id': 'resource:inventory-unmanaged',
        'constraint_applicable': bool(unmanaged),
        'owner': p['controller_id'],
        'next_action': f'{unmanaged}项unmanaged仅full准入基线；逐项精确核证，不授权删除',
        'recheck_condition': inventory['recheck_condition'],
    }, terminal_revision=state['revision'])


def project(state):
    from synodx.orchestration.dispatch.work_fact import apply_fact
    from synodx.telemetry.resources.resource_retirement import classification_counts
    value = state['data']['resource_reclaims']
    pending = _pending_observations(value)
    total = len(pending) + len(_missing_observations(value))
    counts = classification_counts(value, observation_ids=pending)
    classification = '; classification=' + str(counts) if value.get('classifications') else ''
    if value.get('observations') or value.get('active_policy_digest'):
        apply_fact(state, {'work_ref': 'resource:observed-inventory', 'semantic_key': 'inventory',
            'disposition': 'retained_constraint' if total else 'completed',
            'constraint_id': 'resource:observed-held', 'constraint_applicable': bool(total),
            'owner': policy(state)['controller_id'], 'next_action': f'{total}项观察保留；逐对象核证，不授权删除' + classification,
            'recheck_condition': '同Store observations分页；完整集合参与准入'},
            terminal_revision=state['revision'])
    active = value.get('active_policy_digest')
    from synodx.telemetry.resources.resource_evolution import blocked_policies
    blocked = blocked_policies(value)
    if blocked:
        apply_fact(state, {'work_ref': 'resource:policy', 'semantic_key': 'policy',
            'disposition': 'retained_constraint', 'constraint_id': 'resource:policy-blocked',
            'constraint_applicable': True, 'owner': policy(state)['controller_id'],
            'next_action': f'{len(blocked)}个policy须原审核者解决CHANGES后重新非作者接收'},
            terminal_revision=state['revision'])
    elif active and any(fact['work_ref'] == 'resource:policy' for fact in state.get('work_facts', [])):
        apply_fact(state, {'work_ref': 'resource:policy', 'semantic_key': 'policy',
            'disposition': 'completed', 'constraint_id': 'resource:policy-blocked',
            'constraint_applicable': False, 'owner': policy(state)['controller_id']},
            terminal_revision=state['revision'])
    if total or blocked:
        if all(step['status'] == 'done' for step in state['steps']) and state['phase'] not in ('blocked', 'reconciliation_required'):
            state['phase'] = 'closing'


from synodx.telemetry.resources.resource_policy import for_item


install_facade_bridge(__name__, (_resource_observation_helpers,))
