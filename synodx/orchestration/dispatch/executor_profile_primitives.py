"""Executor-profile primitives: capability constants and dispatch profile errors."""

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

_UNSUPPORTED = 'unsupported'
_SUPPORTED = 'supported'
_UNKNOWN = 'unknown'

_FORBIDDEN_READONLY_SUBSTRINGS = (
    '--dangerously-skip-permissions',
    '--dangerously-bypass-approvals-and-sandbox',
    '--always-approve',
    '--approve-for-me',
    '--yolo',
    'bypassPermissions',
    'bypass_permissions',
    'workspace-write',
    'danger-full-access',
    'approval_policy="never"',
    'approval_policy=never',
    '"yoloMode":true',
    '"yoloMode": true',
)
_AUTO_APPROVE_MARKERS = (
    'allow_all',
    'approval_policy="never"',
    'approval_policy=never',
    '--dangerously-skip-permissions',
    '--dangerously-bypass-approvals-and-sandbox',
    '--always-approve',
    '--approve-for-me',
    'bypassPermissions',
    'bypass_permissions',
    'yolo',
    'coop-work',
)
_ALLOWED_AGENT_PROFILE_TOOLS = frozenset({
    'read_file', 'list_dir', 'grep', 'glob', 'search', 'fetch',
})
_TOOLS_LINE_RE = re.compile(r'^\s*tools\s*:\s*(.*)$', re.IGNORECASE)
_YAML_ITEM_RE = re.compile(r'^\s*-\s+(.+?)\s*$')
_RUNTIME_PLACEHOLDERS = (
    '{prompt_file}', '{output_file}', '{project_root}',
    '{mode}', '{model}', '{prompt}', '{effort}', '{turn_dir}',
)
_POLICY_PATH_FLAGS = ('--settings', '--agent-profile')
_POLICY_VAR_RE = re.compile(
    r'\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)\}'
    r'|\$(?P<plain>[A-Za-z_][A-Za-z0-9_]*)'
    r'|%(?P<percent>[A-Za-z_][A-Za-z0-9_]*)%'
)


def _has_runtime_placeholder(raw: str) -> bool:
    return any(slot in raw for slot in _RUNTIME_PLACEHOLDERS)


class DispatchProfileError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def non_interactive_capability(entry: Mapping) -> dict:
    """Declare the profile's non-interactive capability.

    ``{"argv": [...]}`` appends the declared fragment; the string
    ``"unsupported"`` refuses non-interactive dispatch; a missing field stays
    ``unknown`` and never silently adds permission-loosening arguments.
    """
    raw = entry.get('non_interactive') if isinstance(entry, Mapping) else None
    if raw is None:
        return {'status': _UNKNOWN, 'argv': None}
    if isinstance(raw, str) and raw.strip() == _UNSUPPORTED:
        return {'status': _UNSUPPORTED, 'argv': None}
    if isinstance(raw, Mapping) and set(raw) <= {'argv'} \
            and isinstance(raw.get('argv'), list) \
            and all(isinstance(part, str) and part.strip() for part in raw['argv']) \
            and raw['argv']:
        return {'status': _SUPPORTED, 'argv': tuple(raw['argv'])}
    raise DispatchProfileError('non_interactive_invalid')


def semantic_failure_patterns(entry: Mapping) -> tuple:
    """Declared false-positive patterns (e.g. ``approval request failed``)."""
    raw = entry.get('semantic_failure_patterns') if isinstance(entry, Mapping) else None
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
            isinstance(item, str) and item.strip() for item in raw):
        raise DispatchProfileError('semantic_failure_patterns_invalid')
    return tuple(item for item in raw)


def effective_entry(entry: Mapping) -> tuple[dict, dict]:
    """Return the entry with the declared non_interactive argv applied.

    Unknown or unsupported declarations leave the argv untouched; the
    capability block is returned for the receipt. Re-applying an already
    applied entry is idempotent and never appends the fragment twice.
    """
    capability = non_interactive_capability(entry)
    chosen = dict(entry)
    if entry.get('_non_interactive_applied') is True:
        return chosen, capability
    if capability['argv'] is not None:
        chosen['argv_template'] = [*(entry.get('argv_template') or []),
                                    *capability['argv']]
        chosen['_non_interactive_applied'] = True
    return chosen, capability


