"""Layer 1: case-aware process environment policy.

Pure standard library. Callers pass overrides and blocked keys; this module
never invents a host PATH fallback when isolation is in effect.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence


def fold_env_key(key: str, *, case_insensitive: bool | None = None) -> str:
    fold = (os.name == "nt") if case_insensitive is None else bool(case_insensitive)
    return key.casefold() if fold else key


def _reject_env_key(key) -> bool:
    return (not isinstance(key, str) or not key or key != key.strip()
            or "=" in key or "\x00" in key)


def _folds_keys(case_insensitive: bool | None) -> bool:
    return (os.name == "nt") if case_insensitive is None else bool(case_insensitive)


def validate_env_mapping(raw, *, error_code: str = "invalid_executor_env",
                         case_insensitive: bool | None = None) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError(error_code)
    cleaned: dict[str, str] = {}
    seen: set[str] = set()
    fold = _folds_keys(case_insensitive)
    for key, value in raw.items():
        if _reject_env_key(key) or not isinstance(value, str) or "\x00" in value:
            raise ValueError(error_code)
        folded = fold_env_key(key, case_insensitive=case_insensitive)
        if fold and folded in seen:
            raise ValueError(error_code)
        seen.add(folded)
        cleaned[key] = value
    return cleaned


def validate_blocked_env_keys(raw, *, error_code: str = "invalid_blocked_env_keys",
                              case_insensitive: bool | None = None) -> tuple[str, ...]:
    if raw is None or isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ValueError(error_code)
    kept: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if _reject_env_key(item):
            raise ValueError(error_code)
        folded = fold_env_key(item, case_insensitive=case_insensitive)
        if folded in seen:
            continue
        seen.add(folded)
        kept.append(item)
    return tuple(kept)


def check_env_policy_conflicts(overrides: Mapping[str, str] | None,
                               blocked_env_keys: Sequence[str], *,
                               case_insensitive: bool | None = None) -> None:
    if not overrides:
        return
    blocked = {fold_env_key(key, case_insensitive=case_insensitive)
               for key in blocked_env_keys}
    for key in overrides:
        if fold_env_key(key, case_insensitive=case_insensitive) in blocked:
            raise ValueError("conflicting_env_policy")


def lookup_env_value(env: Mapping[str, str], key: str, *,
                     case_insensitive: bool | None = None) -> str | None:
    folded = fold_env_key(key, case_insensitive=case_insensitive)
    for name, value in env.items():
        if fold_env_key(name, case_insensitive=case_insensitive) == folded:
            return value
    return None


def set_env_value(env: dict[str, str], key: str, value: str, *,
                  case_insensitive: bool | None = None) -> None:
    folded = fold_env_key(key, case_insensitive=case_insensitive)
    for name in [name for name in env
                 if fold_env_key(name, case_insensitive=case_insensitive) == folded]:
        del env[name]
    env[key] = value


def merge_process_env(overrides: Mapping[str, str] | None = None,
                      base_env: Mapping[str, str] | None = None, *,
                      blocked_env_keys: Sequence[str] = (),
                      case_insensitive: bool | None = None) -> dict[str, str]:
    blocked = validate_blocked_env_keys(
        blocked_env_keys, case_insensitive=case_insensitive)
    cleaned = {} if overrides is None else validate_env_mapping(
        overrides, case_insensitive=case_insensitive)
    check_env_policy_conflicts(cleaned, blocked, case_insensitive=case_insensitive)
    merged = dict(os.environ if base_env is None else base_env)
    blocked_fold = {fold_env_key(key, case_insensitive=case_insensitive) for key in blocked}
    for name in [name for name in merged
                 if fold_env_key(name, case_insensitive=case_insensitive) in blocked_fold]:
        del merged[name]
    for key, value in cleaned.items():
        set_env_value(merged, key, value, case_insensitive=case_insensitive)
    return merged


def _path_is_blocked(blocked_env_keys: Sequence[str], *,
                     case_insensitive: bool | None) -> bool:
    target = fold_env_key("PATH", case_insensitive=case_insensitive)
    return any(fold_env_key(key, case_insensitive=case_insensitive) == target
               for key in blocked_env_keys)


def _command_is_explicit_path(command: str) -> bool:
    if os.path.dirname(command):
        return True
    return os.name == "nt" and ":" in command


def resolve_command_executable(command: str, env: Mapping[str, str] | None = None, *,
                               blocked_env_keys: Sequence[str] = (),
                               case_insensitive: bool | None = None) -> str | None:
    if not isinstance(command, str) or not command:
        return None
    if _command_is_explicit_path(command):
        return command if os.path.isfile(command) else None
    blocked = validate_blocked_env_keys(
        blocked_env_keys, case_insensitive=case_insensitive)
    if _path_is_blocked(blocked, case_insensitive=case_insensitive):
        return None
    if env is not None:
        eff_path = lookup_env_value(env, "PATH", case_insensitive=case_insensitive)
        if not isinstance(eff_path, str) or not eff_path.strip():
            return None
        return shutil.which(command, path=eff_path)
    return shutil.which(command)


# Operator-controlled deadlines for operations without an executor or project setting.
# Limits for proving shutdown, draining pipes and nonblocking locks are separate safeguards.
_TIMEOUT_DEFAULTS = {
    "VERIFY_SHARD": 900,
    "VERIFY_COMMAND": 900,
    "WAVE_LOCK": 900,
    "PATCH_EXEC": 900,
    "DASHBOARD_START": 5,
    "SPEECH": 60,
    "MOBILE_WALL": 180,
    "MOBILE_IDLE": 120,
    "GIT_PROMPT": 3,
    "GIT_METADATA": 5,
    "GIT_INSPECT": 10,
    "GIT_DIFF": 15,
    "GIT_LINEAGE": 20,
    "GIT_WORKTREE": 30,
    "GIT_MUTATE": 60,
    "GIT_RESOURCE": 120,
}


def runtime_timeout(operation: str, *, explicit=None) -> float:
    """Resolve once per operation, before starting work. Never treat zero as unlimited."""
    key = f"SYNODX_{operation}_TIMEOUT_SEC"
    default = _TIMEOUT_DEFAULTS[operation]
    raw = os.environ.get(key, default) if explicit is None else explicit
    try:
        if isinstance(raw, bool):
            raise ValueError
        seconds = float(raw)
        # Keep a finite millisecond count representable by subprocess wait implementations.
        if not 0 < seconds <= (2**31 - 1) / 1000:
            raise ValueError
        return seconds
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"invalid_timeout:{key}") from None
