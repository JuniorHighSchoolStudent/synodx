"""stage claim owner：行校验、初始/唯一后继 claim 与事务内停止释放。

范围：claim/1、epoch 1 新 UUID、held/not_started；独立公共释放与许可仍拒绝。
不写 pin、attempt/session/pid 或业务接受；停止配对事实归 reconciliation。
维护：本模块唯一维护 claim 结构及状态更新，Store 只保留薄转发。
状态：C2 SOURCE 候选；模拟执行不代表接收、真实 OS 验证或生产授权。
来源：既有 C4 claim owner 及准确 stage 计划 950de59a §3–§5。
"""

import copy
from contextlib import contextmanager
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest
from synodx.storage.store.store_transactions import mutate_managed_transaction

from synodx.storage.store.store_claim_helpers import (
    COLLECTION,
    START_REQUEST,
    _authority_reject,
    _claim_rows,
    _classify_claim,
    _new_claim_row,
    _no_write,
    _result,
    _sign_claim,
    _text,
    _validate_request,
    REQUEST_SCHEMA,
    CLAIM_SCHEMA,
    IDEMPOTENCY_KEY,
    REQUEST_KEYS,
    ROW_KEYS,
    pin_claim_slot,
    held_group_conflict,
    held_pin_claim,
    new_pin_claim_row,
    claim_still_holds,
)

