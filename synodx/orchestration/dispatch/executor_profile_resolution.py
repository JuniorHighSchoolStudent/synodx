"""Executor-profile resolution: mode overlays, matching, and fingerprints."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.execution.process_env_policy import validate_blocked_env_keys
from synodx.orchestration.dispatch.executor_profile_capabilities import _validate_layer_capability_keys
from synodx.orchestration.dispatch.executor_profile_env_paths import _effective_argv, _entry_blocked_env_keys, _entry_policy_env, _flag_values, _json_safe, _normalized_non_interactive, _policy_path_text, _raw_text, _resolved_policy_mode, _string_list, _stripped
from synodx.orchestration.dispatch.executor_profile_primitives import DispatchProfileError, _CONTRACT_CAPABILITY_KEYS, _has_runtime_placeholder, _merge_capability_boundary, _supports_mode, validate_mode_overrides


def has_permission_boundary_marker(entry: Mapping | None, *,
                                   mode: str | None = None) -> bool:
    """Return True when the profile declares a permission boundary or external policy."""
    if not isinstance(entry, Mapping):
        return False
    view = (resolve_entry_for_mode(entry, mode) or entry) if mode is not None else entry
    if (entry.get('external_policy_files') is not None
            or view.get('external_policy_files') is not None):
        return True
    argv = _effective_argv(view)
    if _flag_values(argv, '--settings') or _flag_values(argv, '--agent-profile'):
        return True
    cb = view.get('capability_boundary')
    if cb is not None:
        return not isinstance(cb, Mapping) or bool(set(cb.keys()) - {'execution_style'})
    return False


def resolve_entry_for_mode(entry: Mapping | None, mode: str) -> dict | None:
    """Return a mode-resolved view of ``entry`` with ``mode_overrides`` merged."""
    if not isinstance(entry, Mapping):
        return None
    validate_mode_overrides(entry)
    if not _supports_mode(entry, mode):
        return None
    _validate_layer_capability_keys(entry)
    resolved = dict(entry)
    overrides = entry.get('mode_overrides')
    mode_override = overrides.get(mode) if isinstance(overrides, Mapping) else None
    if isinstance(mode_override, Mapping):
        _validate_layer_capability_keys(mode_override)
        base_cb = entry.get('capability_boundary')
        override_cb = mode_override.get('capability_boundary')
        for key, value in mode_override.items():
            resolved[key] = value
        merged_cb = _merge_capability_boundary(base_cb, override_cb, mode_override)
        if merged_cb is not None:
            for key in _CONTRACT_CAPABILITY_KEYS:
                in_top = key in mode_override
                in_cb = isinstance(override_cb, Mapping) and key in override_cb
                if in_cb and not in_top:
                    resolved.pop(key, None)
                elif in_top and not in_cb:
                    merged_cb.pop(key, None)
            resolved['capability_boundary'] = merged_cb
    if isinstance(overrides, Mapping) or has_permission_boundary_marker(entry):
        resolved['modes'] = [mode]
    return resolved


def _model_of(entry: Mapping) -> str:
    value = entry.get('model_id')
    return value.strip() if isinstance(value, str) else ''


def _mode_resolved_view(entry: Mapping, mode: str | None) -> dict:
    chosen = None
    if mode is not None and (
            isinstance(entry.get('mode_overrides'), Mapping)
            or has_permission_boundary_marker(entry)):
        chosen = resolve_entry_for_mode(entry, mode)
    if chosen is None:
        chosen = dict(entry)
    if mode in ('ask', 'work'):
        chosen['_invoked_mode'] = mode
    return chosen


def _resolved_match(same_pool, model: str, *, mode: str | None = None) -> dict | None:
    for entry in same_pool:
        if _model_of(entry) == model:
            chosen = _mode_resolved_view(entry, mode)
            chosen['model_id'] = model
            return chosen
    for entry in same_pool:
        if not _model_of(entry):
            chosen = _mode_resolved_view(entry, mode)
            chosen['model_id'] = model
            return chosen
    return None


def match_executor_profile(executors: Sequence, pool: str, model: str, *,
                           mode: str | None = None) -> dict | None:
    """Pick the profile for a seat: exact model match first, then flexible.

    Mode-specific entries win; when none matches, ``work`` falls back only
    to entries not explicitly declared readonly (fail-closed).
    """
    if not isinstance(executors, Sequence):
        return None
    same_pool = [entry for entry in executors
                 if isinstance(entry, Mapping) and entry.get('pool') == pool]
    if mode is None:
        return _resolved_match(same_pool, model)
    preferred = [entry for entry in same_pool if _supports_mode(entry, mode)]
    found = _resolved_match(preferred, model, mode=mode)
    if found is not None:
        return found
    if mode == 'work':
        fallback = [entry for entry in same_pool
                    if not bool(entry.get('declared_readonly'))]
    else:
        fallback = same_pool
    return _resolved_match(fallback, model)


def _hit(text: str, patterns) -> str | None:
    for pattern in patterns:
        if pattern and pattern in text:
            return pattern
    return None


def evaluate_semantic_state(outcome: Mapping, patterns=()) -> str:
    """Classify an execution outcome: ok / semantic_error / failed.

    Pattern matching runs over the full reply, stdout, and stderr; the
    truncated ``stderr_excerpt`` is display-only and never searched. Exit
    code 0 with a declared failure pattern in output, or with an empty
    reply, is a semantic error and is never recorded as success.
    """
    patterns = tuple(patterns)
    if outcome.get('ok') is True:
        combined = '\n'.join(str(outcome.get(key) or '')
                             for key in ('reply_text', 'stdout', 'stderr'))
        return 'ok' if _hit(combined, patterns) is None else 'semantic_error'
    if outcome.get('error_code') == 'empty_reply':
        return 'semantic_error'
    if outcome.get('exit_code') == 0 and patterns:
        combined = '\n'.join(str(outcome.get(key) or '')
                             for key in ('reply_text', 'stdout', 'stderr'))
        if _hit(combined, patterns) is not None:
            return 'semantic_error'
    return 'failed'


def validate_executor_model_identity(entry: Mapping | None,
                                    expected_model: str | None) -> None:
    """Fail closed when a profile's resolved model contradicts the seat model."""
    if not isinstance(entry, Mapping):
        return
    if not isinstance(expected_model, str) or not expected_model.strip():
        return
    resolved = entry.get('resolved_model')
    if isinstance(resolved, str) and resolved.strip() \
            and resolved.strip() != expected_model.strip():
        raise DispatchProfileError('executor_resolved_model_mismatch')


