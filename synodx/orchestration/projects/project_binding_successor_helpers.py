"""Extracted submodule ``project_binding_successor_helpers`` from ``project_binding_successor.py``."""

import copy
from pathlib import PureWindowsPath
from synodx.policy.quorum import goal_authorization
from synodx.policy.config import onboarding_binding as binding
from synodx.storage.store import store_project_binding
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.orchestration.pipeline.lifecycle_axes import (
    digest as _digest,
    mapping as _mapping,
    revision as _revision,
    text as _text,
)
from synodx.runtime.launch.profile_launch_contracts import _BINDING_KEYS, exact_field_code
from synodx.storage.store.store import canonical_digest


AXIS = 'project_binding_successor'


REQUEST_SCHEMA = 'project-binding-successor-request/1'


RECORD_SCHEMA = 'project-binding-successor-store-record/1'


INITIAL_RECORD_SCHEMA = 'project-binding-store-record/1'


AUTHORITY_SCHEMA = 'project-binding-successor-authority/1'


SOURCE_USE_SCHEMA = 'Root-project-binding-successor-source-use/1'


SOURCE_USE_DECISION = 'ADMIT_EXACT_BINDING_SUCCESSOR'


GRANT_SCHEMA = 'Root-project-binding-successor-grant/1'


GRANT_DECISION = 'AUTHORIZE_EXACT_BINDING_SUCCESSOR'


COLLECTION = store_project_binding.COLLECTION


DOCUMENT_KINDS = ('global_config', 'role_spec', 'assignment')


REQUEST_KEYS = frozenset('schema idempotency_key receipt_id work_ref axis source parent_work_ref evidence_refs observation'.split())


OBSERVATION_KEYS = frozenset('project_id previous_registration_record_digest new_project_binding new_binding_digest document_refs acceptance_refs input_reception_refs origin_authority_ref authority_ref source_use_ref grant_ref'.split())


RECORD_KEYS = frozenset('schema idempotency_key request_digest store_revision previous_registration_record_digest request bundle provenance record_digest'.split())


PROVENANCE_KEYS = frozenset('origin_authority_ref authority_ref source_use_ref grant_ref input_reception_refs document_records acceptance_records'.split())


AUTHORITY_KEYS = frozenset('schema root project_id origin_authority_ref author_id receiver_id controller_id controller_binding purpose'.split())


SOURCE_USE_KEYS = frozenset('schema decision receiver_id origin_authority_ref authority_ref source_head source_refs code_reception_ref allowed_operations document_refs acceptance_refs input_reception_refs'.split())


GRANT_KEYS = frozenset('schema decision receiver_id origin_authority_ref authority_ref source_use_ref expected_config_digest expected_revision request_preimage change_review_refs'.split())


PROOF_KEYS = frozenset('subject_digest controller_id actor_id scope_complete issuer_authority_ref origin_authority_ref source_use_ref grant_ref'.split())


def _file_ref(value):
    """纯值形 FileRef；canonical/reparse/原字节留 apply 的 read_bytes。"""
    _mapping(value, {'path', 'sha256'})
    path = _text(value['path'])
    if not PureWindowsPath(path).is_absolute():
        raise ConfigError('type_invalid')
    _digest(value['sha256'])
    return {'path': path, 'sha256': value['sha256']}


def _file_set(value):
    _mapping(value, frozenset(DOCUMENT_KINDS))
    return {kind: _file_ref(value[kind]) for kind in DOCUMENT_KINDS}


def _file_ref_list(value):
    if not isinstance(value, list) or not value:
        raise ConfigError('type_invalid')
    refs = [_file_ref(item) for item in value]
    keys = [(ref['path'], ref['sha256']) for ref in refs]
    if len(set(keys)) != len(keys):
        raise ConfigError('identity_conflict')
    return refs


def _read_json(ref):
    """复用 G owner 的严格读取（拒重复键/NaN，read_ref 核原字节与 reparse）。"""
    try:
        return goal_authorization._read_json(ref)
    except (ValueError, OSError) as error:
        raise ConfigError('source_ref_invalid') from error


