"""Executor-profile resolved capability declarations (execution style, roles, limits)."""

import hashlib
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.executor_profile_env_paths import _effective_argv, _entry_blocked_env_keys, _entry_policy_env, _flag_values
from synodx.orchestration.dispatch.executor_profile_primitives import DispatchProfileError, _CAPABILITY_KEY_GROUPS, _CONTRACT_CAPABILITY_KEYS, _is_verified_cpython_311_plus, _supports_mode, validate_mode_overrides
from synodx.runtime.execution.process_env_policy import fold_env_key, lookup_env_value, merge_process_env

_UNEXPANDED_SLOT_RE = re.compile(r'\{[A-Za-z_][A-Za-z0-9_]*\}')
_SAFE_PY_FLAGS = frozenset({'-B', '-u', '-s', '-S', '-I', '-P', '-E', '-O', '-OO'})
_SCRIPT_INTERPRETER_STEMS = frozenset({'python', 'python3', 'py', 'node', 'pwsh', 'powershell', 'bash', 'sh'})
_INLINE_SCRIPT_FLAGS = frozenset({'-c', '-e', '--eval', '-command', '-encodedcommand'})

_MISSING = object()
_VALID_EXECUTION_STYLES = frozenset({
    'packaged_context_only', 'packaged_context_patch_apply', 'interactive_tools',
})
_ATTACHMENT_DELIVERY_FIELDS = frozenset({
    'supported', 'default_mode', 'auto_offload_filename',
    'max_attachment_bytes', 'max_total_attachment_bytes', 'max_attachment_count',
})
_ATTACHMENT_DELIVERY_POSITIVE_INTS = (
    'max_attachment_bytes', 'max_total_attachment_bytes', 'max_attachment_count',
)