from synodx.storage.store import (
    store_claim_helpers as _store_claim_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def commit_initial_claim_transaction(store, request, *, expected_revision):
    if isinstance(expected_revision, bool) or type(expected_revision) is not int:
        raise ConfigError('type_invalid')
    code = _validate_request(request)
    if code is not None:
        request_digest = (canonical_digest(request)
                          if isinstance(request, dict) else None)
        return copy.deepcopy(_no_write(store, 'rejected', code,
                                       request_digest))
    request_digest = canonical_digest(request)

    def apply(state, next_revision):
        rejected = _authority_reject(state, request_digest)
        if rejected is not None:
            return False, rejected
        loaded = _claim_rows(state)
        if loaded is None:
            return False, _result(
                'rejected', 'claim_record_unverifiable', None,
                request_digest, state['revision'])
        data, rows = loaded
        outcome, result = _classify_claim(
            rows, request_digest, expected_revision, state['revision'])
        if outcome != 'proceed':
            return False, result
        row = _new_claim_row(request_digest, request['work_ref'],
                             next_revision)
        rows.append(row)
        data[COLLECTION] = rows
        return True, _result('appended', 'appended', row['record_digest'],
                             request_digest, next_revision)

    return copy.deepcopy(mutate_managed_transaction(store, apply))


def release_claim_occupancy(store, claim_id, *, expected_revision):
    """独立公共释放仍只读拒绝；不代表原对象对账事务未实现。"""
    if isinstance(expected_revision, bool) or type(expected_revision) is not int:
        raise ConfigError('type_invalid')
    if not _text(claim_id):
        return _no_write(store, 'rejected', 'type_invalid')
    if store.read()['revision'] != expected_revision:
        return _no_write(store, 'conflict', 'revision_conflict')
    loaded = _claim_rows(store.read())
    if loaded is None:
        return _no_write(store, 'rejected', 'claim_record_unverifiable')
    if not any(row['claim_id'] == claim_id and row['occupancy'] == 'held'
               for row in loaded[1]):
        return _no_write(store, 'rejected', 'claim_unproven')
    observations = store.read().get('data', {}).get(
        'reconciliation_observations')
    if not isinstance(observations, list):
        return _no_write(store, 'rejected', 'occupancy_release_unproven')
    matched = False
    for item in observations:
        if not isinstance(item, dict):
            return _no_write(store, 'rejected',
                             'occupancy_release_unproven')
        matched = matched or item.get('claim_id') == claim_id
    if not matched:
        return _no_write(store, 'rejected', 'occupancy_release_unproven')
    return _no_write(store, 'rejected', 'release_not_implemented')


def stage_observation_key(claim, kind):
    return f'resource-exit:{kind}:{claim["claim_id"]}:{claim["request_digest"]}'


def _start_permit_apply(store, state, revision, request, expected_revision, controller):
    from synodx.runtime.adapters import adapters
    from synodx.runtime.process_observation import _supported_runtime
    from synodx.interfaces.views.publication import publication_of
    from synodx.telemetry.resources.resource_exit import authorize_dispatch
    from synodx.runtime.execution.runtime import _budget_gate, _build_env, _resolve_log_dir, _verify_cwd, _verify_hashes
    from synodx.orchestration.pipeline.stage_policy import PolicyBlocked, preflight
    digest = canonical_digest(request)
    rejected = _authority_reject(state, digest)
    if rejected is not None:
        return False, rejected
    loaded = _claim_rows(state)
    if loaded is None:
        return False, _result('rejected', 'claim_record_unverifiable', None, digest, state['revision'])
    data, rows = loaded
    existing = next((row for row in rows if row['idempotency_key'] == 'stage-start:' + digest), None)
    if existing is not None:
        return False, _result('idempotent', 'start_permit_consumption_reserved', existing['record_digest'],
                              digest, existing['start_permit']['issued_revision'])
    if expected_revision != state['revision']:
        return False, _result('conflict', 'revision_conflict', None, digest, state['revision'])
    if publication_of(store.root, state['revision']) != 'ok':
        return False, _result('rejected', 'publication_pending', None, digest, state['revision'])
    ticket, profile, prompt = authorize_dispatch(state, request['dispatch_ref'], controller)
    stage_policy = preflight(state)
    if stage_policy is None:
        return False, _result('rejected', 'stage_start_budget_unconfigured', None, digest, state['revision'])
    # 已发布链有 revision + 1 条事件，预留准确许可、spawn 和 stop 三条。
    if state['revision'] + 4 > stage_policy['limits']['event_count']:
        raise PolicyBlocked('event_count', stage_policy)
    if not _supported_runtime():
        return False, _result('rejected', 'start_permit_runtime_unsupported', None, digest, state['revision'])
    _verify_cwd(profile, store.root)
    _verify_hashes(profile)
    _budget_gate(profile)
    _build_env(profile['permissions']['environment'])
    log_dir = store.runtime_dir / 'resource-exit' / ticket['attempt_id']
    if _resolve_log_dir(store.root, log_dir).exists():
        return False, _result('rejected', 'stage_attempt_original_exists', None, digest, state['revision'])
    target = ('resource_id', 'work_ref', 'object_digest', 'policy_digest', 'epoch', 'stage', 'role',
              'source_digest', 'subject_digest')
    exact_stage = canonical_digest({key: ticket[key] for key in target})
    if any(row.get('start_permit', {}).get('stage_digest') == exact_stage
           or row.get('start_permit', {}).get('attempt_id') == ticket['attempt_id'] for row in rows):
        return False, _result('conflict', 'stage_dispatch_already_reserved', None, digest, state['revision'])
    argv = adapters.command(profile, prompt, ticket['session_id'])
    row = _new_claim_row(digest, ticket['work_ref'], revision)
    row.update(start_intent='start_pending', idempotency_key='stage-start:' + digest, start_permit={
        'dispatch_ref': request['dispatch_ref'], 'stage_digest': exact_stage, 'argv_digest': canonical_digest(argv),
        'attempt_id': ticket['attempt_id'], 'issued_revision': revision})
    _sign_claim(row)
    rows.append(row)
    data[COLLECTION] = rows
    return True, _result('appended', 'start_permit_reserved', row['record_digest'], digest, revision)


def issue_start_permit(store, request, *, expected_revision, controller_check=None):
    """仅获准的受管闭环阶段原子占用，普通启动接口保留原拒绝。"""
    if not isinstance(request, dict) or request.get('schema') != START_REQUEST:
        return _no_write(store, 'rejected', 'start_permit_unavailable')
    if (set(request) != {'schema', 'dispatch_ref'} or type(expected_revision) is not int
            or expected_revision < 0 or not callable(controller_check)):
        return _no_write(store, 'rejected', 'stage_start_authority_unproven')
    request = copy.deepcopy(request)
    def apply(state, revision):
        return _start_permit_apply(store, state, revision, request, expected_revision, controller_check)
    return copy.deepcopy(mutate_managed_transaction(store, apply))


class StageCustody:
    """一次已发布许可与同一原进程的对账边界。"""

    def __init__(self, store, claim):
        self.store = store
        self.claim = claim
        self.started = False

    @contextmanager
    def start(self, argv):
        from synodx.interfaces.views.publication import publication_of
        from synodx.telemetry.resources.resource_git import lease
        permit = self.claim['start_permit']
        revision = permit['issued_revision']
        with lease(self.store):
            state = self.store.read()
            checked = _claim_rows(state)
            if (self.started or checked is None or not any(row == self.claim for row in checked[1])
                    or state['revision'] != revision or state['paused'] or state['phase'] != 'closing'
                    or canonical_digest(argv) != permit['argv_digest']
                    or publication_of(self.store.root, revision) != 'ok'):
                raise ValueError('resource stage original launch permit not current and published')
            self.started = True
            yield

    def observe(self, kind, proc):
        from synodx.orchestration.pipeline.reconciliation import record_original
        request = {'schema': f'reconciliation-{kind}-request/1',
                   'idempotency_key': stage_observation_key(self.claim, kind),
                   'expected_revision': self.store.read()['revision']}
        result = record_original(self.store, request, proc, kind)
        if result['decision'] != 'appended':
            raise ValueError(f'resource stage original {kind} not verified: {result["code"]}')


def _release_in_reconciliation(claim, revision):
    """仅原对象停止对账的写事务调用；不提供独立释放授权。"""
    expected = 'start_pending' if 'start_permit' in claim else 'not_started'
    if claim['occupancy'] != 'held' or claim['start_intent'] != expected:
        raise ConfigError('occupancy_release_unproven')
    claim.update(occupancy='released', start_intent='not_started', store_revision=revision)
    _sign_claim(claim)


def release_after_qualified_stop(state, claim_id, epoch):
    """正式 release LC 已核 capture/stop/epoch 后，在同 state 精确释放该 claim。

    只按 claim_id+epoch 定点，不沿“全根唯一 held”猜目标，也不放开独立公共释放。
    """
    if not _text(claim_id) or isinstance(epoch, bool) or type(epoch) is not int:
        raise ConfigError('type_invalid')
    loaded = _claim_rows(state)
    if loaded is None:
        raise ConfigError('claim_record_unverifiable')
    matches = [row for row in loaded[1] if row['claim_id'] == claim_id]
    if len(matches) != 1:
        raise ConfigError('claim_release_unproven')
    claim = matches[0]
    if claim['occupancy'] != 'held' or claim['epoch'] != epoch:
        raise ConfigError('claim_release_unproven')
    revision = state['revision'] + 1
    claim.update(occupancy='released', start_intent='not_started',
                 store_revision=revision)
    _sign_claim(claim)
    from synodx.orchestration.pipeline import reconciliation
    rows = (state.get('data') or {}).get(reconciliation.COLLECTION)
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get('claim_id') == claim_id:
                row['occupancy'] = 'released'
                row['store_revision'] = revision
                reconciliation._seal(row)


def _successor_apply(state, revision, request, expected_revision):
    from synodx.orchestration.pipeline import reconciliation
    digest = canonical_digest(request)
    rejected = _result('rejected', 'claim_unproven', None, digest, state['revision'])
    if _authority_reject(state, digest) is not None:
        return False, _authority_reject(state, digest)
    loaded = reconciliation._registry(state)
    if loaded is None:
        return False, rejected
    claims, _ = loaded
    parent = next((row for row in claims
                   if row['claim_id'] == request['previous_claim_id']), None)
    if parent is None or not reconciliation.qualified_release_pair(state, parent):
        return False, rejected
    key = 'claim:successor:' + digest
    existing = next((row for row in claims if row['idempotency_key'] == key), None)
    if existing is not None:
        if existing['request_digest'] != digest or existing['work_ref'] != parent['work_ref']:
            return False, rejected
        return False, _result('idempotent', 'idempotent', existing['record_digest'],
                               existing['request_digest'], existing['store_revision'])
    if state['revision'] != expected_revision or any(c['occupancy'] == 'held' for c in claims):
        return False, _result('conflict', 'revision_or_occupancy_conflict', None,
                               digest, state['revision'])
    row = _new_claim_row(digest, parent['work_ref'], revision)
    row['idempotency_key'] = key
    row['record_digest'] = canonical_digest(
        {name: value for name, value in row.items() if name != 'record_digest'})
    claims.append(row)
    state['data'][COLLECTION] = claims
    return True, _result('appended', 'appended', row['record_digest'], digest, revision)


def commit_successor_claim_transaction(store, request, *, expected_revision):
    if (not isinstance(request, dict)
            or set(request) != {'schema', 'previous_claim_id'}
            or request['schema'] != 'claim-successor-request/1'
            or not _text(request['previous_claim_id'])
            or type(expected_revision) is not int or expected_revision < 0):
        return _no_write(store, 'rejected', 'type_invalid')
    def apply(state, revision):
        return _successor_apply(state, revision, request, expected_revision)
    return copy.deepcopy(mutate_managed_transaction(store, apply))


install_facade_bridge(__name__, (_store_claim_helpers,))
