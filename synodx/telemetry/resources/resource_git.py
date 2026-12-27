"""准确项目Git事实及合作排他租约；无force/clean/prune，非全OS锁。"""

import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from synodx.runtime.paths import canonical_absolute, write_json
from synodx.telemetry.resources.resource_policy import policy
from synodx.storage.store.store import canonical_digest, file_lock

from synodx.telemetry.resources.resource_git_helpers import (
    git,
    inspect,
    inventory,
    owner_identity,
    run,
    validate_resource_id,
    creation_path,
    create,
    creation_proof,
    allowed,
)

from synodx.telemetry.resources import (
    resource_git_helpers as _resource_git_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


@contextmanager
def lease(store, resource_id='project', expected_epoch=None, *, allow_foreign=False):
    p = policy(store.read())
    if p is None:
        raise ValueError('explicit resource policy required')
    lock = Path(p['common_git_dir']) / 'synodx-resource.lock'
    with file_lock(lock, blocking=False):
        locator = Path(p['common_git_dir']) / 'synodx-resource-owner.json'
        expected = owner_identity(store, p)
        if locator.exists():
            if json.loads(locator.read_bytes()) != expected and not allow_foreign:
                raise ValueError('resource authority belongs to another Store/root')
        row = store.read().get('data', {}).get('resource_reclaims', {}).get('rows', {}).get(resource_id)
        if expected_epoch is not None and (row is None or row['epoch'] != expected_epoch):
            raise ValueError('resource fencing epoch drift')
        yield


def bind_owner(store, previous=None, *, dry_run=False):
    """调用者已在同lease内提交受信typed绑定；locator只定位权威，不存资源账。"""
    from synodx.storage.store.store import Store
    state = store.read()
    p = policy(state)
    locator = Path(p['common_git_dir']) / 'synodx-resource-owner.json'
    expected = owner_identity(store, p)
    if locator.exists():
        old = json.loads(locator.read_bytes())
        if old == expected:
            return
        if old != previous:
            raise ValueError('resource exact previous locator required for handover')
        prior = Store(old['root'])
        if owner_identity(prior, policy(prior.read())) != old:
            raise ValueError('resource prior authority identity drift')
        value = prior.read()
        from synodx.telemetry.resources.resource_reclaim import _idle
        _idle(value)
        registry = value.get('data', {}).get('resource_reclaims', {})
        if (value['phase'] != 'complete' or registry.get('authority', {}).get('state') != 'retired'
                or any(not row['accepted'] for row in registry.get('rows', {}).values())
                or any(step['status'] != 'done' for step in value['steps'])):
            raise ValueError('resource prior authority not independently closed/retired')
    if not dry_run:
        write_json(locator, expected)


def cooperative_operation(store, resource_id, epoch, operation):
    with lease(store, resource_id, epoch):
        return operation()


def capacity(p, extra=0):
    view = inventory(p)
    if view['total'] + extra > p['max_worktrees']:
        raise ValueError('worktree_capacity; owner=' + p['controller_id'] + '; reclaim/recheck')
    return view


def same(p, row, *, registration_only=False):
    current = inspect(p, row['identity']['path'])
    from synodx.telemetry.resources.resource_retirement import options, basis
    opted = options(p)
    if current['locked']:
        raise ValueError('resource identity/status drift')
    if canonical_digest(current) != row['object_digest']:
        from synodx.telemetry.resources.resource_content_settlement import enabled, _partial, _plan
        if (not enabled(p) or not row.get('content_settlement')
                or row.get('content_settlement_started') is not True):
            raise ValueError('resource identity/status drift')
        _partial(p, row, _plan(row))
    clean = ''
    if opted:
        clean = run(['git', '-C', current['path'], 'status', '--porcelain=v1', '-z',
                     '--untracked-files=all'])['stdout']
        if clean:
            from synodx.telemetry.resources.resource_content_settlement import enabled
            if not enabled(p):
                raise ValueError('resource tracked/untracked changes remain held')
            basis(p, row)
        if current['ignored_files']:
            basis(p, row)
    elif current['status']:
        raise ValueError('resource identity/status drift')
    result = subprocess.run(['git', '--git-dir', p['common_git_dir'], 'merge-base',
                             '--is-ancestor', current['head'], p['accepted_head']], capture_output=True)
    if result.returncode == 1 and opted and opted['allow_qualified_nonancestor']:
        # 正式行尚未入账，不能inline qualify；只延后完全clean的已知rc1。
        fully_clean = not clean and not current.get('ignored_files') and not current['status']
        if not (registration_only and fully_clean):
            basis(p, row)
    elif result.returncode != 0:
        raise ValueError('resource nonancestor or Git ancestry unknown; exact opt-in basis required')
    return current


def retain(p, resource_id, oid, suffix='head'):
    validate_resource_id(resource_id)
    ref = f'refs/synodx/retained/{resource_id}/{suffix}'
    check = subprocess.run(['git', '--git-dir', p['common_git_dir'], 'rev-parse', '--verify', ref],
                           capture_output=True, text=True)
    if check.returncode == 0:
        if check.stdout.strip() != oid:
            raise ValueError('resource retained ref conflict')
    else:
        git(p, 'update-ref', ref, oid, '0' * len(oid))
    return ref


def _receipt_path(row, suffix):
    parent = Path(canonical_absolute(Path(row['archive']['manifest']['path']).parent))
    return parent / (hashlib.sha256(row['cleanup_id'].encode('utf-8')).hexdigest() + suffix)


def execution_evidence(row):
    return _receipt_path(row, '.execution.json')


def receipt_paths_ready(row):
    paths = [execution_evidence(row)]
    if (row.get('kind') != 'branch' and row['delete_branch']
            and row['identity']['branch'] != 'HEAD'):
        paths.append(_receipt_path(row, '.branch-execution.json'))
    for path in paths:
        # Fixed Python mkstemp adds .<8 random>.tmp (13); reserve16 plus terminating NUL.
        if os.name == 'nt' and len(str(path).encode('utf-16-le')) // 2 + 17 > 260:
            raise ValueError('resource receipt atomic path unsupported; use an approved shorter archive root')
        canonical_absolute(path)


def remove(p, row):
    receipt_paths_ready(row)
    from synodx.telemetry.resources.resource_content_settlement import execute, launch
    completion = execute(p, row)
    if completion is not None:
        row['content_settlement_result'] = completion
    launch(row)
    if not row.get('content_settlement'):
        same(p, row)
    result = git(p, 'worktree', 'remove', '--', row['identity']['path'])
    evidence = execution_evidence(row)
    if evidence.exists() and json.loads(evidence.read_bytes()) != result:
        raise ValueError('resource execution evidence conflict')
    write_json(evidence, result)
    if any(canonical_absolute(item['worktree']) == row['identity']['path']
           for item in inventory(p)['rows']):
        raise ValueError('resource removal registration remains')
    return result


def branch_ready(p, row):
    branch, head = row['identity']['branch'], row['identity']['head']
    if branch == 'HEAD':
        return
    if (branch in p['protected_refs'] or not branch.startswith('refs/heads/')
            or any(char in branch for char in '\n\r')):
        raise ValueError('resource protected branch')
    if any(item.get('branch') == branch
           and canonical_absolute(item['worktree']) != row['identity']['path']
           for item in inventory(p)['rows']):
        raise ValueError('resource branch has another consumer')
    if git(p, 'rev-parse', '--verify', branch)['stdout'].strip() != head:
        raise ValueError('resource branch ref drift')


def delete_branch(p, row):
    receipt_paths_ready(dict(row, delete_branch=True))
    branch_ready(p, row)
    branch, head = row['identity']['branch'], row['identity']['head']
    if branch == 'HEAD':
        return
    if any(item.get('branch') == branch for item in inventory(p)['rows']):
        raise ValueError('resource branch still checked out')
    ref = row['archive']['retained_ref']
    result = git(p, 'update-ref', '--stdin', stdin=(f'start\nverify {ref} {head}\n'
        f'delete {branch} {head}\nprepare\ncommit\n'))
    path = branch_evidence(row)
    if path.exists() and json.loads(path.read_bytes()) != result:
        raise ValueError('resource branch execution conflict')
    write_json(path, result)
    return result


def branch_evidence(row):
    return Path(canonical_absolute(_receipt_path(row, '.branch-execution.json')))


def finish_branch(p, row, *, existing_only=False):
    """仅续准确旧branch，不重复worktree remove；无原件的absent仍unknown。"""
    if not row['delete_branch'] or row['identity']['branch'] == 'HEAD':
        return {'status': 'not_requested'}
    evidence = branch_evidence(row)
    if evidence.exists():
        result = json.loads(evidence.read_bytes())
        branch, head = row['identity']['branch'], row['identity']['head']
        expected = (f'start\nverify {row["archive"]["retained_ref"]} {head}\n'
                    f'delete {branch} {head}\nprepare\ncommit\n')
        if (result.get('argv') != ['git', '--git-dir', p['common_git_dir'], 'update-ref', '--stdin']
                or result.get('stdin') != expected or result.get('exit_code') != 0):
            raise ValueError('resource branch original result mismatch')
        check = subprocess.run(['git', '--git-dir', p['common_git_dir'], 'show-ref', '--verify', '--quiet', branch],
                               capture_output=True)
        if check.returncode != 1:
            raise ValueError('resource branch replaced/unknown after previous cleanup')
        return result
    if existing_only:
        raise ValueError('resource original branch result missing; no new branch effect permitted')
    return delete_branch(p, row)


from synodx.telemetry.resources.resource_content_attributes import (
    require_raw_checkout,
    settlement_attributes,
    replacement_sizes,
)


install_facade_bridge(__name__, (_resource_git_helpers,))
