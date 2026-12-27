"""R 真实来源/授权/捕获实例门：PipelineAcceptanceGate 受信 Controller。

范围：仅 adopt/revoke/accept 的 Root 来源域、准确 authority/SourceUse/mode grant
与捕获实例核验，并返回固定八键 Controller proof；只读同一 Store 及其初配
``config.goal_authority_ref`` 指向的 Goal 原始域，不写 Store/root、不签 Root、
不生成 adoption/accept 票、不代 Core 判交付/意见/验证/quorum。

来源域：同 Store 初配 Goal authority 的 root/receiver/grant_directory；新 R
authority 的 ``origin_authority_ref`` 必须等此锚，issuer（新 R authority）必须
不同于 origin；authority/SourceUse/mode grant 必须为该受信目录下的普通
``.json``；Controller 的 code/file 绑定必须等于当次真实实例，另一同代码捕获
实例不等价。adopt 经 ``goal_authorization.require_action`` 核 G 当前性与 C1
loaded revision；revoke 只安全撤回；accept 沿所选 active adoption 的
SourceUse/grant 委托，不另请 Root 搬票。

维护：本模块是 R 捕获实例 Controller 的单一 owner；DTO 闭集复用
``pipeline_acceptance_contracts``，当前 adoption 链复用
``pipeline_acceptance.select_current_adoption``。来源：pipeline-acceptance
qualified contract 2dd9025d、作者补正 b44dca06、lifecycle supplement 4fc44ccd。
"""

from pathlib import Path
from synodx.policy.quorum import goal_authorization
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.orchestration.pipeline.pipeline_acceptance import select_current_adoption
from synodx.orchestration.pipeline.pipeline_acceptance_contracts import AXIS, OPERATIONS
from synodx.telemetry.resources.resource_policy import controller_binding
from synodx.storage.store.store import Store, canonical_digest

from synodx.orchestration.pipeline.pipeline_acceptance_authority_helpers import (
    SUBJECT_KEYS,
    _authority,
    _digest,
    _file_ref,
    _grant,
    _mapping,
    _origin,
    _request,
    _same_ref,
    _source_use,
    _text,
    REQUEST_SCHEMA,
    PURPOSE,
    SOURCE_USE_SCHEMA,
    SOURCE_USE_DECISION,
    GRANT_SCHEMA,
    GRANT_DECISION,
    ALLOWED_OPERATIONS,
    SOURCE_USE_KEYS,
    GRANT_KEYS,
    CODE_KEYS,
)

