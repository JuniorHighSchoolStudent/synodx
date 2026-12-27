"""Extracted submodule ``resource_observation_helpers`` from ``resource_observation.py``."""

import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from synodx.telemetry.resources import resource_git as native
from synodx.telemetry.resources.resource_policy import for_action, policy, read_ref
from synodx.storage.store.store import canonical_digest
from synodx.runtime.paths import canonical_absolute


ACTIONS = frozenset(('observe_batch', 'participant_adopt', 'promote'))


SCOPE_CACHE_MAX_ENTRIES = 16  # 有界条数上限：最多缓存16份raw bytes解析结果，非总字节上限。


def is_branch_row(row):
    return isinstance(row, dict) and row.get('kind') == 'branch'


def inventory_page(store, offset=0, limit=16):
    from synodx.telemetry.resources.resource_reclaim import registry
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 16:
        raise ValueError('resource inventory page bounds invalid')
    state = store.read()
    policy(state)
    value = registry(state)['inventory']
    return {**{key: item for key, item in value.items() if key != 'rows'},
            'store_revision': state['revision'], 'offset': offset,
            'rows': value.get('rows', [])[offset:offset + limit],
            'next_offset': offset + limit if offset + limit < value.get('total', 0) else None}


def _inventory(state, rows):
    p = policy(state)
    result = native.inventory(p)
    managed = {row['identity']['path'] for row in rows.values()
               if not is_branch_row(row) and row['state'] != 'reclaimed'}
    protected = {canonical_absolute(path) for path in p['protected_paths']}
    result['managed'] = sum(canonical_absolute(item['worktree']) in managed
                            for item in result['rows'])
    result['protected'] = sum(canonical_absolute(item['worktree']) in protected
                              for item in result['rows'])
    result['unmanaged'] = result['total'] - result['managed'] - result['protected']
    result.update(owner=p['controller_id'],
                  recheck_condition='同Store full行与原生inventory核owner；元观察另轴，不授退出许可',
                  legacy_state='unknown',
                  scope='full exit admission only; metadata observations held/unknown tracked separately')
    return result


