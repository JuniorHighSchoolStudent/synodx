"""同 Store 项目绑定后继：闭合请求/记录、纯链头选择与 proceed 追加新注册行。

`project_binding_head` 纯选唯一 head；`apply_successor` 是原 LC proceed 的 axis 钩子，
在同一受管事务内把新注册行追加到原 `project_bindings`，LC 信封/分类/CAS/发布仍归
store_lifecycle。不另开事务、不改 initial config、不重建 root、不建 scheduler/ledger/
current 指针/旁路集合、不自动 retry、不消费旧 C1/G1 SourceUse、不调用 apply_fact。
"""

import copy
from synodx.policy.config import onboarding_binding as binding
from synodx.storage.store import store_project_binding
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.orchestration.pipeline.lifecycle_axes import (
    digest as _digest,
    mapping as _mapping,
    revision as _revision,
    text as _text,
)
from synodx.runtime.paths import canonical_absolute
from synodx.storage.store.store import canonical_digest

from synodx.orchestration.projects.project_binding_successor_helpers import (
    AUTHORITY_KEYS,
    AUTHORITY_SCHEMA,
    AXIS,
    COLLECTION,
    GRANT_DECISION,
    GRANT_KEYS,
    GRANT_SCHEMA,
    PROOF_KEYS,
    RECORD_SCHEMA,
    SOURCE_USE_DECISION,
    SOURCE_USE_KEYS,
    SOURCE_USE_SCHEMA,
    _controller_binding,
    _file_ref,
    _file_ref_list,
    _file_set,
    _linear_chain,
    _load_origin,
    _read_json,
    _registry_rows,
    _require_direct_json,
    validate_request,
    REQUEST_SCHEMA,
    INITIAL_RECORD_SCHEMA,
    DOCUMENT_KINDS,
    REQUEST_KEYS,
    OBSERVATION_KEYS,
    RECORD_KEYS,
    PROVENANCE_KEYS,
    validate_record,
    project_binding_head,
)

