"""Python-path and interpreter argv helpers for executor probes."""

import inspect
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_executor_render import validate_executor_env
from synodx.runtime.execution.process_env_policy import fold_env_key, validate_blocked_env_keys

_PYTHON_EXE_SUFFIX_RE = re.compile(r'\.(?:exe|cmd|bat)$', re.IGNORECASE)
_PYTHON_NAME_RE = re.compile(r'^py(?:thon(?:w)?(?:\d+(?:\.\d+)*)?)?$', re.IGNORECASE)
_PY_VERSION_RE = re.compile(r'^-\d+(?:\.\d+)?(?:-(?:32|64))?$')
_TERMINATING_PY_FLAGS = frozenset((
    '-h', '-V', '--help', '--version', '-?', '--help-env',
    '--help-xoptions', '--help-all',
))
_PY_SINGLE_ARG_FLAGS = frozenset(('-W', '-X', '--check-hash-based-pycs'))
_PY_NO_ARG_CHARS = frozenset('BEIObdiqsuvPxS')


def _strip_python_exe_suffix(name: str) -> str:
    return _PYTHON_EXE_SUFFIX_RE.sub('', name)


def _is_python_executable(token: str) -> bool:
    if not isinstance(token, str) or not token:
        return False
    base = _strip_python_exe_suffix(os.path.basename(token))
    if _PYTHON_NAME_RE.fullmatch(base) is not None:
        return True
    own = _strip_python_exe_suffix(os.path.basename(sys.executable))
    return bool(own) and base.lower() == own.lower()


def _is_synodx_module_argv(argv) -> bool:
    if not (isinstance(argv, (list, tuple)) and len(argv) >= 2
            and all(isinstance(t, str) for t in argv)
            and _is_python_executable(argv[0])):
        return False
    i = 1
    base = _strip_python_exe_suffix(os.path.basename(argv[0])).lower()
    if (base == 'py' and i < len(argv)
            and _PY_VERSION_RE.fullmatch(argv[i]) is not None):
        i += 1
    while i < len(argv):
        tok = argv[i]
        if tok in _TERMINATING_PY_FLAGS:
            return False
        if tok == '-m':
            return (i + 1 < len(argv)
                    and (argv[i + 1] == 'synodx'
                         or argv[i + 1].startswith('synodx.')))
        if tok.startswith('-m') and len(tok) > 2:
            target = tok[2:]
            return target == 'synodx' or target.startswith('synodx.')
        if tok in _PY_SINGLE_ARG_FLAGS:
            if i + 1 >= len(argv):
                return False
            i += 2
            continue
        if tok.startswith(('-W', '-X', '--check-hash-based-pycs=')):
            i += 1
            continue
        if (tok.startswith('-') and not tok.startswith('--')
                and len(tok) > 1
                and all(ch in _PY_NO_ARG_CHARS for ch in tok[1:])):
            i += 1
            continue
        return False
    return False


def _with_probe_pythonpath_impl(entry: Mapping, *,
                                fold_env_key_fn=fold_env_key) -> dict:
    copied = dict(entry)
    if not _is_synodx_module_argv(copied.get('argv_template')):
        return copied
    raw_blocked = copied.get('blocked_env_keys')
    if raw_blocked is None:
        blocked_tuple = ()
    else:
        try:
            blocked_tuple = validate_blocked_env_keys(raw_blocked)
        except (ValueError, TypeError):
            return copied
    blocked_lower = {k.lower() for k in blocked_tuple}
    if 'env' not in copied:
        new_env = {}
    else:
        try:
            validated_env = validate_executor_env(copied['env'])
        except (ValueError, TypeError):
            return copied
        new_env = dict(validated_env)
    pp_fold = fold_env_key_fn('PYTHONPATH')
    if 'pythonpath' not in blocked_lower:
        from synodx import REPO_ROOT
        pkg_root = str(REPO_ROOT)
        pp_key, existing = None, None
        for key, val in new_env.items():
            if fold_env_key_fn(key) == pp_fold:
                pp_key, existing = key, val
                break
        if pp_key is None:
            pp_key = 'PYTHONPATH'
            for key, val in os.environ.items():
                if fold_env_key_fn(key) == pp_fold:
                    existing = val
                    break
        parts = [pkg_root]
        seen = {os.path.normcase(os.path.normpath(pkg_root))}
        for seg in (existing or '').split(os.pathsep):
            if not seg.strip():
                continue
            norm = os.path.normcase(os.path.normpath(seg))
            if norm in seen:
                continue
            seen.add(norm)
            parts.append(seg)
        new_env[pp_key] = os.pathsep.join(parts)
    if 'pythondontwritebytecode' not in blocked_lower:
        bcb_fold = fold_env_key_fn('PYTHONDONTWRITEBYTECODE')
        has_bcb = (any(fold_env_key_fn(k) == bcb_fold for k in new_env)
                   or any(fold_env_key_fn(k) == bcb_fold for k in os.environ))
        if not has_bcb:
            new_env['PYTHONDONTWRITEBYTECODE'] = '1'
    if (('env' not in copied and new_env)
            or ('env' in copied and new_env != copied['env'])):
        copied['env'] = new_env
    return copied


def _accepts_keyword(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD
               for param in params.values())
