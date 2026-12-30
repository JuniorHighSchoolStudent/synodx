"""Layer 4: Isolated ephemeral git worktree sandbox with dirty overlay and CAS writeback."""

from __future__ import annotations

import contextlib, hashlib, os, subprocess, tempfile
from collections.abc import Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.ephemeral_worktree_lease import finalize_ephemeral_sandbox, open_sandbox_lifecycle_lease
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_bytes, locked_file

_IGNORED_DIR_NAMES = frozenset({'.git', '__pycache__', 'node_modules', '.venv', 'venv', '.pytest_cache'})


def _git_tracked_paths(root: Path) -> set[str]:
    proc = subprocess.run(['git', '-C', str(root), 'ls-files', '-z'], capture_output=True, check=False)
    return set() if proc.returncode != 0 else {p.decode('utf-8', errors='surrogateescape').replace('\\', '/') for p in proc.stdout.split(b'\x00') if p}


def _is_ignored_rel(rel_posix: str, write_set: Sequence[str] | set[str] = (), *, tree_root: Path | None = None) -> bool:
    parts = rel_posix.split('/')
    if '.git' in parts: return True
    if rel_posix in write_set: return False
    if rel_posix.endswith(('.pyc', '.pyo')): return True
    allowed = {'/'.join(w.split('/')[:i]) for w in write_set for i in range(1, len(w.split('/')))}
    cur = ''
    for idx, part in enumerate(parts):
        cur = f'{cur}/{part}' if cur else part
        if part in _IGNORED_DIR_NAMES and cur not in allowed:
            if part == 'venv' and idx > 0 and (tree_root is None or not (tree_root / cur / 'pyvenv.cfg').is_file()):
                continue
            return True
    return False


def _mode_sha_token(mode: int, raw: bytes) -> str:
    return f'{(mode & 0o777):03o}:{hashlib.sha256(raw).hexdigest()}'


def _file_sha256_or_none(root: Path, rel_posix: str) -> str | None:
    target = root / rel_posix
    reject_reparse_chain(target)
    if not target.exists(): return None
    if not target.is_file(): raise DispatchProfileError('ephemeral_worktree_unsupported_object')
    return _mode_sha_token(target.stat().st_mode, target.read_bytes())


def _raise_walk_error(err: OSError) -> None:
    raise DispatchProfileError('ephemeral_worktree_scan_failed') from err


def _snapshot_tree_state(tree_root: Path, write_set: Sequence[str] = ()) -> tuple[dict[str, str], dict[str, str]]:
    digests, specials = {}, {}
    base = Path(tree_root).resolve()
    protected = set(write_set) | _git_tracked_paths(base)
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False, onerror=_raise_walk_error):
        kept_dirs, cur_dir = [], Path(dirpath)
        for dname in dirnames:
            dfull = cur_dir / dname
            drel = dfull.relative_to(base).as_posix()
            if _is_ignored_rel(drel, protected, tree_root=base):
                continue
            if dfull.is_symlink():
                specials[drel] = f'symlink:{os.readlink(dfull)}'
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            full = cur_dir / fname
            rel = full.relative_to(base).as_posix()
            if _is_ignored_rel(rel, protected, tree_root=base):
                continue
            if full.is_symlink():
                specials[rel] = f'symlink:{os.readlink(full)}'
            elif not full.is_file():
                specials[rel] = 'special'
            else:
                digests[rel] = _mode_sha_token(full.stat().st_mode, full.read_bytes())
    return digests, specials


def _resolve_git_repo_top(root: Path) -> tuple[Path, str]:
    proc = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise DispatchProfileError('ephemeral_worktree_git_unavailable')
    top = Path(proc.stdout.strip()).resolve()
    try:
        rel = Path(root).resolve().relative_to(top).as_posix()
    except ValueError as err:
        raise DispatchProfileError('ephemeral_worktree_git_unavailable') from err
    return top, ('' if rel == '.' else rel)


