"""Executor-profile capabilities: non_interactive, failure patterns, matching."""

import hashlib
import json  # noqa: F401 - callers patch profile_mod.json.dumps
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.dispatch.executor_profile_boundaries import CURRENT_ACP_ADAPTER_VERSION, CURRENT_ACP_MEDIATION_MECHANISM, _agent_profile_has_bypass_permission_mode, _has_auto_approve_marker, _has_forbidden_readonly_token, _parse_agent_profile_tools, _resolve_current_adapter_artifact_sha256, _validate_argv_policy_files, _validate_readonly_agent_profile, _validate_readonly_repo_boundary, _validate_readonly_settings_file, infer_work_approval_mode, resolve_host_hook_isolation, resolve_readonly_fs_mediation, resolve_sensitive_read_isolation, validate_host_hook_isolation, validate_readonly_tool_access, validate_work_approval_mode
from synodx.orchestration.dispatch.executor_profile_capabilities import _ATTACHMENT_DELIVERY_FIELDS, _ATTACHMENT_DELIVERY_POSITIVE_INTS, _MISSING, _VALID_EXECUTION_STYLES, _cap_values_equal, _extract_layer_capability_keys, _nonempty_str_or_missing, _normalize_attachment_delivery, _positive_int_or_missing, _resolved_capability_view, _role_fit_tuple, _validate_layer_capability_keys, resolve_executor_execution_style, resolve_executor_input_limits, resolve_executor_role_fit
from synodx.orchestration.dispatch.executor_profile_env_paths import _checked_policy_path, _effective_argv, _entry_blocked_env_keys, _entry_policy_env, _expand_policy_home, _expand_policy_path, _expand_policy_text, _expanded_policy_flag_value, _explicit_env_value, _explicit_home_override, _flag_value, _flag_values, _json_safe, _normalized_non_interactive, _policy_home_from_env, _policy_path_text, _raw_text, _resolved_policy_mode, _string_list, _stripped, _validate_external_policy_files, expand_policy_flag_argv
from synodx.orchestration.dispatch.executor_profile_primitives import _ALLOWED_AGENT_PROFILE_TOOLS, _AUTO_APPROVE_MARKERS, _CAPABILITY_KEY_GROUPS, _CONTRACT_CAPABILITY_KEYS, _FORBIDDEN_READONLY_SUBSTRINGS, _MODE_OVERRIDE_NAMES, _POLICY_PATH_FLAGS, _POLICY_VAR_RE, _RUNTIME_PLACEHOLDERS, _SUPPORTED, _TOOLS_LINE_RE, _UNKNOWN, _UNSUPPORTED, _YAML_ITEM_RE, DispatchProfileError, _has_runtime_placeholder, _merge_capability_boundary, _supports_mode, effective_entry, non_interactive_capability, semantic_failure_patterns, validate_mode_overrides
from synodx.orchestration.dispatch.executor_profile_resolution import FINGERPRINT_VERSION, _external_policy_digests, _hit, _mode_resolved_view, _model_of, _resolved_match, compute_executor_fingerprint, compute_executor_fingerprint_pair, compute_executor_fingerprint_v1, evaluate_semantic_state, has_permission_boundary_marker, legacy_v1_fingerprint_compatible, match_executor_profile, resolve_entry_for_mode, validate_executor_model_identity

_IGNORED_SNAPSHOT_CAP = 2048
_IGNORED_SNAPSHOT_MAX_FILES = 65536


def _run_git_bytes(root: Path, *args: str) -> tuple[int, bytes, str]:
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    try:
        proc = subprocess.run(
            ['git', '--no-optional-locks', *args],
            cwd=str(root), env=env, capture_output=True, timeout=runtime_timeout("GIT_WORKTREE"))
    except (OSError, subprocess.SubprocessError) as err:
        return -1, b'', str(err)
    return int(proc.returncode), proc.stdout or b'', (proc.stderr or b'').decode('utf-8', 'replace')