def native_snapshot(p):
    worktrees = native.inventory(p)['rows']
    text = native.git(p, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads')['stdout']
    heads = [{'ref': line.split(' ', 1)[0], 'oid': line.split(' ', 1)[1]}
             for line in text.splitlines()]
    return {'worktrees': worktrees, 'heads': heads}


def scope_items(ref):
    # 每次仍核原件bytes；只缓存相同bytes的原生ID/结构校验，避免402项反复起Git进程。
    return copy.deepcopy(_scope_items(read_ref(ref)))


@lru_cache(maxsize=SCOPE_CACHE_MAX_ENTRIES)
def _scope_items(raw):
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError('resource observation scope invalid')
    if doc.get('schema') == 'resource-observation-scope/1':
        items = doc.get('items')
    elif doc.get('schema') == 'ROOT-resource-expansion-object-scope/1':
        items = [{'resource_id': row['resource_id'], 'kind': 'worktree', 'locator': row['path']}
                 for row in doc['worktrees']]
        items += [{'resource_id': 'head-' + hashlib.sha256(row['ref'].encode()).hexdigest()[:20],
                   'kind': 'branch', 'locator': row['ref']} for row in doc['branches']]
    else:
        raise ValueError('resource observation scope schema invalid')
    if not isinstance(items, list) or not items:
        raise ValueError('resource observation scope empty')
    result, seen = {}, set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {'resource_id', 'kind', 'locator'}:
            raise ValueError('resource observation scope item invalid')
        native.validate_resource_id(item['resource_id'])
        if item['kind'] not in ('worktree', 'branch') or not isinstance(item['locator'], str):
            raise ValueError('resource observation scope locator invalid')
        identity = (item['kind'], item['locator'])
        if item['resource_id'] in result or identity in seen:
            raise ValueError('resource observation scope duplicate identity')
        result[item['resource_id']] = item
        seen.add(identity)
    return result


def active_count(value):
    return sum(not row['accepted'] for row in value['rows'].values())


def capacity(state, p):
    from synodx.telemetry.resources.resource_reclaim import registry
    if p['schema'] in ('resource-reclaim-policy/2', 'resource-reclaim-policy/3', 'resource-reclaim-policy/4') and active_count(registry(state)) >= p['max_active']:
        raise ValueError('resource active full capacity; safe closure remains permitted')


def _observe(state, value, request):
    from synodx.telemetry.resources.resource_evolution import guard_optional
    payload = request['payload']
    if set(payload) != {'scope_digest', 'inventory_digest', 'items'}:
        raise ValueError('resource observation batch fields invalid')
    p = for_action(state, request['resource_id'], request['action'], payload)
    guard_optional(state)
    entry = value['policy_revisions'][value['active_policy_digest']]
    doc = entry['document']
    if payload['scope_digest'] != doc['scope_ref']['sha256'] or payload['inventory_digest'] != doc['inventory_digest']:
        raise ValueError('resource observation scope/inventory binding mismatch')
    snapshot = native_snapshot(p)
    if canonical_digest(snapshot) != payload['inventory_digest']:
        raise ValueError('resource observation native inventory drift')
    items = payload['items']
    if not isinstance(items, list) or not 1 <= len(items) <= 16:
        raise ValueError('resource observation batch must contain 1..16 items')
    scope = scope_items(doc['scope_ref'])
    observed = value.setdefault('observations', {})
    for item in items:
        row = _capture(item, scope, snapshot, value, value['active_policy_digest'])
        old = observed.get(item['resource_id'])
        if old is not None and old != row:
            raise ValueError('resource observation identity/content conflict')
        observed[item['resource_id']] = row
    for kind, field in (('worktree', 'max_observed_worktrees'), ('branch', 'max_observed_heads')):
        if sum(row['kind'] == kind for row in observed.values()) > p[field]:
            raise ValueError('resource observation finite scope capacity exceeded')
    return {'decision': 'observed', 'count': len(items)}


def _capture(item, scope, snapshot, value, policy_digest):
    if (not isinstance(item, dict) or set(item) !=
            {'resource_id', 'kind', 'locator', 'owner', 'recheck_condition'}):
        raise ValueError('resource observed item fields invalid')
    expected = scope.get(item['resource_id'])
    if expected != {key: item[key] for key in ('resource_id', 'kind', 'locator')}:
        raise ValueError('resource observed item not in exact scope')
    if any(not isinstance(item[key], str) or not item[key] or len(item[key]) > 512
           for key in ('owner', 'recheck_condition')):
        raise ValueError('resource observation owner/recheck required')
    if item['kind'] == 'worktree':
        member = next((row for row in snapshot['worktrees'] if row['worktree'] == item['locator']), None)
    else:
        member = next((row for row in snapshot['heads'] if row['ref'] == item['locator']), None)
    if member is None:
        raise ValueError('resource observed native membership missing')
    row = dict(item, state='held', policy_digest=policy_digest, native=copy.deepcopy(member),
               identity_status='unknown', directory_identity=None, row_id=None)
    if item['kind'] == 'worktree':
        try:
            path = canonical_absolute(item['locator'])
            stat = Path(path).stat(follow_symlinks=False)
            row.update(identity_status='observed', directory_identity={'path': path,
                       'device': stat.st_dev, 'inode': stat.st_ino})
            row['row_id'] = next((rid for rid, full in value['rows'].items()
                if not is_branch_row(full) and full['identity']['path'] == path and _linkable(full)), None)
        except (ValueError, OSError):
            pass  # 元数据范围内缺件/unsupported也纳管；绝不追认full/ready。
    if item['kind'] == 'branch':
        row['row_id'] = next((rid for rid, full in value['rows'].items()
            if _linkable(full) and _branch_matches(row, full)), None)
    row['linked_object_digest'] = (value['rows'][row['row_id']]['object_digest']
                                   if row['row_id'] else None)
    row['observation_digest'] = canonical_digest({key: value for key, value in row.items() if key not in ('row_id', 'linked_object_digest')})
    return row


def _linkable(row):
    return (row['state'] in ('held', 'ready', 'archived') and not row.get('cleanup_id')
            and not (row.get('creation_id') and not row.get('creation_result')))


def _branch_matches(observed, row):
    return (row['identity'].get('branch') == observed['native']['ref']
            and row['identity'].get('head') == observed['native']['oid'])
