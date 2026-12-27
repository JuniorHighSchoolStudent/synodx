"""project_pin_authority：只读 metadata pin 的 PC authority/adoption/revoke 授权。

范围/边界：observation 闭集、同 Store goal_authority_ref 来源锚、新 PC SourceUse、
adoption/revoke 顺序、grant 预像与 Controller subject-proof 核验，以及纯
latest/current 读出；不写 Store、不造信封/分类/CAS、不签 SourceUse、不 apply_fact。
来源：pipeline-pc-rm-qualified-contract §2 与 project-pin-metadata-qualified-contract。
"""

import copy
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import controller_binding, read_ref
from synodx.storage.store.store import canonical_digest

from synodx.orchestration.pipeline.project_pin_authority_helpers import (
    ALLOWED_OPERATIONS,
    AXIS,
    REQUEST_SCHEMA,
    SOURCE_USE_DECISION,
    SOURCE_USE_SCHEMA,
    _PROOF_KEYS,
    _SOURCE_USE_KEYS,
    _authority,
    _file_ref,
    _load_grant,
    _load_json,
    _load_origin,
    _mapping,
    _require_location,
    _same_ref,
    _text,
    validate_observation,
    AUTHORITY_SCHEMA,
    GRANT_SCHEMA,
    GRANT_DECISION,
    PURPOSE,
    OPERATIONS,
)

