"""Extracted submodule ``resource_policy_helpers`` from ``resource_policy.py``."""

import hashlib
import json
import re
import datetime
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.storage.store.store import canonical_digest


FIELDS = frozenset(('schema policy_id revision common_git_dir allowed_parent archive_root '
                    'accepted_head protected_paths protected_refs max_worktrees max_registered '
                    'max_archive_bytes controller_id author_id source_refs review_roles '
                    'authority_ref controller_binding archive_requirements').split())


SUCCESSOR_FIELDS = frozenset(('allowed_parents nested_primary_paths max_observed_worktrees '
                              'max_observed_heads max_active').split())


_RENEWAL_KEYS = frozenset(('schema covers_policy_digest covered_source_digest successor_source_digest '
                           'successor_review_due_at qualification_ref').split())


_QUALIFICATION_KEYS = frozenset(('schema covers_policy_digest archive_authority_ref successor_review_due_at '
                                 'cold_original_refs root_adoption_ref objects').split())


_OBJECT_KEYS = frozenset(('resource_id object_digest manifest_ref').split())


def read_ref(ref):
    if not isinstance(ref, dict) or set(ref) != {'path', 'sha256'}:
        raise ValueError('resource evidence reference invalid')
    if (not isinstance(ref['path'], str) or not Path(ref['path']).is_absolute()
            or not isinstance(ref['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])):
        raise ValueError('resource evidence absolute path/SHA256 required')
    path = canonical_absolute(ref['path'])
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != ref['sha256']:
        raise ValueError('resource evidence digest drift')
    return data


def policy(state):
    config = state.get('config', {})
    if 'resource_reclaim_policy' not in config:
        return None
    value = config['resource_reclaim_policy']
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError('resource policy fields invalid')
    if value['schema'] != 'resource-reclaim-policy/1' or type(value['revision']) is not int:
        raise ValueError('resource policy version invalid')
    for field in ('revision', 'max_worktrees', 'max_registered', 'max_archive_bytes'):
        if type(value[field]) is not int or value[field] < 1:
            raise ValueError('resource policy positive limits required')
    for field in ('common_git_dir', 'allowed_parent', 'archive_root'):
        if not isinstance(value[field], str) or not Path(value[field]).is_absolute():
            raise ValueError('resource policy absolute paths required')
        canonical_absolute(value[field])
    for field in ('policy_id', 'controller_id', 'author_id', 'accepted_head'):
        if not isinstance(value[field], str) or not value[field] or '\n' in value[field]:
            raise ValueError('resource policy identity invalid')
    for field in ('protected_paths', 'protected_refs'):
        if (not isinstance(value[field], list) or any(not isinstance(item, str) or not item
                for item in value[field]) or len(set(value[field])) != len(value[field])):
            raise ValueError('resource policy protection list invalid')
    for item in value['protected_paths']:
        if not Path(item).is_absolute():
            raise ValueError('resource protection absolute path required')
        canonical_absolute(item)
    if not isinstance(value['review_roles'], dict) or set(value['review_roles']) != {'pre', 'post'}:
        raise ValueError('resource review role mapping required')
    for phase in ('pre', 'post'):
        roles = value['review_roles'].get(phase)
        if (not isinstance(roles, list) or len(roles) != 2
                or any(not isinstance(role, str) or not role for role in roles)
                or len(set(roles)) != len(roles)):
            raise ValueError('resource independent review roles required')
    if not isinstance(value['source_refs'], list) or not value['source_refs']:
        raise ValueError('resource source pins required')
    for ref in value['source_refs']:
        read_ref(ref)
    _contract(value)
    saved = json.loads(json.dumps(config, sort_keys=True, separators=(',', ':'), ensure_ascii=False))
    if canonical_digest(saved) != state['config_digest']:
        raise ValueError('resource policy/config digest drift')
    return value


def _contract(p):
    from synodx.orchestration.pipeline.stage_policy import _ref
    if not read_ref(p['authority_ref']):
        raise ValueError('resource original authority empty')
    if not isinstance(p['controller_binding'], dict) or set(p['controller_binding']) != {'path', 'sha256', 'code_sha256'}:
        raise ValueError('resource controller binding fields invalid')
    _ref(p['controller_binding'], handler=True)
    read_ref({key: p['controller_binding'][key] for key in ('path', 'sha256')})
    requirements = p['archive_requirements']
    fixed = {'storage_scope': 'local_only', 'original_retention_days': 0,
             'additional_copies_required': 0, 'hold': 'clear',
             'retain_condition': 'preserve_archive_and_retained_refs'}
    if (not isinstance(requirements, dict) or set(requirements) != set(fixed) | {'review_due_at'}
            or any(type(requirements[key]) is not type(value) or requirements[key] != value
                   for key, value in fixed.items())
            or not isinstance(requirements['review_due_at'], str)):
        raise ValueError('resource archive requirements unsupported/unknown')
    due = datetime.datetime.fromisoformat(requirements['review_due_at'].replace('Z', '+00:00'))
    if due.tzinfo is None:
        raise ValueError('resource archive review date timezone required')


def _aware(value, message):
    if not isinstance(value, str):
        raise ValueError(message)
    parsed = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError(message)
    return parsed


def _sha(value, message):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError(message)


def _validated_qualification(value, source_digest):
    if (not isinstance(value, dict) or set(value) != _RENEWAL_KEYS
            or value['schema'] != 'resource-archive-review-renewal/1'):
        raise ValueError('resource archive review renewal fields invalid')
    for key in ('covers_policy_digest', 'covered_source_digest', 'successor_source_digest'):
        _sha(value[key], 'resource archive review renewal digest invalid')
    if value['successor_source_digest'] != source_digest:
        raise ValueError('resource archive review renewal source mismatch')
    _aware(value['successor_review_due_at'], 'resource archive review renewal expiry invalid')
    return _qualification(json.loads(read_ref(value['qualification_ref'])), value)


def _qualification(document, renewal):
    if (not isinstance(document, dict) or set(document) != _QUALIFICATION_KEYS
            or document['schema'] != 'resource-archive-review-qualification/1'
            or document['covers_policy_digest'] != renewal['covers_policy_digest']
            or document['successor_review_due_at'] != renewal['successor_review_due_at']):
        raise ValueError('resource archive review qualification mismatch')
    read_ref(document['archive_authority_ref'])
    read_ref(document['root_adoption_ref'])
    cold = document['cold_original_refs']
    if not isinstance(cold, list) or not cold:
        raise ValueError('resource archive review qualification cold refs invalid')
    seen = []
    for ref in cold:
        read_ref(ref)
        if ref['sha256'] in seen:
            raise ValueError('resource archive review qualification cold refs invalid')
        seen.append(ref['sha256'])
    _qualification_objects(document['objects'])
    return document


def _qualification_objects(objects):
    if not isinstance(objects, list) or not objects:
        raise ValueError('resource archive review qualification objects invalid')
    seen = []
    for item in objects:
        if (not isinstance(item, dict) or set(item) != _OBJECT_KEYS
                or not isinstance(item['resource_id'], str) or not item['resource_id']
                or item['resource_id'] in seen):
            raise ValueError('resource archive review qualification objects invalid')
        _sha(item['object_digest'], 'resource archive review qualification objects invalid')
        read_ref(item['manifest_ref'])
        seen.append(item['resource_id'])


def _validate_work_resources(value):
    """顶层 work_resources 闭集：仅受管 work_ref、唯一非空 id 表；不复制 owned 内同名。"""
    work = value.get('work_resources')
    managed = (value.get('managed_exit') or {}).get('work_refs')
    if not isinstance(work, dict) or not isinstance(managed, dict):
        raise ValueError('resource work resources require managed exit work scope')
    for key, ids in work.items():
        if (not isinstance(key, str) or not key or len(key) > 128 or key not in managed
                or not isinstance(ids, list)
                or any(not isinstance(item, str) or not item or len(item) > 128 for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError('resource work resources exact managed ids invalid')


def _owned_managed_owner_consistency(value):
    """owned_empty_dirs 与 managed_exit 交集 work_ref 的 owner 必须一致。"""
    owned = value.get('owned_empty_dirs')
    managed = value.get('managed_exit')
    if not isinstance(owned, dict) or not isinstance(managed, dict):
        return
    owned_refs, managed_refs = owned.get('work_refs'), managed.get('work_refs')
    if not isinstance(owned_refs, dict) or not isinstance(managed_refs, dict):
        return
    for work, owner in owned_refs.items():
        if work in managed_refs and managed_refs[work] != owner:
            raise ValueError('resource owned/managed exit work owner inconsistent')
