"""Executor-profile environment expansion and policy path helpers."""

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.execution.process_env_policy import fold_env_key, lookup_env_value, merge_process_env, validate_blocked_env_keys
from synodx.orchestration.dispatch.executor_profile_primitives import DispatchProfileError, _POLICY_PATH_FLAGS, _POLICY_VAR_RE, _has_runtime_placeholder, non_interactive_capability


def _stripped(value) -> str:
    return value.strip() if isinstance(value, str) else ''


def _raw_text(value) -> str:
    return value if isinstance(value, str) else ''


def _string_list(value) -> list:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str)]


def _json_safe(value):
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _normalized_non_interactive(value):
    if isinstance(value, str):
        return value.strip()
    return _json_safe(value)


def _explicit_env_value(env: Mapping[str, str] | None, key: str, *,
                       case_insensitive: bool | None = None):
    if not isinstance(env, Mapping):
        return None
    target = fold_env_key(key, case_insensitive=case_insensitive)
    for name, value in env.items():
        if fold_env_key(str(name), case_insensitive=case_insensitive) == target:
            return value
    return None


def _explicit_home_override(env: Mapping[str, str] | None, *,
                            case_insensitive: bool | None = None):
    """Return an explicit HOME/USERPROFILE override, including ''.

    None means the caller did not set either key. An empty string locks
    expansion off and must not fall through to the other host variable.
    """
    keys = ('USERPROFILE', 'HOME') if os.name == 'nt' else ('HOME',)
    for key in keys:
        if not isinstance(env, Mapping):
            return None
        target = fold_env_key(key, case_insensitive=case_insensitive)
        if any(fold_env_key(str(name), case_insensitive=case_insensitive) == target
               for name in env):
            value = _explicit_env_value(env, key, case_insensitive=case_insensitive)
            return value if isinstance(value, str) and value else ''
    return None


def _policy_home_from_env(merged: Mapping[str, str], *,
                          case_insensitive: bool | None = None,
                          explicit_env: Mapping[str, str] | None = None) -> str | None:
    locked = _explicit_home_override(explicit_env, case_insensitive=case_insensitive)
    if locked is not None:
        return locked
    def look(key: str) -> str | None:
        return lookup_env_value(merged, key, case_insensitive=case_insensitive)
    if os.name == 'nt':
        for key in ('USERPROFILE', 'HOME'):
            value = look(key)
            if value is not None:
                return value
        drive, path = look('HOMEDRIVE'), look('HOMEPATH')
        if drive and path:
            return drive + path
        if drive is not None or path is not None:
            return ''
        return None
    return look('HOME')


def _expand_policy_home(raw: str, merged: Mapping[str, str], *,
                        allow_host_fallback: bool,
                        case_insensitive: bool | None = None,
                        explicit_env: Mapping[str, str] | None = None) -> str:
    if not raw.startswith('~'):
        return raw
    locked = _explicit_home_override(explicit_env, case_insensitive=case_insensitive)
    host_fallback = allow_host_fallback and locked is None
    if raw != '~' and raw[1:2] not in ('/', '\\'):
        return os.path.expanduser(raw) if host_fallback else raw
    home = _policy_home_from_env(
        merged, case_insensitive=case_insensitive, explicit_env=explicit_env)
    if home:
        return home + raw[1:]
    if host_fallback:
        return os.path.expanduser(raw)
    return raw


def _expand_policy_text(raw: str, env: Mapping[str, str] | None = None, *,
                        blocked_env_keys: Sequence[str] = ()) -> str:
    blocked = tuple(blocked_env_keys or ())
    if env is None and not blocked:
        return os.path.expandvars(os.path.expanduser(raw))
    merged = merge_process_env(env, blocked_env_keys=blocked)
    expanded = _expand_policy_home(
        raw, merged, allow_host_fallback=False, explicit_env=env)

    def replace(match: re.Match) -> str:
        name = (match.group('braced') or match.group('plain')
                or match.group('percent'))
        found = lookup_env_value(merged, name)
        return match.group(0) if found is None else found

    return _POLICY_VAR_RE.sub(replace, expanded)


def _resolved_policy_mode(entry: Mapping | None,
                          mode: str | None = None) -> str | None:
    if mode in ('ask', 'work'):
        return mode
    if not isinstance(entry, Mapping):
        return None
    declared = entry.get('mode')
    if declared in ('ask', 'work'):
        return declared
    modes = entry.get('modes')
    if isinstance(modes, (list, tuple)):
        names = {item for item in modes if item in ('ask', 'work')}
        if len(names) == 1:
            return next(iter(names))
    return None


def _policy_path_text(raw: str, env: Mapping[str, str] | None,
                      mode: str | None = None, *,
                      blocked_env_keys: Sequence[str] = ()) -> str:
    text = _expand_policy_text(raw, env, blocked_env_keys=blocked_env_keys)
    if mode in ('ask', 'work'):
        text = text.replace('{mode}', mode)
    return text


