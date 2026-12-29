"""Extracted submodule ``goal_authorization_checks`` from ``goal_authorization.py``."""

import copy
import json
from pathlib import Path
from synodx.runtime import provenance_vocab as resource_policy
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.orchestration.pipeline.lifecycle_axes import (
    digest as _digest,
    mapping as _mapping,
    revision as _revision,
    text as _text,
)
from synodx.runtime.paths import canonical_absolute
from synodx.runtime.io_primitives import canonical_digest


__all__ = [
    'AXIS', 'REQUEST_SCHEMA', 'authorize_receipt', 'ever_enforced',
    'require_begin', 'require_action', 'currentness', 'summary']


AXIS = 'goal_authorization'


REQUEST_SCHEMA = 'goal-authorization-request/1'


AUTHORITY_SCHEMA = 'goal-authority/1'


SOURCE_USE_SCHEMA = 'Root-goal-source-use-grant/1'


SOURCE_USE_DECISION = 'ADMIT_EXACT_GOAL_AUTHORITY'


GRANT_SCHEMA = 'Root-goal-operation-grant/1'


GRANT_DECISION = 'AUTHORIZE_EXACT_GOAL_OPERATION'


OPERATIONS = ('grant', 'supersede', 'revoke')


AUTHORITY_KEYS = frozenset({
    'schema', 'root', 'project_id', 'author_id', 'receiver_id', 'controller_id',
    'controller_binding', 'grant_directory'})


CONTROLLER_KEYS = frozenset({'path', 'sha256', 'code_sha256'})


SOURCE_USE_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'source_head', 'source_refs',
    'code_reception_ref', 'authority_ref', 'allowed_operations'})


GRANT_KEYS = frozenset({
    'schema', 'decision', 'receiver_id', 'authority_ref', 'source_use_ref',
    'expected_config_digest', 'expected_revision', 'request_preimage',
    'scope_review_refs'})


PROOF_KEYS = frozenset({
    'subject_digest', 'controller_id', 'actor_id', 'scope_complete',
    'issuer_authority_ref', 'source_use_ref', 'grant_ref'})


_FILE_KEYS = frozenset({'path', 'sha256'})


def _reject_constant(value):
    raise ValueError('non-finite number rejected')


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key rejected')
        result[key] = value
    return result


def _loads(data):
    return json.loads(data, parse_constant=_reject_constant,
                      object_pairs_hook=_no_duplicates)


def _file_ref(value):
    _mapping(value, _FILE_KEYS)
    _text(value['path'])
    _digest(value['sha256'])
    return {'path': value['path'], 'sha256': value['sha256']}


def _controller_binding(value):
    _mapping(value, CONTROLLER_KEYS)
    _text(value['path'])
    _digest(value['sha256'])
    _digest(value['code_sha256'])
    return {'path': value['path'], 'sha256': value['sha256'],
            'code_sha256': value['code_sha256']}


def _read_json(ref):
    return _loads(resource_policy.read_ref(_file_ref(ref)))


def _load_authority(ref):
    document = _read_json(ref)
    _mapping(document, AUTHORITY_KEYS)
    if document['schema'] != AUTHORITY_SCHEMA:
        raise ConfigError('schema_unknown')
    _text(document['root'])
    for key in ('project_id', 'author_id', 'receiver_id', 'controller_id'):
        _text(document[key])
    controller = _controller_binding(document['controller_binding'])
    # 严格核 controller 文件原字节仍与声明一致（code_sha256 由调用方复算）。
    resource_policy.read_ref({'path': controller['path'],
                              'sha256': controller['sha256']})
    return {
        'root': document['root'], 'project_id': document['project_id'],
        'author_id': document['author_id'], 'receiver_id': document['receiver_id'],
        'controller_id': document['controller_id'],
        'controller_binding': controller,
        'grant_directory': canonical_absolute(_text(document['grant_directory']))}


def _load_source_use(ref, authority, anchor, operation):
    document = _read_json(ref)
    _mapping(document, SOURCE_USE_KEYS)
    if (document['schema'] != SOURCE_USE_SCHEMA
            or document['decision'] != SOURCE_USE_DECISION):
        raise ConfigError('schema_unknown')
    _text(document['receiver_id'])
    _text(document['source_head'])
    if document['receiver_id'] != authority['receiver_id']:
        raise ValueError('goal source use receiver mismatch')
    if _file_ref(document['authority_ref']) != _file_ref(anchor):
        raise ValueError('goal source use authority mismatch')
    allowed = document['allowed_operations']
    if (not isinstance(allowed, list) or len(allowed) != len(OPERATIONS)
            or any(not isinstance(op, str) or op not in OPERATIONS
                   for op in allowed)
            or sorted(allowed) != sorted(OPERATIONS)):
        raise ValueError('goal operation not admitted')
    if operation not in allowed:
        raise ValueError('goal operation not admitted')
    source_refs = document['source_refs']
    if not isinstance(source_refs, list) or not source_refs:
        raise ValueError('goal source refs missing')
    seen, normalized = set(), []
    for item in source_refs:
        file_ref = _file_ref(item)
        resource_policy.read_ref(file_ref)
        identity = canonical_absolute(file_ref['path'])
        if identity in seen:
            raise ValueError('goal source refs duplicated')
        seen.add(identity)
        normalized.append(file_ref)
    reception = _file_ref(document['code_reception_ref'])
    resource_policy.read_ref(reception)
    return {'source_use_ref': _file_ref(ref), 'source_refs': normalized,
            'code_reception_ref': reception}


