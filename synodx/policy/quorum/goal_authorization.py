"""Goal 授权：初配锚、Root 来源、授权收据、永久 activation 与动作前门。

范围：仅 ``goal_authorization`` 轴的受权记录核验、当前性判定与 begin 门；不写
Store/SQL、不调用 model、不另建台账。收据仍唯一经原 classify/事务追加，纯
scope 选择与 eligible 判定由 ``goal_scope`` 提供。P/C/R/M 与真实业务接受、
claim/permit 均不在本模块。

来源：G 合同（state-continuity-pipeline-chain-contract-20261204）§2 与
goal-authorization-qualified-contract-20261204 的启用谓词；其余 schema/来源/
proof/consumer 范围逐字沿前驱。
"""

import copy
from synodx.runtime import provenance_vocab as resource_policy
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.runtime.io_primitives import canonical_digest

from synodx.policy.quorum.goal_authorization_checks import (
    AXIS,
    PROOF_KEYS,
    _file_ref,
    _load_authority,
    _load_grant,
    _load_source_use,
    _read_json,
    _require_frame,
    _require_grant_request,
    _require_operation_state,
    _subject,
    REQUEST_SCHEMA,
    AUTHORITY_SCHEMA,
    SOURCE_USE_SCHEMA,
    SOURCE_USE_DECISION,
    GRANT_SCHEMA,
    GRANT_DECISION,
    OPERATIONS,
    AUTHORITY_KEYS,
    CONTROLLER_KEYS,
    SOURCE_USE_KEYS,
    GRANT_KEYS,
)