def _supports_mode(entry: Mapping, mode: str) -> bool:
    modes = entry.get('modes', ('ask', 'work'))
    return isinstance(modes, (list, tuple)) and mode in modes


_MODE_OVERRIDE_NAMES = frozenset(("ask", "work"))
_CONTRACT_CAPABILITY_KEYS = (
    'execution_style', 'recommended_roles', 'excluded_roles',
    'max_input_chars', 'max_input_bytes', 'attachment_delivery',
)


def _merge_capability_boundary(base_cb, override_cb, mode_override: Mapping) -> dict | None:
    if isinstance(base_cb, Mapping) and isinstance(override_cb, Mapping):
        return {**base_cb, **override_cb}
    if isinstance(override_cb, Mapping):
        return dict(override_cb)
    if isinstance(base_cb, Mapping) and 'capability_boundary' not in mode_override:
        return dict(base_cb)
    return None


def validate_mode_overrides(entry: Mapping) -> None:
    """Fail closed on unknown mode keys or non-object override values."""
    if not isinstance(entry, Mapping) or "mode_overrides" not in entry:
        return
    overrides = entry.get("mode_overrides")
    if not isinstance(overrides, Mapping):
        raise DispatchProfileError("mode_overrides_invalid")
    for key, value in overrides.items():
        if key not in _MODE_OVERRIDE_NAMES or not isinstance(value, Mapping):
            raise DispatchProfileError("mode_overrides_invalid")


_CAPABILITY_KEY_GROUPS = (
    (('execution_style',), 'execution_style_invalid'),
    (('recommended_roles', 'excluded_roles'), 'executor_role_fit_invalid'),
    (('max_input_chars', 'max_input_bytes', 'attachment_delivery'), 'executor_input_limits_invalid'),
)
_INTERPRETER_VERIFY_CACHE: dict[tuple[str, str], bool] = {}


def _is_verified_cpython_311_plus(py_exe: Path, py_exe_sha: str) -> bool:
    """Verify `py_exe` IS the actual CPython >= 3.11 binary (fail-closed on forwarding shims/older/non-CPython)."""
    try:
        real_target = os.path.realpath(str(py_exe))
    except OSError:
        return False
    cache_key = (os.path.normcase(real_target), py_exe_sha)
    cached = _INTERPRETER_VERIFY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        self_real = os.path.realpath(sys.executable)
        if os.path.normcase(self_real) == cache_key[0]:
            ok = sys.implementation.name == 'cpython' and sys.version_info >= (3, 11)
            _INTERPRETER_VERIFY_CACHE[cache_key] = ok
            return ok
    except OSError:
        pass
    try:
        kwargs = {'capture_output': True, 'stdin': subprocess.DEVNULL, 'timeout': 5}
        if os.name == 'nt':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        probe = 'import json,os,sys;print(json.dumps([sys.implementation.name,sys.version_info[0],sys.version_info[1],os.path.realpath(sys.executable)]))'
        proc = subprocess.run([str(py_exe), '-I', '-c', probe], **kwargs)
        data = json.loads((proc.stdout or b'').decode('utf-8', 'replace').strip()) if proc.returncode == 0 else None
        ok = (
            isinstance(data, list) and len(data) == 4
            and data[0] == 'cpython'
            and type(data[1]) is int and type(data[2]) is int and (data[1], data[2]) >= (3, 11)
            and isinstance(data[3], str) and bool(data[3])
            and os.path.normcase(os.path.realpath(data[3])) == cache_key[0]
            and hashlib.sha256(Path(data[3]).read_bytes()).hexdigest() == py_exe_sha
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        ok = False
    _INTERPRETER_VERIFY_CACHE[cache_key] = ok
    return ok