def _file_sha_strict(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _git_meta_files(base: Path, prefix: str) -> tuple[list[tuple[str, Path]], str | None]:
    found: list[tuple[str, Path]] = []
    for rel in ('config', 'packed-refs', 'info/exclude'):
        target = base / rel
        if target.is_file():
            found.append((f'{prefix}:{rel}', target))
    hooks_dir = base / 'hooks'
    if hooks_dir.is_dir():
        try:
            for item in sorted(hooks_dir.rglob('*')):
                if not item.is_file():
                    continue
                rel_posix = item.relative_to(base).as_posix()
                if rel_posix.startswith('synodx/') or '/synodx/' in rel_posix:
                    continue
                found.append((f'{prefix}:{rel_posix}', item))
        except OSError:
            return found, 'git_meta_io_error'
    return found, None


def _capture_git_meta_digest(root: Path) -> tuple[str | None, str | None]:
    rc1, out1, err1 = _run_git_bytes(root, 'rev-parse', '--git-dir')
    rc2, out2, err2 = _run_git_bytes(root, 'rev-parse', '--git-common-dir')
    if rc1 != 0 or rc2 != 0:
        return None, (err1 or err2 or 'git_dir_failed').strip()
    git_dir_raw = out1.decode('utf-8', 'replace').strip()
    common_dir_raw = out2.decode('utf-8', 'replace').strip()
    git_dir = Path(git_dir_raw) if Path(git_dir_raw).is_absolute() else root / git_dir_raw
    common_dir = (Path(common_dir_raw) if Path(common_dir_raw).is_absolute()
                  else root / common_dir_raw)
    git_items, err_g = _git_meta_files(git_dir, 'git_dir')
    common_items, err_c = _git_meta_files(common_dir, 'common_dir')
    if err_g or err_c:
        return None, err_g or err_c
    items = git_items + common_items
    items.sort(key=lambda pair: pair[0])
    digest = hashlib.sha256()
    for label, path in items:
        sha = _file_sha_strict(path)
        if sha is None:
            return None, 'git_meta_io_error'
        digest.update(label.encode('utf-8'))
        digest.update(b'\x00')
        digest.update(sha.encode('ascii'))
        digest.update(b'\n')
    return digest.hexdigest(), None


def _norm_rel(raw: str) -> str:
    text = raw.replace('\\', '/').strip()
    while text.startswith('./'):
        text = text[2:]
    return text.rstrip('/')


def _is_excluded_rel(rel: str, excludes: tuple[str, ...]) -> bool:
    if rel == '.git/synodx' or rel.startswith('.git/synodx/'):
        return True
    for excl in excludes:
        if rel == excl or rel.startswith(excl + '/'):
            return True
    return False


def _record_ignored_file(file_path: Path, file_rel: str,
                         ignored_entries: dict, state: dict) -> str | None:
    state['count'] += 1
    if state['count'] > _IGNORED_SNAPSHOT_MAX_FILES:
        return 'ignored_snapshot_incomplete'
    sha = _file_sha_strict(file_path)
    if sha is None:
        return 'ignored_snapshot_incomplete'
    try:
        f_mode = os.lstat(file_path).st_mode & 0o7777
    except OSError:
        return 'ignored_snapshot_incomplete'
    if state['count'] <= _IGNORED_SNAPSHOT_CAP:
        ignored_entries[file_rel] = ['file', sha, f_mode]
    else:
        state['overflow_hasher'].update(
            file_rel.encode('utf-8') + b'\x00' + f'{sha}:{f_mode:04o}'.encode('ascii') + b'\n')
        state['overflow_count'] += 1
    return None


def _collect_ignored_dir_files(root: Path, directory: Path,
                               ignored_entries: dict, state: dict,
                               excludes: tuple[str, ...] = ()) -> str | None:
    walk_failed = False

    def _on_walk_error(_err) -> None:
        nonlocal walk_failed
        walk_failed = True

    try:
        for dirpath, dirnames, filenames in os.walk(directory, onerror=_on_walk_error):
            if walk_failed:
                return 'ignored_snapshot_incomplete'
            base = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames
                if not _is_excluded_rel(
                    _norm_rel((base / d).relative_to(root).as_posix()), excludes
                )
            )
            filenames.sort()
            for fname in filenames:
                file_path = base / fname
                if not file_path.is_file():
                    continue
                file_rel = _norm_rel(file_path.relative_to(root).as_posix())
                if _is_excluded_rel(file_rel, excludes):
                    continue
                err = _record_ignored_file(file_path, file_rel, ignored_entries, state)
                if err is not None:
                    return err
    except OSError:
        return 'ignored_snapshot_incomplete'
    if walk_failed:
        return 'ignored_snapshot_incomplete'
    return None


