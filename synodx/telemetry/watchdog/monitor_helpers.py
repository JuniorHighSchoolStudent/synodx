"""Extracted submodule ``monitor_helpers`` from ``monitor.py``."""

from synodx.storage.store.store import canonical_digest


_OBSERVATION_SCHEMA = 'flow-observation/1'


_POLICY_SCHEMA = 'flow-monitor-policy/1'


_REPORT_SCHEMA = 'flow-monitor-report/1'


_PROCESS_STATUSES = ('alive', 'exited', 'unknown')


_RUNTIME_STATUSES = ('running', 'tool_running', 'auth_required',
                     'blocked', 'unknown')


_EVIDENCE_STATUSES = ('current', 'stale', 'unknown')


_BLOCKER_STATUSES = ('open', 'closed', 'unknown')


_RESOURCE_STATUSES = ('available', 'blocked', 'unknown')


_RESOURCE_REASONS = ('capacity', 'budget')


_REASON_KINDS = frozenset({
    'observation_stale', 'process_exited', 'runtime_stalled', 'auth_required',
    'progress_stalled', 'evidence_stale', 'blocked_overdue', 'budget_reached',
    'capacity_wait',
})


_HEX_DIGITS = frozenset('0123456789abcdef')


def _object(value, allowed, name):
    if not isinstance(value, dict) or set(value) != set(allowed):
        raise ValueError(f'{name}: must be an object with exactly {sorted(allowed)}')
    return value


def _enum(value, allowed, name):
    if value not in allowed:
        raise ValueError(f'{name}: invalid value')
    return value


def _id(value, name):
    if not isinstance(value, str) or value == '':
        raise ValueError(f'{name}: must be a non-empty string')
    return value


def _sha(value, name):
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in _HEX_DIGITS for c in value)):
        raise ValueError(f'{name}: must be a 64-char lowercase hex sha256')
    return value


def _nonneg_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{name}: must be a non-negative int')
    return value


def _pos_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f'{name}: must be a positive int')
    return value


def _opt_int(value, name):
    if value is None:
        return None
    return _nonneg_int(value, name)


def _ref(value, name):
    _object(value, ('artifact_id', 'sha256'), name)
    return {
        'artifact_id': _id(value['artifact_id'], f'{name}.artifact_id'),
        'sha256': _sha(value['sha256'], f'{name}.sha256'),
    }


def _refs(value, name, allow_empty):
    if not isinstance(value, list):
        raise ValueError(f'{name}: must be a list')
    if not value and not allow_empty:
        raise ValueError(f'{name}: must be non-empty')
    seen = set()
    refs = []
    for item in value:
        ref = _ref(item, name)
        if ref['artifact_id'] in seen:
            raise ValueError(f'{name}: duplicate artifact_id')
        seen.add(ref['artifact_id'])
        refs.append(ref)
    return refs


def _validate_process(process):
    _object(process, ('status', 'identity_ref'), 'process')
    _enum(process['status'], _PROCESS_STATUSES, 'process.status')
    identity = process['identity_ref']
    if identity is None:
        if process['status'] != 'unknown':
            raise ValueError('process.identity_ref: required when not unknown')
    else:
        _ref(identity, 'process.identity_ref')


def _validate_runtime(runtime, sampled_ms):
    _object(runtime, ('status', 'started_ms', 'last_event_ms',
                      'activity_deadline_ms'), 'runtime')
    _enum(runtime['status'], _RUNTIME_STATUSES, 'runtime.status')
    started = _opt_int(runtime['started_ms'], 'runtime.started_ms')
    last = _opt_int(runtime['last_event_ms'], 'runtime.last_event_ms')
    _opt_int(runtime['activity_deadline_ms'], 'runtime.activity_deadline_ms')
    for label, value in (('runtime.started_ms', started),
                         ('runtime.last_event_ms', last)):
        if value is not None and value > sampled_ms:
            raise ValueError(f'{label}: must not exceed sampled_ms')


def _validate_progress(progress, sampled_ms):
    _object(progress, ('last_progress_ms', 'artifact_refs'), 'progress')
    last = _opt_int(progress['last_progress_ms'], 'progress.last_progress_ms')
    refs = _refs(progress['artifact_refs'], 'progress.artifact_refs', True)
    if last is not None and last > sampled_ms:
        raise ValueError('progress.last_progress_ms: must not exceed sampled_ms')
    if last is not None and not refs:
        raise ValueError('progress.last_progress_ms: requires artifact_refs')


def _validate_evidence(evidence, sampled_ms):
    _object(evidence, ('status', 'checked_ms'), 'evidence')
    _enum(evidence['status'], _EVIDENCE_STATUSES, 'evidence.status')
    checked = _opt_int(evidence['checked_ms'], 'evidence.checked_ms')
    if evidence['status'] == 'current' and checked is None:
        raise ValueError('evidence.current: requires checked_ms')
    if checked is not None and checked > sampled_ms:
        raise ValueError('evidence.checked_ms: must not exceed sampled_ms')


