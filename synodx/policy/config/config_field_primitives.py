"""Layer 2 纯计算：分层配置字段基础校验原语（零文件系统 IO）。"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.config.config_patch_validators import LayeredConfigError, _finite
from synodx.policy.config.config_schema_and_merge import _AUDIT_GRANULARITIES, _HOST_CHARS, _HOST_LABEL_RE, _PLUGIN_ID_RE, _SOURCES

_VERIFIER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _limits(value) -> dict:
    if not isinstance(value, Mapping):
        raise LayeredConfigError("pool_concurrency_limits_invalid")
    result = {}
    for key, limit in value.items():
        if not isinstance(key, str) or not key.strip() or type(limit) is not int or limit < 0:
            raise LayeredConfigError("pool_concurrency_limits_invalid")
        result[key.strip()] = limit
    return result


def _sources(value):
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, list) or not value:
        raise LayeredConfigError("allowed_model_sources_invalid")
    if any(item not in _SOURCES for item in value):
        raise LayeredConfigError("allowed_model_sources_invalid")
    return list(value)


def _token(part) -> str:
    if not isinstance(part, str) or not part.strip():
        raise LayeredConfigError("gate_commands_invalid")
    return part


def _argv(value) -> list:
    if isinstance(value, str) or not isinstance(value, list):
        raise LayeredConfigError("gate_commands_invalid")
    commands = []
    for item in value:
        if isinstance(item, str) or not isinstance(item, list) or not item:
            raise LayeredConfigError("gate_commands_invalid")
        commands.append([_token(part) for part in item])
    return commands


def _rel(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LayeredConfigError("protected_paths_invalid")
    text = value.strip()
    drive, _rest = os.path.splitdrive(text)
    parts = text.replace("\\", "/").split("/")
    absolute = bool(drive or text.startswith(("/", "\\")) or Path(text).is_absolute())
    if absolute or any(part in ("", ".", "..") for part in parts):
        raise LayeredConfigError("protected_paths_invalid")
    return text


def _paths(value) -> list:
    if isinstance(value, str) or not isinstance(value, list):
        raise LayeredConfigError("protected_paths_invalid")
    return [_rel(item) for item in value]


def _timeouts(eff: dict) -> None:
    idle, wall = _finite(eff["watchdog_idle_timeout_sec"]), _finite(eff["watchdog_wall_timeout_sec"])
    if idle <= 0 or wall < idle:
        raise LayeredConfigError("watchdog_timeout_invalid")
    eff["watchdog_idle_timeout_sec"] = idle
    eff["watchdog_wall_timeout_sec"] = wall


def _int_low(value, low: int, code: str) -> int:
    if type(value) is not int or value < low:
        raise LayeredConfigError(code)
    return value


def _int_range(value, low: int, high: int, code: str) -> int:
    if type(value) is not int or value < low or value > high:
        raise LayeredConfigError(code)
    return value


def _port(value) -> int:
    if type(value) is not int or not 1024 <= value <= 65535:
        raise LayeredConfigError("dashboard_port_invalid")
    return value


def _text(value, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LayeredConfigError(code)
    return value.strip()


def _choice(value, allowed, code: str):
    if value not in allowed:
        raise LayeredConfigError(code)
    return value


def _public_prior_path(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise LayeredConfigError("public_prior_path_invalid")
    return value.strip()


def _pricing_catalog_path(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or _has_control_chars(value):
        raise LayeredConfigError("pricing_catalog_path_invalid")
    return value.strip()


def _float_range(value, low: float, high: float, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LayeredConfigError(code)
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        raise LayeredConfigError(code) from None
    if not math.isfinite(number) or not low <= number <= high:
        raise LayeredConfigError(code)
    return number


def _validate_float_policy(eff: dict) -> None:
    eff["cost_tolerance_ratio"] = _float_range(
        eff["cost_tolerance_ratio"], 0.0, 0.5, "cost_tolerance_invalid")
    eff["cost_tolerance_abs"] = _float_range(
        eff["cost_tolerance_abs"], 0.0, 10.0, "cost_tolerance_invalid")
    eff["advisory_paid_cost_cap_ratio"] = _float_range(
        eff["advisory_paid_cost_cap_ratio"], 0.0, 1.0,
        "advisory_paid_cost_cap_invalid")
    eff["deficit_decay_half_life_sec"] = _float_range(
        eff["deficit_decay_half_life_sec"], 60.0, 2592000.0,
        "deficit_policy_invalid")
    eff["deficit_clamp_max"] = _float_range(
        eff["deficit_clamp_max"], 0.1, 20.0, "deficit_policy_invalid")


def _plugin_id(value, code: str) -> str:
    if not isinstance(value, str) or _PLUGIN_ID_RE.fullmatch(value) is None:
        raise LayeredConfigError(code)
    return value


def _enabled_plugins(value) -> list:
    if isinstance(value, str) or not isinstance(value, list):
        raise LayeredConfigError("enabled_plugins_invalid")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        plugin_id = _plugin_id(item, "enabled_plugins_invalid")
        if plugin_id not in seen:
            seen.add(plugin_id)
            result.append(plugin_id)
    return result


def _plugin_configs(value) -> dict:
    if not isinstance(value, Mapping):
        raise LayeredConfigError("plugin_configs_invalid")
    result = {}
    for plugin_id, raw_config in value.items():
        key = _plugin_id(plugin_id, "plugin_configs_invalid")
        if not isinstance(raw_config, Mapping):
            raise LayeredConfigError("plugin_configs_invalid")
        config = dict(raw_config)
        try:
            json.dumps(config, allow_nan=False)
        except (TypeError, ValueError):
            raise LayeredConfigError("plugin_configs_invalid") from None
        result[key] = config
    return result


def _audit_granularities(value) -> list:
    if isinstance(value, str) or not isinstance(value, list) or not value:
        raise LayeredConfigError("allowed_audit_granularities_invalid")
    normalized = []
    for item in value:
        if not isinstance(item, str) or item.strip() not in _AUDIT_GRANULARITIES:
            raise LayeredConfigError("allowed_audit_granularities_invalid")
        if item.strip() not in normalized:
            normalized.append(item.strip())
    return sorted(normalized)


def _bool_field(value, code: str) -> bool:
    if type(value) is not bool:
        raise LayeredConfigError(code)
    return value


def _has_control_chars(text: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def _valid_hostname(host: str) -> bool:
    if not host or len(host) > 253 or set(host) - _HOST_CHARS:
        return False
    return all(_HOST_LABEL_RE.fullmatch(label) is not None for label in host.split("."))


def _allowed_hosts(value) -> list:
    if isinstance(value, str) or not isinstance(value, list):
        raise LayeredConfigError("allowed_remote_hosts_invalid")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or _has_control_chars(item):
            raise LayeredConfigError("allowed_remote_hosts_invalid")
        host = item.strip().lower()
        if not _valid_hostname(host):
            raise LayeredConfigError("allowed_remote_hosts_invalid")
        if host not in seen:
            seen.add(host)
            result.append(host)
    return result


def normalize_approved_verifiers(value) -> dict[str, str]:
    """Validate project-scoped named verifier registry (id -> single-line command)."""
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > 64:
        raise LayeredConfigError("approved_verifiers_invalid")
    out: dict[str, str] = {}
    for raw_k, raw_v in value.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise LayeredConfigError("approved_verifiers_invalid")
        key, cmd = raw_k.strip(), raw_v.strip()
        if not key or not _VERIFIER_ID_RE.fullmatch(key) or key in out:
            raise LayeredConfigError("approved_verifiers_invalid")
        if not cmd or len(cmd) > 1024 or _has_control_chars(cmd):
            raise LayeredConfigError("approved_verifiers_invalid")
        out[key] = cmd
    return dict(sorted(out.items()))
