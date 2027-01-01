"""Escalation workspace snapshot and write-set verification (Layer 4)."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, path_within_writeset
from synodx.orchestration.dispatch.dispatch_executor_profile import capture_git_workspace_snapshot


def _verify_git_head(work_dir: Path, *, run_subprocess=None):
    """Return the live HEAD commit of work_dir, or None when unavailable."""
    try:
        runner = subprocess.run if run_subprocess is None else run_subprocess
        proc = runner(
            ['git', 'rev-parse', 'HEAD'], cwd=str(work_dir),
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=runtime_timeout("GIT_WORKTREE"))
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or '').strip() or None


def _norm_escalation_path(raw) -> str:
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='replace')
    if not isinstance(raw, str):
        return ''
    text = raw.replace('\\', '/').strip()
    while text.startswith('./'):
        text = text[2:]
    return text.rstrip('/')


def _is_ephemeral_bytecode_cache_path(rel: str) -> bool:
    norm = _norm_escalation_path(rel)
    if not norm:
        return False
    parts = norm.split('/')
    return (len(parts) >= 2 and '__pycache__' in parts[:-1]
            and parts[-1].lower().endswith(('.pyc', '.pyo')))


def _git_capture_bytes(work_dir, *args, run_subprocess=None):
    try:
        runner = subprocess.run if run_subprocess is None else run_subprocess
        proc = runner(
            ['git', *args], cwd=str(work_dir), capture_output=True, timeout=runtime_timeout("GIT_MUTATE"))
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _parse_index_blobs(raw):
    result = {}
    for token in raw.split(b'\x00'):
        if not token:
            continue
        text = token.decode('utf-8', errors='replace')
        left, sep, path = text.partition('\t')
        parts = left.split()
        rel = _norm_escalation_path(path)
        if not sep or len(parts) < 2 or not rel:
            return None
        result[rel] = (parts[0], parts[1])
    return result


def _parse_rename_endpoints(raw) -> set[str]:
    tokens = raw.split(b'\x00')
    endpoints = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            index += 1
            continue
        record = token.decode('utf-8', errors='replace')
        if len(record) < 4:
            index += 1
            continue
        xy = record[:2]
        target = _norm_escalation_path(record[3:])
        if 'R' in xy or 'C' in xy:
            if target:
                endpoints.add(target)
            if index + 1 < len(tokens):
                source = _norm_escalation_path(tokens[index + 1])
                if source:
                    endpoints.add(source)
            index += 2
        else:
            index += 1
    return endpoints


def _capture_escalation_workspace_state(
    exec_root, *, run_subprocess=None, capture_snapshot_fn=None,
) -> dict:
    root = Path(exec_root)
    head = _verify_git_head(root, run_subprocess=run_subprocess)
    try:
        snap = (capture_snapshot_fn or capture_git_workspace_snapshot)(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'ok': False}
    if not head or not isinstance(snap, Mapping) or snap.get('ok') is not True:
        return {'ok': False}
    ls_raw = _git_capture_bytes(
        root, 'ls-files', '-s', '-z', run_subprocess=run_subprocess)
    status_raw = _git_capture_bytes(
        root, 'status', '--porcelain=v1', '-z', '-uall',
        run_subprocess=run_subprocess)
    if ls_raw is None or status_raw is None:
        return {'ok': False}
    index_blobs = _parse_index_blobs(ls_raw)
    if index_blobs is None:
        return {'ok': False}
    raw_ignored = snap.get('ignored_entries')
    ignored_entries = (dict(raw_ignored)
                       if isinstance(raw_ignored, Mapping) else {})
    try:
        overflow_count = int(snap.get('ignored_overflow_count') or 0)
    except (TypeError, ValueError):
        overflow_count = 1
    has_overflow = bool(
        snap.get('ignored_overflow') or overflow_count > 0
        or '__overflow_digest__' in ignored_entries
        or 'ignored_overflow' in ignored_entries)
    raw_entries = snap.get('entries')
    entries = dict(raw_entries) if isinstance(raw_entries, Mapping) else {}
    return {
        'ok': True,
        'head': head,
        'entries': entries,
        'index_blobs': index_blobs,
        'rename_endpoints': sorted(_parse_rename_endpoints(status_raw)),
        'ignored_entries': ignored_entries,
        'staged_digest': snap.get('staged_digest'),
        'has_ignored_overflow': has_overflow,
    }


def _commit_changed_paths(
    exec_root, old_head, new_head, *, run_subprocess=None,
):
    raw = _git_capture_bytes(
        exec_root, 'diff', '--name-status', '-z', old_head, new_head,
        run_subprocess=run_subprocess)
    if raw is None:
        return None
    tokens = raw.split(b'\x00')
    changed = set()
    index = 0
    while index < len(tokens):
        if not tokens[index]:
            index += 1
            continue
        status = tokens[index].decode('utf-8', errors='replace')
        index += 1
        if status and status[0] in ('R', 'C'):
            if index + 1 >= len(tokens):
                return None
            old = _norm_escalation_path(tokens[index])
            new = _norm_escalation_path(tokens[index + 1])
            if old:
                changed.add(old)
            if new:
                changed.add(new)
            index += 2
        else:
            if index >= len(tokens):
                return None
            path = _norm_escalation_path(tokens[index])
            if path:
                changed.add(path)
            index += 1
    return changed


def _dict_changed_paths(before, after) -> set[str]:
    left = before if isinstance(before, Mapping) else {}
    right = after if isinstance(after, Mapping) else {}
    changed = set()
    for key in set(left) | set(right):
        rel = _norm_escalation_path(key)
        if not rel:
            continue
        if key not in left or key not in right or left.get(key) != right.get(key):
            changed.add(rel)
    return changed


def _path_allowed_in_writeset(path, resolved_ws) -> bool:
    try:
        return bool(path_within_writeset(path, resolved_ws))
    except (ClaimConflictError, TypeError, ValueError):
        return False


def _escalation_hold(code: str, message: str, **extra) -> dict:
    hold = {'code': code, 'message': message, 'gaps': [code]}
    hold.update(extra)
    return hold


def _check_escalation_workspace(
    exec_root, baseline_state, after_state, resolved_ws, *,
    run_subprocess=None,
):
    if (not isinstance(baseline_state, Mapping)
            or baseline_state.get('ok') is not True):
        return _escalation_hold(
            'escalation_snapshot_unverifiable',
            'baseline workspace snapshot could not be verified'), set()
    if (not isinstance(after_state, Mapping)
            or after_state.get('ok') is not True):
        return _escalation_hold(
            'escalation_snapshot_unverifiable',
            'post-attempt workspace snapshot could not be verified'), set()
    if (baseline_state.get('has_ignored_overflow')
            or after_state.get('has_ignored_overflow')):
        return _escalation_hold(
            'escalation_snapshot_unverifiable',
            'ignored file snapshot overflow prevents write-set verification'), set()
    changed = set()
    base_head = baseline_state.get('head')
    after_head = after_state.get('head')
    if after_head != base_head:
        committed = _commit_changed_paths(
            exec_root, base_head, after_head,
            run_subprocess=run_subprocess)
        if committed is None:
            return _escalation_hold(
                'escalation_snapshot_unverifiable',
                'committed change diff could not be read'), set()
        changed |= committed
    changed |= _dict_changed_paths(
        baseline_state.get('entries'), after_state.get('entries'))
    changed |= _dict_changed_paths(
        baseline_state.get('index_blobs'), after_state.get('index_blobs'))
    changed |= (set(after_state.get('rename_endpoints') or ())
                - set(baseline_state.get('rename_endpoints') or ()))
    changed |= {
        p for p in _dict_changed_paths(
            baseline_state.get('ignored_entries'),
            after_state.get('ignored_entries'))
        if not _is_ephemeral_bytecode_cache_path(p)
    }
    changed = {p for p in (_norm_escalation_path(item) for item in changed) if p}
    if (baseline_state.get('staged_digest') != after_state.get('staged_digest')
            and not changed):
        return _escalation_hold(
            'escalation_snapshot_unverifiable',
            'staged digest changed without attributable paths'), set()
    if resolved_ws:
        offending = sorted(
            path for path in changed
            if not _path_allowed_in_writeset(path, resolved_ws))
        if offending:
            return _escalation_hold(
                'escalation_writeset_polluted',
                'escalation changed paths outside declared write set',
                polluted_paths=offending), changed
    return None, changed
