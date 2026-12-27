"""已接收资源策略的有限运行预算；原配置、历史和普通增长门不变。"""

import copy
import datetime
import json
from pathlib import Path
from synodx.storage.store.store import canonical_digest

from synodx.telemetry.resources.resource_runtime_budget_helpers import (
    _ACTIONS,
    _KEYS,
    _REPAIR,
    _active,
    _checkpoint,
    _context,
    _defer_precise,
    _document,
    _due,
    _in_budget,
    _positive,
    _recovery_gate,
    _reject_amount,
    _verify_anchor,
    begin,
    end,
)

from synodx.telemetry.resources import (
    resource_runtime_budget_helpers as _resource_runtime_budget_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def authorized(store, request, selected, *, state=None, recovery_ref=None,
               control_proof=None, control_subject=None):
    """旧三参兼容。state 缺省不读 Store；恢复证明只在调用方显式传入时核。"""
    current = _context.get()
    if current is None or current['store'] is not store:
        raise ValueError('runtime budget requires original resource operation scope')
    current.update(request=copy.deepcopy(request), policy_digest=canonical_digest(selected),
                   recovery_ref=recovery_ref, control_proof=control_proof,
                   control_subject=control_subject)
    if state is None:
        if any(item is not None for item in (recovery_ref, control_proof, control_subject)):
            raise ValueError('resource runtime budget recovery requires original state')
        return
    _preflight(store, state, request, selected, recovery_ref, control_proof, control_subject)


def _accepted(state):
    entries = state.get('data', {}).get('resource_reclaims', {}).get('policy_revisions', {})
    return [entry['document'] for entry in entries.values() if entry.get('ever_accepted')
            and 'runtime_budget' in entry['document']['policy']]


def validate(state, budget):
    from synodx.telemetry.resources.resource_observation import scope_items
    from synodx.telemetry.resources.resource_policy import read_ref
    from synodx.orchestration.pipeline.stage_policy import _ref, validate_policy
    if not isinstance(budget, dict) or set(budget) != _KEYS or budget['schema'] != 'resource-runtime-budget/1':
        raise ValueError('resource runtime budget fields invalid')
    base = validate_policy(state['config'])
    if (base is None or budget['base_config_digest'] != state['config_digest']
            or budget['base_runtime_policy_digest'] != canonical_digest(base)):
        raise ValueError('resource runtime budget original config mismatch')
    _limits(budget, base)
    for key in ('checkpoint_ref', 'scope_ref', 'authority_ref'):
        _ref(budget[key])
    if not read_ref(budget['authority_ref']):
        raise ValueError('resource runtime budget authority is empty')
    _scope_capacity(state, budget)
    identity = budget['store_identity']
    if (not isinstance(identity, dict) or set(identity) != {'path', 'device', 'inode'}
            or not isinstance(identity['path'], str) or not Path(identity['path']).is_absolute()
            or any(type(identity[k]) is not int or identity[k] < 1 for k in ('device', 'inode'))):
        raise ValueError('resource runtime budget Store identity invalid')
    checkpoint = _checkpoint(budget)
    if budget['limits']['event_count'] > checkpoint['event_count'] + budget['max_additional_events']:
        raise ValueError('resource runtime budget total exceeds finite allocation')
    anchors = _accepted(state)
    if anchors and budget['checkpoint_ref'] != min(anchors, key=lambda d: d['revision'])['policy']['runtime_budget']['checkpoint_ref']:
        raise ValueError('resource runtime budget checkpoint cannot reset consumed allocation')
    if not anchors:
        _initial_anchor(state, budget)
    if (_due(budget['valid_until']) <= datetime.datetime.now(datetime.timezone.utc)
            and not any(doc['policy']['runtime_budget'] == budget for doc in anchors)):
        raise ValueError('resource runtime budget first activation expired')


def _scope_capacity(state, budget):
    from synodx.telemetry.resources.resource_observation import scope_items
    value = state['data']['resource_reclaims']
    entries = value.get('policy_revisions', {})
    entry = entries.get(value.get('active_policy_digest'))
    policy = entry['document']['policy'] if entry else state['config']['resource_reclaim_policy']
    items = scope_items(budget['scope_ref'])
    for kind, field in (('worktree', 'max_observed_worktrees'), ('branch', 'max_observed_heads')):
        count = sum(item['kind'] == kind for item in items.values())
        if count > policy.get(field, policy['max_worktrees']):
            raise ValueError('resource runtime budget scope exceeds configured observation capacity')
    observed = value.get('observations', {})
    if any(rid not in observed or item != {k: observed[rid][k] for k in ('resource_id', 'kind', 'locator')}
           for rid, item in items.items()):
        raise ValueError('resource runtime budget exact observed scope mismatch')


def _initial_anchor(state, budget):
    import sqlite3
    from contextlib import closing
    current = _context.get()
    if current is None:
        return  # 纯候选校验不是准入；实际typed append/accept一定有原Store作用域。
    if ((current.get('request') or {}).get('action') == 'policy_append'
            and _checkpoint(budget)['revision'] != state['revision']):
        raise ValueError('resource runtime budget initial checkpoint is stale')
    with closing(sqlite3.connect('file:' + current['store'].db_path.as_posix() + '?mode=ro', uri=True)) as db:
        _verify_anchor(db, budget, current)


def _limits(budget, base):
    limits, caps, actions = budget['limits'], budget['event_byte_caps'], budget['allowed_actions']
    if (not isinstance(limits, dict) or set(limits) != {'event_count', 'event_bytes'}
            or any(not _positive(v) for v in limits.values())
            or any(limits[k] < base['limits'][k] for k in limits)
            or not _positive(budget['max_additional_events'])
            or type(budget['remediation_events']) is not int
            or not 0 <= budget['remediation_events'] <= budget['max_additional_events']
            or not isinstance(actions, list) or not actions or any(not isinstance(a, str) for a in actions)
            or len(set(actions)) != len(actions)
            or not set(actions) <= _ACTIONS or not isinstance(caps, dict) or set(caps) != set(actions)
            or any(not _positive(v) or v > limits['event_bytes'] for v in caps.values())):
        raise ValueError('resource runtime budget finite action limits invalid')


def _request_ids(state, request):
    from synodx.telemetry.resources.resource_exit_scope import request_ids
    return request_ids(state, request)


def _repairs(conn, checkpoint):
    count = 0
    for row in conn.execute('SELECT snapshot FROM events WHERE revision>?', (checkpoint['revision'],)):
        event = json.loads(row[0])
        slots = {item['path'][3] for item in event.get('changes', []) if len(item['path']) >= 4
                 and item['path'][:3] == ['data', 'resource_reclaims', 'requests']}
        count += any(slot.split(':')[1] in _REPAIR for slot in slots)
    return count


def _necessary(before, after, request):
    from synodx.telemetry.resources import resource_git as native
    if request['action'] not in ('apply', 'reconcile', 'hold'):
        return False
    rid = request['resource_id']
    old = before['data']['resource_reclaims']['rows'].get(rid, {})
    new = after['data']['resource_reclaims']['rows'].get(rid, {})
    if (old.get('state') == 'removing' and new.get('state') == 'held' and old.get('cleanup_id')
            and old.get('cleanup_id') == new.get('cleanup_id') and old.get('epoch') == new.get('epoch')
            and old.get('object_digest') == new.get('object_digest') and not new.get('result')):
        return True
    if (old.get('result') or not new.get('result') or old.get('cleanup_id') != new.get('cleanup_id')
            or old.get('object_digest') != new.get('object_digest') or new.get('state') != 'reclaimed'):
        return False
    if new.get('kind') == 'owned_empty_dir':
        # owned 效果无 Git execution receipt；在读旧 Git 原件前按准确 kind 分派。
        from synodx.telemetry.resources.resource_empty_dir_effect import necessary_result
        return necessary_result(old, new, request)
    path = native.execution_evidence(new)
    return json.loads(path.read_bytes()) == new['result']['native'] and new['result']['native']['exit_code'] == 0


def _opinion_closure(before, after, request):
    """首个必要反对及原owner准确关闭；不把重复反对/复核循环变成免费增长。"""
    action, payload = request['action'], request['payload']
    value = before['data']['resource_reclaims']
    if action == 'policy_accept':
        digest = payload['candidate_digest']
        old = value['policy_revisions'][digest]
        new = after['data']['resource_reclaims']['policy_revisions'][digest]
        return old.get('ever_accepted') and old['state'] == 'blocked' and new['state'] == 'accepted'
    if action not in ('review', 'policy_review'):
        return False
    document = _document(payload['evidence'] if action == 'review' else payload['evidence_ref'])
    if action == 'policy_review':
        reviews = value['policy_revisions'][payload['candidate_digest']]['reviews']
        slot = document['role']
    else:
        reviews = value['rows'][request['resource_id']]['reviews']
        slot = document['phase'] + ':' + document['role']
    previous = reviews.get(slot)
    if previous is None:
        return document['verdict'] == 'CHANGES'
    old = _document(previous)
    if document['verdict'] == 'CHANGES':
        return old['verdict'] != 'CHANGES' and (old['subject'] != document['subject'] or not old.get('supersedes'))
    return (old['verdict'] == 'CHANGES' and document.get('supersedes') == previous
            and document.get('resolution_ref') is not None)


def _resource_transition(before, after):
    ignored = {'revision', 'data', 'work_facts', 'history_index', 'phase'}
    if any(before.get(key) != after.get(key) for key in set(before) | set(after) if key not in ignored):
        return False
    old, new = before.get('data', {}), after.get('data', {})
    return (old.get('resource_reclaims') != new.get('resource_reclaims')
            and {k: v for k, v in old.items() if k != 'resource_reclaims'}
            == {k: v for k, v in new.items() if k != 'resource_reclaims'})


def capacity(conn, before, after, base, event_bytes):
    """返回(采用的policy,必要实际效果)；None保持未启用时的原语义。"""
    current = _context.get()
    budget = _active(before) if before else None
    if not budget or current is None or current['request'] is None:
        return None
    request = current['request']
    from synodx.telemetry.resources.resource_exit_scope import history_revision_transition, work_receipt_transition
    if not (_resource_transition(before, after)
            or work_receipt_transition(before, after, request)
            or history_revision_transition(before, after, request)):
        return base, False
    if _necessary(before, after, request) or _opinion_closure(before, after, request):
        return base, True
    all_entries = before['data']['resource_reclaims']['policy_revisions'].values()
    trusted = any(e.get('ever_accepted') and canonical_digest(e['document']['policy']) == current['policy_digest'] for e in all_entries)
    covered = trusted and _in_budget(before, budget, request)
    if not covered:
        return base, False
    if (_due(budget['valid_until']) <= datetime.datetime.now(datetime.timezone.utc)
            and not _expired_control(before, budget, current, request)):
        raise ValueError('resource runtime budget window_expired')
    validate(before, budget)
    checkpoint = _verify_anchor(conn, budget, current)
    count = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
    if count + 1 - checkpoint['event_count'] > budget['max_additional_events']:
        raise ValueError('resource runtime budget amount_exhausted: additional allocation exhausted')
    if request['action'] in _REPAIR and _repairs(conn, checkpoint) + 1 > budget['remediation_events']:
        raise ValueError('resource runtime budget amount_exhausted: remediation allocation exhausted')
    if event_bytes > budget['event_byte_caps'][request['action']]:
        raise ValueError('resource runtime budget amount_exhausted: per-action event bytes exceeded')
    result = copy.deepcopy(base)
    result['limits'].update(budget['limits'])
    return result, False


def guard_native_effect(store, state):
    """新 Native 或可能首写 branch 前核窗口、额度与 scope。已证 tree+branch 不调用。"""
    current = _context.get()
    if current is None or current.get('store') is not store or not current.get('request'):
        raise ValueError('runtime budget requires original resource operation scope')
    budget = _active(state)
    if budget is None:
        return
    request = current['request']
    if _due(budget['valid_until']) <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('resource runtime budget window_expired')
    if not _in_budget(state, budget, request):
        raise ValueError('resource runtime budget scope mismatch')
    _reject_amount(store, budget)


def _preflight(store, state, request, selected, recovery_ref, proof, subject):
    budget = _active(state)
    if budget is None:
        if recovery_ref is not None:
            raise ValueError('resource runtime budget recovery requires active budget')
        return
    if recovery_ref is not None:
        _recovery_gate(state, budget, request, selected, recovery_ref, proof, subject)
        _reject_amount(store, budget)
        return
    if _defer_precise(state, request):
        return
    if _due(budget['valid_until']) <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('resource runtime budget window_expired')
    if _in_budget(state, budget, request):
        _reject_amount(store, budget)
    else:
        from synodx.telemetry.resources.resource_exit_scope import is_owned_request
        if is_owned_request(state, request):
            raise ValueError('resource runtime budget exact owned scope mismatch')


def _expired_control(before, budget, current, request):
    ref = current.get('recovery_ref')
    if ref is None:
        return False
    from synodx.telemetry.resources.resource_policy import selected_policy
    active = before['data']['resource_reclaims'].get('active_policy_digest')
    selected = selected_policy(before, active)
    if canonical_digest(selected) != current.get('policy_digest'):
        raise ValueError('resource runtime budget recovery proof mismatch')
    _recovery_gate(before, budget, request, selected, ref, current.get('control_proof'), current.get('control_subject'))
    return True


install_facade_bridge(__name__, (_resource_runtime_budget_helpers,))
