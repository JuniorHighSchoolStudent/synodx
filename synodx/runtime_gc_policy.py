"""Runtime state GC policy: defaults, fail-closed normalization and eligibility.

Layer 2 module. Unknown or malformed input never degrades into a permissive
default for fields the caller did set.
"""

import math
from collections.abc import Mapping

RUNTIME_GC_POLICY_SCHEMA = "runtime-gc-policy/1"
FORCED_PROTECTED_SUBDIRS = ("gc-receipts", "gc-archives", "gc-leases", "gc-fences")
DEFAULT_PROTECTED_SUBDIRS = (*FORCED_PROTECTED_SUBDIRS, "mobile_sync", "config_wal", "toolchains")
DEFAULT_ALLOWED_EVIDENCE_CLASSES = ("scratch_runtime", "merged_worktree", "diagnostic_log")
EVIDENCE_CLASSES = (*DEFAULT_ALLOWED_EVIDENCE_CLASSES, "legacy_unlinked_store")
BACKUP_MODES = ("required", "local_only_exception")
SECONDS_PER_DAY = 86400.0
_FIELDS = frozenset({
    "enabled", "max_runtime_mb", "max_runtime_files", "terminal_retention_days",
    "auto_gc_on_terminal", "protected_subdirs", "hold_ids", "allow_worktree_prune",
    "allow_unlinked_runtime_dirs", "allowed_evidence_classes",
    "require_archive_verification", "backup_mode", "local_only_reason",
})
_DEFAULTS = {
    "enabled": False,
    "max_runtime_mb": 512.0,
    "max_runtime_files": 20000,
    "terminal_retention_days": 0.0,
    "auto_gc_on_terminal": False,
    "protected_subdirs": list(DEFAULT_PROTECTED_SUBDIRS),
    "hold_ids": [],
    "allow_worktree_prune": True,
    "allow_unlinked_runtime_dirs": False,
    "allowed_evidence_classes": list(DEFAULT_ALLOWED_EVIDENCE_CLASSES),
    "require_archive_verification": True,
    "backup_mode": "required",
    "local_only_reason": None,
}


class RuntimeGcPolicyError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def default_runtime_gc_policy() -> dict:
    return {**_DEFAULTS, "protected_subdirs": list(_DEFAULTS["protected_subdirs"]),
            "hold_ids": list(_DEFAULTS["hold_ids"]),
            "allowed_evidence_classes": list(_DEFAULTS["allowed_evidence_classes"])}


def _flag(raw: Mapping, key: str) -> bool:
    value = raw.get(key, _DEFAULTS[key])
    if type(value) is not bool:
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    return value


def _number(raw: Mapping, key: str, *, minimum: float,
            exclusive: bool = False, integer: bool = False):
    value = raw.get(key, _DEFAULTS[key])
    if integer:
        valid = type(value) is int
    else:
        valid = not isinstance(value, bool) and isinstance(value, (int, float))
    if not valid or not math.isfinite(value):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    if value < minimum or (exclusive and value == minimum):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    return int(value) if integer else float(value)


def _names(raw: Mapping, key: str) -> list:
    value = raw.get(key, _DEFAULTS[key])
    if not isinstance(value, list):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    names = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
        name = item.strip()
        if ".." in name or "/" in name or "\\" in name:
            raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
        if name not in names:
            names.append(name)
    return names


def _choice(raw: Mapping, key: str, allowed: tuple) -> str:
    value = raw.get(key, _DEFAULTS[key])
    if not isinstance(value, str) or value not in allowed:
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    return value


def _evidence_classes(raw: Mapping) -> list:
    value = raw.get("allowed_evidence_classes", _DEFAULTS["allowed_evidence_classes"])
    if not isinstance(value, list):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    if any(not isinstance(item, str) or item not in EVIDENCE_CLASSES for item in value):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    return list(dict.fromkeys(value))


def _local_only_reason(raw: Mapping, backup_mode: str):
    value = raw.get("local_only_reason", _DEFAULTS["local_only_reason"])
    if backup_mode == "local_only_exception":
        if not isinstance(value, str) or not value.strip():
            raise RuntimeGcPolicyError("local_only_reason_required")
        return value.strip()
    if value is not None:
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    return None


def normalize_runtime_gc_policy(raw: Mapping | None) -> dict:
    if raw is None:
        return default_runtime_gc_policy()
    if not isinstance(raw, Mapping):
        raise RuntimeGcPolicyError("runtime_gc_policy_invalid")
    if set(raw) - _FIELDS:
        raise RuntimeGcPolicyError("runtime_gc_policy_unknown_field")
    if not raw:
        return default_runtime_gc_policy()
    protected = _names(raw, "protected_subdirs")
    protected = [forced for forced in FORCED_PROTECTED_SUBDIRS if forced not in protected] + protected
    backup_mode = _choice(raw, "backup_mode", BACKUP_MODES)
    return {
        "enabled": _flag(raw, "enabled"),
        "max_runtime_mb": _number(raw, "max_runtime_mb", minimum=0.0, exclusive=True),
        "max_runtime_files": _number(raw, "max_runtime_files", minimum=1, integer=True),
        "terminal_retention_days": _number(raw, "terminal_retention_days", minimum=0.0),
        "auto_gc_on_terminal": _flag(raw, "auto_gc_on_terminal"),
        "protected_subdirs": protected,
        "hold_ids": _names(raw, "hold_ids"),
        "allow_worktree_prune": _flag(raw, "allow_worktree_prune"),
        "allow_unlinked_runtime_dirs": _flag(raw, "allow_unlinked_runtime_dirs"),
        "allowed_evidence_classes": _evidence_classes(raw),
        "require_archive_verification": _flag(raw, "require_archive_verification"),
        "backup_mode": backup_mode,
        "local_only_reason": _local_only_reason(raw, backup_mode),
    }


def _finite(value) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value))


def evaluate_gc_eligibility(entry: Mapping, policy: Mapping | None,
                            now_ts: float, *, normalized_policy: Mapping | None = None
                            ) -> tuple[bool, str]:
    norm = (normalized_policy if isinstance(normalized_policy, Mapping)
            else normalize_runtime_gc_policy(policy))
    if norm["enabled"] is not True:
        return False, "policy_disabled"
    state = entry.get("lifecycle_state") if isinstance(entry, Mapping) else None
    if state != "reclaimable_terminal":
        return False, f"state_not_reclaimable:{state}"
    terminal_ts = entry.get("terminal_ts") if isinstance(entry, Mapping) else None
    if not _finite(terminal_ts):
        return False, "terminal_time_unknown"
    if not _finite(now_ts):
        return False, "now_ts_invalid"
    retention = norm["terminal_retention_days"] * SECONDS_PER_DAY
    if float(now_ts) - float(terminal_ts) < retention:
        return False, "retention_window_active"
    return True, "eligible_terminal"