def _require_grant_location(ref, directory):
    path = Path(canonical_absolute(ref['path']))
    if path.parent != Path(directory) or path.suffix != '.json':
        raise ValueError('goal grant outside trusted directory')
    if path.is_symlink():
        raise ValueError('goal grant reparse rejected')


def _load_grant(ref, authority, anchor):
    document = _read_json(ref)
    _mapping(document, GRANT_KEYS)
    if (document['schema'] != GRANT_SCHEMA
            or document['decision'] != GRANT_DECISION):
        raise ConfigError('schema_unknown')
    _text(document['receiver_id'])
    _digest(document['expected_config_digest'])
    _revision(document['expected_revision'])
    if document['receiver_id'] != authority['receiver_id']:
        raise ValueError('goal grant receiver mismatch')
    if _file_ref(document['authority_ref']) != _file_ref(anchor):
        raise ValueError('goal grant authority mismatch')
    _file_ref(document['source_use_ref'])
    reviews = document['scope_review_refs']
    if not isinstance(reviews, list) or not reviews:
        raise ValueError('goal scope reviews missing')
    for review in reviews:
        resource_policy.read_ref(_file_ref(review))
    _require_grant_location(ref, authority['grant_directory'])
    return document


def _require_frame(document, observation, request):
    if document.get('axis') != AXIS or request.get('axis') != AXIS:
        raise ConfigError('type_invalid')
    if request.get('schema') != REQUEST_SCHEMA:
        raise ConfigError('schema_unknown')
    if document.get('parent_work_ref') is not None:
        raise ConfigError('type_invalid')
    if document.get('work_ref') != 'goal:' + observation['goal_id']:
        raise ConfigError('type_invalid')


def _require_operation_state(state, observation):
    """每 Goal 最新完整 row.record_digest 为前驱；不以 document 摘要当 prev。"""
    from synodx.policy.quorum import goal_scope
    latest = goal_scope.latest_row(state, observation['goal_id'])
    operation = observation['operation']
    previous = observation['previous_record_digest']
    scope = observation['scope']
    if operation == 'grant':
        if not isinstance(scope, dict):
            raise ConfigError('type_invalid')
        if latest is not None:
            raise ValueError('goal already has authorization history')
        if previous is not None:
            raise ValueError('goal initial grant requires null predecessor')
        return
    if operation not in ('supersede', 'revoke'):
        raise ConfigError('type_invalid')
    if operation == 'revoke' and scope is not None:
        raise ConfigError('type_invalid')
    if operation == 'supersede' and not isinstance(scope, dict):
        raise ConfigError('type_invalid')
    if latest is None:
        raise ValueError('goal successor requires prior record')
    if previous != latest['record_digest']:
        raise ValueError('goal predecessor is not latest record digest')


def _require_grant_request(grant, request, state):
    if grant['expected_revision'] != state['revision']:
        raise ValueError('goal grant revision does not match CAS')
    if grant['expected_config_digest'] != state['config_digest']:
        raise ValueError('goal grant config drift')
    preimage = copy.deepcopy(request)
    inner = preimage.get('observation')
    if not isinstance(inner, dict) or 'grant_ref' not in inner:
        raise ConfigError('type_invalid')
    del inner['grant_ref']
    if grant['request_preimage'] != preimage:
        raise ValueError('goal grant preimage differs from request')


def _subject(root, authority, anchor, observation, request, grant, grant_ref):
    scope = observation['scope']
    return {
        'axis': AXIS, 'root': root, 'project_id': authority['project_id'],
        'goal_id': observation['goal_id'], 'operation': observation['operation'],
        'revision': grant['expected_revision'],
        'config_digest': grant['expected_config_digest'],
        'request_digest': canonical_digest(request),
        'authority_ref': _file_ref(anchor), 'grant_ref': grant_ref,
        'previous_record_digest': observation['previous_record_digest'],
        'scope_digest': None if scope is None else scope['scope_digest']}
