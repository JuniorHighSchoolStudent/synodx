"""Executor-profile permission boundaries: readonly tool access and approval modes."""

import json
from collections.abc import Mapping, Sequence

from synodx.orchestration.dispatch.executor_profile_env_paths import _checked_policy_path, _effective_argv, _entry_blocked_env_keys, _entry_policy_env, _flag_values, _resolved_policy_mode, _validate_external_policy_files
from synodx.orchestration.dispatch.executor_profile_primitives import DispatchProfileError, _ALLOWED_AGENT_PROFILE_TOOLS, _AUTO_APPROVE_MARKERS, _FORBIDDEN_READONLY_SUBSTRINGS, _TOOLS_LINE_RE, _YAML_ITEM_RE
from synodx.orchestration.dispatch.executor_profile_resolution import resolve_entry_for_mode


def _has_forbidden_readonly_token(argv: Sequence[str]) -> bool:
    for token in argv:
        if token == 'yolo' or token.endswith('=yolo'):
            return True
        if any(bad in token for bad in _FORBIDDEN_READONLY_SUBSTRINGS):
            return True
    return False


def _validate_readonly_settings_file(raw_path: str, *, env=None,
                                     mode=None, blocked_env_keys=()) -> None:
    target = _checked_policy_path(
        raw_path, env, mode, blocked_env_keys=blocked_env_keys)
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        raise DispatchProfileError('external_policy_file_unreadable') from None
    perms = data.get('permissions') if isinstance(data, Mapping) else None
    deny = perms.get('deny') if isinstance(perms, Mapping) else None
    if not isinstance(deny, list):
        raise DispatchProfileError('readonly_settings_insufficient')
    denied = {item.strip().lower() for item in deny if isinstance(item, str)}
    has_write = 'write_file' in denied
    has_edit = 'edit_file' in denied
    has_cmd = bool(denied & {'command', 'run_command'})
    if not (has_write and has_edit and has_cmd):
        raise DispatchProfileError('readonly_settings_insufficient')


def _parse_agent_profile_tools(text: str) -> list[str]:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        match = _TOOLS_LINE_RE.match(line)
        if match is None:
            continue
        rest = match.group(1).strip()
        if rest:
            if rest.startswith('[') and rest.endswith(']'):
                rest = rest[1:-1]
            return [part.strip().strip('"\'').lower()
                    for part in rest.split(',') if part.strip().strip('"\'')]
        collected = []
        for follow in lines[idx + 1:]:
            item_match = _YAML_ITEM_RE.match(follow)
            if item_match is None:
                break
            collected.append(item_match.group(1).strip().strip('"\'').lower())
        return collected
    return []


def _validate_readonly_agent_profile(raw_path: str, *, env=None,
                                     mode=None, blocked_env_keys=()) -> None:
    target = _checked_policy_path(
        raw_path, env, mode, blocked_env_keys=blocked_env_keys)
    try:
        text = target.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        raise DispatchProfileError('external_policy_file_unreadable') from None
    tools = _parse_agent_profile_tools(text)
    if not tools or any(tool not in _ALLOWED_AGENT_PROFILE_TOOLS for tool in tools):
        raise DispatchProfileError('readonly_agent_profile_invalid')


def _validate_readonly_repo_boundary(ask_view: Mapping, sri) -> None:
    if ask_view.get('declared_readonly') is not True:
        raise DispatchProfileError('readonly_not_declared')
    argv = _effective_argv(ask_view)
    if _has_forbidden_readonly_token(argv):
        raise DispatchProfileError('readonly_forbidden_flag')
    pol_vals = _flag_values(argv, '--permission-policy')
    acp_readonly = (
        'acp-exec' in argv
        and bool(pol_vals)
        and all(v == 'allow_readonly' for v in pol_vals)
    )
    if 'acp-exec' in argv and not acp_readonly:
        raise DispatchProfileError('readonly_permission_policy_invalid')
    entry_env = _entry_policy_env(ask_view, mode='ask')
    blocked = _entry_blocked_env_keys(ask_view, strict=True)
    for settings_val in _flag_values(argv, '--settings'):
        _validate_readonly_settings_file(
            settings_val, env=entry_env, mode='ask', blocked_env_keys=blocked)
    for profile_val in _flag_values(argv, '--agent-profile'):
        _validate_readonly_agent_profile(
            profile_val, env=entry_env, mode='ask', blocked_env_keys=blocked)
    if sri is not None and sri not in ('enforced', 'unverified_host_user'):
        raise DispatchProfileError('sensitive_read_isolation_invalid')
    if sri == 'enforced' and not acp_readonly:
        raise DispatchProfileError('readonly_sensitive_isolation_unverified')


