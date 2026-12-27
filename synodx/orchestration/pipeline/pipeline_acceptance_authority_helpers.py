"""Extracted submodule ``pipeline_acceptance_authority_helpers`` from ``pipeline_acceptance_authority.py``."""

import copy
import json
from pathlib import Path
from synodx.policy.quorum import goal_authorization
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.orchestration.pipeline.pipeline_acceptance_contracts import (
    AXIS,
    AUTHORITY_KEYS,
    AUTHORITY_SCHEMA,
    validate_observation,
)
from synodx.telemetry.resources.resource_policy import read_ref
from synodx.storage.store.store import canonical_digest


__all__ = ['PipelineAcceptanceGate']


REQUEST_SCHEMA = 'pipeline-acceptance-request/1'


PURPOSE = 'linear_review_gated_only'


SOURCE_USE_SCHEMA = 'Root-pipeline-source-use/1'


SOURCE_USE_DECISION = 'ADMIT_EXACT_PIPELINE_ACCEPTANCE'


GRANT_SCHEMA = 'Root-pipeline-mode-grant/1'


GRANT_DECISION = 'AUTHORIZE_EXACT_PIPELINE_MODE'


ALLOWED_OPERATIONS = frozenset({'adopt', 'revoke', 'accept', 'advance'})


SUBJECT_KEYS = frozenset({
    'axis', 'root', 'project_id', 'binding_digest', 'policy_digest', 'operation',
    'revision', 'config_digest', 'request_digest', 'origin_authority_ref',
    'authority_ref', 'source_use_ref', 'grant_ref', 'authority_record_digest',
    'goal_record_digest'})


SOURCE_USE_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'origin_authority_ref', 'authority_ref',
    'source_head', 'source_refs', 'code_reception_ref', 'allowed_operations'})


GRANT_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'origin_authority_ref', 'authority_ref',
    'source_use_ref', 'expected_config_digest', 'expected_revision',
    'request_preimage', 'scope_review_refs'})


CODE_KEYS = frozenset({'decision', 'receiver_id', 'source_head'})


_FILE_KEYS = frozenset({'path', 'sha256'})


_BINDING_KEYS = frozenset({'path', 'sha256', 'code_sha256'})


_HEX = frozenset('0123456789abcdef')


def _reject_constant(_value):
    raise ValueError('non-finite number rejected')


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key rejected')
        result[key] = value
    return result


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


def _same_ref(left, right):
    return (canonical_absolute(_text(left['path']))
            == canonical_absolute(_text(right['path']))
            and _digest(left['sha256']) == _digest(right['sha256']))


def _read(ref):
    return json.loads(read_ref(_file_ref(ref)),
                      parse_constant=_reject_constant,
                      object_pairs_hook=_no_duplicates)


def _location(ref, directory):
    path = Path(canonical_absolute(_text(ref['path'])))
    if path.parent != Path(directory) or path.suffix != '.json':
        raise ValueError('pipeline acceptance source outside trusted directory')
    if path.is_symlink():
        raise ValueError('pipeline acceptance source reparse rejected')


def _origin(anchor):
    document = _read(anchor)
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
            'receiver_id': document['receiver_id'],
            'grant_directory': canonical_absolute(_text(document['grant_directory']))}


def _authority(ref):
    document = _read(ref)
    _mapping(document, AUTHORITY_KEYS)
    if (document['schema'] != AUTHORITY_SCHEMA
            or document['purpose'] != PURPOSE):
        raise ConfigError('schema_unknown')
    root = _text(document['root'])
    if not Path(root).is_absolute():
        raise ConfigError('type_invalid')
    for key in ('project_id', 'author_id', 'receiver_id', 'controller_id'):
        _text(document[key])
    _digest(document['binding_digest'])
    _digest(document['policy_digest'])
    _file_ref(document['origin_authority_ref'])
    binding = _binding(document['controller_binding'])
    read_ref({'path': binding['path'], 'sha256': binding['sha256']})
    if document['author_id'] == document['receiver_id']:
        raise ValueError('pipeline acceptance authority not independent')
    return document


