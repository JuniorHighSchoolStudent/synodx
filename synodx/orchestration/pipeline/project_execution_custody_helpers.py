"""Extracted submodule ``project_execution_custody_helpers`` from ``project_execution_custody.py``."""

import copy
import hashlib
import subprocess
import sys
from pathlib import Path
from synodx.runtime import provenance_vocab as resource_policy
from synodx.orchestration.pipeline import (
    project_execution_contracts as contracts,
    project_execution_read as reader,
)
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.runtime.paths import canonical_absolute
from synodx.storage.store.store import canonical_digest


AXIS = 'project_execution'


_CAPTURE_DIGEST_KEYS = ('stdout_sha256', 'stderr_sha256')


def host_binding(manifest):
    host = contracts._ref(manifest.get('host_interpreter_ref'))
    artifacts = manifest.get('artifact_refs')
    if not isinstance(artifacts, dict):
        raise ConfigError('host_interpreter_invalid')
    kind = manifest.get('execution_kind')
    if kind == 'verification_command':
        if set(artifacts) != set(contracts.VERIFICATION_ARTIFACTS):
            raise ConfigError('host_interpreter_invalid')
        if contracts._ref(artifacts['executable']) != host:
            raise ConfigError('host_interpreter_mismatch')
    elif kind == 'model':
        if set(artifacts) != set(contracts.MODEL_ARTIFACTS):
            raise ConfigError('host_interpreter_invalid')
        for name in contracts.MODEL_ARTIFACTS:
            resource_policy.read_ref(contracts._ref(artifacts[name]))
    elif kind == 'review_control':
        raise ConfigError('review_control_no_os_launch')
    else:
        raise ConfigError('execution_kind_invalid')
    try:
        actual_path = canonical_absolute(sys.executable)
        actual_sha = hashlib.sha256(Path(actual_path).read_bytes()).hexdigest()
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('host_interpreter_unavailable') from exc
    if (canonical_absolute(host['path']) != actual_path
            or host['sha256'] != actual_sha):
        raise ConfigError('host_interpreter_mismatch')
    try:
        resource_policy.read_ref(host)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('host_interpreter_unavailable') from exc
    return host


