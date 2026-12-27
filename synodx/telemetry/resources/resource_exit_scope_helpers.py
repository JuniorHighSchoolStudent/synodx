"""Extracted submodule ``resource_exit_scope_helpers`` from ``resource_exit_scope.py``."""

import json


_HISTORY_ACTION = 'history_revision'


_HISTORY_SEMANTIC = frozenset(('acceptance', 'inventory'))


_HISTORY_PAYLOAD_KEYS = frozenset(
    ('work_ref', 'owner', 'policy_digest', 'input_digest', 'corrections'))


_HISTORY_CORRECTION_KEYS = frozenset(
    ('work_ref', 'semantic_key', 'old_terminal_revision', 'terminal_revision',
     'target_digest', 'basis_event_revision', 'basis_event_sha256'))


_HISTORY_CAP = 65536


_WORK_AXES = frozenset(('work_item', 'work_terminal'))


def request_ids(state, request):
    """请求精确涉及的 resource_id 集合；policy_* 取候选 scope 全集。"""
    from synodx.telemetry.resources.resource_observation import scope_items
    action, payload = request['action'], request['payload']
    if action in ('classify_batch', 'observe_batch'):
        return {item['resource_id'] for item in payload['items']}
    if action.startswith('policy_'):
        if action == 'policy_append':
            from synodx.telemetry.resources.resource_policy import read_ref
            document = json.loads(read_ref(payload['document_ref']))
        else:
            document = state['data']['resource_reclaims']['policy_revisions'][
                payload['candidate_digest']]['document']
        return set(scope_items(document['scope_ref']))
    return {request['resource_id']}


def in_scope(state, budget, request):
    """单一有限预算 scope 判据；未知/越界/被阻断一律 False，不扩原配额。"""
    from synodx.telemetry.resources.resource_evolution import blocked_policies
    from synodx.telemetry.resources.resource_observation import scope_items
    value = state.get('data', {}).get('resource_reclaims', {})
    if blocked_policies(value) or request['action'] not in budget['allowed_actions']:
        return False
    if request['action'] == _HISTORY_ACTION:
        return _history_revision_scope(state, request, value, budget)
    if is_owned_request(state, request):
        return _approved_request(state, request, value)
    return request_ids(state, request) <= set(scope_items(budget['scope_ref']))


def is_owned_request(state, request):
    action = request['action']
    if action in ('register_empty_dir', 'record_resource_process', 'release_failed',
                  'work_item', 'work_terminal'):
        return True
    value = state.get('data', {}).get('resource_reclaims', {})
    row = value.get('rows', {}).get(request.get('resource_id')) or {}
    return row.get('kind') == 'owned_empty_dir'


def _approved_request(state, request, value):
    from synodx.runtime.paths import canonical_absolute
    from synodx.telemetry.resources.resource_policy import selected_policy

    pin = value.get('active_policy_digest')
    if pin is None:
        return False
    policy = selected_policy(state, pin)
    action = request['action']
    payload = request['payload']
    rid = request.get('resource_id')
    row = value.get('rows', {}).get(rid)
    identity = payload if row is None or action in ('work_item', 'work_terminal') else row
    work, owner = identity.get('work_ref'), identity.get('owner')
    if identity.get('policy_digest') != pin or not isinstance(work, str):
        return False
    approved = (policy.get('work_resources') or {}).get(work)
    managed = (policy.get('managed_exit') or {}).get('work_refs', {})
    if not isinstance(approved, list) or managed.get(work) != owner:
        return False
    if action in ('work_item', 'work_terminal'):
        return True
    owned = policy.get('owned_empty_dirs') or {}
    if rid not in approved or (owned.get('work_refs') or {}).get(work) != owner:
        return False
    roots = {canonical_absolute(path): actor for path, actor in owned.get('owners', {}).items()}
    return roots.get(canonical_absolute(identity['allowed_root'])) == owner