def _strip_repo_subprefix(repo_rel: str, sub_prefix: str) -> str | None:
    if not sub_prefix:
        return repo_rel
    return repo_rel[len(sub_prefix) + 1:] if repo_rel.startswith(sub_prefix + '/') else None


def _dirty_host_paths(root: Path, declared_write_set: Sequence[str]) -> list[str]:
    base = Path(root).resolve()
    repo_top, sub_prefix = _resolve_git_repo_top(base)
    proc = subprocess.run(
        ['git', '-C', str(repo_top), '--literal-pathspecs', '-c', 'core.quotepath=false',
         'status', '--porcelain=v1', '-z', '--untracked-files=all'],
        capture_output=True, check=False,
    )
    if proc.returncode != 0:
        raise DispatchProfileError('ephemeral_worktree_git_status_failed')
    entries = [item.decode('utf-8', errors='surrogateescape') for item in proc.stdout.split(b'\x00') if item]
    protected = set(declared_write_set) | _git_tracked_paths(base)
    paths: set[str] = set(declared_write_set)
    idx = 0
    while idx < len(entries):
        rec = entries[idx]
        if len(rec) >= 4:
            xy = rec[:2]
            rel = _strip_repo_subprefix(rec[3:].replace('\\', '/'), sub_prefix)
            if rel and not _is_ignored_rel(rel, protected, tree_root=base):
                paths.add(rel)
            if 'R' in xy or 'C' in xy:
                idx += 1
                if idx < len(entries):
                    old_rel = _strip_repo_subprefix(entries[idx].replace('\\', '/'), sub_prefix)
                    if old_rel and not _is_ignored_rel(old_rel, protected, tree_root=base):
                        paths.add(old_rel)
        idx += 1
    return sorted(p for p in paths if p and not _is_ignored_rel(p, protected, tree_root=base))


def _prepare_sandbox_overlay_target(sandbox_root: Path, dst: Path) -> None:
    rel_parts = dst.relative_to(sandbox_root).parts
    cur = sandbox_root
    for part in rel_parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            cur.unlink()
    if dst.is_symlink():
        dst.unlink()
    reject_reparse_chain(dst)
    resolved = dst.resolve(strict=False)
    if resolved == sandbox_root or sandbox_root not in resolved.parents:
        raise DispatchProfileError('ephemeral_worktree_unsupported_object')


def _write_bytes_preserving_mode(target: Path, data: bytes, mode: int | None = None) -> None:
    eff_mode = mode
    if eff_mode is None and target.is_file() and not target.is_symlink():
        with contextlib.suppress(OSError):
            eff_mode = target.stat().st_mode & 0o777
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, data, prefix=f'.{target.name}.')
    if eff_mode is not None:
        os.chmod(target, eff_mode)


def _atomic_cas_replace_bytes(host_root: Path, rel: str, expected_sha: str | None, data: bytes, mode: int | None = None) -> bool:
    target = host_root / rel
    eff_mode = mode
    if eff_mode is None and target.is_file() and not target.is_symlink():
        with contextlib.suppress(OSError):
            eff_mode = target.stat().st_mode & 0o777
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{target.name}.', dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError('ephemeral_worktree_short_write')
                written += chunk
            os.fsync(fd)
        finally:
            os.close(fd)
        if eff_mode is not None:
            os.chmod(tmp_path, eff_mode)
        if _live_host_digest(host_root, rel)[2] != expected_sha:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            return False
        prev_nt_mode = None
        if os.name == 'nt' and target.is_file() and not target.is_symlink():
            with contextlib.suppress(OSError):
                cur_st_mode = target.stat().st_mode & 0o777
                if not (cur_st_mode & 0o200):
                    prev_nt_mode = cur_st_mode
                    os.chmod(target, 0o666)
        try:
            os.replace(tmp_path, target)
        except BaseException:
            if prev_nt_mode is not None:
                with contextlib.suppress(OSError):
                    os.chmod(target, prev_nt_mode)
            raise
        return True
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _overlay_dirty_files(host_root: Path, sandbox_root: Path, rel_paths: Sequence[str]) -> None:
    sb_base = sandbox_root.resolve()
    for rel in rel_paths:
        src, dst = host_root / rel, sb_base / rel
        _prepare_sandbox_overlay_target(sb_base, dst)
        if src.is_symlink():
            continue
        if src.is_file():
            if dst.exists() and not dst.is_file():
                raise DispatchProfileError('ephemeral_worktree_unsupported_object')
            _write_bytes_preserving_mode(dst, src.read_bytes(), src.stat().st_mode & 0o777)
        elif not src.exists() and dst.is_file():
            dst.unlink()