def _validate_observation(value):
    _mapping(value, OBSERVATION_KEYS)
    body = value['new_project_binding']
    code = exact_field_code(body, _BINDING_KEYS)
    if code is not None:
        raise ConfigError(code)
    digest = _digest(value['new_binding_digest'])
    if digest != canonical_digest(body):
        raise ConfigError('digest_invalid')
    return {
        'project_id': _text(value['project_id']),
        'previous_registration_record_digest': _digest(value['previous_registration_record_digest']),
        'new_project_binding': copy.deepcopy(body), 'new_binding_digest': digest,
        'document_refs': _file_set(value['document_refs']),
        'acceptance_refs': _file_ref_list(value['acceptance_refs']),
        'input_reception_refs': _file_set(value['input_reception_refs']),
        'origin_authority_ref': _file_ref(value['origin_authority_ref']),
        'authority_ref': _file_ref(value['authority_ref']),
        'source_use_ref': _file_ref(value['source_use_ref']),
        'grant_ref': _file_ref(value['grant_ref'])}


def validate_request(request):
    """校验并归一化请求；ref 仅值形，活体 canonical/reparse 留 apply 重读。"""
    _mapping(request, REQUEST_KEYS)
    if request['schema'] != REQUEST_SCHEMA:
        raise ConfigError('schema_unknown')
    if request['axis'] != AXIS or request['parent_work_ref'] is not None:
        raise ConfigError('type_invalid')
    for key in ('idempotency_key', 'receipt_id', 'work_ref', 'source'):
        _text(request[key])
    observation = _validate_observation(request['observation'])
    if request['work_ref'] != 'project:' + observation['project_id'] + ':binding':
        raise ConfigError('type_invalid')
    refs = request['evidence_refs']
    evidence = [] if not refs else _file_ref_list(refs)
    return {
        'schema': REQUEST_SCHEMA, 'idempotency_key': request['idempotency_key'],
        'receipt_id': request['receipt_id'], 'work_ref': request['work_ref'],
        'axis': AXIS, 'source': request['source'], 'parent_work_ref': None,
        'evidence_refs': evidence, 'observation': observation}


def _initial_row(record):
    """纯形复核 C1 初配行：只核 head 选链所需完整性，不触碰文件系统。"""
    _mapping(record, binding.RECORD_KEYS)
    body = {key: value for key, value in record.items() if key != 'record_digest'}
    _mapping(record['request'], binding.REQUEST_KEYS)
    if (record['schema'] != INITIAL_RECORD_SCHEMA
            or not isinstance(record['bundle'], dict)
            or record['record_digest'] != canonical_digest(body)
            or record['request_digest'] != canonical_digest(record['request'])
            or record['bundle'].get('binding_digest') != record['request']['binding_digest']
            or record['bundle'].get('project_id') != record['request']['project_id']
            or record['bundle'].get('store_revision') != record['store_revision']):
        raise ConfigError('binding_record_unverifiable')
    _revision(record['store_revision'])
    _mapping(record['provenance'], binding.PROVENANCE_KEYS)
    binding.require_consistent_bundle(record['bundle'])


def _validate_successor_record(record):
    _mapping(record, RECORD_KEYS)
    body = {key: value for key, value in record.items() if key != 'record_digest'}
    _revision(record['store_revision'])
    request = validate_request(record['request'])
    observation = request['observation']
    if (record['schema'] != RECORD_SCHEMA
            or record['record_digest'] != canonical_digest(body)
            or record['request_digest'] != canonical_digest(record['request'])
            or record['idempotency_key'] != request['idempotency_key']
            or record['previous_registration_record_digest']
            != observation['previous_registration_record_digest']):
        raise ConfigError('binding_record_unverifiable')
    bundle, provenance = record['bundle'], record['provenance']
    binding.require_consistent_bundle(bundle)
    if (bundle.get('store_revision') != record['store_revision']
            or bundle.get('binding_digest') != observation['new_binding_digest']
            or bundle.get('project_id') != observation['project_id']
            or bundle.get('project_binding') != observation['new_project_binding']):
        raise ConfigError('binding_record_unverifiable')
    _mapping(provenance, PROVENANCE_KEYS)
    for key in ('origin_authority_ref', 'authority_ref', 'source_use_ref', 'grant_ref'):
        if _file_ref(provenance[key]) != observation[key]:
            raise ConfigError('identity_conflict')
    if _file_set(provenance['input_reception_refs']) != observation['input_reception_refs']:
        raise ConfigError('identity_conflict')
    for key, count in (('document_records', len(DOCUMENT_KINDS)), ('acceptance_records', None)):
        rows = provenance[key]
        if not isinstance(rows, list) or not rows or (count is not None and len(rows) != count):
            raise ConfigError('type_invalid')
        for item in rows:
            _mapping(item, {'record_digest', 'store_revision'})
            _digest(item['record_digest'])
            _revision(item['store_revision'])