def _external_policy_digests(entry: Mapping, argv_template: Sequence[str], *,
                             mode: str | None = None) -> tuple[bool, dict]:
    paths: list[str] = []
    has_marker = has_permission_boundary_marker(entry)
    raw_files = entry.get('external_policy_files')
    if isinstance(raw_files, (list, tuple)):
        for item in raw_files:
            if isinstance(item, str) and item.strip() and item not in paths:
                paths.append(item)
    for flag in ('--settings', '--agent-profile'):
        for val in _flag_values(argv_template, flag):
            has_marker = True
            if val and val not in paths:
                paths.append(val)
    resolved_mode = _resolved_policy_mode(entry, mode)
    entry_env = _entry_policy_env(entry, mode=resolved_mode)
    blocked = _entry_blocked_env_keys(entry)
    digests = {}
    for raw_path in paths:
        expanded = _policy_path_text(
            raw_path, entry_env, resolved_mode, blocked_env_keys=blocked)
        if _has_runtime_placeholder(expanded):
            digests[raw_path] = 'missing'
            continue
        try:
            digests[raw_path] = hashlib.sha256(
                Path(expanded).read_bytes()).hexdigest()
        except OSError:
            digests[raw_path] = 'missing'
    return has_marker, digests


FINGERPRINT_VERSION = 2
_ACP_EXEC_NOISE_FLAG_ARITY = {
    '--idle-timeout': 1,
    '--wall-timeout': 1,
    '--capacity-retries': 1,
    '--capacity-backoff-sec': 1,
    '--heartbeat-stderr': 0,
}
_COSMETIC_CAPABILITY_BOUNDARY_KEYS = frozenset({
    'recommended_roles', 'excluded_roles', 'role_positioning',
})
_KNOWN_V1_COMPAT_BOUNDARY_KEYS = frozenset(_CONTRACT_CAPABILITY_KEYS) | frozenset({
    'tool_access', 'sensitive_read_isolation', 'host_hook_isolation',
    'work_approval_mode', 'execution_style', 'recommended_roles',
    'excluded_roles', 'role_positioning', 'max_input_bytes',
    'max_input_tokens', 'attachment_delivery', 'response_format',
    'readonly_fs_mediation',
})


