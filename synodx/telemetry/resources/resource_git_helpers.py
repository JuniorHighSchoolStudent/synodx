"""Extracted submodule ``resource_git_helpers`` from ``resource_git.py``."""

import hashlib
import json
import re
import subprocess
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.paths import canonical_absolute, write_json
from synodx.storage.store.store import canonical_digest


def run(argv, *, stdin=None):
    proc = subprocess.run(argv, input=None if stdin is None else stdin.encode('utf-8'),
                          capture_output=True, timeout=runtime_timeout("GIT_RESOURCE"))
    result = {'argv': list(argv), 'exit_code': proc.returncode,
              'stdout': proc.stdout.decode('utf-8'), 'stderr': proc.stderr.decode('utf-8')}
    if stdin is not None:
        result['stdin'] = stdin
    if proc.returncode:
        raise ValueError('resource git failed: ' + str(result))
    return result


def git(p, *args, stdin=None):
    return run(['git', '--git-dir', p['common_git_dir'], *args], stdin=stdin)


def validate_resource_id(value):
    """统一小写单组件域；不与大小写敏感的幂等键混用。"""
    if (not isinstance(value, str) or not re.fullmatch(r'[a-z0-9_-][a-z0-9._-]{0,127}', value)
            or '..' in value or value.endswith(('.', '.lock'))
            or value.split('.')[0] in {'con', 'prn', 'aux', 'nul',
                *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}):
        raise ValueError('resource_id must be a safe lowercase path/ref component')
    run(['git', 'check-ref-format', f'refs/synodx/retained/{value}/head'])


def creation_path(p, row):
    validate_resource_id(row['resource_id'])
    if not re.fullmatch('[0-9a-f]{64}', row['creation_id']):
        raise ValueError('resource creation identity invalid')
    root = Path(canonical_absolute(p['archive_root']))
    path = Path(canonical_absolute(root / '.executions' / 'create' /
                                  row['resource_id'] / (row['creation_id'] + '.json')))
    if not path.is_relative_to(root):
        raise ValueError('resource creation evidence escapes archive root')
    return path