from synodx.policy.quorum import (
    goal_authorization_checks as _goal_authorization_checks,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _verify_proof(proof, subject, authority, anchor, source_use_ref, grant_ref):
    if not isinstance(proof, dict) or set(proof) != PROOF_KEYS:
        raise ValueError('goal controller proof shape invalid')
    if proof['subject_digest'] != canonical_digest(subject):
        raise ValueError('goal controller subject digest mismatch')
    if proof['controller_id'] != authority['controller_id']:
        raise ValueError('goal controller identity mismatch')
    if proof['actor_id'] != authority['receiver_id']:
        raise ValueError('goal controller actor mismatch')
    if proof['scope_complete'] is not True:
        raise ValueError('goal controller scope incomplete')
    if _file_ref(proof['issuer_authority_ref']) != _file_ref(anchor):
        raise ValueError('goal controller issuer authority mismatch')
    if _file_ref(proof['source_use_ref']) != source_use_ref:
        raise ValueError('goal controller source use mismatch')
    if _file_ref(proof['grant_ref']) != grant_ref:
        raise ValueError('goal controller grant ref mismatch')


def _authorize(state, document, request, controller_check, store):
    observation = document['observation']
    _require_frame(document, observation, request)
    config = state.get('config') or {}
    anchor = config.get('goal_authority_ref')
    if anchor is None:
        raise ConfigError('goal_authority_unconfigured')
    if canonical_digest(config) != state.get('config_digest'):
        raise ValueError('goal config digest drift')
    authority = _load_authority(anchor)
    root = canonical_absolute(store.root)
    if canonical_absolute(authority['root']) != root:
        raise ValueError('goal authority root mismatch')
    if authority['author_id'] == authority['receiver_id']:
        raise ValueError('goal authority not independent')
    if not callable(controller_check):
        raise ValueError('trusted goal controller required')
    try:
        actual = resource_policy.controller_binding(controller_check)
    except (ValueError, TypeError) as error:
        raise ValueError('goal controller binding unavailable') from error
    if actual != authority['controller_binding']:
        raise ValueError('goal controller code/file binding drift')
    grant_ref = _file_ref(observation['grant_ref'])
    grant = _load_grant(grant_ref, authority, anchor)
    source_use_ref = _file_ref(grant['source_use_ref'])
    _load_source_use(source_use_ref, authority, anchor, observation['operation'])
    _require_operation_state(state, observation)
    _require_grant_request(grant, request, state)
    scope = observation['scope']
    if scope is not None and (
            scope['project_id'] != authority['project_id']
            or scope['goal_id'] != observation['goal_id']):
        raise ValueError('goal scope identity mismatch')
    subject = _subject(root, authority, anchor, observation, request, grant,
                       grant_ref)
    proof = controller_check(AXIS, subject)
    _verify_proof(proof, subject, authority, anchor, source_use_ref, grant_ref)
    return copy.deepcopy(proof)


def authorize_receipt(state, document, request, controller_check, *, store):
    """proceed 后的收据授权：核初配锚/SourceUse/Root grant 并由受信 Controller 证明。

    无事实/预算副作用；same-key 回放与冲突已在原分类先行返回，不进入本函数。
    文件缺失/不可读统一关闭为 ``ValueError``，不向宿主泄漏 ``OSError``。
    """
    try:
        return _authorize(state, document, request, controller_check, store)
    except OSError as error:
        raise ConfigError('goal_source_unavailable') from error


def ever_enforced(state):
    """同 Store 已提交过完整受权 grant 行即永久为真；行损坏失败关闭。

    不查文件可读性、目录 latest、当前授权是否仍有效或 active 字段。损坏行
    经原信封复算抛错，绝不吞成 False。
    """
    from synodx.policy.quorum import goal_scope
    for row in goal_scope.goal_rows(state):
        document = row['document']
        if document.get('axis') != AXIS:
            continue
        if document['observation']['operation'] == 'grant':
            return True
    return False


def _verify_scope_current(observation, authority, anchor, state):
    scope = observation['scope']
    if not isinstance(scope, dict) or observation['scope_ref'] is None:
        raise ValueError('goal scope snapshot missing')
    if _read_json(observation['scope_ref']) != scope:
        raise ValueError('goal scope snapshot drift')
    if scope.get('project_id') != authority['project_id']:
        raise ValueError('goal scope project mismatch')
    resource_policy.read_ref(_file_ref(scope['user_intent_ref']))
    resource_policy.read_ref(_file_ref(scope['plan_ref']))
    for work in scope['work_scopes']:
        resource_policy.read_ref(_file_ref(work['acceptance_ref']))
        resource_policy.read_ref(_file_ref(work['role_resource_ref']))
    grant = _load_grant(_file_ref(observation['grant_ref']), authority, anchor)
    if grant['expected_config_digest'] != state['config_digest']:
        raise ValueError('goal grant config drift')
    _load_source_use(_file_ref(grant['source_use_ref']), authority, anchor,
                     observation['operation'])


def currentness(state, root, goal_id):
    """返回 unconfigured/unbound/ok/revoked/stale/unknown，不做写。"""
    config = state.get('config') or {}
    anchor = config.get('goal_authority_ref')
    if anchor is None:
        return 'unconfigured'
    try:
        authority = _load_authority(anchor)
    except OSError:
        return 'unknown'
    except (ValueError, ConfigError, KeyError, TypeError):
        return 'stale'
    try:
        if canonical_absolute(authority['root']) != canonical_absolute(root):
            return 'stale'
    except (ValueError, OSError):
        return 'stale'
    if authority['author_id'] == authority['receiver_id']:
        return 'stale'
    try:
        if canonical_digest(config) != state.get('config_digest'):
            return 'stale'
        from synodx.policy.quorum import goal_scope
        row = goal_scope.latest_row(state, goal_id)
    except (ValueError, ConfigError, KeyError, TypeError):
        return 'stale'
    if row is None:
        return 'unbound'
    observation = row['document']['observation']
    if observation['operation'] == 'revoke':
        return 'revoked'
    try:
        _verify_scope_current(observation, authority, anchor, state)
    except OSError:
        return 'unknown'
    except (ValueError, ConfigError, KeyError, TypeError):
        return 'stale'
    return 'ok'


def _require_binding(store, state, context):
    try:
        readback = store.read_admitted_binding_bundle(
            project_id=context['project_id'],
            binding_digest=context['binding_digest'])
    except (ValueError, ConfigError, OSError, RuntimeError) as error:
        raise ValueError('goal_binding_unproven; C1 readback unavailable') from error
    if (readback.get('observed_revision') != state['revision']
            or readback.get('project_id') != context['project_id']
            or readback.get('binding_digest') != context['binding_digest']):
        raise ValueError('goal_binding_unproven; C1 readback mismatch')


def require_action(store, state, context):
    """IO 当前性 + 真实 C1 读回门；结果仅 scope_eligible，不是 claim/permit。"""
    from synodx.policy.quorum import goal_scope
    result = goal_scope.require_action(state, context)
    status = currentness(state, store.root, context['goal_id'])
    if status != 'ok':
        raise ValueError('goal_source_' + status + '; action withheld')
    _require_binding(store, state, context)
    return result


def require_begin(store, state, step, goal_context=None):
    """后继 Store.begin 薄门：先永久 activation，再 step/action 交叉核与 IO 门。"""
    try:
        enforced = ever_enforced(state)
    except (ValueError, ConfigError) as error:
        raise ValueError('goal_witness_corrupt; begin withheld') from error
    if not enforced:
        if goal_context is not None:
            raise ValueError('goal_unbound; explicit goal context unproven')
        return None
    if goal_context is None:
        raise ValueError('goal_context_required; authorization enforced')
    work_ref = goal_context.get('work_ref') if isinstance(goal_context, dict) else None
    action = goal_context.get('action') if isinstance(goal_context, dict) else None
    if work_ref != 'step:' + step or action != 'dispatch':
        raise ValueError('goal_context_mismatch; begin withheld')
    return require_action(store, state, goal_context)


def summary(state, root):
    """读端派生视图：逐 Goal 最新操作与当前性；不持久化、不新增台账。"""
    from synodx.policy.quorum import goal_scope
    goal_ids = []
    for row in goal_scope.goal_rows(state):
        goal_id = row['document']['observation']['goal_id']
        if goal_id not in goal_ids:
            goal_ids.append(goal_id)
    goals = []
    for goal_id in goal_ids:
        row = goal_scope.latest_row(state, goal_id)
        goals.append({
            'goal_id': goal_id,
            'operation': row['document']['observation']['operation'],
            'record_digest': row['record_digest'],
            'store_revision': row['store_revision'],
            'currentness': currentness(state, root, goal_id)})
    return {'revision': state['revision'], 'goals': goals}


install_facade_bridge(__name__, (_goal_authorization_checks,))