def _cap_values_equal(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if set(left) != set(right):
            return False
        return all(_cap_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return (len(left) == len(right)
                and all(_cap_values_equal(a, b) for a, b in zip(left, right)))
    return left == right


def _extract_layer_capability_keys(
    layer: Mapping, keys: Sequence[str], error_code: str,
) -> dict:
    if 'capability_boundary' in layer and not isinstance(layer.get('capability_boundary'), Mapping):
        raise DispatchProfileError('capability_boundary_invalid')
    boundary = layer.get('capability_boundary')
    boundary_map = boundary if isinstance(boundary, Mapping) else {}
    extracted = {}
    for key in keys:
        in_top = key in layer
        in_cb = key in boundary_map
        if in_top and in_cb:
            if not _cap_values_equal(layer[key], boundary_map[key]):
                raise DispatchProfileError(error_code)
            value = layer[key]
        elif in_top:
            value = layer[key]
        elif in_cb:
            value = boundary_map[key]
        else:
            continue
        if value is None:
            raise DispatchProfileError(error_code)
        extracted[key] = value
    return extracted


def _validate_layer_capability_keys(layer: Mapping) -> None:
    for keys, error_code in _CAPABILITY_KEY_GROUPS:
        _extract_layer_capability_keys(layer, keys, error_code)


def _resolved_capability_view(
    entry: Mapping,
    mode: str,
    keys: Sequence[str] = _CONTRACT_CAPABILITY_KEYS,
    error_code: str = 'capability_boundary_invalid',
) -> dict:
    """Return the mode-resolved capability view in strict layer priority order."""
    if not isinstance(entry, Mapping):
        return {}
    validate_mode_overrides(entry)
    if not _supports_mode(entry, mode):
        return {}
    merged = _extract_layer_capability_keys(entry, keys, error_code)
    overrides = entry.get('mode_overrides')
    mode_override = overrides.get(mode) if isinstance(overrides, Mapping) else None
    if isinstance(mode_override, Mapping):
        merged.update(
            _extract_layer_capability_keys(mode_override, keys, error_code))
    return merged


def _expand_mediation_env(ask_view: Mapping, project_root) -> dict | None:
    raw_env = _entry_policy_env(ask_view, mode='ask') or {}
    blocked = _entry_blocked_env_keys(ask_view, strict=True)
    slots = {
        '{mode}': 'ask',
        '{model}': str(ask_view.get('resolved_model') or ask_view.get('model_id') or ''),
        '{effort}': str(ask_view.get('resolved_effort') or ask_view.get('frozen_effort') or ask_view.get('effort') or ''),
    }
    if project_root is not None:
        slots['{project_root}'] = str(Path(project_root).resolve())
    expanded, seen_folded = {}, set()
    for key, val in raw_env.items():
        if not isinstance(key, str) or not isinstance(val, str):
            return None
        folded = fold_env_key(key)
        if folded in seen_folded:
            return None
        seen_folded.add(folded)
        rendered = val
        for tok, rep in slots.items():
            if tok in rendered:
                rendered = rendered.replace(tok, rep)
        if _UNEXPANDED_SLOT_RE.search(rendered):
            return None
        expanded[key] = rendered
    return merge_process_env(expanded, blocked_env_keys=blocked)


def _hash_synodx_pkg_tree(pkg_dir: Path) -> str | None:
    try:
        if pkg_dir.is_symlink() or not (pkg_dir / '__init__.py').is_file():
            return None
        py_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(pkg_dir, followlinks=False):
            base = Path(dirpath)
            if any((base / d).is_symlink() for d in dirnames):
                return None
            dirnames.sort()
            for fname in sorted(filenames):
                if not fname.endswith('.py'):
                    continue
                path = base / fname
                if path.is_symlink() or not path.is_file():
                    return None
                py_files.append(path)
        if not py_files:
            return None
        py_files.sort(key=lambda p: p.relative_to(pkg_dir).as_posix())
        hasher = hashlib.sha256()
        for path in py_files:
            rel = path.relative_to(pkg_dir).as_posix()
            fsha = hashlib.sha256(path.read_bytes()).hexdigest()
            hasher.update(rel.encode('utf-8') + b'\x00' + fsha.encode('ascii') + b'\n')
        return hasher.hexdigest()
    except OSError:
        return None


def _resolve_synodx_search_dir(flags: set[str], outer_env: Mapping, project_root) -> Path | None:
    isolated = '-I' in flags
    ignore_env = isolated or '-E' in flags
    safe_path = isolated or '-P' in flags or (
        not ignore_env and bool(lookup_env_value(outer_env, 'PYTHONSAFEPATH')))
    entries: list[str] = []
    if not safe_path:
        entries.append('')
    if not ignore_env:
        pypath = lookup_env_value(outer_env, 'PYTHONPATH')
        if pypath:
            entries.extend(pypath.split(os.pathsep))
    if not entries:
        return None
    root_path = Path(project_root).resolve() if project_root is not None else None
    for raw in entries:
        if raw == '':
            if root_path is None or not root_path.is_dir():
                return None
            cand = root_path
        else:
            cand = Path(raw)
            if not cand.is_absolute():
                if root_path is None:
                    return None
                cand = (root_path / cand).resolve()
            if not cand.is_dir() or cand.suffix.lower() in ('.zip', '.egg', '.whl'):
                return None
        if (cand / 'synodx.py').is_file():
            return None
        pkg = cand / 'synodx'
        if pkg.is_dir() and not pkg.is_symlink() and (pkg / '__init__.py').is_file():
            return pkg
    return None


def _resolve_backend_artifact_hashes(argv: Sequence[str], acp_idx: int, project_root) -> tuple[str, str] | None:
    try:
        sep = list(argv).index('--', acp_idx + 1)
    except ValueError:
        return None
    acp_args, backend = list(argv[acp_idx + 1:sep]), list(argv[sep + 1:])
    if not backend:
        return None
    ws_vals = _flag_values(acp_args, '--workspace')
    backend_cwd = Path(project_root).resolve() if project_root is not None else None
    if ws_vals:
        raw_ws = ws_vals[-1]
        if _UNEXPANDED_SLOT_RE.search(raw_ws):
            return None
        ws_path = Path(raw_ws)
        if not ws_path.is_absolute():
            if backend_cwd is None:
                return None
            ws_path = (backend_cwd / ws_path).resolve()
        backend_cwd = ws_path
    exe_path = Path(backend[0])
    if not exe_path.is_absolute() or not exe_path.is_file():
        return None
    try:
        exe_sha = hashlib.sha256(exe_path.read_bytes()).hexdigest()
    except OSError:
        return None
    target_sha = 'none'
    if exe_path.stem.lower() in _SCRIPT_INTERPRETER_STEMS:
        idx = 1
        while idx < len(backend) and backend[idx].startswith('-'):
            if backend[idx].lower() in _INLINE_SCRIPT_FLAGS:
                return None
            idx += 1
        if idx < len(backend):
            script = Path(backend[idx])
            if not script.is_absolute():
                if backend_cwd is None:
                    return None
                script = (backend_cwd / script).resolve()
            if not script.is_file():
                return None
            try:
                target_sha = hashlib.sha256(script.read_bytes()).hexdigest()
            except OSError:
                return None
    return exe_sha, target_sha


def _resolve_current_adapter_artifact_sha256(ask_view: Mapping, *, project_root=None) -> str | None:
    """Compute fail-closed artifact digest over Python interpreter + synodx/**/*.py + backend executable/script."""
    if not isinstance(ask_view, Mapping):
        return None
    argv = _effective_argv(ask_view)
    if len(argv) < 5:
        return None
    py_exe = Path(argv[0])
    if (not py_exe.is_absolute() or not py_exe.is_file()
            or not re.fullmatch(r'python(?:3(?:\.\d+)?)?w?', py_exe.stem.lower())):
        return None
    try:
        py_exe_sha = hashlib.sha256(py_exe.read_bytes()).hexdigest()
    except OSError:
        return None
    if not _is_verified_cpython_311_plus(py_exe, py_exe_sha):
        return None
    flags, idx = set(), 1
    while idx < len(argv) and argv[idx] != '-m':
        tok = argv[idx]
        if tok == '-X' and idx + 1 < len(argv):
            flags.add('-X')
            idx += 2
        elif tok in _SAFE_PY_FLAGS:
            flags.add(tok)
            idx += 1
        else:
            return None
    if idx + 1 >= len(argv) or argv[idx] != '-m' or argv[idx + 1] != 'synodx':
        return None
    try:
        acp_idx = list(argv).index('acp-exec', idx + 2)
    except ValueError:
        return None
    outer_env = _expand_mediation_env(ask_view, project_root)
    if outer_env is None:
        return None
    pkg_dir = _resolve_synodx_search_dir(flags, outer_env, project_root)
    pkg_sha = _hash_synodx_pkg_tree(pkg_dir) if pkg_dir is not None else None
    backend_hashes = _resolve_backend_artifact_hashes(argv, acp_idx, project_root)
    if not pkg_sha or backend_hashes is None:
        return None
    exe_sha, target_sha = backend_hashes
    body = f'python_exe={py_exe_sha}\nsynodx_pkg={pkg_sha}\nbackend_exe={exe_sha}\nbackend_target={target_sha}\n'
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def resolve_executor_execution_style(entry: Mapping, *, mode: str = 'ask') -> str:
    """Resolve the declared execution style fail-closed."""
    view = _resolved_capability_view(
        entry, mode, ('execution_style',), 'execution_style_invalid')
    style = view.get('execution_style', _MISSING)
    if style is _MISSING:
        return 'unspecified'
    if isinstance(style, str) and style in _VALID_EXECUTION_STYLES:
        return style
    raise DispatchProfileError('execution_style_invalid')


def _role_fit_tuple(value) -> tuple[str, ...]:
    if value is _MISSING:
        return ()
    if not isinstance(value, list):
        raise DispatchProfileError('executor_role_fit_invalid')
    result, seen = [], set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DispatchProfileError('executor_role_fit_invalid')
        role = item.strip()
        if role not in seen:
            seen.add(role)
            result.append(role)
    return tuple(result)


def resolve_executor_role_fit(entry: Mapping, *, mode: str = 'ask') -> dict:
    """Resolve declared recommended/excluded audit roles fail-closed."""
    view = _resolved_capability_view(
        entry, mode, ('recommended_roles', 'excluded_roles'),
        'executor_role_fit_invalid')
    return {
        'recommended_roles': _role_fit_tuple(
            view.get('recommended_roles', _MISSING)),
        'excluded_roles': _role_fit_tuple(
            view.get('excluded_roles', _MISSING)),
    }


def _positive_int_or_missing(value, code: str):
    if value is _MISSING:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise DispatchProfileError(code)
    return value


def _nonempty_str_or_missing(value, code: str):
    if value is _MISSING:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DispatchProfileError(code)
    return value.strip()


def _normalize_attachment_delivery(value) -> dict:
    code = 'executor_input_limits_invalid'
    delivery = {
        'supported': False, 'default_mode': None, 'auto_offload_filename': None,
        'max_attachment_bytes': None, 'max_total_attachment_bytes': None,
        'max_attachment_count': None,
    }
    if value is _MISSING:
        return delivery
    if not isinstance(value, Mapping) or set(value) - _ATTACHMENT_DELIVERY_FIELDS:
        raise DispatchProfileError(code)
    if 'supported' in value:
        if type(value['supported']) is not bool:
            raise DispatchProfileError(code)
        delivery['supported'] = value['supported']
    for key in ('default_mode', 'auto_offload_filename'):
        if key in value:
            delivery[key] = _nonempty_str_or_missing(value[key], code)
    for key in _ATTACHMENT_DELIVERY_POSITIVE_INTS:
        if key in value:
            delivery[key] = _positive_int_or_missing(value[key], code)
    return delivery


def resolve_executor_input_limits(entry: Mapping, *, mode: str = 'ask') -> dict:
    """Resolve declared input and attachment-delivery limits fail-closed."""
    code = 'executor_input_limits_invalid'
    view = _resolved_capability_view(
        entry, mode,
        ('max_input_chars', 'max_input_bytes', 'attachment_delivery'), code)
    return {
        'max_input_chars': _positive_int_or_missing(
            view.get('max_input_chars', _MISSING), code),
        'max_input_bytes': _positive_int_or_missing(
            view.get('max_input_bytes', _MISSING), code),
        'attachment_delivery': _normalize_attachment_delivery(
            view.get('attachment_delivery', _MISSING)),
    }