def create(p, row):
    """调用方持lease且已提交pending；只捕获真实Git结果/当初对象，不自签接受。"""
    path = creation_path(p, row)
    if path.exists():
        raise ValueError('resource creation original exists; reconcile instead of re-add')
    result = git(p, 'worktree', 'add', '--detach', row['identity']['path'], row['identity']['head'])
    identity = inspect(p, row['identity']['path'])
    receipt = {'schema': 'resource-create-execution/1', 'creation_id': row['creation_id'],
               'resource_id': row['resource_id'], 'request_digest': row['creation_request_digest'],
               'config_digest': row['creation_config_digest'], 'intent_revision': row['creation_revision'],
               'policy_digest': canonical_digest(p), 'authority_ref': p['authority_ref'],
               'native': result, 'identity': identity}
    write_json(path, receipt)
    return receipt, {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def creation_proof(p, row, ref):
    from synodx.telemetry.resources.resource_policy import read_ref
    capture = row.get('creation_capture')
    if not isinstance(capture, dict) or ref != capture.get('execution_ref'):
        raise ValueError('resource creation committed capture required; outcome remains unknown')
    raw = read_ref(ref)
    path = creation_path(p, row)
    if canonical_absolute(ref['path']) != canonical_absolute(path):
        raise ValueError('resource creation original location mismatch')
    receipt = json.loads(raw)
    expected = {'schema': 'resource-create-execution/1', 'creation_id': row['creation_id'],
                'resource_id': row['resource_id'], 'request_digest': row['creation_request_digest'],
                'config_digest': row['creation_config_digest'], 'intent_revision': row['creation_revision'],
                'policy_digest': canonical_digest(p), 'authority_ref': p['authority_ref']}
    if not isinstance(receipt, dict) or set(receipt) != set(expected) | {'native', 'identity'}:
        raise ValueError('resource creation original fields invalid')
    if any(receipt[key] != value for key, value in expected.items()):
        raise ValueError('resource creation original subject mismatch')
    if canonical_digest(receipt['identity']) != capture.get('identity_digest'):
        raise ValueError('resource creation captured identity mismatch')
    native = receipt['native']
    argv = ['git', '--git-dir', p['common_git_dir'], 'worktree', 'add', '--detach',
            row['identity']['path'], row['identity']['head']]
    if (not isinstance(native, dict) or native.get('argv') != argv or native.get('exit_code') != 0
            or type(native.get('exit_code')) is not int):
        raise ValueError('resource creation original successful execution required')
    identity = inspect(p, row['identity']['path'])
    if (canonical_digest(identity) != canonical_digest(receipt['identity'])
            or identity['head'] != row['identity']['head'] or identity['branch'] != 'HEAD'
            or identity['status'] or identity['locked']):
        raise ValueError('resource created object replaced/drifted; do not adopt')
    return receipt


def inventory(p):
    text = git(p, 'worktree', 'list', '--porcelain', '-z')['stdout']
    rows, row = [], {}
    for token in text.split('\0'):
        if not token:
            if row:
                rows.append(row)
                row = {}
            continue
        key, _, value = token.partition(' ')
        row[key] = value
    if row:
        rows.append(row)
    if not rows or any('worktree' not in row for row in rows):
        raise ValueError('resource inventory unknown')
    return {'total': len(rows), 'rows': rows,
            'digest': canonical_digest(rows), 'page_size': 16}


def allowed(p, path):
    target = Path(canonical_absolute(path))
    parents = [Path(canonical_absolute(item)) for item in p.get('allowed_parents', [p['allowed_parent']])]
    if not any(target != parent and target.is_relative_to(parent) for parent in parents):
        raise ValueError('resource outside authorized parent')
    if any(target == Path(canonical_absolute(item)) or target.is_relative_to(Path(canonical_absolute(item)))
           or Path(canonical_absolute(item)).is_relative_to(target)
           for item in p['protected_paths']):
        raise ValueError('resource protected path')
    for item in inventory(p)['rows']:
        other = Path(canonical_absolute(item['worktree']))
        if other == target or not (other.is_relative_to(target) or target.is_relative_to(other)):
            continue
        exact = {canonical_absolute(path) for path in p.get('nested_primary_paths', [])}
        if canonical_absolute(target) in exact and target.is_relative_to(other) and _primary(p, other):
            continue
        raise ValueError('resource nested worktree scope unsupported')
    return target


def _primary(p, path):
    directory = run(['git', '-C', str(path), 'rev-parse', '--absolute-git-dir'])['stdout'].strip()
    return canonical_absolute(directory) == canonical_absolute(p['common_git_dir'])


def _tracked(target):
    flags = run(['git', '-C', str(target), 'ls-files', '-v', '-z'])['stdout']
    if any(item and item[0] != 'H' for item in flags.split('\0')):
        raise ValueError('resource index hidden flags unsupported')
    output = run(['git', '-C', str(target), 'ls-files', '--stage', '-z'])['stdout']
    files = []
    for entry in output.split('\0'):
        if not entry:
            continue
        meta, name = entry.split('\t', 1)
        mode, oid, stage = meta.split()
        path = Path(canonical_absolute(target / name))
        if mode not in ('100644', '100755') or stage != '0' or not path.is_relative_to(target):
            raise ValueError('resource unsupported tracked object')
        data = path.read_bytes()
        files.append({'path': name, 'sha256': hashlib.sha256(data).hexdigest(),
                      'size': len(data), 'mode': mode, 'git_oid': oid})
    return sorted(files, key=lambda item: item['path'])


def inspect(p, path):
    target = allowed(p, path)
    stat = target.stat(follow_symlinks=False)
    if not stat.st_ino:
        raise ValueError('resource directory identity unknown')
    common = run(['git', '-C', str(target), 'rev-parse', '--git-common-dir'])['stdout'].strip()
    common = canonical_absolute(target / common)
    if common != canonical_absolute(p['common_git_dir']):
        raise ValueError('resource repository mismatch')
    git_dir = run(['git', '-C', str(target), 'rev-parse', '--absolute-git-dir'])['stdout'].strip()
    if canonical_absolute(git_dir) == common:
        raise ValueError('resource primary tree protected')
    head = run(['git', '-C', str(target), 'rev-parse', 'HEAD'])['stdout'].strip()
    branch = run(['git', '-C', str(target), 'rev-parse', '--symbolic-full-name', 'HEAD'])['stdout'].strip()
    status = run(['git', '-C', str(target), 'status', '--porcelain=v1', '-z',
                  '--untracked-files=all', '--ignored'])['stdout']
    registration = next((item for item in inventory(p)['rows']
                         if canonical_absolute(item['worktree']) == str(target.as_posix())), None)
    if registration is None:
        raise ValueError('resource registration missing')
    identity = {'path': canonical_absolute(target), 'device': stat.st_dev, 'inode': stat.st_ino,
                'git_dir': canonical_absolute(git_dir), 'head': head, 'branch': branch,
                'status': status, 'locked': 'locked' in registration, 'files': _tracked(target)}
    from synodx.telemetry.resources.resource_retirement import ignored
    preserved = ignored(p, target)
    if preserved is not None:
        identity['ignored_files'] = preserved
        from synodx.telemetry.resources.resource_content_identity import complete, enabled
        if enabled(p):
            run(['git', '-C', str(target), 'diff', '--cached', '--quiet', '--exit-code', 'HEAD', '--'])
        complete(p, target, identity)
        limits = p['retirement']
        files = identity['files'] + preserved + identity.get('untracked_files', [])
        if len(files) > limits['max_files'] or sum(item['size'] for item in files) > limits['max_bytes']:
            raise ValueError('resource complete content capacity exceeded')
    return identity


def owner_identity(store, p):
    identity = store.root.stat()
    return {'schema': 'resource-owner-locator/1', 'root': canonical_absolute(store.root),
            'controller_id': p['controller_id'], 'device': identity.st_dev, 'inode': identity.st_ino}