def _is_managed_acp_exec_argv(argv: Sequence[str]) -> bool:
    tokens = list(argv)
    limit = tokens.index('--') if '--' in tokens else len(tokens)
    for idx in range(max(0, limit - 2)):
        if (tokens[idx] == '-m'
                and tokens[idx + 1] == 'synodx'
                and tokens[idx + 2] == 'acp-exec'):
            return True
    return False


def _strip_acp_exec_operational_flags(argv: Sequence[str]) -> list[str]:
    tokens = [str(tok) for tok in argv]
    if not _is_managed_acp_exec_argv(tokens):
        return tokens
    out: list[str] = []
    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        if tok == '--':
            out.extend(tokens[idx:])
            break
        if tok in _ACP_EXEC_NOISE_FLAG_ARITY:
            arity = _ACP_EXEC_NOISE_FLAG_ARITY[tok]
            if arity == 0:
                idx += 1
                continue
            if idx + arity < total and tokens[idx + 1] != '--':
                idx += 1 + arity
                continue
        eq_flag, sep, _rest = tok.partition('=')
        if sep and _ACP_EXEC_NOISE_FLAG_ARITY.get(eq_flag) == 1:
            idx += 1
            continue
        out.append(tok)
        idx += 1
    return out


def _sanitize_capability_boundary_v2(boundary):
    if not isinstance(boundary, Mapping):
        return _json_safe(boundary)
    return {
        str(k): _json_safe(v)
        for k, v in boundary.items()
        if str(k) not in _COSMETIC_CAPABILITY_BOUNDARY_KEYS
    }