def _parse_porcelain_status(root: Path, raw: bytes,
                            excludes: tuple[str, ...]) -> tuple[dict, dict | None, str | None]:
    entries: dict = {}
    ignored_entries: dict = {}
    state = {'count': 0, 'overflow_count': 0, 'overflow_hasher': hashlib.sha256()}
    snap_err: str | None = None
    ignored_failed = False
    entries_io_failed = False
    tokens = raw.split(b'\x00')
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            index += 1
            continue
        rec = token.decode('utf-8', 'replace')
        if len(rec) < 4:
            index += 1
            continue
        xy = rec[:2]
        rel = _norm_rel(rec[3:])
        index += 2 if ('R' in xy or 'C' in xy) else 1
        if not rel or _is_excluded_rel(rel, excludes):
            continue
        full = root / rel
        if xy == '!!':
            if not ignored_failed:
                err = None
                if full.is_file():
                    err = _record_ignored_file(full, rel, ignored_entries, state)
                elif full.is_dir():
                    err = _collect_ignored_dir_files(
                        root, full, ignored_entries, state, excludes)
                if err is not None:
                    ignored_failed = True
                    snap_err = snap_err or err
            continue
        is_file = full.is_file()
        f_mode = None
        if is_file or (full.exists() and not full.is_dir()):
            sha = _file_sha_strict(full)
            try:
                f_mode = os.lstat(full).st_mode & 0o7777
            except OSError:
                sha = None
            if sha is None:
                entries_io_failed = True
                snap_err = snap_err or 'snapshot_io_error'
                digest = 'io_error'
            else:
                digest = sha
        else:
            digest = ''
        entries[rel] = [xy, is_file, digest, f_mode]
    if ignored_failed:
        ignored_out = None
    else:
        if state['overflow_count'] > 0:
            ignored_entries['__overflow_digest__'] = [
                'overflow_sha256', state['overflow_count'],
                state['overflow_hasher'].hexdigest(),
            ]
        ignored_out = ignored_entries
    if entries_io_failed and snap_err is None:
        snap_err = 'snapshot_io_error'
    return entries, ignored_out, snap_err


def _resolve_git_excludes(root: Path, git_root: Path,
                          exclude_rel_paths) -> tuple[str, ...]:
    excludes: list[str] = []
    try:
        root_res = root.resolve()
        git_res = git_root.resolve()
    except OSError:
        root_res, git_res = root, git_root
    for raw in (exclude_rel_paths or ()):
        text = str(raw)
        norm = _norm_rel(text)
        if norm and norm not in excludes:
            excludes.append(norm)
        try:
            candidate = Path(text)
            if not candidate.is_absolute():
                candidate = root_res / candidate
            rel = _norm_rel(candidate.resolve().relative_to(git_res).as_posix())
            if rel and rel not in excludes:
                excludes.append(rel)
        except (OSError, ValueError):
            continue
    return tuple(excludes)