from synodx.orchestration.projects import (
    project_binding_successor_helpers as _project_binding_successor_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _load_authority(ref, observation, origin, store):
    _require_direct_json(ref, origin['grant_directory'])
    document = _read_json(ref)
    _mapping(document, AUTHORITY_KEYS)
    root = canonical_absolute(store.root)
    if (document['schema'] != AUTHORITY_SCHEMA
            or document['purpose'] != 'same_store_binding_successor'
            or canonical_absolute(_text(document['root'])) != root
            or canonical_absolute(origin['root']) != root
            or origin['author_id'] == origin['receiver_id']):
        raise ConfigError('binding_successor_unapproved')
    for key in ('project_id', 'author_id', 'receiver_id', 'controller_id'):
        _text(document[key])
    if (_file_ref(document['origin_authority_ref']) != observation['origin_authority_ref']
            or document['project_id'] != observation['project_id']
            or document['project_id'] != origin['project_id']
            or document['author_id'] == document['receiver_id']
            or ref == observation['origin_authority_ref']):
        raise ConfigError('binding_successor_unapproved')
    return {
        'root': root, 'project_id': document['project_id'],
        'author_id': document['author_id'], 'receiver_id': document['receiver_id'],
        'controller_id': document['controller_id'],
        'controller_binding': _controller_binding(document['controller_binding'])}


def _load_source_use(observation, authority, directory):
    _require_direct_json(observation['source_use_ref'], directory)
    document = _read_json(observation['source_use_ref'])
    _mapping(document, SOURCE_USE_KEYS)
    if (document['schema'] != SOURCE_USE_SCHEMA
            or document['decision'] != SOURCE_USE_DECISION
            or document['receiver_id'] != authority['receiver_id']
            or _text(document['source_head']) is None
            or _file_ref(document['origin_authority_ref']) != observation['origin_authority_ref']
            or _file_ref(document['authority_ref']) != observation['authority_ref']
            or document['allowed_operations'] != ['supersede_binding']
            or _file_set(document['document_refs']) != observation['document_refs']
            or _file_set(document['input_reception_refs']) != observation['input_reception_refs']
            or _file_ref_list(document['acceptance_refs']) != observation['acceptance_refs']):
        raise ConfigError('binding_successor_unapproved')
    forbidden = {canonical_absolute(observation['source_use_ref']['path']),
                 canonical_absolute(observation['grant_ref']['path'])}
    refs, admitted = document['source_refs'], {}
    if not isinstance(refs, list) or not refs:
        raise ConfigError('binding_successor_unapproved')
    for item in refs:
        ref = _file_ref(item)
        identity = canonical_absolute(ref['path'])
        if identity in forbidden or identity in admitted:
            raise ConfigError('binding_successor_unapproved')
        admitted[identity] = ref['sha256']
        binding.read_bytes(ref)
    binding.read_bytes(_file_ref(document['code_reception_ref']))
    return admitted


def _load_grant(observation, request, origin, authority, state):
    _require_direct_json(observation['grant_ref'], origin['grant_directory'])
    document = _read_json(observation['grant_ref'])
    _mapping(document, GRANT_KEYS)
    if (document['schema'] != GRANT_SCHEMA or document['decision'] != GRANT_DECISION
            or document['receiver_id'] != authority['receiver_id']
            or _file_ref(document['origin_authority_ref']) != observation['origin_authority_ref']
            or _file_ref(document['authority_ref']) != observation['authority_ref']
            or _file_ref(document['source_use_ref']) != observation['source_use_ref']
            or document['expected_config_digest'] != state['config_digest']
            or document['expected_revision'] != state['revision']):
        raise ConfigError('binding_successor_unapproved')
    _digest(document['expected_config_digest'])
    _revision(document['expected_revision'])
    preimage = copy.deepcopy(request)
    del preimage['observation']['grant_ref']
    reviews = document['change_review_refs']
    if (document['request_preimage'] != preimage
            or not isinstance(reviews, list) or not reviews):
        raise ConfigError('binding_successor_unapproved')
    for review in reviews:
        binding.read_bytes(_file_ref(review))


def _resolve_carriers(state, observation, next_revision):
    owner, data = observation['new_project_binding'], state.get('data') or {}
    registry = data.get('immutable_documents')
    if not isinstance(registry, dict):
        raise ConfigError('binding_successor_unapproved')
    documents, records = {}, []
    for kind, array, field in store_project_binding._PREPARED:
        rows = registry.get(array)
        found = [row for row in rows if isinstance(row, dict)
                 and row.get('document_digest') == owner.get(field)] \
            if isinstance(rows, list) else []
        if len(found) != 1:
            raise ConfigError('binding_successor_unapproved')
        documents[kind] = copy.deepcopy(found[0]['document'])
        if _read_json(observation['document_refs'][kind]) != documents[kind]:
            raise ConfigError('binding_successor_unapproved')
        records.append({'record_digest': found[0]['record_digest'],
                        'store_revision': found[0]['store_revision']})
    try:
        evidence, acceptance_records = store_project_binding._acceptance_records(
            data, documents['assignment'])
    except ConfigError as error:
        raise ConfigError('binding_successor_unapproved') from error
    by_id = {doc.get('evidence_id'): doc for doc in evidence}
    for ref in observation['acceptance_refs']:
        document = _read_json(ref)
        if by_id.get(document.get('evidence_id')) != document:
            raise ConfigError('binding_successor_unapproved')
    if len(by_id) != len(observation['acceptance_refs']):
        raise ConfigError('binding_successor_unapproved')
    if (any(record['store_revision'] >= next_revision for record in records)
            or any(record['store_revision'] >= records[2]['store_revision']
                   for record in acceptance_records)):
        raise ConfigError('binding_successor_unapproved')
    provenance = {
        'origin_authority_ref': observation['origin_authority_ref'],
        'authority_ref': observation['authority_ref'],
        'source_use_ref': observation['source_use_ref'],
        'grant_ref': observation['grant_ref'],
        'input_reception_refs': observation['input_reception_refs'],
        'document_records': records, 'acceptance_records': acceptance_records}
    return documents, evidence, provenance


def _transition_busy(state):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    try:
        return writer_verdict(state) != 'unbound'
    except (ValueError, OSError, KeyError, TypeError):
        return True


def _require_continuity(old, new):
    if (old.get('project_id') != new.get('project_id')
            or old.get('project_root') != new.get('project_root')
            or old.get('coordination_root') != new.get('coordination_root')):
        raise ConfigError('binding_successor_conflict')
    old_roots = old.get('registered_read_roots') or []
    new_roots = new.get('registered_read_roots')
    if not isinstance(new_roots, list) or new_roots[:len(old_roots)] != old_roots:
        raise ConfigError('binding_successor_conflict')
    for item in new_roots[len(old_roots):]:
        try:
            canonical_absolute(item['path'])
        except (ValueError, KeyError, TypeError):
            raise ConfigError('binding_successor_conflict')


def _subject(state, authority, observation, request):
    return {
        'axis': AXIS, 'root': authority['root'],
        'store_identity': state['config']['store_identity'],
        'project_id': observation['project_id'],
        'previous_registration_record_digest': observation['previous_registration_record_digest'],
        'new_binding_digest': observation['new_binding_digest'],
        'revision': state['revision'], 'config_digest': state['config_digest'],
        'request_digest': canonical_digest(request),
        'origin_authority_ref': observation['origin_authority_ref'],
        'authority_ref': observation['authority_ref'],
        'source_use_ref': observation['source_use_ref'],
        'grant_ref': observation['grant_ref']}


def _invoke(controller_check, authority, observation, subject, admitted):
    from synodx.runtime import provenance_vocab as resource_policy
    if not callable(controller_check):
        raise ConfigError('binding_successor_unapproved')
    try:
        actual = resource_policy.controller_binding(controller_check)
    except (ValueError, TypeError):
        raise ConfigError('binding_successor_unapproved')
    # 回调前：actual 的 canonical path/SHA 须仍是本次 SourceUse 冻结源集。
    if (actual != authority['controller_binding']
            or admitted.get(canonical_absolute(actual['path'])) != actual['sha256']):
        raise ConfigError('binding_successor_unapproved')
    proof = controller_check(AXIS, copy.deepcopy(subject))
    if (not isinstance(proof, dict) or set(proof) != PROOF_KEYS
            or proof['scope_complete'] is not True
            or proof['subject_digest'] != canonical_digest(subject)
            or proof['controller_id'] != authority['controller_id']
            or proof['actor_id'] != authority['receiver_id']
            or _file_ref(proof['issuer_authority_ref']) != observation['authority_ref']
            or _file_ref(proof['origin_authority_ref']) != observation['origin_authority_ref']
            or _file_ref(proof['source_use_ref']) != observation['source_use_ref']
            or _file_ref(proof['grant_ref']) != observation['grant_ref']):
        raise ConfigError('binding_successor_unapproved')
    return proof


def _build_record(request, observation, bundle, provenance, next_revision):
    record = {
        'schema': RECORD_SCHEMA, 'idempotency_key': request['idempotency_key'],
        'request_digest': canonical_digest(request), 'store_revision': next_revision,
        'previous_registration_record_digest': observation['previous_registration_record_digest'],
        'request': copy.deepcopy(request), 'bundle': bundle, 'provenance': provenance}
    record['record_digest'] = canonical_digest(record)
    return record


def apply_successor(state, next_revision, request, controller_check, *, store):
    """原 LC proceed 的 axis 钩子：返回冲突码或 None；成功时追加新注册行。

    LC same-key/digest/receipt/CAS 分类由原 store_lifecycle 先行，本函数只承接
    proceed；LC 信封仍由原 LC 在同一 CAS 追加，本模块不提交第二个事务。
    """
    raw = copy.deepcopy(request)
    observation = validate_request(copy.deepcopy(request))['observation']
    _revision(next_revision)
    config = state.get('config')
    if (not isinstance(config, dict)
            or canonical_digest(config) != state.get('config_digest')):
        raise ConfigError('binding_successor_unapproved')
    anchor = config.get('goal_authority_ref')
    if anchor is None or observation['origin_authority_ref'] != _file_ref(anchor):
        raise ConfigError('binding_successor_unapproved')
    origin = _load_origin(anchor)
    authority = _load_authority(observation['authority_ref'], observation, origin, store)
    if raw['source'] != authority['receiver_id']:
        raise ConfigError('binding_successor_unapproved')
    chain = _linear_chain(_registry_rows(state))
    if chain is None:
        raise ConfigError('binding_successor_unapproved')
    head = chain[-1]
    if head['bundle']['store_identity'] != config.get('store_identity'):
        raise ConfigError('binding_successor_unapproved')
    if observation['previous_registration_record_digest'] != head['record_digest']:
        return 'binding_predecessor_stale'
    if observation['new_binding_digest'] in {
            row['bundle']['binding_digest'] for row in chain}:
        return 'binding_successor_conflict'
    if _transition_busy(state):
        return 'binding_transition_busy'
    _require_continuity(head['bundle']['project_binding'], observation['new_project_binding'])
    admitted = _load_source_use(observation, authority, origin['grant_directory'])
    _load_grant(observation, raw, origin, authority, state)
    documents, acceptance, provenance = _resolve_carriers(state, observation, next_revision)
    bundle = binding.build_bundle(
        observation['new_project_binding'], documents, acceptance,
        store_identity=head['bundle']['store_identity'], store_revision=next_revision)
    binding.require_consistent_bundle(bundle)
    binding.require_configuration_set(documents, acceptance)
    binding._require_capability_baseline_supported(documents)
    _invoke(controller_check, authority, observation,
            _subject(state, authority, observation, raw), admitted)
    record = _build_record(raw, observation, bundle, provenance, next_revision)
    state.setdefault('data', {}).setdefault(COLLECTION, []).append(record)
    return None


install_facade_bridge(__name__, (_project_binding_successor_helpers,))
