"""Extracted submodule ``project_pin_authority_helpers`` from ``project_pin_authority.py``."""

import json
from pathlib import Path
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import read_ref


__all__ = ['AXIS', 'REQUEST_SCHEMA', 'authorize_receipt', 'current_authority',
           'latest_row', 'validate_observation']


AXIS = 'project_pin_authority'


REQUEST_SCHEMA = 'project-pin-authority-request/1'


AUTHORITY_SCHEMA = 'project-pin-authority/1'


SOURCE_USE_SCHEMA = 'Root-project-pin-source-use/1'


SOURCE_USE_DECISION = 'ADMIT_EXACT_PROJECT_PIN_METADATA'


GRANT_SCHEMA = 'Root-project-pin-operation-grant/1'


GRANT_DECISION = 'AUTHORIZE_EXACT_PROJECT_PIN_OPERATION'


PURPOSE = 'readonly_pin_only'


OPERATIONS = frozenset({'adopt', 'revoke'})


ALLOWED_OPERATIONS = frozenset({
    'adopt', 'revoke', 'reserve', 'pin', 'release', 'observe'})


_FILE_KEYS = frozenset({'path', 'sha256'})


_BINDING_KEYS = frozenset({'path', 'sha256', 'code_sha256'})


_AUTHORITY_KEYS = frozenset({
    'schema', 'root', 'project_id', 'binding_digest', 'origin_authority_ref',
    'author_id', 'receiver_id', 'controller_id', 'controller_binding',
    'producer_binding', 'work_refs', 'role_instance_ids', 'purpose'})


_OBSERVATION_KEYS = frozenset({
    'operation', 'authority_ref', 'authority', 'source_use_ref',
    'origin_authority_ref', 'previous_record_digest', 'grant_ref',
    'goal_context'})


_CONTEXT_KEYS = frozenset({
    'goal_id', 'project_id', 'binding_digest', 'work_ref', 'action', 'plan_ref',
    'write_paths', 'acceptance_ref', 'role_resource_ref'})


_SOURCE_USE_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'origin_authority_ref', 'authority_ref',
    'source_head', 'source_refs', 'code_reception_ref', 'allowed_operations'})


_GRANT_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'origin_authority_ref', 'authority_ref',
    'source_use_ref', 'expected_config_digest', 'expected_revision',
    'request_preimage', 'scope_review_refs'})


_PROOF_KEYS = frozenset({
    'subject_digest', 'controller_id', 'actor_id', 'scope_complete',
    'issuer_authority_ref', 'origin_authority_ref', 'source_use_ref',
    'grant_ref'})


_HEX = frozenset('0123456789abcdef')


def _text(value):
    if (not isinstance(value, str) or not value or len(value) > 512
            or '\n' in value or '\r' in value):
        raise ConfigError('type_invalid')
    return value


def _digest(value):
    if (not isinstance(value, str) or len(value) != 64
            or any(char not in _HEX for char in value)):
        raise ConfigError('type_invalid')
    return value


def _mapping(value, keys):
    if not isinstance(value, dict):
        raise ConfigError('type_invalid')
    if set(value) != keys:
        raise ConfigError('missing_field' if keys - set(value) else 'unknown_field')
    return value


def _file_ref(value):
    _mapping(value, _FILE_KEYS)
    return {'path': _text(value['path']), 'sha256': _digest(value['sha256'])}


def _binding(value):
    _mapping(value, _BINDING_KEYS)
    return {'path': _text(value['path']), 'sha256': _digest(value['sha256']),
            'code_sha256': _digest(value['code_sha256'])}


def _unique_text(value):
    if not isinstance(value, list) or not value:
        raise ConfigError('type_invalid')
    items = [_text(item) for item in value]
    if len(set(items)) != len(items):
        raise ConfigError('identity_conflict')
    return items


def _authority(value):
    """project-pin-authority/1 闭合快照；来源/实例真实性留 IO 授权。"""
    _mapping(value, _AUTHORITY_KEYS)
    if value['schema'] != AUTHORITY_SCHEMA or value['purpose'] != PURPOSE:
        raise ConfigError('schema_unknown')
    root = _text(value['root'])
    if not Path(root).is_absolute():
        raise ConfigError('type_invalid')
    author_id, receiver_id = _text(value['author_id']), _text(value['receiver_id'])
    if author_id == receiver_id:
        raise ValueError('project pin authority not independent')
    return {
        'schema': AUTHORITY_SCHEMA, 'root': root,
        'project_id': _text(value['project_id']),
        'binding_digest': _digest(value['binding_digest']),
        'origin_authority_ref': _file_ref(value['origin_authority_ref']),
        'author_id': author_id, 'receiver_id': receiver_id,
        'controller_id': _text(value['controller_id']),
        'controller_binding': _binding(value['controller_binding']),
        'producer_binding': _binding(value['producer_binding']),
        'work_refs': _unique_text(value['work_refs']),
        'role_instance_ids': _unique_text(value['role_instance_ids']),
        'purpose': PURPOSE}


