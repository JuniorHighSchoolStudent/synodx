"""Worktree-partitioned live SSOT derived status projection and chained post-merge hook."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime import paths
from synodx.storage.ledgers.store_locked_json import atomic_write_json

from synodx.interfaces.governance.post_merge_projection_helpers import (
    HOOK_MARKER_BEGIN,
    HOOK_MARKER_END,
    MANAGED_HOOK_NAMES,
    POST_COMMIT_HOOK_MARKER_BEGIN,
    POST_COMMIT_HOOK_MARKER_END,
    PostMergeProjectionHookError,
    USER_ORIG_DIRNAME,
    USER_ORIG_SUFFIX,
    _HOOK_BASENAME,
    _HOOK_MARKERS,
    _git_output,
    _has_managed_markers,
    _is_managed_hook,
    _is_strictly_managed_hook,
    _managed_hook_script,
    _normalize_python_executable,
    _validate_hook_name,
    _write_text_atomic,
    build_live_status_projection,
    default_derived_projection_dir,
    default_derived_projection_paths,
    render_live_status_projection_markdown,
    verify_derived_status_projection,
    worktree_identity,
    DERIVED_PROJECTION_SCHEMA,
)

from synodx.interfaces.governance import (
    post_merge_projection_helpers as _post_merge_projection_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def sync_live_status_projection(root: Path, *, output_json: Path | None = None,
                                output_md: Path | None = None,
                                recorded_at: str | None = None) -> dict:
    root = Path(root)
    projection = build_live_status_projection(root, recorded_at=recorded_at)
    markdown = render_live_status_projection_markdown(projection)
    if output_json is None or output_md is None:
        default_json, default_md = default_derived_projection_paths(root)
        output_json = output_json if output_json is not None else default_json
        output_md = output_md if output_md is not None else default_md
    atomic_write_json(Path(output_json), projection)
    _write_text_atomic(Path(output_md), markdown)
    return {
        'status': 'ok',
        'projection_json_path': str(output_json),
        'projection_md_path': str(output_md),
        'projection': projection,
        'markdown': markdown,
    }


def _resolve_git_hooks_dir(root: Path) -> Path:
    out = _git_output(root, 'rev-parse', '--git-path', 'hooks')
    if not out:
        raise PostMergeProjectionHookError(
            'not_a_git_repository', 'git rev-parse --git-path hooks failed')
    path = Path(out.splitlines()[0].strip())
    if not path.is_absolute():
        path = Path(root) / path
    paths.reject_reparse_chain(path)
    return path


def _hook_paths(root: Path, hook_name: str = _HOOK_BASENAME) -> tuple[Path, Path]:
    name = _validate_hook_name(hook_name)
    hooks_dir = _resolve_git_hooks_dir(root)
    backup_path = hooks_dir / USER_ORIG_DIRNAME / name
    return hooks_dir / name, backup_path


def _legacy_backup_path(hook_path: Path, hook_name: str | None = None) -> Path:
    name = hook_path.name if hook_name is None else _validate_hook_name(hook_name)
    return hook_path.parent / (name + USER_ORIG_SUFFIX)


def _reject_hook_paths(hook_path: Path, backup_path: Path) -> None:
    for path in (hook_path, backup_path.parent, backup_path,
                 _legacy_backup_path(hook_path)):
        paths.reject_reparse_chain(path)


def _chmod_executable(path: Path) -> None:
    try:
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass


def _remove_empty_dir(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError:
        pass


def _stage_managed_wrapper(hooks_dir: Path, script: str) -> Path:
    handle = tempfile.NamedTemporaryFile(
        dir=hooks_dir, prefix='.synodx-hook-', suffix='.tmp', delete=False)
    tmp_path = Path(handle.name)
    try:
        with handle:
            handle.write(script.encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o755)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return tmp_path


def _publish_managed_wrapper(hook_path: Path, backup_path: Path, tmp_path: Path,
                             *, wrap_existing: bool) -> None:
    backup_dir = backup_path.parent
    moved_original = False
    if wrap_existing:
        backup_dir.mkdir(exist_ok=True)
        os.replace(hook_path, backup_path)
        moved_original = True
    try:
        os.replace(tmp_path, hook_path)
    except OSError:
        try:
            if moved_original:
                os.replace(backup_path, hook_path)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            if moved_original:
                _remove_empty_dir(backup_dir)
        raise


def install_projection_hook(root: Path, *, hook_name: str = _HOOK_BASENAME,
                            python_executable: str | None = None) -> dict:
    name = _validate_hook_name(hook_name)
    root = Path(root)
    hook_path, backup_path = _hook_paths(root, name)
    _reject_hook_paths(hook_path, backup_path)
    legacy_path = _legacy_backup_path(hook_path, name)
    existing = hook_path.read_bytes() if hook_path.exists() else None
    text = existing.decode('utf-8-sig', 'replace') if existing is not None else ''
    strict = existing is not None and _is_strictly_managed_hook(text, name)
    has_markers = _has_managed_markers(text, name)
    has_backup = backup_path.exists()
    if existing is None and has_backup:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            f'{name} backup exists but the managed {name} hook is missing')
    if legacy_path.exists() and not strict:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            f'legacy {name} backup exists alongside an unmanaged {name} hook')
    if existing is not None and not strict and (has_markers or has_backup):
        raise PostMergeProjectionHookError(
            'hook_externally_modified_conflict',
            f'{name} hook was modified outside the managed marker block')
    wrap_existing = existing is not None and not strict
    wrapped = has_backup or wrap_existing
    hooks_dir = hook_path.parent
    hooks_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = _stage_managed_wrapper(
        hooks_dir, _managed_hook_script(python_executable, wrapped=wrapped, hook_name=name))
    try:
        _publish_managed_wrapper(
            hook_path, backup_path, tmp_path, wrap_existing=wrap_existing)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    _chmod_executable(hook_path)
    return {
        'status': 'installed', 'changed': True, 'hook_name': name,
        'hook_path': str(hook_path), 'managed_block_installed': True,
        'user_hook_backed_up': backup_path.exists(), 'backup_path': str(backup_path),
    }


def install_post_merge_hook(root: Path, *, python_executable: str | None = None) -> dict:
    return install_projection_hook(root, hook_name='post-merge', python_executable=python_executable)


def install_post_commit_hook(root: Path, *, python_executable: str | None = None) -> dict:
    return install_projection_hook(root, hook_name='post-commit', python_executable=python_executable)


def install_all_projection_hooks(root: Path, *, python_executable: str | None = None) -> dict:
    hooks = {name: install_projection_hook(root, hook_name=name, python_executable=python_executable)
             for name in MANAGED_HOOK_NAMES}
    return {'status': 'installed', 'changed': True, 'hooks': hooks}


def uninstall_projection_hook(root: Path, *, hook_name: str = _HOOK_BASENAME) -> dict:
    name = _validate_hook_name(hook_name)
    root = Path(root)
    hook_path, backup_path = _hook_paths(root, name)
    _reject_hook_paths(hook_path, backup_path)
    legacy_path = _legacy_backup_path(hook_path, name)
    hook_exists, backup_exists = hook_path.exists(), backup_path.exists()
    text = (hook_path.read_text(encoding='utf-8-sig', errors='replace')
            if hook_exists else '')
    strict = hook_exists and _is_strictly_managed_hook(text, name)
    has_markers = _has_managed_markers(text, name)
    base = {
        'hook_name': name, 'hook_path': str(hook_path), 'backup_path': str(backup_path),
        'managed_block_installed': strict, 'user_hook_backed_up': backup_exists,
    }
    if hook_exists and not strict:
        if has_markers or backup_exists:
            raise PostMergeProjectionHookError(
                'hook_externally_modified_conflict',
                'managed hook was modified outside the managed marker block')
        if legacy_path.exists():
            raise PostMergeProjectionHookError(
                'existing_hook_backup_conflict',
                f'legacy {name} backup exists alongside an unmanaged {name} hook')
        return {**base, 'status': 'noop', 'changed': False, 'restored_user_hook': False}
    if legacy_path.exists() and not strict:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            f'legacy {name} backup exists alongside an unmanaged {name} hook')
    if (strict or not hook_exists) and backup_exists:
        os.replace(backup_path, hook_path)
        _remove_empty_dir(backup_path.parent)
        return {**base, 'status': 'uninstalled', 'changed': True,
                'restored_user_hook': True, 'managed_block_installed': False,
                'user_hook_backed_up': False}
    if strict:
        hook_path.unlink()
        return {**base, 'status': 'uninstalled', 'changed': True,
                'restored_user_hook': False, 'managed_block_installed': False}
    return {**base, 'status': 'noop', 'changed': False, 'restored_user_hook': False}


def uninstall_post_merge_hook(root: Path) -> dict:
    return uninstall_projection_hook(root, hook_name='post-merge')


def uninstall_post_commit_hook(root: Path) -> dict:
    return uninstall_projection_hook(root, hook_name='post-commit')


def uninstall_all_projection_hooks(root: Path) -> dict:
    hooks = {name: uninstall_projection_hook(root, hook_name=name)
             for name in MANAGED_HOOK_NAMES}
    changed = any(item.get('changed') for item in hooks.values())
    return {'status': 'uninstalled' if changed else 'noop', 'changed': changed, 'hooks': hooks}


def _single_hook_status(root: Path, hook_name: str) -> dict:
    hook_path, backup_path = _hook_paths(root, hook_name)
    managed = hook_path.is_file() and _is_managed_hook(
        hook_path.read_text(encoding='utf-8-sig', errors='replace'), hook_name)
    return {
        'hook_name': hook_name, 'hook_path': str(hook_path),
        'hook_exists': hook_path.is_file(), 'managed_block_installed': managed,
        'user_hook_backed_up': backup_path.exists(),
    }


def get_post_merge_hook_status(root: Path) -> dict:
    root = Path(root)
    hooks = {name: _single_hook_status(root, name) for name in MANAGED_HOOK_NAMES}
    pm = hooks['post-merge']
    json_path, md_path = default_derived_projection_paths(root)
    verification, recorded_at, head = None, None, None
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            verification = verify_derived_status_projection(root, data)
            recorded_at = data.get('recorded_at')
            git_info = data.get('git') if isinstance(data.get('git'), Mapping) else {}
            head = git_info.get('head')
    return {
        'hook_path': pm['hook_path'], 'hook_exists': pm['hook_exists'],
        'managed_block_installed': pm['managed_block_installed'],
        'user_hook_backed_up': pm['user_hook_backed_up'],
        'post_commit': hooks['post-commit'], 'hooks': hooks,
        'worktree_key': worktree_identity(root)['worktree_key'],
        'projection_json_path': str(json_path), 'projection_json_exists': json_path.is_file(),
        'projection_md_path': str(md_path), 'projection_md_exists': md_path.is_file(),
        'projection_verification': verification,
        'last_projection_recorded_at': recorded_at, 'last_projection_head': head,
    }


def _append_hook_log(log_dir: Path, entry: Mapping) -> None:
    try:
        target = Path(log_dir)
        paths.reject_reparse_chain(target)
        target.mkdir(parents=True, exist_ok=True)
        with (target / 'post-merge-hook.log').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    except (OSError, ValueError):
        pass


def run_post_merge_projection_hook(root: Path, *, output_json: Path | None = None,
                                   output_md: Path | None = None,
                                   recorded_at: str | None = None) -> dict:
    root = Path(root)
    log_dir = default_derived_projection_dir(root)
    try:
        result = sync_live_status_projection(
            root, output_json=output_json, output_md=output_md, recorded_at=recorded_at)
        projection = result['projection']
        git_info = projection.get('git') if isinstance(projection.get('git'), Mapping) else {}
        _append_hook_log(log_dir, {
            'status': 'ok', 'recorded_at': projection.get('recorded_at'),
            'git_head': git_info.get('head', 'unknown'),
        })
        return result
    except Exception as error:
        code = getattr(error, 'code', None) or type(error).__name__
        message = str(error)
        _append_hook_log(log_dir, {'status': 'error', 'code': code, 'message': message})
        return {'status': 'error', 'code': code, 'message': message}


install_facade_bridge(__name__, (_post_merge_projection_helpers,))