def _unlink_host_file_preserving_mode_on_error(target: Path) -> None:
    prev_mode = None
    if os.name == 'nt' and target.is_file() and not target.is_symlink():
        with contextlib.suppress(OSError):
            if not ((st_mode := target.stat().st_mode & 0o777) & 0o200):
                prev_mode = st_mode
                os.chmod(target, 0o666)
    try:
        if target.is_file():
            target.unlink()
    except BaseException:
        if prev_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(target, prev_mode)
        raise

def _restore_host_backups(
    host_root: Path,
    touched: dict[str, tuple[tuple[bytes, int] | None, tuple[bytes, int] | None]],
) -> list[str]:
    failed: list[str] = []
    for rel, (prior, written) in touched.items():
        try:
            cur_raw, cur_mode, cur_tok = _live_host_digest(host_root, rel)
            cur_pair = (cur_raw, cur_mode) if cur_raw is not None and cur_mode is not None else None
            if cur_pair != written:
                continue
            if prior is None:
                _unlink_host_file_preserving_mode_on_error(host_root / rel)
            elif not _atomic_cas_replace_bytes(host_root, rel, cur_tok, prior[0], prior[1]):
                failed.append(rel)
        except (OSError, DispatchProfileError):
            failed.append(rel)
    return failed


def _live_host_digest(host_root: Path, rel: str) -> tuple[bytes | None, int | None, str | None]:
    target = host_root / rel
    reject_reparse_chain(target)
    if target.exists() and not target.is_file():
        raise DispatchProfileError('ephemeral_worktree_unsupported_object')
    raw = target.read_bytes() if target.is_file() else None
    mode = (target.stat().st_mode & 0o777) if raw is not None else None
    sha = _mode_sha_token(mode, raw) if raw is not None and mode is not None else None
    return raw, mode, sha


def _commit_locked_write_set(host_root: Path, write_set: tuple[str, ...], changed_or_added: list[str],
                             deleted: list[str], staged_new: dict[str, tuple[bytes, int]],
                             host_pre_digests: dict[str, str | None]) -> dict | None:
    backups: dict[str, tuple[bytes, int] | None] = {}
    for rel in write_set:
        raw, mode, cur_sha = _live_host_digest(host_root, rel)
        if cur_sha != host_pre_digests.get(rel):
            return {'ok': False, 'applied': False,
                    'code': 'ephemeral_worktree_host_conflict', 'conflict_path': rel}
        backups[rel] = (raw, int(mode or 0o644)) if raw is not None else None
    touched: dict[str, tuple[tuple[bytes, int] | None, tuple[bytes, int] | None]] = {}
    try:
        for rel in changed_or_added:
            data, mode = staged_new[rel]
            if not _atomic_cas_replace_bytes(host_root, rel, host_pre_digests.get(rel), data, mode):
                rb_err = _restore_host_backups(host_root, touched)
                code = 'ephemeral_worktree_rollback_failed' if rb_err else 'ephemeral_worktree_host_conflict'
                return {'ok': False, 'applied': False, 'code': code, 'conflict_path': rel,
                        **({'rollback_failed_paths': rb_err} if rb_err else {})}
            touched[rel] = (backups.get(rel), (data, (host_root / rel).stat().st_mode & 0o777))
        for rel in deleted:
            if _live_host_digest(host_root, rel)[2] != host_pre_digests.get(rel):
                rb_err = _restore_host_backups(host_root, touched)
                code = 'ephemeral_worktree_rollback_failed' if rb_err else 'ephemeral_worktree_host_conflict'
                return {'ok': False, 'applied': False, 'code': code, 'conflict_path': rel,
                        **({'rollback_failed_paths': rb_err} if rb_err else {})}
            _unlink_host_file_preserving_mode_on_error(host_root / rel)
            touched[rel] = (backups.get(rel), None)
    except OSError as write_err:
        rb_err = _restore_host_backups(host_root, touched)
        if rb_err:
            return {'ok': False, 'applied': False, 'code': 'ephemeral_worktree_rollback_failed', 'rollback_failed_paths': rb_err, 'write_error': f'{type(write_err).__name__}:{write_err}'}
        raise
    except BaseException as err:
        rb_err = _restore_host_backups(host_root, touched)
        if rb_err:
            setattr(err, 'rollback_failed_paths', list(rb_err))
        raise
    return None