def _build_fingerprint_payload(entry: Mapping, *, mode: str | None,
                               version: int) -> dict:
    if mode is not None and (
            isinstance(entry.get('mode_overrides'), Mapping)
            or has_permission_boundary_marker(entry)):
        entry = resolve_entry_for_mode(entry, mode) or entry
    pool = _stripped(entry.get('pool'))
    model_id = _stripped(entry.get('model_id'))
    resolved_model = _stripped(entry.get('resolved_model'))
    mode_raw = entry.get('mode')
    mode_field = mode_raw if isinstance(mode_raw, str) else None
    modes = _string_list(entry.get('modes'))
    effective_mode = mode_field if isinstance(mode_field, str) else (modes[0] if modes else '')
    effort = _raw_text(entry.get('effort'))
    frozen_effort = _raw_text(entry.get('frozen_effort'))
    resolved_effort = _raw_text(entry.get('resolved_effort'))
    effective_effort = (resolved_effort or frozen_effort or effort or '').strip().lower()
    raw_env = entry.get('env')
    env = ({str(key): _json_safe(raw_env[key]) for key in sorted(raw_env, key=str)}
           if isinstance(raw_env, Mapping) else {})
    raw_argv = _string_list(entry.get('argv_template'))
    argv_template = (
        _strip_acp_exec_operational_flags(raw_argv)
        if version >= 2 else raw_argv
    )
    payload = {
        'pool': pool,
        'model_id': model_id,
        'resolved_model': resolved_model,
        'effective_model': resolved_model or model_id,
        'mode': mode_field,
        'modes': modes,
        'effective_mode': effective_mode,
        'effort': effort,
        'frozen_effort': frozen_effort,
        'resolved_effort': resolved_effort,
        'effective_effort': effective_effort,
        'argv_template': argv_template,
        'non_interactive': _normalized_non_interactive(entry.get('non_interactive')),
        'declared_readonly': bool(entry.get('declared_readonly')),
        'output_mode': _json_safe(entry.get('output_mode')),
        'env': env,
        'cwd_mode': _json_safe(entry.get('cwd_mode')),
        'stdin_mode': _json_safe(entry.get('stdin_mode')),
        'semantic_failure_patterns': _string_list(entry.get('semantic_failure_patterns')),
    }
    raw_blocked = entry.get('blocked_env_keys')
    if raw_blocked not in (None, (), []):
        try:
            normalized = validate_blocked_env_keys(raw_blocked, case_insensitive=True)
        except ValueError:
            normalized = ()
        if normalized:
            payload['blocked_env_keys'] = sorted(
                normalized, key=lambda item: (item.casefold(), item))
    has_ext, ext_digests = _external_policy_digests(
        entry, _effective_argv(entry), mode=mode)
    boundary = entry.get('capability_boundary')
    explicit_hook = isinstance(boundary, Mapping) and 'host_hook_isolation' in boundary
    if has_ext or explicit_hook:
        payload['capability_boundary'] = (
            _sanitize_capability_boundary_v2(boundary)
            if version >= 2 else _json_safe(boundary)
        )
    if has_ext:
        payload['external_policy_sha256'] = ext_digests
    return payload


def compute_executor_fingerprint_v1(entry: Mapping | None, *,
                                    mode: str | None = None) -> str | None:
    """Legacy v1 SHA-256 fingerprint retained for controlled migration matching."""
    if not isinstance(entry, Mapping):
        return None
    payload = _build_fingerprint_payload(entry, mode=mode, version=1)
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def compute_executor_fingerprint(entry: Mapping | None, *,
                                 mode: str | None = None) -> str | None:
    """Deterministic v2 SHA-256 over execution/render capability fields only.

    Strips operational liveness flags on managed ``-m synodx acp-exec`` wrappers
    and cosmetic routing hints in ``capability_boundary``, while hashing all
    security/transport boundaries and any unknown boundary keys fail-closed.
    """
    if not isinstance(entry, Mapping):
        return None
    payload = _build_fingerprint_payload(entry, mode=mode, version=FINGERPRINT_VERSION)
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def compute_executor_fingerprint_pair(
    entry: Mapping | None, *, mode: str | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(v2_fingerprint, legacy_v1_fingerprint)`` for one entry."""
    return (
        compute_executor_fingerprint(entry, mode=mode),
        compute_executor_fingerprint_v1(entry, mode=mode),
    )


def legacy_v1_fingerprint_compatible(
    entry: Mapping | None, *, mode: str | None = None,
) -> bool:
    """Return True iff a persisted v1 row can safely satisfy ``entry`` without reprobe."""
    if not isinstance(entry, Mapping):
        return False
    view = (
        (resolve_entry_for_mode(entry, mode) or entry)
        if mode is not None and (
            isinstance(entry.get('mode_overrides'), Mapping)
            or has_permission_boundary_marker(entry))
        else entry
    )
    boundary = view.get('capability_boundary')
    if boundary is None:
        return True
    if not isinstance(boundary, Mapping):
        return False
    unknown_keys = {str(k) for k in boundary.keys()} - _KNOWN_V1_COMPAT_BOUNDARY_KEYS
    if unknown_keys:
        return False
    if boundary.get('readonly_fs_mediation') == 'readonly_fs_exclusive':
        return False
    return True