def _validate_blockers(blockers):
    if not isinstance(blockers, list):
        raise ValueError('blockers: must be a list')
    seen = set()
    for blocker in blockers:
        _object(blocker, ('blocker_id', 'owner_role', 'status', 'due_ms'),
                'blocker')
        _id(blocker['blocker_id'], 'blocker.blocker_id')
        _id(blocker['owner_role'], 'blocker.owner_role')
        _enum(blocker['status'], _BLOCKER_STATUSES, 'blocker.status')
        _opt_int(blocker['due_ms'], 'blocker.due_ms')
        if blocker['blocker_id'] in seen:
            raise ValueError('blocker.blocker_id: duplicate')
        seen.add(blocker['blocker_id'])


def _validate_resources(resources):
    _object(resources, ('status', 'reason'), 'resources')
    _enum(resources['status'], _RESOURCE_STATUSES, 'resources.status')
    reason = resources['reason']
    if reason is not None and reason not in _RESOURCE_REASONS:
        raise ValueError('resources.reason: invalid')
    if resources['status'] == 'blocked':
        if reason is None:
            raise ValueError('resources.blocked: requires reason')
    elif reason is not None:
        raise ValueError('resources.reason: must be null when not blocked')


def _validate_observation(obs):
    _object(obs, (
        'schema', 'observation_id', 'work_ref', 'attempt_id', 'clock_epoch',
        'subject_digest', 'now_ms', 'sampled_ms', 'source_refs', 'process',
        'runtime', 'progress', 'evidence', 'blockers', 'resources',
    ), 'observation')
    if obs['schema'] != _OBSERVATION_SCHEMA:
        raise ValueError('observation.schema: must be flow-observation/1')
    for field in ('observation_id', 'work_ref', 'attempt_id', 'clock_epoch'):
        _id(obs[field], f'observation.{field}')
    _sha(obs['subject_digest'], 'observation.subject_digest')
    now_ms = _nonneg_int(obs['now_ms'], 'observation.now_ms')
    sampled_ms = _nonneg_int(obs['sampled_ms'], 'observation.sampled_ms')
    if sampled_ms > now_ms:
        raise ValueError('observation.sampled_ms: must not exceed now_ms')
    _refs(obs['source_refs'], 'observation.source_refs', False)
    _validate_process(obs['process'])
    _validate_runtime(obs['runtime'], sampled_ms)
    _validate_progress(obs['progress'], sampled_ms)
    _validate_evidence(obs['evidence'], sampled_ms)
    _validate_blockers(obs['blockers'])
    _validate_resources(obs['resources'])
    return obs


def _validate_policy(policy):
    _object(policy, (
        'schema', 'policy_ref', 'runtime_idle_ms', 'progress_idle_ms',
        'evidence_max_age_ms', 'observation_max_age_ms',
    ), 'policy')
    if policy['schema'] != _POLICY_SCHEMA:
        raise ValueError('policy.schema: must be flow-monitor-policy/1')
    _ref(policy['policy_ref'], 'policy.policy_ref')
    for field in ('runtime_idle_ms', 'progress_idle_ms', 'evidence_max_age_ms',
                  'observation_max_age_ms'):
        _pos_int(policy[field], f'policy.{field}')
    return policy


def _reason_key(work_ref, attempt_id, subject_digest, kind, subject_id):
    return canonical_digest(
        [work_ref, attempt_id, subject_digest, kind, subject_id])


def _validate_previous(previous, policy, obs):
    if previous is None:
        return None
    _object(previous, ('clock_epoch', 'sampled_ms', 'policy_ref',
                       'active_reasons'), 'previous')
    _id(previous['clock_epoch'], 'previous.clock_epoch')
    _nonneg_int(previous['sampled_ms'], 'previous.sampled_ms')
    if _ref(previous['policy_ref'], 'previous.policy_ref') != _ref(
            policy['policy_ref'], 'policy.policy_ref'):
        raise ValueError('previous.policy_ref: must equal policy.policy_ref')
    if previous['clock_epoch'] == obs['clock_epoch'] and \
            previous['sampled_ms'] > obs['sampled_ms']:
        raise ValueError('previous.sampled_ms: must not regress')
    reasons = previous['active_reasons']
    if not isinstance(reasons, list):
        raise ValueError('previous.active_reasons: must be a list')
    seen = set()
    for reason in reasons:
        _object(reason, ('key', 'kind', 'subject_id', 'source_refs'), 'reason')
        key = _sha(reason['key'], 'reason.key')
        _id(reason['kind'], 'reason.kind')
        subject_id = _id(reason['subject_id'], 'reason.subject_id')
        _refs(reason['source_refs'], 'reason.source_refs', False)
        if reason['kind'] not in _REASON_KINDS:
            raise ValueError('reason.kind: not an allowed kind')
        if reason['kind'] != 'blocked_overdue' and subject_id != obs['attempt_id']:
            raise ValueError('reason.subject_id: must equal attempt_id')
        if key in seen:
            raise ValueError('reason.key: duplicate')
        seen.add(key)
    for reason in reasons:
        if reason['key'] != _reason_key(obs['work_ref'], obs['attempt_id'],
                                        obs['subject_digest'],
                                        reason['kind'], reason['subject_id']):
            raise ValueError('reason.key: must match canonical digest')
    return previous


def _copy_reason(reason):
    return {
        'key': reason['key'],
        'kind': reason['kind'],
        'subject_id': reason['subject_id'],
        'source_refs': [dict(r) for r in reason['source_refs']],
    }
