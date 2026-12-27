"""Worktree-partitioned live SSOT derived status projection and chained post-merge hook."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from . import paths
from .arch_layer_catalog import audit_architecture_catalog_and_imports
from .collaboration_doc_governance import DocGovernanceError
from .doc_hygiene_auditor import discover_default_doc_governance_policy_path
from .doc_truth_auditor import has_repository_roadmap_files, load_repository_roadmap_items
from .store_locked_json import atomic_write_json

DERIVED_PROJECTION_SCHEMA = 'synodx-status-projection/1'
HOOK_MARKER_BEGIN = '# >>> synodx post-merge projection hook >>>'
HOOK_MARKER_END = '# <<< synodx post-merge projection hook <<<'
USER_ORIG_DIRNAME = '.synodx-user-hooks'
USER_ORIG_SUFFIX = '.synodx-user-orig'
_HOOK_BASENAME = 'post-merge'
_PROJECTION_KEYS = (
    'architecture_layers', 'roadmap_projection', 'open_blockers',
    'multi_agent_collaboration',
)


class PostMergeProjectionHookError(ValueError):
    """Fail-closed error carrying a stable machine-readable ``code``."""

    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def worktree_identity(root: Path) -> dict:
    canon = paths.canonical_absolute(root)
    return {
        'worktree_root': canon,
        'worktree_key': hashlib.sha256(canon.encode('utf-8')).hexdigest()[:16],
    }


def default_derived_projection_dir(root: Path) -> Path:
    target = (paths.resolve_project_runtime_dir(root) / 'derived-status'
              / 'worktrees' / worktree_identity(root)['worktree_key'])
    paths.reject_reparse_chain(target)
    return target


def default_derived_projection_paths(root: Path) -> tuple[Path, Path]:
    base = default_derived_projection_dir(root)
    return base / 'status-projection.json', base / 'status-projection.md'


def _git_output(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ['git', '-C', str(root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode('utf-8-sig', 'replace').strip()


def _git_head(root: Path) -> str | None:
    return _git_output(root, 'rev-parse', 'HEAD') or None


def _git_info(root: Path) -> dict:
    head = _git_head(root)
    branch = _git_output(root, 'rev-parse', '--abbrev-ref', 'HEAD')
    return {
        'available': head is not None,
        'head': head or 'unknown',
        'branch': branch or 'unknown',
    }


def _architecture_summary(audit: Mapping) -> dict:
    return {
        'aligned': bool(audit.get('aligned')),
        'total_modules': int(audit.get('total_modules') or 0),
        'unmapped_count': len(audit.get('unmapped_modules') or ()),
        'dependency_violation_count': len(audit.get('dependency_violations') or ()),
    }


def _roadmap_projection(root: Path) -> tuple[list[dict], str | None]:
    if not has_repository_roadmap_files(root):
        return [], None
    try:
        items = load_repository_roadmap_items(root)
    except (OSError, DocGovernanceError) as err:
        return [], getattr(err, 'code', None) or str(err)
    return [dict(item, status='unknown') for item in items], None


def _doc_governance_projection(root: Path) -> dict:
    result = {'policy_path': None, 'bindings_path': None, 'documents': []}
    policy_path = discover_default_doc_governance_policy_path(root)
    if policy_path is None:
        return result
    try:
        rel = policy_path.relative_to(root).as_posix()
    except ValueError:
        rel = policy_path.name
    result['policy_path'] = rel
    try:
        policy = json.loads(policy_path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return result
    bindings_rel = policy.get('bindings_path') if isinstance(policy, dict) else None
    if not isinstance(bindings_rel, str) or not bindings_rel:
        return result
    result['bindings_path'] = bindings_rel
    result['documents'] = _governed_documents(root, bindings_rel)
    return result


def _governed_documents(root: Path, bindings_rel: str) -> list[dict]:
    documents = []
    try:
        bindings = json.loads((root / bindings_rel).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return documents
    if not isinstance(bindings, dict):
        return documents
    for row in bindings.get('documents') or ():
        if not isinstance(row, dict):
            continue
        rel = row.get('path')
        if not isinstance(rel, str) or not rel or Path(rel).is_absolute() or '..' in Path(rel).parts:
            continue
        target = root / rel
        sha = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        documents.append({'path': rel, 'sha256': sha})
    return documents


def _requests_summary(root: Path) -> dict:
    base = root / 'coordination' / 'requests'
    result = {'request_count': 0, 'result_count': 0,
              'archive_manifest_count': 0, 'recent_request_ids': []}
    if not base.is_dir():
        return result
    dirs = sorted((item for item in base.iterdir() if item.is_dir()),
                  key=lambda item: item.name)
    result['request_count'] = len(dirs)
    result['result_count'] = sum(1 for item in dirs if (item / 'result.md').is_file())
    result['archive_manifest_count'] = sum(
        1 for item in dirs if (item / 'archive-manifest.json').is_file())
    newest = sorted(dirs, key=lambda item: (item.stat().st_mtime_ns, item.name),
                    reverse=True)[:5]
    result['recent_request_ids'] = [item.name for item in newest]
    return result


def _digest_value(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'),
                     ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def build_live_status_projection(root: Path, *, recorded_at: str | None = None) -> dict:
    root = Path(root)
    identity = worktree_identity(root)
    audit = audit_architecture_catalog_and_imports(root)
    roadmap_items, roadmap_error = _roadmap_projection(root)
    projection = {
        'schema': DERIVED_PROJECTION_SCHEMA,
        'source': 'auto_ssot_derived',
        'recorded_at': recorded_at or datetime.now(timezone.utc).isoformat(),
        'worktree_root': identity['worktree_root'],
        'worktree_key': identity['worktree_key'],
        'git': _git_info(root),
        'architecture_layers': audit.get('layers', []),
        'architecture_summary': _architecture_summary(audit),
        'roadmap_projection': roadmap_items,
        'open_blockers': [],
        'open_blockers_status': 'unknown',
        'multi_agent_collaboration': {'status': 'unknown', 'source': 'auto_ssot_derived'},
        'doc_governance': _doc_governance_projection(root),
        'requests_summary': _requests_summary(root),
    }
    if roadmap_error is not None:
        projection['roadmap_error'] = roadmap_error
    projection['projection_digest'] = _digest_value(projection)
    return projection


def verify_derived_status_projection(root: Path, data: Mapping) -> dict:
    result = {'valid': False, 'fresh': False, 'freshness': 'invalid',
              'reason': 'unverified', 'expected_worktree_root': None,
              'expected_head': None}
    if not isinstance(data, Mapping):
        result['reason'] = 'not_mapping'
        return result
    expected = data.get('projection_digest')
    if data.get('schema') != DERIVED_PROJECTION_SCHEMA or not isinstance(expected, str):
        result['reason'] = 'schema_or_digest_missing'
        return result
    body = {key: value for key, value in data.items() if key != 'projection_digest'}
    if _digest_value(body) != expected:
        result['reason'] = 'digest_mismatch'
        return result
    if any(key not in data for key in _PROJECTION_KEYS):
        result['reason'] = 'missing_projection_keys'
        return result
    result['valid'] = True
    identity = worktree_identity(root)
    result['expected_worktree_root'] = identity['worktree_root']
    if data.get('worktree_root') != identity['worktree_root']:
        result['valid'] = False
        result['freshness'] = 'stale'
        result['reason'] = 'worktree_root_mismatch'
        return result
    recorded_git = data.get('git') if isinstance(data.get('git'), Mapping) else {}
    live_git = _git_info(root)
    result['expected_head'] = live_git['head'] if live_git['available'] else None
    if not live_git['available']:
        result['freshness'] = 'unknown'
        result['reason'] = 'git_head_unavailable'
        return result
    if (recorded_git.get('available') is not True
            or recorded_git.get('head') != live_git['head']):
        result['freshness'] = 'stale'
        result['reason'] = 'git_head_mismatch'
        return result
    result['fresh'] = True
    result['freshness'] = 'fresh'
    result['reason'] = 'ok'
    return result


def render_live_status_projection_markdown(projection: Mapping) -> str:
    git_info = projection.get('git') if isinstance(projection.get('git'), Mapping) else {}
    lines = [
        '# SynodX 派生状态投影（自动生成，请勿手改）',
        '',
        f"- 生成时间: {projection.get('recorded_at')}",
        f"- Schema: {projection.get('schema')}",
        f"- Git HEAD: {git_info.get('head', 'unknown')}",
        f"- Git 分支: {git_info.get('branch', 'unknown')}",
        f"- Worktree Key: {projection.get('worktree_key')}",
        f"- Projection Digest: {projection.get('projection_digest')}",
        '',
        '## 架构分层',
        '',
        '| layer_id | arch_layer | module_count |',
        '| --- | --- | --- |',
    ]
    for layer in projection.get('architecture_layers') or ():
        lines.append(f"| {layer.get('layer_id')} | {layer.get('arch_layer')} | "
                     f"{layer.get('module_count')} |")
    lines.extend(['', '## 路线图切片', '',
                  '| roadmap_item_id | work_ref | coverage | status |',
                  '| --- | --- | --- | --- |'])
    for item in projection.get('roadmap_projection') or ():
        lines.append(f"| {item.get('roadmap_item_id')} | {item.get('work_ref')} | "
                     f"{item.get('coverage')} | {item.get('status', 'unknown')} |")
    requests = projection.get('requests_summary') or {}
    lines.extend([
        '', '## 开放阻断', '',
        f"- open_blockers_status: {projection.get('open_blockers_status', 'unknown')}",
        '', '## 请求摘要', '',
        f"- 请求目录数: {requests.get('request_count', 0)}",
        f"- result.md 数: {requests.get('result_count', 0)}",
        f"- archive-manifest 数: {requests.get('archive_manifest_count', 0)}",
        f"- 最近请求: {', '.join(requests.get('recent_request_ids') or ()) or 'none'}",
        '',
    ])
    return '\n'.join(lines)


def _write_text_atomic(path: Path, text: str) -> None:
    target = Path(path).absolute()
    paths.reject_reparse_chain(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + '.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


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


def _hook_paths(root: Path) -> tuple[Path, Path]:
    hooks_dir = _resolve_git_hooks_dir(root)
    backup_path = hooks_dir / USER_ORIG_DIRNAME / _HOOK_BASENAME
    return hooks_dir / _HOOK_BASENAME, backup_path


def _legacy_backup_path(hook_path: Path) -> Path:
    return hook_path.parent / (_HOOK_BASENAME + USER_ORIG_SUFFIX)


def _reject_hook_paths(hook_path: Path, backup_path: Path) -> None:
    for path in (hook_path, backup_path.parent, backup_path,
                 _legacy_backup_path(hook_path)):
        paths.reject_reparse_chain(path)


def _is_managed_hook(text: str) -> bool:
    return HOOK_MARKER_BEGIN in text and HOOK_MARKER_END in text


def _has_managed_markers(text: str) -> bool:
    return HOOK_MARKER_BEGIN in text or HOOK_MARKER_END in text


def _is_strictly_managed_hook(text: str) -> bool:
    lines = text.splitlines()
    begin_indices = [
        idx for idx, line in enumerate(lines) if line == HOOK_MARKER_BEGIN]
    end_indices = [
        idx for idx, line in enumerate(lines) if line == HOOK_MARKER_END]
    if len(begin_indices) != 1 or len(end_indices) != 1:
        return False
    begin_idx, end_idx = begin_indices[0], end_indices[0]
    if begin_idx >= end_idx:
        return False
    for idx, line in enumerate(lines[:begin_idx]):
        if idx == 0 and line == '#!/bin/sh':
            continue
        if line.strip():
            return False
    return all(not line.strip() for line in lines[end_idx + 1:])


def _normalize_python_executable(python_executable: str | None) -> str:
    exe = python_executable or sys.executable
    return shlex.quote(str(Path(exe)).replace('\\', '/'))


def _managed_hook_script(python_executable: str | None, *, wrapped: bool) -> str:
    quoted = _normalize_python_executable(python_executable)
    lines = ['#!/bin/sh', HOOK_MARKER_BEGIN,
             '# Auto-managed by synodx; edits between markers may be overwritten.']
    if wrapped:
        orig = f'"$HOOK_DIR/{USER_ORIG_DIRNAME}/{_HOOK_BASENAME}"'
        lines.extend([
            'HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"',
            f'if [ -x {orig} ]; then',
            f'  {orig} "$@"',
            '  ORIG_RC=$?',
            'else',
            '  ORIG_RC=0',
            'fi',
        ])
    lines.extend([
        'REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"',
        f'{quoted} -B -m synodx docs hook run --root "$REPO_ROOT" --quiet || true',
    ])
    if wrapped:
        lines.append('exit "$ORIG_RC"')
    lines.extend([HOOK_MARKER_END, ''])
    return '\n'.join(lines)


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


def install_post_merge_hook(root: Path, *, python_executable: str | None = None) -> dict:
    root = Path(root)
    hook_path, backup_path = _hook_paths(root)
    _reject_hook_paths(hook_path, backup_path)
    legacy_path = _legacy_backup_path(hook_path)
    existing = hook_path.read_bytes() if hook_path.exists() else None
    text = existing.decode('utf-8-sig', 'replace') if existing is not None else ''
    strict = existing is not None and _is_strictly_managed_hook(text)
    has_markers = _has_managed_markers(text)
    has_backup = backup_path.exists()
    if existing is None and has_backup:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            'post-merge backup exists but the managed post-merge hook is missing')
    if legacy_path.exists() and not strict:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            'legacy post-merge backup exists alongside an unmanaged post-merge hook')
    if existing is not None and not strict and (has_markers or has_backup):
        raise PostMergeProjectionHookError(
            'hook_externally_modified_conflict',
            'post-merge hook was modified outside the managed marker block')
    wrap_existing = existing is not None and not strict
    wrapped = has_backup or wrap_existing
    hooks_dir = hook_path.parent
    hooks_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = _stage_managed_wrapper(
        hooks_dir, _managed_hook_script(python_executable, wrapped=wrapped))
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
        'status': 'installed', 'changed': True, 'hook_path': str(hook_path),
        'managed_block_installed': True, 'user_hook_backed_up': backup_path.exists(),
        'backup_path': str(backup_path),
    }


def uninstall_post_merge_hook(root: Path) -> dict:
    root = Path(root)
    hook_path, backup_path = _hook_paths(root)
    _reject_hook_paths(hook_path, backup_path)
    legacy_path = _legacy_backup_path(hook_path)
    hook_exists, backup_exists = hook_path.exists(), backup_path.exists()
    text = (hook_path.read_text(encoding='utf-8-sig', errors='replace')
            if hook_exists else '')
    strict = hook_exists and _is_strictly_managed_hook(text)
    has_markers = _has_managed_markers(text)
    base = {
        'hook_path': str(hook_path), 'backup_path': str(backup_path),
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
                'legacy post-merge backup exists alongside an unmanaged post-merge hook')
        return {**base, 'status': 'noop', 'changed': False, 'restored_user_hook': False}
    if legacy_path.exists() and not strict:
        raise PostMergeProjectionHookError(
            'existing_hook_backup_conflict',
            'legacy post-merge backup exists alongside an unmanaged post-merge hook')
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


def get_post_merge_hook_status(root: Path) -> dict:
    root = Path(root)
    hook_path, backup_path = _hook_paths(root)
    managed = hook_path.is_file() and _is_managed_hook(
        hook_path.read_text(encoding='utf-8-sig', errors='replace'))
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
        'hook_path': str(hook_path), 'hook_exists': hook_path.is_file(),
        'managed_block_installed': managed, 'user_hook_backed_up': backup_path.exists(),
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