def _entry_blocked_env_keys(entry: Mapping | None, *,
                            strict: bool = False) -> tuple[str, ...]:
    if not isinstance(entry, Mapping) or 'blocked_env_keys' not in entry:
        return ()
    try:
        return validate_blocked_env_keys(
            entry.get('blocked_env_keys'), case_insensitive=True)
    except ValueError:
        if strict:
            raise DispatchProfileError('invalid_blocked_env_keys') from None
        return ()


def _expand_policy_path(raw: str, *,
                        env: Mapping[str, str] | None = None,
                        mode: str | None = None,
                        blocked_env_keys: Sequence[str] = ()) -> Path:
    return Path(_policy_path_text(raw, env, mode, blocked_env_keys=blocked_env_keys))


def _entry_policy_env(entry: Mapping | None, *,
                      mode: str | None = None) -> dict[str, str] | None:
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get('env')
    if not isinstance(raw, Mapping):
        return None
    env = {
        key: value for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, str)
    }
    if not env:
        return None
    resolved_mode = _resolved_policy_mode(entry, mode)
    if resolved_mode is not None:
        env = {key: value.replace('{mode}', resolved_mode)
               for key, value in env.items()}
    return env


def _checked_policy_path(raw: str, env: Mapping[str, str] | None,
                         mode: str | None = None, *,
                         blocked_env_keys: Sequence[str] = ()) -> Path:
    expanded = _policy_path_text(raw, env, mode, blocked_env_keys=blocked_env_keys)
    if _has_runtime_placeholder(expanded):
        raise DispatchProfileError('external_policy_file_unreadable')
    return Path(expanded)


def _expanded_policy_flag_value(value: str,
                                env: Mapping[str, str] | None, *,
                                blocked_env_keys: Sequence[str] = ()) -> str:
    if not value or _has_runtime_placeholder(value):
        return value
    expanded_text = _expand_policy_text(value, env, blocked_env_keys=blocked_env_keys)
    expanded = Path(expanded_text)
    if expanded_text == value and (expanded.is_absolute() or not expanded.is_file()):
        return value
    try:
        return str(Path(expanded_text).resolve())
    except OSError:
        return expanded_text


def expand_policy_flag_argv(argv: Sequence[str], *,
                            env: Mapping[str, str] | None = None,
                            blocked_env_keys: Sequence[str] = ()) -> list[str]:
    expanded_argv = list(argv)
    index = 0
    total = len(expanded_argv)
    while index < total:
        token = expanded_argv[index]
        if token in _POLICY_PATH_FLAGS:
            if index + 1 < total:
                expanded_argv[index + 1] = _expanded_policy_flag_value(
                    expanded_argv[index + 1], env, blocked_env_keys=blocked_env_keys)
            index += 2
            continue
        for flag in _POLICY_PATH_FLAGS:
            prefix = f'{flag}='
            if token.startswith(prefix):
                value = token[len(prefix):]
                expanded = _expanded_policy_flag_value(
                    value, env, blocked_env_keys=blocked_env_keys)
                if expanded != value:
                    expanded_argv[index] = f'{prefix}{expanded}'
                break
        index += 1
    return expanded_argv


def _validate_external_policy_files(entry: Mapping, *,
                                    mode: str | None = None) -> None:
    raw = entry.get('external_policy_files')
    if raw is None:
        return
    if not isinstance(raw, (list, tuple)) or any(
            not isinstance(item, str) or not item.strip() for item in raw):
        raise DispatchProfileError('external_policy_file_unreadable')
    resolved_mode = _resolved_policy_mode(entry, mode)
    entry_env = _entry_policy_env(entry, mode=resolved_mode)
    blocked = _entry_blocked_env_keys(entry, strict=True)
    for item in raw:
        target = _checked_policy_path(
            item, entry_env, resolved_mode, blocked_env_keys=blocked)
        if not target.is_file():
            raise DispatchProfileError('external_policy_file_unreadable')
        try:
            with target.open('rb') as handle:
                handle.read(1)
        except OSError:
            raise DispatchProfileError('external_policy_file_unreadable') from None


def _effective_argv(entry: Mapping) -> list[str]:
    base = entry.get('argv_template') or ()
    if entry.get('_non_interactive_applied') is True:
        return [part for part in base if isinstance(part, str)]
    cap = non_interactive_capability(entry)
    extra = cap['argv'] or ()
    return [*(part for part in base if isinstance(part, str)),
            *(part for part in extra if isinstance(part, str))]


def _flag_values(argv: Sequence[str], flag: str) -> list[str]:
    prefix = f'{flag}='
    values: list[str] = []
    index = 0
    total = len(argv)
    while index < total:
        token = argv[index]
        if token == flag:
            values.append(argv[index + 1] if index + 1 < total else '')
            index += 2
            continue
        if token.startswith(prefix):
            values.append(token[len(prefix):])
        index += 1
    return values


def _flag_value(argv: Sequence[str], flag: str) -> str | None:
    prefix = f'{flag}='
    for index, token in enumerate(argv):
        if token == flag:
            return argv[index + 1] if index + 1 < len(argv) else ''
        if token.startswith(prefix):
            return token[len(prefix):]
    return None