def _harvest_write_set(host_root: Path, worktree_top: Path, sub_prefix: str, write_set: tuple[str, ...],
                       baseline_digests: dict[str, str], baseline_specials: dict[str, str],
                       host_pre_digests: dict[str, str | None]) -> dict:
    repo_ws = tuple(f'{sub_prefix}/{p}' if sub_prefix else p for p in write_set)
    ws_map = dict(zip(repo_ws, write_set))
    to_proj = lambda rp: ws_map.get(rp) or (_strip_repo_subprefix(rp, sub_prefix) if sub_prefix else rp) or f'../{rp}'
    try:
        after_digests, after_specials = _snapshot_tree_state(worktree_top, repo_ws)
    except DispatchProfileError as err:
        return {'ok': False, 'applied': False, 'code': err.code}
    unsupported = [rel for rel, r_rel in zip(write_set, repo_ws)
                   if r_rel in after_specials or (worktree_top / r_rel).is_symlink()
                   or ((worktree_top / r_rel).exists() and not (worktree_top / r_rel).is_file())]
    unsupported += [p_rel for r_rel in sorted(set(baseline_specials) | set(after_specials))
                    if baseline_specials.get(r_rel) != after_specials.get(r_rel) and (p_rel := to_proj(r_rel)) not in unsupported]
    if unsupported:
        return {'ok': False, 'applied': False, 'code': 'ephemeral_worktree_unsupported_object', 'unsupported_paths': sorted(unsupported)}
    changed_repo = sorted(rp for rp, sha in after_digests.items() if baseline_digests.get(rp) != sha)
    deleted_repo = sorted(rp for rp in baseline_digests if rp not in after_digests)
    if any((worktree_top / rp).exists() or (worktree_top / rp).is_symlink() for rp in deleted_repo):
        return {'ok': False, 'applied': False, 'code': 'ephemeral_worktree_scan_failed'}
    outside = [to_proj(rp) for rp in sorted(set(changed_repo) | set(deleted_repo)) if rp not in ws_map]
    if outside:
        return {'ok': False, 'applied': False, 'code': 'ephemeral_worktree_writeset_violation', 'outside_paths': outside}
    changed_or_added, deleted = [ws_map[rp] for rp in changed_repo], [ws_map[rp] for rp in deleted_repo]
    staged_new = {ws_map[rp]: ((worktree_top / rp).read_bytes(), (worktree_top / rp).stat().st_mode & 0o777) for rp in changed_repo}
    lock_target = resolve_project_runtime_dir(host_root) / 'ephemeral-worktree'
    with locked_file(lock_target, lock_error_factory=lambda: DispatchProfileError('ephemeral_worktree_lock_failed')):
        from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
        try:
            repo_top, _rel = _resolve_git_repo_top(host_root)
            live_mode = load_effective_config(repo_top)['effective'].get('mode')
            if live_mode == 'active' and host_root.resolve() != repo_top.resolve() and (host_root / '.synodx' / 'project-config.json').is_file():
                live_mode = load_effective_config(host_root)['effective'].get('mode')
        except (DispatchProfileError, LayeredConfigError, OSError, ValueError):
            return {'ok': False, 'applied': False, 'code': 'config_unavailable'}
        if live_mode != 'active':
            return {'ok': False, 'applied': False, 'code': 'project_observe_only'}
        if (conflict := _commit_locked_write_set(host_root, write_set, changed_or_added, deleted, staged_new, host_pre_digests)) is not None:
            return conflict
    return {'ok': True, 'applied': True, 'applied_paths': changed_or_added, 'deleted_paths': deleted}