def work_receipt_transition(before, after, request):
    if request['action'] not in ('work_item', 'work_terminal'):
        return False
    ignored = {'revision', 'data', 'work_facts', 'history_index', 'phase'}
    if any(before.get(key) != after.get(key) for key in (set(before) | set(after)) - ignored):
        return False
    old, new = before.get('data', {}), after.get('data', {})
    keys = (set(old) | set(new)) - {'lifecycle_receipts', 'resource_reclaims'}
    if any(old.get(key) != new.get(key) for key in keys):
        return False
    receipts = old.get('lifecycle_receipts', [])
    updated = new.get('lifecycle_receipts', [])
    if len(updated) != len(receipts) + 1 or updated[:-1] != receipts:
        return False
    document = updated[-1]['document']
    observation = document['observation']
    scope = request['payload']
    if (document['axis'] != request['action']
            or document['work_ref'] != scope['work_ref']
            or any(observation[key] != scope[key] for key in ('owner', 'policy_digest'))):
        return False
    previous = old.get('resource_reclaims', {})
    current = new.get('resource_reclaims', {})
    if any(previous.get(key) != current.get(key)
           for key in (set(previous) | set(current)) - {'rows'}):
        return False
    old_rows, new_rows = previous.get('rows', {}), current.get('rows', {})
    return set(old_rows) == set(new_rows) and all(
        {key: value for key, value in row.items() if key != 'work_terminal'}
        == {key: value for key, value in new_rows[rid].items() if key != 'work_terminal'}
        and (row.get('work_ref') == scope['work_ref']
             or row.get('work_terminal') == new_rows[rid].get('work_terminal'))
        for rid, row in old_rows.items())


def _positive_revision(value):
    return type(value) is int and value > 0


def _digest_text(value):
    return (isinstance(value, str) and len(value) == 64
            and all(char in '0123456789abcdef' for char in value))


def _correction_ok(correction):
    """单条 correction 闭集：仅 resource:* 的 acceptance/inventory，七字段齐全。"""
    if not isinstance(correction, dict) or set(correction) != _HISTORY_CORRECTION_KEYS:
        return False
    work = correction.get('work_ref')
    if not isinstance(work, str) or not work.startswith('resource:'):
        return False
    if correction.get('semantic_key') not in _HISTORY_SEMANTIC:
        return False
    if (not _positive_revision(correction.get('old_terminal_revision'))
            or not _positive_revision(correction.get('terminal_revision'))
            or not _positive_revision(correction.get('basis_event_revision'))):
        return False
    if correction['terminal_revision'] != correction['basis_event_revision']:
        return False
    return (_digest_text(correction.get('target_digest'))
            and _digest_text(correction.get('basis_event_sha256')))


def _history_stub(history, identity):
    """当前 history 中该 (work_ref, semantic_key) 的唯一 stub；缺失/多条返回 None。"""
    if not isinstance(history, list):
        return None
    matches = [entry for entry in history
               if isinstance(entry, dict)
               and (entry.get('work_ref'), entry.get('semantic_key')) == identity]
    return matches[0] if len(matches) == 1 else None


def _history_revision_scope(state, request, value, budget):
    """history_revision 的预算范围：active pin/selected policy/七字段闭集/唯一 stub。"""
    from synodx.telemetry.resources.resource_policy import selected_policy
    from synodx.storage.store.store import canonical_digest

    payload = request.get('payload')
    if not isinstance(payload, dict) or set(payload) != _HISTORY_PAYLOAD_KEYS:
        return False
    caps = budget.get('event_byte_caps')
    cap = caps.get(_HISTORY_ACTION) if isinstance(caps, dict) else None
    if type(cap) is not int or not 0 < cap <= _HISTORY_CAP:
        return False
    pin = value.get('active_policy_digest')
    if pin is None or payload.get('policy_digest') != pin:
        return False
    if not _digest_text(payload.get('input_digest')):
        return False
    try:
        selected_policy(state, pin)
    except ValueError:
        return False
    corrections = payload.get('corrections')
    if not isinstance(corrections, list) or not 1 <= len(corrections) <= 16:
        return False
    if any(not _correction_ok(correction) for correction in corrections):
        return False
    identities = [(item['work_ref'], item['semantic_key']) for item in corrections]
    if len(set(identities)) != len(identities):
        return False
    history = state.get('history_index')
    for correction in corrections:
        stub = _history_stub(history, (correction['work_ref'], correction['semantic_key']))
        if stub is None:
            return False
        if (stub.get('terminal_revision') != correction['old_terminal_revision']
                or canonical_digest(stub) != correction['target_digest']):
            return False
    return True