def capture_git_workspace_snapshot(repo_root, *, exclude_rel_paths=()) -> dict:
    """Capture a read-only Git workspace snapshot using --no-optional-locks."""
    root = Path(repo_root)
    if not root.exists():
        return {
            'is_git': False, 'ok': False, 'error': 'root_missing',
            'head_sha': None, 'staged_digest': None, 'git_meta_digest': None,
            'entries': None, 'ignored_entries': None,
        }
    rc_top, out_top, err_top = _run_git_bytes(root, 'rev-parse', '--show-toplevel')
    top_text = out_top.decode('utf-8', 'replace').strip() if rc_top == 0 else ''
    if rc_top != 0 or not top_text:
        if rc_top > 0 and 'not a git repository' in err_top.lower():
            return {
                'is_git': False, 'ok': True, 'error': None,
                'head_sha': None, 'staged_digest': None, 'git_meta_digest': None,
                'entries': None, 'ignored_entries': None,
            }
        return {
            'is_git': None, 'ok': False,
            'error': f'toplevel:{err_top.strip() or rc_top}',
            'head_sha': None, 'staged_digest': None, 'git_meta_digest': None,
            'entries': None, 'ignored_entries': None,
        }
    git_root = Path(top_text)
    ok = True
    errors: list[str] = []
    rc_head, out_head, err_head = _run_git_bytes(git_root, 'rev-parse', '--verify', 'HEAD')
    if rc_head == 0:
        head_sha = out_head.decode('utf-8', 'replace').strip() or None
    else:
        head_sha = None
        ok = False
        errors.append(f'head:{err_head.strip() or rc_head}')
    git_meta_digest, meta_err = _capture_git_meta_digest(git_root)
    if meta_err is not None:
        ok = False
        errors.append(f'meta:{meta_err}')
    rc_stage, out_stage, err_stage = _run_git_bytes(git_root, 'ls-files', '--stage', '-z')
    if rc_stage == 0:
        staged_digest = hashlib.sha256(out_stage).hexdigest()
    else:
        staged_digest = None
        ok = False
        errors.append(f'stage:{err_stage.strip() or rc_stage}')
    excludes = _resolve_git_excludes(root, git_root, exclude_rel_paths)
    tracked_modes_digest = None
    if rc_stage == 0:
        tm_h, tm_failed = hashlib.sha256(), False
        for rec in out_stage.split(b'\x00'):
            if not rec or b'\t' not in rec:
                continue
            rel = _norm_rel(rec.split(b'\t', 1)[1].decode('utf-8', 'replace'))
            if not rel or _is_excluded_rel(rel, excludes):
                continue
            try:
                tm_mode = os.lstat(git_root / rel).st_mode & 0o7777
            except FileNotFoundError:
                tm_mode = -1
            except OSError:
                tm_failed = True; break
            tm_h.update(f'{rel}\0{tm_mode:05o}\n'.encode('utf-8'))
        if tm_failed:
            ok = False; errors.append('tracked_modes_io_error')
        else:
            tracked_modes_digest = tm_h.hexdigest()
    rc_st, out_st, err_st = _run_git_bytes(
        git_root, 'status', '--porcelain=v1', '-z', '-uall', '--ignored=matching')
    if rc_st == 0:
        entries, ignored_entries, snap_err = _parse_porcelain_status(git_root, out_st, excludes)
        if snap_err is not None:
            ok = False
            errors.append(snap_err)
    else:
        entries, ignored_entries = None, None
        ok = False
        errors.append(f'status:{err_st.strip() or rc_st}')
    return {
        'is_git': True,
        'ok': ok,
        'error': '; '.join(errors) if errors else None,
        'head_sha': head_sha,
        'staged_digest': staged_digest,
        'tracked_modes_digest': tracked_modes_digest,
        'git_meta_digest': git_meta_digest,
        'entries': entries,
        'ignored_entries': ignored_entries,
    }


def _entries_confirmed_differ(before_entries, after_entries) -> bool:
    if not isinstance(before_entries, Mapping) or not isinstance(after_entries, Mapping):
        return False
    if set(before_entries.keys()) != set(after_entries.keys()):
        return True
    for rel, b_meta in before_entries.items():
        a_meta = after_entries[rel]
        if (not isinstance(b_meta, (list, tuple)) or len(b_meta) < 3
                or not isinstance(a_meta, (list, tuple)) or len(a_meta) < 3):
            if b_meta != a_meta:
                return True
            continue
        b_xy, b_is_file, b_sha = b_meta[0], b_meta[1], b_meta[2]
        a_xy, a_is_file, a_sha = a_meta[0], a_meta[1], a_meta[2]
        if b_xy != a_xy or b_is_file != a_is_file:
            return True
        if b_sha != 'io_error' and a_sha != 'io_error' and b_sha != a_sha:
            return True
        if len(b_meta) >= 4 and len(a_meta) >= 4 and b_meta[3] is not None and a_meta[3] is not None and b_meta[3] != a_meta[3]:
            return True
    return False


def snapshots_content_differ(before_snap, after_snap) -> bool:
    """Compare non-None content fields of two workspace snapshots, ignoring ok/error."""
    if not isinstance(before_snap, Mapping) or not isinstance(after_snap, Mapping):
        return False
    before_git = before_snap.get('is_git')
    after_git = after_snap.get('is_git')
    if (type(before_git) is bool and type(after_git) is bool
            and before_git != after_git):
        return True
    for key in ('head_sha', 'staged_digest', 'tracked_modes_digest', 'git_meta_digest', 'ignored_entries'):
        before_val = before_snap.get(key)
        after_val = after_snap.get(key)
        if before_val is not None and after_val is not None and before_val != after_val:
            return True
    return _entries_confirmed_differ(before_snap.get('entries'), after_snap.get('entries'))