def validate_record(record):
    """双 schema 闭合：初配复用原 C1 键集/bundle，后继核自身完整闭集。"""
    if not isinstance(record, dict):
        raise ConfigError('type_invalid')
    schema = record.get('schema')
    if schema == INITIAL_RECORD_SCHEMA:
        return _initial_row(record)
    if schema != RECORD_SCHEMA:
        raise ConfigError('schema_unknown')
    return _validate_successor_record(record)


def _registry_rows(state):
    data = state.get('data') if isinstance(state, dict) else None
    if data is None:
        return []
    if not isinstance(data, dict):
        raise ConfigError('type_invalid')
    rows = data.get(COLLECTION)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ConfigError('type_invalid')
    for row in rows:
        validate_record(row)
    return rows


def _linear_chain(rows):
    if not rows:
        return None
    roots = [row for row in rows if row['schema'] == INITIAL_RECORD_SCHEMA]
    successors = [row for row in rows if row['schema'] == RECORD_SCHEMA]
    if len(roots) != 1 or len(roots) + len(successors) != len(rows):
        return None
    by_digest = {}
    for row in rows:
        if row['record_digest'] in by_digest:
            return None
        by_digest[row['record_digest']] = row
    next_of = {}
    for row in successors:
        previous = row['previous_registration_record_digest']
        if previous not in by_digest or previous in next_of:
            return None
        next_of[previous] = row
    chain, seen = [roots[0]], {roots[0]['record_digest']}
    while chain[-1]['record_digest'] in next_of:
        nxt = next_of[chain[-1]['record_digest']]
        if (nxt['record_digest'] in seen
                or nxt['store_revision'] <= chain[-1]['store_revision']):
            return None
        seen.add(nxt['record_digest'])
        chain.append(nxt)
    if len(chain) != len(rows):
        return None
    first = chain[0]['bundle']
    body = first.get('project_binding') or {}
    roots_pair = (body.get('project_root'), body.get('coordination_root'))
    for row in chain[1:]:
        bundle, other = row['bundle'], row['bundle'].get('project_binding') or {}
        if (bundle.get('store_identity') != first.get('store_identity')
                or bundle.get('project_id') != first.get('project_id')
                or (other.get('project_root'), other.get('coordination_root')) != roots_pair):
            return None
    digests = [row['bundle']['binding_digest'] for row in chain]
    return chain if len(set(digests)) == len(digests) else None


def project_binding_head(state):
    """纯函数：从同一 loaded state 选唯一有效 head，返回四键或 None，无 IO。"""
    try:
        chain = _linear_chain(_registry_rows(state))
    except (ConfigError, ValueError, KeyError, TypeError):
        return None
    if chain is None:
        return None
    head = chain[-1]
    return {
        'project_id': head['bundle']['project_id'],
        'binding_digest': head['bundle']['binding_digest'],
        'registration_record_digest': head['record_digest'],
        'registered_revision': head['store_revision']}


def _load_origin(ref):
    try:
        return goal_authorization._load_authority(ref)
    except (ValueError, OSError) as error:
        raise ConfigError('binding_successor_unapproved') from error


def _require_direct_json(ref, directory):
    try:
        goal_authorization._require_grant_location(ref, directory)
    except (ValueError, KeyError, TypeError):
        raise ConfigError('binding_successor_unapproved')


def _controller_binding(value):
    try:
        return goal_authorization._controller_binding(value)
    except (ValueError, OSError) as error:
        raise ConfigError('binding_successor_unapproved') from error