def _source_use(ref, directory, authority, authority_ref, anchor, operation):
    document = _read(ref)
    _mapping(document, SOURCE_USE_KEYS)
    if (document['schema'] != SOURCE_USE_SCHEMA
            or document['decision'] != SOURCE_USE_DECISION):
        raise ConfigError('schema_unknown')
    if _text(document['receiver_id']) != authority['receiver_id']:
        raise ValueError('pipeline acceptance source use receiver mismatch')
    if not _same_ref(_file_ref(document['origin_authority_ref']), anchor):
        raise ValueError('pipeline acceptance source use origin mismatch')
    if not _same_ref(_file_ref(document['authority_ref']), authority_ref):
        raise ValueError('pipeline acceptance source use authority mismatch')
    _text(document['source_head'])
    allowed = document['allowed_operations']
    if (not isinstance(allowed, list) or len(allowed) != len(ALLOWED_OPERATIONS)
            or any(not isinstance(op, str) or op not in ALLOWED_OPERATIONS
                   for op in allowed)
            or set(allowed) != ALLOWED_OPERATIONS or operation not in allowed):
        raise ValueError('pipeline acceptance operation not admitted')
    refs = document['source_refs']
    if not isinstance(refs, list) or not refs:
        raise ValueError('pipeline acceptance source refs missing')
    seed = canonical_absolute(__file__)
    seen, covered = set(), False
    for item in refs:
        file_ref = _file_ref(item)
        read_ref(file_ref)
        identity = canonical_absolute(file_ref['path'])
        if identity in seen:
            raise ValueError('pipeline acceptance source refs duplicated')
        seen.add(identity)
        if identity == seed:
            covered = True
    if not covered:
        raise ValueError('pipeline acceptance source refs do not cover code')
    reception = _file_ref(document['code_reception_ref'])
    code = _read(reception)
    _mapping(code, CODE_KEYS)
    if (code['decision'] != 'ACCEPT'
            or code['receiver_id'] != authority['receiver_id']
            or code['source_head'] != document['source_head']):
        raise ValueError('pipeline acceptance code reception mismatch')
    _location(ref, directory)
    return document


def _grant(ref, directory, authority, authority_ref, anchor):
    document = _read(ref)
    _mapping(document, GRANT_KEYS)
    if (document['schema'] != GRANT_SCHEMA
            or document['decision'] != GRANT_DECISION):
        raise ConfigError('schema_unknown')
    if _text(document['receiver_id']) != authority['receiver_id']:
        raise ValueError('pipeline acceptance grant receiver mismatch')
    if not _same_ref(_file_ref(document['origin_authority_ref']), anchor):
        raise ValueError('pipeline acceptance grant origin mismatch')
    if not _same_ref(_file_ref(document['authority_ref']), authority_ref):
        raise ValueError('pipeline acceptance grant authority mismatch')
    _file_ref(document['source_use_ref'])
    _digest(document['expected_config_digest'])
    if (isinstance(document['expected_revision'], bool)
            or type(document['expected_revision']) is not int):
        raise ConfigError('type_invalid')
    reviews = document['scope_review_refs']
    if not isinstance(reviews, list) or not reviews:
        raise ValueError('pipeline acceptance grant scope reviews missing')
    for review in reviews:
        read_ref(_file_ref(review))
    if not isinstance(document['request_preimage'], dict):
        raise ConfigError('type_invalid')
    _location(ref, directory)
    return document


def _request(grant, subject):
    request = copy.deepcopy(grant['request_preimage'])
    if (request.get('schema') != REQUEST_SCHEMA
            or request.get('axis') != AXIS
            or request.get('parent_work_ref') is not None
            or not isinstance(request.get('work_ref'), str)):
        raise ConfigError('type_invalid')
    observation = request.get('observation')
    if not isinstance(observation, dict) or 'grant_ref' in observation:
        raise ConfigError('type_invalid')
    observation['grant_ref'] = copy.deepcopy(subject['grant_ref'])
    if canonical_digest(request) != subject['request_digest']:
        raise ValueError('pipeline acceptance request digest mismatch')
    return request, validate_observation(observation, request['work_ref'])