def _validate_argv_policy_files(view: Mapping, *,
                                mode: str | None = None) -> None:
    argv = _effective_argv(view)
    resolved_mode = _resolved_policy_mode(view, mode)
    entry_env = _entry_policy_env(view, mode=resolved_mode)
    blocked = _entry_blocked_env_keys(view, strict=True)
    for flag in ('--settings', '--agent-profile'):
        for val in _flag_values(argv, flag):
            if not val.strip():
                raise DispatchProfileError('external_policy_file_unreadable')
            target = _checked_policy_path(
                val, entry_env, resolved_mode, blocked_env_keys=blocked)
            if not target.is_file():
                raise DispatchProfileError('external_policy_file_unreadable')
            try:
                with target.open('rb') as handle:
                    handle.read(1)
            except OSError:
                raise DispatchProfileError('external_policy_file_unreadable') from None


def validate_host_hook_isolation(entry, *, mode=None) -> str:
    """Resolve declared host-hook isolation. ``enforced`` is never trusted."""
    view = entry
    if isinstance(entry, Mapping) and mode in ('ask', 'work'):
        resolved = resolve_entry_for_mode(entry, mode)
        if resolved is not None:
            view = resolved
    boundary = view.get('capability_boundary') if isinstance(view, Mapping) else None
    raw = boundary.get('host_hook_isolation') if isinstance(boundary, Mapping) else None
    if not isinstance(boundary, Mapping) or 'host_hook_isolation' not in boundary:
        return 'unverified_host_user'
    if raw in ('unverified_host_user', 'not_applicable'):
        return raw
    if raw == 'enforced':
        raise DispatchProfileError('host_hook_isolation_unverified')
    raise DispatchProfileError('host_hook_isolation_invalid')


def resolve_host_hook_isolation(entry, *, mode=None) -> str:
    return validate_host_hook_isolation(entry, mode=mode)


def validate_readonly_tool_access(entry: Mapping | None) -> str:
    """Validate ask-mode readonly tool access declaration fail-closed."""
    validate_host_hook_isolation(entry, mode='ask')
    ask_view = resolve_entry_for_mode(entry, 'ask')
    if ask_view is None:
        return 'not_applicable'
    _validate_external_policy_files(ask_view, mode='ask')
    _validate_argv_policy_files(ask_view, mode='ask')
    boundary = ask_view.get('capability_boundary')
    if boundary is not None and not isinstance(boundary, Mapping):
        raise DispatchProfileError('capability_boundary_invalid')
    tool_access = boundary.get('tool_access') if isinstance(boundary, Mapping) else None
    if tool_access is None:
        return 'legacy_unspecified'
    if tool_access not in ('none', 'readonly_repo'):
        raise DispatchProfileError('readonly_tool_access_invalid')
    sri = boundary.get('sensitive_read_isolation') if isinstance(boundary, Mapping) else None
    if tool_access == 'none':
        if sri not in (None, 'not_applicable'):
            raise DispatchProfileError('sensitive_read_isolation_invalid')
        return 'none'
    _validate_readonly_repo_boundary(ask_view, sri)
    return 'readonly_repo'


def resolve_sensitive_read_isolation(entry: Mapping | None) -> str:
    """Resolve effective sensitive-read isolation state for ask-mode entries."""
    tool_access = validate_readonly_tool_access(entry)
    if tool_access in ('not_applicable', 'none'):
        return 'not_applicable'
    if tool_access == 'legacy_unspecified':
        return 'unverified_host_user'
    ask_view = resolve_entry_for_mode(entry, 'ask') or {}
    boundary = ask_view.get('capability_boundary')
    sri = boundary.get('sensitive_read_isolation') if isinstance(boundary, Mapping) else None
    return 'enforced' if sri == 'enforced' else 'unverified_host_user'


def _has_auto_approve_marker(argv: Sequence[str]) -> bool:
    for token in argv:
        if any(marker in token for marker in _AUTO_APPROVE_MARKERS):
            return True
    return False


def validate_work_approval_mode(entry: Mapping | None) -> str:
    """Validate work-mode approval boundary declaration fail-closed."""
    validate_host_hook_isolation(entry, mode='work')
    work_view = resolve_entry_for_mode(entry, 'work')
    if work_view is None:
        return 'not_applicable'
    _validate_external_policy_files(work_view, mode='work')
    _validate_argv_policy_files(work_view, mode='work')
    boundary = work_view.get('capability_boundary')
    if boundary is not None and not isinstance(boundary, Mapping):
        raise DispatchProfileError('capability_boundary_invalid')
    raw = boundary.get('work_approval_mode') if isinstance(boundary, Mapping) else None
    if raw is None:
        return 'unspecified'
    if raw not in ('auto_approve', 'interactive'):
        raise DispatchProfileError('work_approval_mode_invalid')
    if raw == 'auto_approve':
        if bool(work_view.get('declared_readonly')):
            raise DispatchProfileError('work_declared_readonly_conflict')
        if not _has_auto_approve_marker(_effective_argv(work_view)):
            raise DispatchProfileError('work_auto_approve_flag_missing')
    return raw


def infer_work_approval_mode(entry: Mapping | None) -> str:
    """Return declared work approval mode, or infer auto_approve from argv."""
    mode = validate_work_approval_mode(entry)
    if mode != 'unspecified':
        return mode
    work_view = resolve_entry_for_mode(entry, 'work')
    if work_view is not None and _has_auto_approve_marker(_effective_argv(work_view)):
        return 'auto_approve'
    return 'unknown'
