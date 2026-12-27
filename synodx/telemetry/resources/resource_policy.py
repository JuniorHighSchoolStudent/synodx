"""本地资源策略/可信控制入口；不宣称全宿主排他或原生审核接入。"""

import hashlib
import json
import re
import datetime
import marshal
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.storage.store.store import canonical_digest

from synodx.telemetry.resources.resource_policy_helpers import (
    FIELDS,
    SUCCESSOR_FIELDS,
    _aware,
    _owned_managed_owner_consistency,
    _validate_work_resources,
    _validated_qualification,
    policy,
    read_ref,
)

from synodx.telemetry.resources import (
    resource_policy_helpers as _resource_policy_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def context(state, resource_id, action, payload):
    p = for_action(state, resource_id, action, payload)
    row = state.get('data', {}).get('resource_reclaims', {}).get('rows', {}).get(resource_id)
    return {'resource_id': resource_id, 'action': action, 'payload': payload,
            'row': row,
            'source_digest': canonical_digest(p['source_refs']),
            'policy_digest': canonical_digest(p)}


def authorize(state, callback, action, subject, *, selected=None):
    p = policy(state) if selected is None else selected
    if not callable(callback):
        raise ValueError('trusted resource controller required')
    binding = p['controller_binding']
    if controller_binding(callback) != binding:
        raise ValueError('resource trusted controller code/file binding drift')
    proof = callback(action, subject)
    if (not isinstance(proof, dict) or proof.get('controller_id') != p['controller_id']
            or proof.get('subject_digest') != canonical_digest(subject)
            or not isinstance(proof.get('actor_id'), str) or not proof['actor_id']):
        raise ValueError('resource controller binding unproven')
    return proof


def validate_renewal(value, source_digest):
    _validated_qualification(value, source_digest)
    return value


def validate_successor(state, value):
    _validate_successor(state, value)
    return value


def _validate_successor(state, value):
    if not isinstance(value, dict):
        raise ValueError('resource successor policy fields invalid')
    extra = {'retirement'} if value.get('schema') in ('resource-reclaim-policy/3', 'resource-reclaim-policy/4') else set()
    if 'runtime_budget' in value:
        if value.get('schema') not in ('resource-reclaim-policy/3', 'resource-reclaim-policy/4'):
            raise ValueError('resource runtime budget requires explicit retirement policy')
        extra.add('runtime_budget')
    if 'archive_review_renewal' in value:
        extra.add('archive_review_renewal')
    if 'managed_exit' in value:
        if value.get('schema') != 'resource-reclaim-policy/4':
            raise ValueError('resource managed exit requires complete content identity')
        extra.add('managed_exit')
    if 'branch_exit' in value:
        if value.get('schema') != 'resource-reclaim-policy/4':
            raise ValueError('resource branch exit requires complete content identity')
        extra.add('branch_exit')
    if 'owned_empty_dirs' in value:
        if value.get('schema') != 'resource-reclaim-policy/4':
            raise ValueError('resource owned empty dir requires complete content identity')
        extra.add('owned_empty_dirs')
    if 'work_resources' in value:
        if value.get('schema') != 'resource-reclaim-policy/4':
            raise ValueError('resource work resources requires complete content identity')
        extra.add('work_resources')
    if (set(value) != FIELDS | SUCCESSOR_FIELDS | extra
            or value['schema'] not in ('resource-reclaim-policy/2', 'resource-reclaim-policy/3', 'resource-reclaim-policy/4')):
        raise ValueError('resource successor policy fields invalid')
    base = policy(state)
    for key in ('common_git_dir', 'archive_root', 'controller_id', 'author_id', 'review_roles'):
        if value[key] != base[key]:
            raise ValueError('resource successor cannot change project/authority identity')
    for key in ('max_observed_worktrees', 'max_observed_heads', 'max_active'):
        if type(value[key]) is not int or value[key] < 1:
            raise ValueError('resource successor limits invalid')
    for key in ('allowed_parents', 'nested_primary_paths'):
        if not isinstance(value[key], list) or any(not isinstance(p, str) or not Path(p).is_absolute()
                                                  for p in value[key]):
            raise ValueError('resource successor exact roots required')
        for path in value[key]:
            canonical_absolute(path)
    original = {key: value[key] for key in FIELDS}
    original['schema'] = 'resource-reclaim-policy/1'
    config = {'resource_reclaim_policy': original}
    policy({'config': config, 'config_digest': canonical_digest(config)})
    if 'retirement' in extra:
        from synodx.telemetry.resources.resource_retirement import validate
        validate(value)
    if 'runtime_budget' in extra:
        from synodx.telemetry.resources.resource_runtime_budget import validate as validate_budget
        validate_budget(state, value['runtime_budget'])
    if 'managed_exit' in extra:
        from synodx.telemetry.resources.resource_exit import validate_options
        validate_options(value)
    if 'branch_exit' in extra:
        from synodx.telemetry.resources.resource_branch_policy import validate_branch_exit
        validate_branch_exit(value)
    if 'owned_empty_dirs' in extra:
        from synodx.telemetry.resources.resource_empty_dir import validate_owned_policy
        validate_owned_policy(value)
    if 'work_resources' in extra:
        _validate_work_resources(value)
    _owned_managed_owner_consistency(value)
    if 'archive_review_renewal' in extra:
        return _validated_qualification(value['archive_review_renewal'], canonical_digest(value['source_refs']))
    return None


def selected_policy(state, digest):
    entries = state.get('data', {}).get('resource_reclaims', {}).get('policy_revisions', {})
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('resource explicit policy digest required')
    entry = entries.get(digest)
    if not isinstance(entry, dict) or not entry.get('ever_accepted'):
        raise ValueError('resource policy pin unknown/unaccepted')
    return validate_successor(state, entry['document']['policy'])


def for_item(state, item=None):
    if isinstance(item, str):
        item = state.get('data', {}).get('resource_reclaims', {}).get('rows', {}).get(item)
    if isinstance(item, dict) and 'policy_digest' in item:
        return selected_policy(state, item['policy_digest'])
    return policy(state)


def for_action(state, resource_id, action, payload):
    value = state.get('data', {}).get('resource_reclaims', {})
    if action.startswith('policy_'):
        active = value.get('active_policy_digest')
        return selected_policy(state, active) if active else policy(state)
    if action in ('observe_batch', 'participant_adopt', 'promote', 'classify_batch'):
        digest = payload.get('policy_digest', value.get('active_policy_digest'))
        if digest != value.get('active_policy_digest'):
            raise ValueError('resource new scope must pin active accepted policy')
        return selected_policy(state, digest)
    if action in ('register', 'create', 'register_empty_dir') and value.get('policy_revisions'):
        digest = payload.get('policy_digest')
        if digest != value.get('active_policy_digest'):
            raise ValueError('resource new item explicit active policy pin required')
        return selected_policy(state, digest)
    if action in ('review', 'prepare_remove', 'apply', 'accept'):
        row = value.get('rows', {}).get(resource_id)
        if isinstance(row, dict):
            bundle = optional_renewal(state, row)
            if bundle is not None:
                return bundle['policy']
    return for_item(state, resource_id)


def _active_entry(state):
    value = state.get('data', {}).get('resource_reclaims', {})
    digest = value.get('active_policy_digest')
    entry = (value.get('policy_revisions') or {}).get(digest) if isinstance(digest, str) else None
    if not isinstance(entry, dict) or entry.get('state') != 'accepted' or not entry.get('ever_accepted'):
        return None
    document = entry.get('document', {}).get('policy')
    if not isinstance(document, dict) or 'archive_review_renewal' not in document:
        return None
    qualification = _validate_successor(state, document)
    return document, digest, qualification


def _row_pin(state, row):
    if isinstance(row, dict) and isinstance(row.get('policy_digest'), str):
        return row['policy_digest']
    return canonical_digest(for_item(state, row))


def active_renewal(state, row):
    found = _active_entry(state)
    if found is None:
        raise ValueError('resource archive review renewal required')
    return _renewal_for_row(state, row, found)


def _renewal_for_row(state, row, found):
    successor, digest, qualification = found
    renewal = successor['archive_review_renewal']
    pin = for_item(state, row)
    if (renewal['covers_policy_digest'] != _row_pin(state, row)
            or renewal['covered_source_digest'] != canonical_digest(pin['source_refs'])
            or renewal['successor_source_digest'] != canonical_digest(successor['source_refs'])):
        raise ValueError('resource archive review renewal source mismatch')
    if _aware(renewal['successor_review_due_at'], 'resource archive review renewal expiry invalid') <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('resource archive review renewal expired')
    return {'policy': successor, 'policy_digest': digest, 'renewal': renewal,
            'renewal_digest': canonical_digest(renewal),
            'qualification_sha': renewal['qualification_ref']['sha256'],
            'manifest_sha': _covered_manifest(row, pin, qualification)}


def _covered_manifest(row, pin, qualification):
    if qualification.get('archive_authority_ref') != pin['authority_ref']:
        raise ValueError('resource archive review qualification authority mismatch')
    matches = [item for item in qualification.get('objects', [])
               if item.get('resource_id') == row.get('resource_id')]
    if len(matches) != 1:
        raise ValueError('resource archive review qualification object missing')
    item = matches[0]
    manifest_ref = (row.get('archive') or {}).get('manifest')
    if item.get('object_digest') != row.get('object_digest') or manifest_ref != item.get('manifest_ref'):
        raise ValueError('resource archive review qualification manifest mismatch')
    manifest = json.loads(read_ref(manifest_ref))
    bundle = manifest.get('bundle')
    if (manifest.get('resource_id') != row.get('resource_id')
            or manifest.get('object_digest') != row.get('object_digest')
            or manifest.get('requirements') != pin['archive_requirements']
            or manifest.get('authority_ref') != pin['authority_ref']
            or not isinstance(bundle, dict) or set(bundle) != {'path', 'sha256'}):
        raise ValueError('resource archive review qualification manifest mismatch')
    return manifest_ref['sha256']


def optional_renewal(state, row):
    if isinstance(row, dict) and row.get('kind') == 'branch':
        return None
    found = _active_entry(state)
    if found is None:
        return None
    renewal = found[0]['archive_review_renewal']
    if renewal['covers_policy_digest'] != _row_pin(state, row):
        return None
    if not any(item['resource_id'] == row.get('resource_id') for item in found[2]['objects']):
        return None
    return _renewal_for_row(state, row, found)


def renewal_window(state, row):
    pin = for_item(state, row)
    due = _aware(pin['archive_requirements']['review_due_at'], 'resource archive review date timezone required')
    if due > datetime.datetime.now(datetime.timezone.utc):
        return False
    try:
        active_renewal(state, row)
    except ValueError as exc:
        if str(exc) == 'resource archive review renewal required':
            raise ValueError('resource archive/delete review due; explicit policy successor required') from exc
        raise
    return True


def controller_binding(callback):
    """函数、bound method与callable实例共享准确文件/code绑定。"""
    target = callback if getattr(callback, '__code__', None) is not None else getattr(callback, '__call__', None)
    code = getattr(target, '__code__', None)
    if code is None:
        raise ValueError('resource Python controller code required')
    path = canonical_absolute(code.co_filename)
    return {'path': path, 'sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest(),
            # format0不依赖marshal引用/字符串intern标志；实际code值不变即稳定。
            'code_sha256': hashlib.sha256(marshal.dumps(code, 0)).hexdigest()}


def released(row, proof):
    if proof.get('scope_complete') is not True:
        return False
    participants = proof.get('participants')
    if not isinstance(participants, list):
        return False
    ids = [item.get('actor_id') for item in participants if isinstance(item, dict)]
    return (len(ids) == len(participants) and all(isinstance(item, str) and item for item in ids)
            and len(set(ids)) == len(ids)
            and set(ids) == set(row['participants'])
            and all(item.get('released') is True and item.get('cooperative') is True
                    for item in participants))


install_facade_bridge(__name__, (_resource_policy_helpers,))