def _goal_context(value):
    _mapping(value, _CONTEXT_KEYS)
    write_paths = value['write_paths']
    if not isinstance(write_paths, list):
        raise ConfigError('type_invalid')
    paths = []
    for item in write_paths:
        path = _text(item)
        if not Path(path).is_absolute():
            raise ConfigError('type_invalid')
        paths.append(path)
    if len(set(paths)) != len(paths):
        raise ConfigError('identity_conflict')
    return {
        'goal_id': _text(value['goal_id']),
        'project_id': _text(value['project_id']),
        'binding_digest': _digest(value['binding_digest']),
        'work_ref': _text(value['work_ref']),
        'action': _text(value['action']),
        'plan_ref': _file_ref(value['plan_ref']),
        'write_paths': paths,
        'acceptance_ref': _file_ref(value['acceptance_ref']),
        'role_resource_ref': _file_ref(value['role_resource_ref'])}


def validate_observation(value):
    """校验并归一化 observation 闭集；状态顺序留 authorize_receipt 用已校验 LC 判。"""
    _mapping(value, _OBSERVATION_KEYS)
    operation = value['operation']
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ConfigError('type_invalid')
    previous = value['previous_record_digest']
    if previous is not None:
        _digest(previous)
    context = value['goal_context']
    if operation == 'adopt':
        context = _goal_context(context)
        if context['action'] != 'claim':
            raise ConfigError('type_invalid')
    elif context is not None or previous is None:
        raise ConfigError('type_invalid')
    return {
        'operation': operation,
        'authority_ref': _file_ref(value['authority_ref']),
        'authority': _authority(value['authority']),
        'source_use_ref': _file_ref(value['source_use_ref']),
        'origin_authority_ref': _file_ref(value['origin_authority_ref']),
        'previous_record_digest': previous,
        'grant_ref': _file_ref(value['grant_ref']),
        'goal_context': context}


def _reject_constant(_value):
    raise ValueError('non-finite number rejected')


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key rejected')
        result[key] = value
    return result


def _load_json(ref):
    return json.loads(read_ref(_file_ref(ref)), parse_constant=_reject_constant,
                      object_pairs_hook=_no_duplicates)


def _same_ref(left, right):
    return (_digest(left['sha256']) == _digest(right['sha256'])
            and canonical_absolute(_text(left['path']))
            == canonical_absolute(_text(right['path'])))


def _require_location(ref, directory):
    path = Path(canonical_absolute(_text(ref['path'])))
    if path.parent != Path(directory) or path.suffix != '.json':
        raise ValueError('project pin source outside trusted directory')


def _load_origin(anchor):
    """只取同 Store 初配 goal_authority_ref 作来源域；核 root/receiver/目录。"""
    from synodx.policy.quorum import goal_authorization
    document = _load_json(anchor)
    _mapping(document, goal_authorization.AUTHORITY_KEYS)
    if document['schema'] != goal_authorization.AUTHORITY_SCHEMA:
        raise ConfigError('schema_unknown')
    for key in ('project_id', 'author_id', 'receiver_id', 'controller_id'):
        _text(document[key])
    root = _text(document['root'])
    if not Path(root).is_absolute():
        raise ConfigError('type_invalid')
    binding = _binding(document['controller_binding'])
    read_ref({'path': binding['path'], 'sha256': binding['sha256']})
    if document['author_id'] == document['receiver_id']:
        raise ValueError('origin authority not independent')
    return {'root': root, 'project_id': document['project_id'],
            'grant_directory': canonical_absolute(
                _text(document['grant_directory']))}


def _load_grant(ref, directory, authority, authority_ref, anchor):
    document = _load_json(ref)
    _mapping(document, _GRANT_KEYS)
    if (document['schema'] != GRANT_SCHEMA
            or document['decision'] != GRANT_DECISION):
        raise ConfigError('schema_unknown')
    if _text(document['receiver_id']) != authority['receiver_id']:
        raise ValueError('project pin grant receiver mismatch')
    if not _same_ref(_file_ref(document['origin_authority_ref']), anchor):
        raise ValueError('project pin grant origin mismatch')
    if not _same_ref(_file_ref(document['authority_ref']), authority_ref):
        raise ValueError('project pin grant authority mismatch')
    _file_ref(document['source_use_ref'])
    _digest(document['expected_config_digest'])
    if isinstance(document['expected_revision'], bool) or type(
            document['expected_revision']) is not int:
        raise ConfigError('type_invalid')
    reviews = document['scope_review_refs']
    if not isinstance(reviews, list):
        raise ConfigError('type_invalid')
    for review in reviews:
        read_ref(_file_ref(review))
    _require_location(ref, directory)
    return document