def git_toplevel(cwd):
    if not isinstance(cwd, str) or not cwd:
        raise ConfigError('execution_root_invalid')
    try:
        result = subprocess.run(
            ['git', '-C', cwd, 'rev-parse', '--show-toplevel'],
            capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError('git_root_unavailable') from exc
    value = (result.stdout or '').strip()
    if result.returncode != 0 or not value or '\n' in value:
        raise ConfigError('git_root_unavailable')
    return canonical_absolute(value)


def git_identity(cwd):
    root = git_toplevel(cwd)

    def git(rev):
        try:
            result = subprocess.run(
                ['git', '-C', root, 'rev-parse', '--verify', rev],
                capture_output=True, text=True, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConfigError('git_root_unavailable') from exc
        value = (result.stdout or '').strip()
        if result.returncode != 0 or not value or '\n' in value:
            raise ConfigError('git_root_unavailable')
        return value

    return {'commit': git('HEAD'), 'tree': git('HEAD^{tree}')}


def verify_git_root(store, state, work_spec, cwd):
    """真实 Git 根必须等于当前已核 C1 binding 的 project_root；不改原 guard。"""
    bundle = reader.current_bundle(store, state, work_spec)
    binding = bundle.get('project_binding') if isinstance(bundle, dict) else None
    project_root = binding.get('project_root') if isinstance(binding, dict) else None
    if not isinstance(project_root, str) or not project_root:
        raise ConfigError('git_root_unverified')
    if canonical_absolute(project_root) != git_toplevel(cwd):
        raise ConfigError('git_root_mismatch')


def verify_pre_head(manifest):
    pre = manifest.get('pre_head_identity')
    if not isinstance(pre, dict):
        raise ConfigError('pre_head_unproven')
    if git_identity(manifest.get('cwd')) != pre:
        raise ConfigError('pre_head_mismatch')


def source_refs(work_spec):
    refs = []
    for item in work_spec.get('input_refs') or []:
        if not isinstance(item, dict):
            raise ConfigError('input_invalid')
        if item.get('category') != 'candidate_source':
            continue
        ref = contracts._ref(item.get('ref'))
        try:
            resource_policy.read_ref(ref)
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigError('input_unavailable') from exc
        if ref not in refs:
            refs.append(ref)
    return refs


def artifact_refs(work_spec):
    refs = []
    for path in work_spec.get('write_paths') or []:
        target = Path(path)
        if not target.is_file():
            continue
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise ConfigError('artifact_unavailable') from exc
        refs.append({'path': path, 'sha256': hashlib.sha256(data).hexdigest()})
    return refs


def input_digest(work_spec):
    document = reader.read_json_ref(work_spec.get('input_bundle_ref'))
    if not isinstance(document, dict):
        raise ConfigError('input_bundle_unproven')
    return canonical_digest(document)


def capture_value(actual):
    try:
        reader_eof = actual.reader_eof
        value = {
            'reader_eof': {'stdout': reader_eof.get('stdout') is True,
                           'stderr': reader_eof.get('stderr') is True},
            'drained': actual.drained is True, 'failure': actual.failure,
            'stdout_ref': copy.deepcopy(actual.stdout_ref),
            'stderr_ref': copy.deepcopy(actual.stderr_ref),
            'stdout_sha256': actual.stdout_sha256,
            'stderr_sha256': actual.stderr_sha256,
            'utf8_valid': actual.utf8_valid is True}
    except AttributeError as exc:
        raise ConfigError('capture_invalid') from exc
    for key in _CAPTURE_DIGEST_KEYS:
        contracts._digest(value[key])
    if value['failure'] is not None and not isinstance(value['failure'], str):
        raise ConfigError('capture_invalid')
    return value


def capture_complete(capture):
    reader_eof = capture['reader_eof']
    return (reader_eof['stdout'] and reader_eof['stderr']
            and capture['drained'] and capture['utf8_valid']
            and capture['failure'] is None
            and capture['stdout_ref'] is not None
            and capture['stderr_ref'] is not None)


def verify_raw(capture):
    for ref, digest in ((capture['stdout_ref'], capture['stdout_sha256']),
                        (capture['stderr_ref'], capture['stderr_sha256'])):
        try:
            data = resource_policy.read_ref(contracts._ref(ref))
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigError('capture_raw_unproven') from exc
        if hashlib.sha256(data).hexdigest() != digest:
            raise ConfigError('capture_raw_unproven')


def snapshot_for(ctx, actual):
    capture = capture_value(actual)
    manifest = ctx['launch_manifest']
    work_spec = ctx['work_spec']
    post = git_identity(manifest.get('cwd'))
    pre = manifest.get('pre_head_identity')
    if not isinstance(pre, dict):
        raise ConfigError('head_identity_unproven')
    if post != pre:
        raise ConfigError('head_identity_drift')
    snapshot = contracts.validate_execution_snapshot({
        'schema': contracts.SNAPSHOT_SCHEMA,
        'execution_root_ref': copy.deepcopy(work_spec.get('execution_root_ref')),
        'head_identity': post,
        'source_refs': source_refs(work_spec),
        'artifact_refs': artifact_refs(work_spec),
        'input_digest': input_digest(work_spec)})
    if capture_complete(capture):
        capture = contracts._capture(capture)
        verify_raw(capture)
    return capture, snapshot


def native_request(claim, kind):
    from synodx.storage.store import store_claim
    return {'schema': 'reconciliation-' + kind + '-request/1',
            'idempotency_key': store_claim.stage_observation_key(claim, kind),
            'expected_revision': None}


def stop_observation(ctx, operation, stop_digest, capture, snapshot, producer,
                     permit_digest, previous):
    return {
        'operation': operation, 'permit_record_digest': permit_digest,
        'start_record_digest': ctx['start_record_digest'],
        'claim_id': ctx['claim_id'], 'epoch': ctx['epoch'],
        'attempt_id': ctx['attempt_id'],
        'previous_stop_record_digest': previous,
        'stop_observation_digest': stop_digest, 'capture': capture,
        'producer_binding': resource_policy.controller_binding(producer),
        'execution_snapshot': snapshot}


def _parent_of(ctx):
    return reader.document(ctx['permit_record']).get('parent_work_ref')
