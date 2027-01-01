"""Extracted submodule ``post_merge_projection_helpers`` from ``post_merge_projection_hook.py``."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime import paths
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_hygiene_auditor import (
    discover_default_doc_governance_policy_path,
)
from synodx.interfaces.governance.doc_truth_auditor import (
    has_repository_roadmap_files,
    load_repository_roadmap_items,
)
from synodx.interfaces.governance.live_collaboration_summary import (
    summarize_live_multi_agent_collaboration,
)


DERIVED_PROJECTION_SCHEMA = 'synodx-status-projection/1'


HOOK_MARKER_BEGIN = '# >>> synodx post-merge projection hook >>>'


HOOK_MARKER_END = '# <<< synodx post-merge projection hook <<<'


POST_COMMIT_HOOK_MARKER_BEGIN = '# >>> synodx post-commit projection hook >>>'


POST_COMMIT_HOOK_MARKER_END = '# <<< synodx post-commit projection hook <<<'


MANAGED_HOOK_NAMES = ('post-merge', 'post-commit')


_HOOK_MARKERS = {
    'post-merge': (HOOK_MARKER_BEGIN, HOOK_MARKER_END),
    'post-commit': (POST_COMMIT_HOOK_MARKER_BEGIN, POST_COMMIT_HOOK_MARKER_END),
}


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
            timeout=runtime_timeout("GIT_METADATA"), check=False,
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
        'multi_agent_collaboration': summarize_live_multi_agent_collaboration(root),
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


def _validate_hook_name(hook_name: str) -> str:
    if hook_name not in MANAGED_HOOK_NAMES:
        raise PostMergeProjectionHookError(
            'invalid_hook_name', f'unsupported projection hook: {hook_name}')
    return hook_name


def _is_managed_hook(text: str, hook_name: str = _HOOK_BASENAME) -> bool:
    begin, end = _HOOK_MARKERS[_validate_hook_name(hook_name)]
    return begin in text and end in text


def _has_managed_markers(text: str, hook_name: str = _HOOK_BASENAME) -> bool:
    begin, end = _HOOK_MARKERS[_validate_hook_name(hook_name)]
    return begin in text or end in text


def _is_strictly_managed_hook(text: str, hook_name: str = _HOOK_BASENAME) -> bool:
    begin, end = _HOOK_MARKERS[_validate_hook_name(hook_name)]
    lines = text.splitlines()
    b_idx = [idx for idx, line in enumerate(lines) if line == begin]
    e_idx = [idx for idx, line in enumerate(lines) if line == end]
    if len(b_idx) != 1 or len(e_idx) != 1 or b_idx[0] >= e_idx[0]:
        return False
    prefix_ok = all((idx == 0 and line == '#!/bin/sh') or not line.strip()
                    for idx, line in enumerate(lines[:b_idx[0]]))
    return prefix_ok and all(not line.strip() for line in lines[e_idx[0] + 1:])


def _normalize_python_executable(python_executable: str | None) -> str:
    return shlex.quote(str(Path(python_executable or sys.executable)).replace('\\', '/'))


def _managed_hook_script(python_executable: str | None, *, wrapped: bool,
                         hook_name: str = _HOOK_BASENAME) -> str:
    name = _validate_hook_name(hook_name)
    begin, end = _HOOK_MARKERS[name]
    quoted = _normalize_python_executable(python_executable)
    lines = ['#!/bin/sh', begin,
             '# Auto-managed by synodx; edits between markers may be overwritten.']
    if wrapped:
        orig = f'"$HOOK_DIR/{USER_ORIG_DIRNAME}/{name}"'
        lines.extend([
            'HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"',
            f'if [ -x {orig} ]; then', f'  {orig} "$@"', '  ORIG_RC=$?',
            'else', '  ORIG_RC=0', 'fi',
        ])
    lines.extend([
        'REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"',
        f'{quoted} -B -m synodx docs hook run --root "$REPO_ROOT" --quiet || true',
    ])
    if wrapped:
        lines.append('exit "$ORIG_RC"')
    lines.extend([end, ''])
    return '\n'.join(lines)