@contextlib.contextmanager
def open_ephemeral_worktree(project_root: Path, declared_write_set: Sequence[str] | None):
    """Create a detached temporary git worktree with dirty overlay and CAS harvest."""
    root = Path(project_root).resolve()
    write_set = tuple(dict.fromkeys(declared_write_set or ()))
    if not write_set:
        raise DispatchProfileError('ephemeral_worktree_writeset_required')
    if any('.git' in p.split('/') for p in write_set):
        raise DispatchProfileError('ephemeral_worktree_invalid_writeset_path')
    repo_top, sub_prefix = _resolve_git_repo_top(root)
    if subprocess.run(['git', '-C', str(repo_top), 'rev-parse', '--verify', 'HEAD^{commit}'],
                      capture_output=True, text=True, check=False).returncode != 0:
        raise DispatchProfileError('ephemeral_worktree_git_unavailable')
    host_pre_digests = {rel: _file_sha256_or_none(root, rel) for rel in write_set}
    repo_ws = tuple(f'{sub_prefix}/{p}' if sub_prefix else p for p in write_set)
    dirty_repo_paths = _dirty_host_paths(repo_top, repo_ws)
    with open_sandbox_lifecycle_lease(root) as lease_ctl:
        tmp_dir = Path(tempfile.mkdtemp(prefix='synodx-ephemeral-wt-'))
        worktree_top = tmp_dir / 'worktree'
        added, harvested, baseline_digests, baseline_specials, sb_proj = False, False, {}, {}, worktree_top
        try:
            if subprocess.run(['git', '-C', str(repo_top), 'worktree', 'add', '--detach', str(worktree_top), 'HEAD'],
                              capture_output=True, text=True, check=False).returncode != 0:
                raise DispatchProfileError('ephemeral_worktree_create_failed')
            added = True
            _overlay_dirty_files(repo_top, worktree_top, dirty_repo_paths)
            baseline_digests, baseline_specials = _snapshot_tree_state(worktree_top, repo_ws)
            lease_ctl['record_baseline'](worktree_top, repo_ws, baseline_digests, baseline_specials)
            sb_proj = (worktree_top / sub_prefix).resolve() if sub_prefix else worktree_top.resolve()

            def _harvest_and_mark() -> dict:
                nonlocal harvested
                res = _harvest_write_set(root, worktree_top, sub_prefix, write_set, baseline_digests, baseline_specials, host_pre_digests)
                if res.get('ok') is True:
                    harvested = True
                    lease_ctl['mark_harvested']()
                else:
                    res.update(lease_ctl['persist_recovery'](worktree_top, sb_proj, repo_ws, baseline_digests, baseline_specials, _snapshot_tree_state, str(res.get('code') or 'harvest_failed')))
                return res

            yield {'sandbox_root': sb_proj, 'write_set': list(write_set), 'harvest': _harvest_and_mark}
        finally:
            finalize_ephemeral_sandbox(
                repo_top, tmp_dir, worktree_top, added=added, harvested=harvested, lease_ctl=lease_ctl,
                teardown_args=(worktree_top, sb_proj, repo_ws, baseline_digests, baseline_specials, _snapshot_tree_state))