from synodx.orchestration.pipeline import (
    project_pin_authority_helpers as _project_pin_authority_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _load_source_use(ref, directory, authority, authority_ref, anchor):
    document = _load_json(ref)
    _mapping(document, _SOURCE_USE_KEYS)
    if (document['schema'] != SOURCE_USE_SCHEMA
            or document['decision'] != SOURCE_USE_DECISION):
        raise ConfigError('schema_unknown')
    if _text(document['receiver_id']) != authority['receiver_id']:
        raise ValueError('project pin source use receiver mismatch')
    if not _same_ref(_file_ref(document['origin_authority_ref']), anchor):
        raise ValueError('project pin source use origin mismatch')
    if not _same_ref(_file_ref(document['authority_ref']), authority_ref):
        raise ValueError('project pin source use authority mismatch')
    _text(document['source_head'])
    allowed = document['allowed_operations']
    if (not isinstance(allowed, list) or len(allowed) != len(ALLOWED_OPERATIONS)
            or any(not isinstance(item, str) or item not in ALLOWED_OPERATIONS
                   for item in allowed) or set(allowed) != set(ALLOWED_OPERATIONS)):
        raise ValueError('project pin operation not admitted')
    refs = document['source_refs']
    if not isinstance(refs, list) or not refs:
        raise ValueError('project pin source refs missing')
    seen = set()
    for item in refs:
        file_ref = _file_ref(item)
        read_ref(file_ref)
        identity = canonical_absolute(file_ref['path'])
        if identity in seen:
            raise ValueError('project pin source refs duplicated')
        seen.add(identity)
    read_ref(_file_ref(document['code_reception_ref']))
    _require_location(ref, directory)
    return document


def _producer_binding():
    from synodx.orchestration.pipeline import project_pin
    function = getattr(project_pin, 'record_original_probe', None)
    if not callable(function):
        raise ValueError('project pin producer binding unavailable')
    return controller_binding(function)


def _rows(state):
    from synodx.storage.store import store_lifecycle
    _data, rows, _by_key, _by_id = store_lifecycle._load_rows(state)
    return [row for row in rows if row['document']['axis'] == AXIS]


def latest_row(state):
    """最新完整 project_pin_authority 信封行（含 revoke），无则 None。"""
    best = None
    for row in _rows(state):
        if best is None or row['store_revision'] > best['store_revision']:
            best = row
    return copy.deepcopy(best) if best is not None else None


def current_authority(state):
    """当前 active adoption 的完整原行；最新为 revoke 或无记录时 None。"""
    row = latest_row(state)
    if row is None or row['document']['observation']['operation'] != 'adopt':
        return None
    return row


def _require_operation_state(state, observation):
    latest = latest_row(state)
    operation = observation['operation']
    previous = observation['previous_record_digest']
    if operation == 'adopt':
        if latest is None:
            if previous is not None:
                raise ValueError('initial adoption requires null predecessor')
        elif latest['document']['observation']['operation'] == 'adopt':
            raise ValueError('project pin adoption already active')
        elif previous != latest['record_digest']:
            raise ValueError('predecessor is not latest record digest')
        return latest
    if latest is None or latest['document']['observation']['operation'] != 'adopt':
        raise ValueError('revoke requires active adoption')
    if previous != latest['record_digest']:
        raise ValueError('predecessor is not latest record digest')
    stored = latest['document']['observation']
    for key in ('authority_ref', 'source_use_ref', 'origin_authority_ref'):
        if not _same_ref(observation[key], stored[key]):
            raise ValueError('revoke differs from stored adoption')
    return latest


def _require_grant_request(grant, request, state):
    if grant['expected_revision'] != state['revision']:
        raise ValueError('project pin grant revision does not match CAS')
    if grant['expected_config_digest'] != state['config_digest']:
        raise ValueError('project pin grant config drift')
    preimage = copy.deepcopy(request)
    inner = preimage.get('observation')
    if not isinstance(inner, dict) or 'grant_ref' not in inner:
        raise ConfigError('type_invalid')
    del inner['grant_ref']
    if grant['request_preimage'] != preimage:
        raise ValueError('project pin grant preimage differs from request')


def _require_work_refs(state, context, authority):
    from synodx.policy.quorum import goal_scope
    row = goal_scope.latest_row(state, context['goal_id'])
    if row is None:
        raise ValueError('goal_unbound')
    scope = row['document']['observation']['scope']
    names = {work['work_ref'] for work in scope['work_scopes']}
    if not set(authority['work_refs']).issubset(names):
        raise ValueError('authority work refs outside current scope')
    if context['work_ref'] not in authority['work_refs']:
        raise ValueError('goal work ref outside authority')


def _verify_proof(proof, subject, authority, authority_ref, anchor,
                  source_use_ref, grant_ref):
    if not isinstance(proof, dict) or set(proof) != _PROOF_KEYS:
        raise ValueError('project pin controller proof shape invalid')
    if proof['subject_digest'] != canonical_digest(subject):
        raise ValueError('project pin controller subject digest mismatch')
    if proof['controller_id'] != authority['controller_id']:
        raise ValueError('project pin controller identity mismatch')
    if proof['actor_id'] != authority['receiver_id']:
        raise ValueError('project pin controller actor mismatch')
    if proof['scope_complete'] is not True:
        raise ValueError('project pin controller scope incomplete')
    if not _same_ref(proof['issuer_authority_ref'], authority_ref):
        raise ValueError('project pin issuer authority mismatch')
    if not _same_ref(proof['origin_authority_ref'], anchor):
        raise ValueError('project pin origin authority mismatch')
    if not _same_ref(proof['source_use_ref'], source_use_ref):
        raise ValueError('project pin source use proof mismatch')
    if not _same_ref(proof['grant_ref'], grant_ref):
        raise ValueError('project pin grant proof mismatch')


def _require_sources(state, document, request, observation, store):
    """核帧/配置锚/来源域/authority/adoption 快照/grant/SourceUse，返回来源事实。"""
    if (document.get('axis') != AXIS or request.get('axis') != AXIS
            or request.get('schema') != REQUEST_SCHEMA
            or document.get('parent_work_ref') is not None):
        raise ConfigError('type_invalid')
    config = state.get('config') or {}
    anchor = config.get('goal_authority_ref')
    if anchor is None:
        raise ConfigError('goal_authority_unconfigured')
    if canonical_digest(config) != state.get('config_digest'):
        raise ValueError('project pin config digest drift')
    origin = _load_origin(anchor)
    root = canonical_absolute(store.root)
    if canonical_absolute(origin['root']) != root:
        raise ValueError('project pin origin root mismatch')
    directory = origin['grant_directory']
    authority = observation['authority']
    authority_ref = observation['authority_ref']
    if not _same_ref(observation['origin_authority_ref'], anchor):
        raise ValueError('project pin observation origin mismatch')
    if canonical_absolute(authority['root']) != root:
        raise ValueError('project pin authority root mismatch')
    if authority['project_id'] != origin['project_id']:
        raise ValueError('project pin authority project mismatch')
    if document.get('work_ref') != 'project:' + authority['project_id'] + ':pin-authority':
        raise ConfigError('type_invalid')
    if document.get('source') != authority['receiver_id']:
        raise ValueError('project pin source receiver mismatch')
    operation = observation['operation']
    latest = _require_operation_state(state, observation)
    if operation == 'adopt':
        _require_location(authority_ref, directory)
        if _authority(_load_json(authority_ref)) != authority:
            raise ValueError('project pin authority snapshot drift')
    elif latest['document']['observation']['authority'] != authority:
        raise ValueError('revoke authority snapshot differs from adoption')
    grant_ref = observation['grant_ref']
    grant = _load_grant(grant_ref, directory, authority, authority_ref, anchor)
    if not _same_ref(_file_ref(grant['source_use_ref']),
                     observation['source_use_ref']):
        raise ValueError('project pin source use ref mismatch')
    _load_source_use(_file_ref(grant['source_use_ref']), directory, authority,
                     authority_ref, anchor)
    _require_grant_request(grant, request, state)
    return root, anchor, authority, authority_ref, grant_ref, operation


def _authorize(state, document, request, controller_check, store):
    observation = validate_observation(document['observation'])
    root, anchor, authority, authority_ref, grant_ref, operation = (
        _require_sources(state, document, request, observation, store))
    if not callable(controller_check):
        raise ValueError('trusted project pin controller required')
    try:
        actual = controller_binding(controller_check)
    except (ValueError, TypeError) as error:
        raise ValueError('project pin controller binding unavailable') from error
    if actual != authority['controller_binding']:
        raise ValueError('project pin controller code/file binding drift')
    if _producer_binding() != authority['producer_binding']:
        raise ValueError('project pin producer binding drift')
    goal_record_digest = None
    if operation == 'adopt':
        from synodx.policy.quorum import goal_authorization
        context = observation['goal_context']
        if (context['project_id'] != authority['project_id']
                or context['binding_digest'] != authority['binding_digest']):
            raise ValueError('project pin goal context identity mismatch')
        result = goal_authorization.require_action(store, state, context)
        if result.get('decision') != 'scope_eligible':
            raise ValueError('project pin goal scope not eligible')
        goal_record_digest = result['goal_record_digest']
        _require_work_refs(state, context, authority)
    subject = {
        'axis': AXIS, 'root': root, 'project_id': authority['project_id'],
        'binding_digest': authority['binding_digest'],
        'operation': operation, 'revision': state['revision'],
        'config_digest': state['config_digest'],
        'request_digest': canonical_digest(request),
        'origin_authority_ref': observation['origin_authority_ref'],
        'authority_ref': authority_ref,
        'source_use_ref': observation['source_use_ref'],
        'grant_ref': grant_ref,
        'authority_record_digest': observation['previous_record_digest'],
        'goal_record_digest': goal_record_digest}
    proof = controller_check(AXIS, subject)
    _verify_proof(proof, subject, authority, authority_ref, anchor,
                  observation['source_use_ref'], grant_ref)
    return copy.deepcopy(proof)


def authorize_receipt(state, document, request, controller_check, *, store):
    """LC proceed 后的授权/来源/subject-proof 核验；无 Store 写入副作用。

    same-key 回放与内容冲突已在原 classifier 先行返回，不进入本函数；文件缺失
    或不可读统一关闭为 ``ValueError``（ConfigError 子类），不泄漏 OSError。
    """
    try:
        return _authorize(state, document, request, controller_check, store)
    except OSError as error:
        raise ConfigError('project_pin_source_unavailable') from error


install_facade_bridge(__name__, (_project_pin_authority_helpers,))
