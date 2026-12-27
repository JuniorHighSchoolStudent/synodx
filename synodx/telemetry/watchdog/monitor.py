"""M 确定性流程观察：纯值 evaluate_flow 分类。

只做结构/类型/值与跨字段校验及确定性分类，不读文件/环境/时钟/网络/
Git/Store/进程，不调用模型，不修改入参，不采集/取消/派发。reason/event
的 key 复用 store.canonical_digest 纯函数生成，不实例化 Store、不新建
摘要模块；全部输入先严格校验（拒绝 float 与非有限数）后才调用摘要函数。
分类阈值全部来自显式传入的 policy，无暗设默认值。
"""

from synodx.telemetry.watchdog.monitor_helpers import (
    _REPORT_SCHEMA,
    _copy_reason,
    _reason_key,
    _ref,
    _validate_observation,
    _validate_policy,
    _validate_previous,
)

from synodx.telemetry.watchdog import (
    monitor_helpers as _monitor_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _make_reason(work, attempt, digest, kind, subject_id, source_refs):
    return {
        'key': _reason_key(work, attempt, digest, kind, subject_id),
        'kind': kind,
        'subject_id': subject_id,
        'source_refs': [dict(r) for r in source_refs],
    }


def _add_reason(current, work, attempt, digest, kind, subject_id, source_refs):
    reason = _make_reason(work, attempt, digest, kind, subject_id, source_refs)
    current[reason['key']] = reason


def _cross_epoch_report(obs, policy_ref, prev):
    reasons = sorted(
        [_copy_reason(r) for r in prev['active_reasons']],
        key=lambda r: r['key'])
    return {
        'schema': _REPORT_SCHEMA,
        'observation_id': obs['observation_id'],
        'work_ref': obs['work_ref'],
        'attempt_id': obs['attempt_id'],
        'subject_digest': obs['subject_digest'],
        'clock_epoch': prev['clock_epoch'],
        'sampled_ms': prev['sampled_ms'],
        'policy_ref': policy_ref,
        'active_reasons': reasons,
        'events': [],
        'recommendations': [],
        'unknowns': ['clock_changed'],
    }


def _stale_report(obs, prev_by_key):
    work = obs['work_ref']
    attempt = obs['attempt_id']
    digest = obs['subject_digest']
    active = {k: _copy_reason(r) for k, r in prev_by_key.items()}
    key = _reason_key(work, attempt, digest, 'observation_stale', attempt)
    opened = []
    if key not in active:
        _add_reason(active, work, attempt, digest, 'observation_stale',
                    attempt, obs['source_refs'])
        opened.append(key)
    return active, opened, [], {'observation'}


def _eval_runtime(obs, pol, work, attempt, digest, now, runtime_status,
                  current, unknowns):
    if runtime_status == 'running':
        start = obs['runtime']['last_event_ms']
        if start is None:
            start = obs['runtime']['started_ms']
        if start is None:
            unknowns.add('runtime')
            return False
        if now - start >= pol['runtime_idle_ms']:
            _add_reason(current, work, attempt, digest, 'runtime_stalled',
                        attempt, obs['source_refs'])
            return False
        return True
    deadline = obs['runtime']['activity_deadline_ms']
    if deadline is None:
        unknowns.add('runtime')
        return False
    if now >= deadline:
        _add_reason(current, work, attempt, digest, 'runtime_stalled',
                    attempt, obs['source_refs'])
        return False
    return True


def _eval_progress(obs, pol, work, attempt, digest, now, current, unknowns):
    last = obs['progress']['last_progress_ms']
    if last is None:
        unknowns.add('progress')
        return False
    if now - last >= pol['progress_idle_ms']:
        _add_reason(current, work, attempt, digest, 'progress_stalled',
                    attempt, obs['source_refs'])
        return False
    return True


def _eval_static(obs, pol, work, attempt, digest, now, current, unknowns):
    # evidence/blockers/resources 与 process/runtime 无关，独立静态评估。
    evidence_status = obs['evidence']['status']
    if evidence_status == 'stale':
        _add_reason(current, work, attempt, digest, 'evidence_stale', attempt,
                    obs['source_refs'])
    elif evidence_status == 'current':
        if now - obs['evidence']['checked_ms'] > pol['evidence_max_age_ms']:
            _add_reason(current, work, attempt, digest, 'evidence_stale',
                        attempt, obs['source_refs'])
    else:
        unknowns.add('evidence')
    for blocker in obs['blockers']:
        status = blocker['status']
        if status == 'open':
            if blocker['due_ms'] is None:
                unknowns.add(f'blocker:{blocker["blocker_id"]}')
            elif now >= blocker['due_ms']:
                _add_reason(current, work, attempt, digest, 'blocked_overdue',
                            blocker['blocker_id'], obs['source_refs'])
        elif status == 'unknown':
            unknowns.add(f'blocker:{blocker["blocker_id"]}')
    resources_status = obs['resources']['status']
    if resources_status == 'blocked':
        kind = ('budget_reached' if obs['resources']['reason'] == 'budget'
                else 'capacity_wait')
        _add_reason(current, work, attempt, digest, kind, attempt,
                    obs['source_refs'])
    elif resources_status == 'unknown':
        unknowns.add('resources')


def _reconcile(obs, pol, prev_by_key, current, unknowns, runtime_under,
               progress_under):
    active = {}
    opened = []
    resolved = []
    now = obs['now_ms']
    runtime_status = obs['runtime']['status']
    evidence_status = obs['evidence']['status']
    resources_status = obs['resources']['status']
    closed = {b['blocker_id'] for b in obs['blockers']
              if b['status'] == 'closed'}
    resolvable = {
        'observation_stale': True,
        'runtime_stalled': runtime_under,
        'progress_stalled': progress_under,
        'auth_required': runtime_status in ('running', 'tool_running'),
        'evidence_stale': evidence_status == 'current'
        and now - obs['evidence']['checked_ms'] <= pol['evidence_max_age_ms'],
        'budget_reached': resources_status == 'available',
        'capacity_wait': resources_status == 'available',
    }
    for key, reason in prev_by_key.items():
        kind = reason['kind']
        if kind == 'blocked_overdue':
            res = reason['subject_id'] in closed
        else:
            res = resolvable.get(kind, False)
        if res:
            resolved.append(key)
        else:
            active[key] = _copy_reason(reason)
    for key, reason in current.items():
        if key not in prev_by_key:
            active[key] = reason
            opened.append(key)
    return active, opened, resolved, unknowns


def _recommendations(work_ref, opened, active):
    causes = sorted(
        key for key in opened
        if active[key]['kind'] in ('runtime_stalled', 'progress_stalled'))
    if not causes:
        return []
    return [{
        'action': 'request_proposal',
        'cause_keys': causes,
        'affected_work_refs': [work_ref],
    }]


def _fresh_report(obs, pol, prev_by_key):
    work = obs['work_ref']
    attempt = obs['attempt_id']
    digest = obs['subject_digest']
    now = obs['now_ms']
    process_status = obs['process']['status']
    runtime_status = obs['runtime']['status']
    exited_key = _reason_key(work, attempt, digest, 'process_exited', attempt)
    conflict = (exited_key in prev_by_key) and process_status == 'alive'
    effective_alive = process_status == 'alive' and not conflict
    unknowns = set()
    current = {}
    if process_status == 'exited':
        _add_reason(current, work, attempt, digest, 'process_exited',
                    attempt, obs['source_refs'])
    elif process_status == 'unknown' or conflict:
        unknowns.add('process')
    if runtime_status == 'unknown':
        unknowns.add('runtime')
    runtime_under = progress_under = False
    if runtime_status == 'auth_required':
        _add_reason(current, work, attempt, digest, 'auth_required',
                    attempt, obs['source_refs'])
    elif effective_alive and runtime_status in ('running', 'tool_running'):
        runtime_under = _eval_runtime(obs, pol, work, attempt, digest, now,
                                      runtime_status, current, unknowns)
        if runtime_status == 'running':
            progress_under = _eval_progress(obs, pol, work, attempt, digest,
                                            now, current, unknowns)
    _eval_static(obs, pol, work, attempt, digest, now, current, unknowns)
    return _reconcile(obs, pol, prev_by_key, current, unknowns,
                      runtime_under, progress_under)


def evaluate_flow(observation, policy, previous):
    obs = _validate_observation(observation)
    pol = _validate_policy(policy)
    prev = _validate_previous(previous, pol, obs)
    policy_ref = _ref(pol['policy_ref'], 'policy.policy_ref')
    prev_by_key = {} if prev is None else {
        r['key']: r for r in prev['active_reasons']}
    if prev is not None and prev['clock_epoch'] != obs['clock_epoch']:
        return _cross_epoch_report(obs, policy_ref, prev)
    if obs['now_ms'] - obs['sampled_ms'] > pol['observation_max_age_ms']:
        active, opened, resolved, unknowns = _stale_report(obs, prev_by_key)
    else:
        active, opened, resolved, unknowns = _fresh_report(obs, pol, prev_by_key)
    events = sorted(
        [{'key': key, 'transition': 'opened',
          'observation_id': obs['observation_id']} for key in opened]
        + [{'key': key, 'transition': 'resolved',
            'observation_id': obs['observation_id']} for key in resolved],
        key=lambda event: (event['key'], event['transition']))
    return {
        'schema': _REPORT_SCHEMA,
        'observation_id': obs['observation_id'],
        'work_ref': obs['work_ref'],
        'attempt_id': obs['attempt_id'],
        'subject_digest': obs['subject_digest'],
        'clock_epoch': obs['clock_epoch'],
        'sampled_ms': obs['sampled_ms'],
        'policy_ref': policy_ref,
        'active_reasons': sorted(active.values(), key=lambda r: r['key']),
        'events': events,
        'recommendations': _recommendations(obs['work_ref'], opened, active),
        'unknowns': sorted(unknowns),
    }


install_facade_bridge(__name__, (_monitor_helpers,))