from synodx.orchestration.pipeline import (
    pipeline_acceptance_authority_helpers as _pipeline_acceptance_authority_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _cross(observation, authority, subject):
    if observation['operation'] != subject['operation']:
        raise ValueError('pipeline acceptance operation mismatch')
    if not _same_ref(observation['authority_ref'], subject['authority_ref']):
        raise ValueError('pipeline acceptance observation authority mismatch')
    if not _same_ref(observation['source_use_ref'], subject['source_use_ref']):
        raise ValueError('pipeline acceptance observation source use mismatch')
    if not _same_ref(observation['grant_ref'], subject['grant_ref']):
        raise ValueError('pipeline acceptance observation grant mismatch')
    if observation['previous_record_digest'] != subject['authority_record_digest']:
        raise ValueError('pipeline acceptance previous adoption mismatch')
    if observation['policy']['policy_digest'] != subject['policy_digest']:
        raise ValueError('pipeline acceptance policy mismatch')
    if not _same_ref(observation['authority']['origin_authority_ref'],
                     subject['origin_authority_ref']):
        raise ValueError('pipeline acceptance observation origin mismatch')
    if observation['authority'] != authority:
        raise ValueError('pipeline acceptance authority snapshot drift')


def _grant_binds(grant, subject, state):
    if grant['expected_config_digest'] != state['config_digest']:
        raise ValueError('pipeline acceptance grant config drift')
    if grant['expected_revision'] != state['revision']:
        raise ValueError('pipeline acceptance grant revision does not match CAS')
    if not _same_ref(_file_ref(grant['authority_ref']), subject['authority_ref']):
        raise ValueError('pipeline acceptance grant authority ref mismatch')
    if not _same_ref(_file_ref(grant['source_use_ref']), subject['source_use_ref']):
        raise ValueError('pipeline acceptance grant source use ref mismatch')
    if not _same_ref(_file_ref(grant['origin_authority_ref']),
                     subject['origin_authority_ref']):
        raise ValueError('pipeline acceptance grant origin ref mismatch')


def _row(state, digest):
    data = state.get('data') if isinstance(state, dict) else None
    rows = data.get('lifecycle_receipts') if isinstance(data, dict) else None
    for row in rows or []:
        document = row.get('document') if isinstance(row, dict) else None
        if (isinstance(document, dict) and document.get('axis') == AXIS
                and row.get('record_digest') == digest):
            return row
    return None


def _active(state, policy, subject):
    selection = select_current_adoption(state, policy)
    if selection['status'] != 'active' or selection['adoption'] is None:
        raise ValueError('pipeline acceptance has no active adoption')
    if selection['adoption']['record_digest'] != subject['authority_record_digest']:
        raise ValueError('pipeline acceptance predecessor is not active adoption')
    return selection['adoption']


def _adopt(store, state, observation, authority, subject):
    previous = subject['authority_record_digest']
    selection = select_current_adoption(state, observation['policy'])
    if selection['status'] == 'none':
        if previous is not None:
            raise ValueError('pipeline acceptance initial adopt requires null predecessor')
    elif selection['status'] == 'revoked':
        rows = [row for row in (state.get('data') or {}).get('lifecycle_receipts') or []
                if isinstance(row, dict) and isinstance(row.get('document'), dict)
                and row['document'].get('axis') == AXIS]
        latest = max(rows, key=lambda row: row.get('store_revision', -1),
                     default=None)
        if (latest is None
                or latest['document'].get('observation', {}).get('operation') != 'revoke'
                or previous is None or latest.get('record_digest') != previous):
            raise ValueError('pipeline acceptance re-adopt must follow latest revoke')
    else:
        raise ValueError('pipeline acceptance adopt requires none/revoked chain')
    context = observation['goal_context']
    if (context['project_id'] != authority['project_id']
            or context['binding_digest'] != authority['binding_digest']):
        raise ValueError('pipeline acceptance goal context identity mismatch')
    result = goal_authorization.require_action(store, state, context)
    if result.get('decision') != 'scope_eligible':
        raise ValueError('pipeline acceptance goal scope not eligible')
    if result['goal_record_digest'] != subject['goal_record_digest']:
        raise ValueError('pipeline acceptance goal record mismatch')
    return result['goal_record_digest']


def _revoke(state, observation, subject):
    if subject['goal_record_digest'] is not None:
        raise ValueError('pipeline acceptance revoke requires null goal record')
    adoption = _active(state, observation['policy'], subject)
    stored = adoption['document']['observation']
    if not _same_ref(stored['authority_ref'], subject['authority_ref']):
        raise ValueError('pipeline acceptance revoke authority differs from adoption')
    if not _same_ref(stored['source_use_ref'], subject['source_use_ref']):
        raise ValueError('pipeline acceptance revoke source use differs from adoption')
    return None


def _accept(state, subject):
    _digest(subject['goal_record_digest'])
    row = _row(state, subject['authority_record_digest'])
    if row is None:
        raise ValueError('pipeline acceptance adoption row missing')
    policy = row['document']['observation']['policy']
    adoption = _active(state, policy, subject)
    stored = adoption['document']['observation']
    for key in ('authority_ref', 'source_use_ref', 'grant_ref'):
        if not _same_ref(stored[key], subject[key]):
            raise ValueError('pipeline acceptance accept differs from adoption')
    return subject['goal_record_digest']


def _subject(subject, authority_ref, source_use_ref):
    _mapping(subject, SUBJECT_KEYS)
    if subject['axis'] != AXIS or subject['operation'] not in OPERATIONS:
        raise ConfigError('type_invalid')
    root_text = _text(subject['root'])
    if not Path(root_text).is_absolute():
        raise ConfigError('type_invalid')
    _text(subject['project_id'])
    for key in ('binding_digest', 'policy_digest', 'config_digest',
                'request_digest'):
        _digest(subject[key])
    if (isinstance(subject['revision'], bool)
            or type(subject['revision']) is not int):
        raise ConfigError('type_invalid')
    for key in ('origin_authority_ref', 'authority_ref', 'source_use_ref',
                'grant_ref'):
        _file_ref(subject[key])
    if subject['authority_record_digest'] is not None:
        _digest(subject['authority_record_digest'])
    if subject['goal_record_digest'] is not None:
        _digest(subject['goal_record_digest'])
    if not _same_ref(authority_ref, subject['authority_ref']):
        raise ValueError('pipeline acceptance captured authority differs from subject')
    if not _same_ref(source_use_ref, subject['source_use_ref']):
        raise ValueError('pipeline acceptance captured source use differs from subject')
    return root_text


def _domain(state, root, subject):
    config = state.get('config') or {}
    anchor = config.get('goal_authority_ref')
    if anchor is None:
        raise ConfigError('goal_authority_unconfigured')
    if canonical_digest(config) != state.get('config_digest'):
        raise ValueError('pipeline acceptance config digest drift')
    origin = _origin(anchor)
    if canonical_absolute(origin['root']) != root:
        raise ValueError('pipeline acceptance origin root mismatch')
    if not _same_ref(subject['origin_authority_ref'], anchor):
        raise ValueError('pipeline acceptance subject origin mismatch')
    if _same_ref(subject['authority_ref'], anchor):
        raise ValueError('pipeline acceptance issuer equals origin')
    authority = _authority(subject['authority_ref'])
    if canonical_absolute(authority['root']) != root:
        raise ValueError('pipeline acceptance authority root mismatch')
    if (authority['project_id'] != origin['project_id']
            or authority['project_id'] != subject['project_id']
            or authority['binding_digest'] != subject['binding_digest']
            or authority['policy_digest'] != subject['policy_digest']):
        raise ValueError('pipeline acceptance authority identity mismatch')
    if authority['receiver_id'] != origin['receiver_id']:
        raise ValueError('pipeline acceptance authority receiver mismatch')
    if not _same_ref(authority['origin_authority_ref'], anchor):
        raise ValueError('pipeline acceptance authority origin mismatch')
    if subject['revision'] != state['revision']:
        raise ValueError('pipeline acceptance subject revision does not match CAS')
    if subject['config_digest'] != state.get('config_digest'):
        raise ValueError('pipeline acceptance subject config drift')
    return anchor, origin, authority


class PipelineAcceptanceGate:
    """捕获准确 R authority/SourceUse 的受信 Controller；构造不做 IO/写。"""

    def __init__(self, authority_ref, source_use_ref):
        self._authority_ref = _file_ref(authority_ref)
        self._source_use_ref = _file_ref(source_use_ref)

    def __call__(self, action, subject):
        if action != AXIS:
            raise ValueError('pipeline acceptance gate action mismatch')
        try:
            return self._run(action, subject)
        except (OSError, RuntimeError) as error:
            raise ValueError('pipeline acceptance source unavailable') from error

    def _run(self, action, subject):
        root_text = _subject(subject, self._authority_ref, self._source_use_ref)
        store = Store(root_text)
        state = store.read()
        root = canonical_absolute(store.root)
        if canonical_absolute(root_text) != root:
            raise ValueError('pipeline acceptance subject root is not store root')
        anchor, origin, authority = _domain(state, root, subject)
        if controller_binding(self) != authority['controller_binding']:
            raise ValueError('pipeline acceptance controller code/file binding drift')
        _source_use(subject['source_use_ref'], origin['grant_directory'],
                    authority, subject['authority_ref'], anchor,
                    subject['operation'])
        if subject['operation'] in ('adopt', 'revoke'):
            grant = _grant(subject['grant_ref'], origin['grant_directory'],
                           authority, subject['authority_ref'], anchor)
            _grant_binds(grant, subject, state)
            _, observation = _request(grant, subject)
            _cross(observation, authority, subject)
            if subject['operation'] == 'adopt':
                _adopt(store, state, observation, authority, subject)
            else:
                _revoke(state, observation, subject)
        else:
            _grant(subject['grant_ref'], origin['grant_directory'], authority,
                   subject['authority_ref'], anchor)
            _accept(state, subject)

        return {
            'subject_digest': canonical_digest(subject),
            'controller_id': authority['controller_id'],
            'actor_id': authority['receiver_id'],
            'scope_complete': True,
            'issuer_authority_ref': subject['authority_ref'],
            'origin_authority_ref': subject['origin_authority_ref'],
            'source_use_ref': subject['source_use_ref'],
            'grant_ref': subject['grant_ref']}


install_facade_bridge(__name__, (_pipeline_acceptance_authority_helpers,))
