"""Runtime 子进程边界：有界墙钟/输出、进程树终止与 invoke 收据。"""

import hashlib
import json
import os
from pathlib import Path
from synodx.runtime.adapters import adapters

from synodx.runtime.execution.runtime_execution_helpers import (
    _resolve_log_dir,
    _sha256,
    _validate_budget,
    _validate_turn_capability,
    run_bounded,
    resolve_log_dir,
)

from synodx.runtime.execution import (
    runtime_execution_helpers as _runtime_execution_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _validate_model_call_limit(profile):
    if 'model_call_limit' not in profile:
        return
    limit = profile['model_call_limit']
    if limit is None:
        return
    if (not isinstance(limit, int) or isinstance(limit, bool)
            or limit < 0):
        raise ValueError('budget_invalid')
    if limit == 0:
        raise ValueError('model_call_limit_zero')
    raise ValueError('cost_unmetered')


def _budget_gate(profile):
    if 'timeout_seconds' not in profile:
        raise ValueError('budget_unconfigured: timeout_seconds')
    if 'max_turns' not in profile:
        raise ValueError('budget_unconfigured: max_turns')
    if ('output_limit_bytes' not in profile
            or profile['output_limit_bytes'] is None):
        raise ValueError('output_limit_unconfigured')
    _validate_budget(profile['timeout_seconds'],
                     profile['output_limit_bytes'])
    _validate_turn_capability(profile['adapter'], profile['max_turns'])
    _validate_model_call_limit(profile)


def invoke(profile, prompt, cwd, log_dir, session_id, *, custody=None):
    _verify_hashes(profile)
    _verify_cwd(profile, cwd)
    _budget_gate(profile)
    argv = adapters.command(profile, prompt, session_id)
    env = _build_env(profile['permissions']['environment'])
    custody_options = {} if custody is None else {'custody': custody}
    bounded = run_bounded(argv, cwd, log_dir, profile['timeout_seconds'],
                          profile['output_limit_bytes'], env=env, **custody_options)
    receipt = adapters.parse(profile, bounded['stdout'], session_id,
                             prompt=prompt)
    receipt['exit_code'] = bounded['exit_code']
    receipt['wall_seconds'] = bounded['wall_seconds']
    receipt['stdout_sha256'] = bounded['stdout_sha256']
    receipt['stderr_sha256'] = bounded['stderr_sha256']
    return receipt


SEAL_NAME = 'terminal-seal.json'


FAILURE_NAME = 'terminal-seal-failure.json'


SEAL_SCHEMA = 'typed-terminal-seal/1'


SEAL_REQUEST_KEYS = ('attempt_id', 'work_ref', 'actor_id', 'subject_sha256',
                     'config_digest', 'required_reads')


def _seal_write(log_path, name, value):
    path = Path(log_path) / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from synodx.runtime.paths import write_json
        write_json(path, value)
    except (OSError, ValueError):
        pass


def _seal_log_path(cwd, log_dir):
    try:
        return _resolve_log_dir(cwd, log_dir)
    except (OSError, TypeError, ValueError):
        return None


def _seal_failure(log_path, exc):
    if log_path is None:
        return
    _seal_write(log_path, FAILURE_NAME, {
        'schema': SEAL_SCHEMA + ':failure',
        'reason': str(exc)[:512]})


def _seal_request_value(request):
    if not isinstance(request, dict):
        raise ValueError('seal request must be an object')
    for key in SEAL_REQUEST_KEYS:
        if key not in request:
            raise ValueError(f'seal request missing {key}')
    if 'head_identity' in request:
        raise ValueError('head_identity is not supplied by the caller')
    if not isinstance(request['required_reads'], list):
        raise ValueError('required_reads must be a list')


def _prompt_bytes(prompt):
    if not isinstance(prompt, str) or not prompt:
        raise ValueError('prompt must be a non-empty str')
    try:
        return prompt.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError('prompt must encode as UTF-8') from exc


def _write_input(log_path, data):
    path = Path(log_path) / 'input.txt'
    try:
        with path.open('xb') as handle:
            handle.write(data)
    except FileExistsError as exc:
        raise ValueError('input.txt already exists') from exc


def _seal(profile, receipt, parsed, request, cwd, input_digest):
    final = parsed.get('raw_text')
    if not isinstance(final, str) or not final:
        raise RuntimeError('final text missing')
    if parsed.get('session_id') != receipt.get('session_id'):
        raise RuntimeError('session identity mismatch')
    pin, code = adapters.profile_pin(profile, 'profile_invalid')
    if pin is None:
        raise RuntimeError(f'profile pin {code}')
    return {
        'schema': SEAL_SCHEMA,
        'attempt_id': request['attempt_id'],
        'session_id': parsed['session_id'],
        'actor_id': request['actor_id'],
        'subject_sha256': request['subject_sha256'],
        'input_digest': input_digest,
        'config_digest': request['config_digest'],
        'work_ref': request['work_ref'],
        'cwd': adapters.canonical_path(cwd),
        'required_reads': [dict(item) for item in request['required_reads']],
        'stdout_sha256': receipt['stdout_sha256'],
        'process_exit_code': receipt['exit_code'],
        'seal_final_sha256': hashlib.sha256(final.encode('utf-8')).hexdigest(),
        'head_identity': None,
        'profile': pin,
    }


def invoke_sealed(profile, prompt, cwd, log_dir, session_id, seal_request, *, custody=None):
    """现有 invoke 的薄包装：只写日志目录 seal，不写 Store。"""
    prompt_data = _prompt_bytes(prompt)
    _seal_request_value(seal_request)
    log_path = _seal_log_path(cwd, log_dir)
    custody_options = {} if custody is None else {'custody': custody}
    try:
        receipt = invoke(profile, prompt, cwd, log_dir, session_id, **custody_options)
    except Exception as exc:
        if custody is None:
            _seal_failure(log_path, exc)
        raise
    if log_path is None:
        return receipt
    try:
        _write_input(log_path, prompt_data)
        data = (log_path / 'stdout.log').read_bytes()
        if hashlib.sha256(data).hexdigest() != receipt.get('stdout_sha256'):
            raise RuntimeError('stdout sha256 mismatch')
        parsed = adapters.parse(profile, data.decode('utf-8'), session_id,
                                prompt=prompt)
        _seal_write(log_path, SEAL_NAME, _seal(
            profile, receipt, parsed, seal_request, cwd,
            hashlib.sha256(prompt_data).hexdigest()))
        return receipt
    except Exception as exc:
        _seal_failure(log_path, exc)
        return receipt


def _verify_cwd(profile, cwd):
    permissions = profile.get('permissions')
    if not isinstance(permissions, dict):
        raise ValueError('permissions are required')
    root = permissions.get('root')
    if not isinstance(root, str) or not root:
        raise ValueError('permissions.root is required')
    actual = adapters.canonical_path(cwd)
    if root != actual:
        raise ValueError(f'cwd does not match permissions.root: {actual} != {root}')


def _build_env(environment):
    if not isinstance(environment, dict):
        raise ValueError('permissions.environment must be an object')
    if set(environment) != {'inherit', 'set'}:
        raise ValueError(
            'permissions.environment must contain exactly inherit and set')
    inherit = environment['inherit']
    if not isinstance(inherit, (list, tuple)):
        raise ValueError('environment.inherit must be a list')
    seen = {}
    for name in inherit:
        if not isinstance(name, str) or not name:
            raise ValueError(
                'environment.inherit names must be non-empty strings')
        key = name.casefold()
        if key in seen:
            raise ValueError(
                f'duplicate or case-ambiguous inherit name: {name}')
        seen[key] = name
    set_values = environment['set']
    if not isinstance(set_values, dict):
        raise ValueError('environment.set must be an object')
    set_seen = set()
    for key, value in set_values.items():
        if not isinstance(key, str) or not key:
            raise ValueError('environment.set keys must be non-empty strings')
        if not isinstance(value, str):
            raise ValueError('environment.set values must be strings')
        folded = key.casefold()
        if folded in seen and seen[folded] != key:
            raise ValueError(
                f'set key case-conflicts with inherit name: {key}')
        if folded in set_seen:
            raise ValueError(
                f'duplicate or case-ambiguous set key: {key}')
        set_seen.add(folded)
    env = {}
    for name in inherit:
        if name in os.environ:
            env[name] = os.environ[name]
    env.update(set_values)
    if not env.get('PATH'):
        raise ValueError('PATH must be non-empty in the subprocess environment')
    if os.name == 'nt' and not env.get('SYSTEMROOT'):
        raise ValueError('SYSTEMROOT must be non-empty on Windows')
    return env


def _verify_hashes(profile):
    _verify_file_hash(profile.get('executable'),
                      profile.get('executable_sha256'), 'executable')
    _verify_file_hash(profile.get('entry'),
                      profile.get('entry_sha256'), 'entry')
    if profile.get('adapter') == 'kimi':
        _verify_file_hash(profile.get('agent_file'),
                          profile.get('agent_file_sha256'), 'agent_file')


def _verify_file_hash(path, expected, label):
    if not path:
        raise ValueError(f'{label} is required')
    if not expected:
        raise ValueError(f'{label}_sha256 is required')
    resolved = Path(path)
    if not resolved.is_absolute():
        raise ValueError(f'{label} must be an absolute path: {path}')
    if not resolved.is_file():
        raise ValueError(f'{label} is not a regular file: {path}')
    actual = _sha256(resolved)
    if actual != expected:
        raise ValueError(f'{label} sha256 mismatch: {actual} != {expected}')


install_facade_bridge(__name__, (_runtime_execution_helpers,))
