"""Layer 2 pure policy for dashboard squad presets and governance impact."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
from importlib import import_module
import re
from types import MappingProxyType

# Layer 1 tier taxonomy SSOT; stdlib importlib keeps this pure-policy module's
# static import graph stdlib-only while binding the canonical rank/normalizers.
_tier_ssot = import_module("synodx.runtime.evidence.capability_evidence_tiers")
AUDIT_RANK = _tier_ssot.AUDIT_RANK
normalize_capability_tier = _tier_ssot.normalize_capability_tier
resolve_item_taxonomy_version = _tier_ssot.resolve_item_taxonomy_version

# Legacy compatibility view derived from Layer 1 AUDIT_RANK (no local rank literals).
TIER_RANK: Mapping[str, int] = MappingProxyType({
    "tier_s1": AUDIT_RANK["tier_s1"],
    "tier_s": AUDIT_RANK["tier_s2"],
    "tier_s2": AUDIT_RANK["tier_s3"],
})

OPAQUE_REASON_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")

ALLOWED_FEASIBILITY_REASONS: frozenset[str] = frozenset({
    "ok",
    "allocation_preview_unavailable",
    "quorum_feasibility_unavailable",
    "insufficient_distinct_families",
    "insufficient_reviewers",
    "insufficient_supervisors",
    "insufficient_audit_candidates",
    "insufficient_exec_candidates",
    "no_eligible_candidates",
    "pool_gate_blocked",
    "tier_floor_unmet",
    "quota_exhausted",
    "matrix_unavailable",
    "role_model_binding_unsatisfied",
    "role_model_binding_ambiguous",
    "quorum_shortage",
})

_KEY_MERGE_FIELDS: frozenset[str] = frozenset({
    "audit_role_min_tiers",
    "session_rotation_policy",
})

_PRESET_SPECS: tuple[dict, ...] = (
    {
        "preset_id": "observe_audit",
        "label": "只读观察审计",
        "summary": "保持只读观察态，优先零成本加权调度并关闭自动会话轮换，保留既有审监门槛与方案评审设置。",
        "patch": {
            "mode": "observe",
            "cost_balance_mode": "free_first_weighted",
            "session_rotation_policy": {"enabled": False},
        },
    },
    {
        "preset_id": "balanced_delivery",
        "label": "均衡协作交付",
        "summary": "启用执行态与方案交叉评审，配置 2 审 + 1 监与顶级审监档位，兼顾协作效率与治理护栏。",
        "patch": {
            "mode": "active",
            "cost_balance_mode": "free_first_weighted",
            "quorum_min_reviewers": 2,
            "quorum_min_supervisors": 1,
            "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
            "require_plan_review": True,
        },
    },
    {
        "preset_id": "strict_governance",
        "label": "严格治理护栏",
        "summary": "启用执行态、方案交叉评审与自动会话轮换，配置 3 审 + 2 监与顶级审监档位。",
        "patch": {
            "mode": "active",
            "cost_balance_mode": "free_first_weighted",
            "quorum_min_reviewers": 3,
            "quorum_min_supervisors": 2,
            "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
            "require_plan_review": True,
            "session_rotation_policy": {"enabled": True},
        },
    },
)

_PRESET_BY_ID: Mapping[str, dict] = MappingProxyType({
    item["preset_id"]: item for item in _PRESET_SPECS
})

_DETECT_ORDER: tuple[str, ...] = (
    "strict_governance",
    "balanced_delivery",
    "observe_audit",
)


class SquadPresetPolicyError(ValueError):
    """Fail-closed policy error carrying a stable opaque error code."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def list_squad_presets() -> list[dict]:
    """Return deep-copied metadata and patches for all immutable presets."""
    return [
        {
            "preset_id": item["preset_id"],
            "label": item["label"],
            "summary": item["summary"],
            "patch": copy.deepcopy(item["patch"]),
        }
        for item in _PRESET_SPECS
    ]


def resolve_preset_patch(preset_id: object) -> dict:
    """Resolve a preset identifier to a deep-copied project-only patch."""
    if not isinstance(preset_id, str) or preset_id not in _PRESET_BY_ID:
        raise SquadPresetPolicyError("unknown_squad_preset")
    return copy.deepcopy(_PRESET_BY_ID[preset_id]["patch"])


def _merge_dict_field(current_val: object, patch_val: Mapping) -> dict:
    """Apply key-level merge semantics matching layered_config_manager."""
    merged = copy.deepcopy(dict(current_val)) if isinstance(current_val, Mapping) else {}
    for key, value in patch_val.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _field_matches_preset(effective: Mapping, field: str, expected: object) -> bool:
    current = effective.get(field)
    if field == "session_rotation_policy":
        return (
            isinstance(current, Mapping)
            and isinstance(expected, Mapping)
            and current.get("enabled") is expected.get("enabled")
        )
    if field == "audit_role_min_tiers":
        if not isinstance(current, Mapping) or not isinstance(expected, Mapping):
            return False
        return all(current.get(role) == tier for role, tier in expected.items())
    return type(current) is type(expected) and current == expected


def detect_active_preset(effective_config: Mapping | None) -> str:
    """Identify the matching preset id or return 'custom'."""
    effective = effective_config if isinstance(effective_config, Mapping) else {}
    for preset_id in _DETECT_ORDER:
        patch = _PRESET_BY_ID[preset_id]["patch"]
        if all(_field_matches_preset(effective, field, val) for field, val in patch.items()):
            return preset_id
    return "custom"


def compute_preset_field_diffs(effective_config: Mapping | None, patch: Mapping) -> list[dict]:
    """Compute structured before/after diffs with key-level dict merge views."""
    effective = effective_config if isinstance(effective_config, Mapping) else {}
    diffs: list[dict] = []
    for field, patch_val in patch.items():
        before = copy.deepcopy(effective.get(field))
        if field in _KEY_MERGE_FIELDS and isinstance(patch_val, Mapping):
            after = _merge_dict_field(before, patch_val)
        else:
            after = copy.deepcopy(patch_val)
        if type(before) is not type(after) or before != after:
            diffs.append({"field": field, "before": before, "after": after})
    return diffs


def _normalize_tier_map(tiers: Mapping, taxonomy_version: int) -> dict | None:
    """Normalize every tier of an audit-role-min-tiers mapping under one version."""
    normalized = {}
    for role, val in tiers.items():
        if not isinstance(val, str):
            return None
        tier = normalize_capability_tier(val, taxonomy_version=taxonomy_version)
        if tier not in AUDIT_RANK:
            return None
        normalized[role] = tier
    return normalized


def _validate_audit_tier_floor(effective: Mapping, patch: Mapping) -> None:
    """Fail-closed block on tier rank decrease, key removal, or unknown tiers."""
    if "audit_role_min_tiers" not in patch:
        return
    patch_tiers = patch["audit_role_min_tiers"]
    if not isinstance(patch_tiers, Mapping):
        raise SquadPresetPolicyError("preset_tier_downgrade_forbidden")
    raw_current = effective.get("audit_role_min_tiers")
    if raw_current is not None and not isinstance(raw_current, Mapping):
        raise SquadPresetPolicyError("preset_tier_downgrade_forbidden")
    current_tiers = dict(raw_current) if isinstance(raw_current, Mapping) else {}
    cur_norm = _normalize_tier_map(
        current_tiers, resolve_item_taxonomy_version(effective, default=1))
    patch_norm = _normalize_tier_map(
        patch_tiers, resolve_item_taxonomy_version(patch, default=1))
    if cur_norm is None or patch_norm is None:
        raise SquadPresetPolicyError("preset_tier_downgrade_forbidden")
    merged_tiers = _merge_dict_field(cur_norm, patch_norm)
    for role, cur_tier in cur_norm.items():
        if role not in merged_tiers:
            raise SquadPresetPolicyError("preset_tier_downgrade_forbidden")
        next_tier = merged_tiers[role]
        if next_tier not in AUDIT_RANK or AUDIT_RANK[next_tier] < AUDIT_RANK[cur_tier]:
            raise SquadPresetPolicyError("preset_tier_downgrade_forbidden")


def _is_int_decreased(current: object, nxt: object) -> bool:
    return (
        type(current) is int
        and type(nxt) is int
        and nxt < current
    )


def _collect_downgrade_fields(effective: Mapping, patch: Mapping) -> list[str]:
    downgrades: list[str] = []
    if "quorum_min_reviewers" in patch and _is_int_decreased(
        effective.get("quorum_min_reviewers"), patch.get("quorum_min_reviewers")
    ):
        downgrades.append("quorum_min_reviewers")
    if "quorum_min_supervisors" in patch and _is_int_decreased(
        effective.get("quorum_min_supervisors"), patch.get("quorum_min_supervisors")
    ):
        downgrades.append("quorum_min_supervisors")
    if effective.get("require_plan_review") is True and patch.get("require_plan_review") is False:
        downgrades.append("require_plan_review")
    if "session_rotation_policy" in patch and isinstance(patch["session_rotation_policy"], Mapping):
        cur_srp = effective.get("session_rotation_policy")
        merged_srp = _merge_dict_field(cur_srp, patch["session_rotation_policy"])
        if isinstance(cur_srp, Mapping) and cur_srp.get("enabled") is True and merged_srp.get("enabled") is False:
            downgrades.append("session_rotation_policy")
    if effective.get("mode") == "active" and patch.get("mode") == "observe":
        downgrades.append("mode")
    return downgrades


def analyze_preset_governance_impact(
    effective_config: Mapping | None,
    patch: Mapping,
    *,
    governance_digest_keys: Iterable[str],
) -> dict:
    """Analyze governance elevation, downgrades, and owner/confirmation gates."""
    effective = effective_config if isinstance(effective_config, Mapping) else {}
    _validate_audit_tier_floor(effective, patch)
    field_diffs = compute_preset_field_diffs(effective, patch)
    downgrade_fields = _collect_downgrade_fields(effective, patch)
    mode_elevated = effective.get("mode") == "observe" and patch.get("mode") == "active"
    digest_keys = frozenset(governance_digest_keys or ())
    touches_digest = any(item["field"] in digest_keys for item in field_diffs)
    requires_owner = bool(mode_elevated or downgrade_fields or touches_digest)
    requires_confirmation = bool(mode_elevated or downgrade_fields)
    return {
        "field_diffs": field_diffs,
        "governance_downgrade_fields": downgrade_fields,
        "mode_elevated": mode_elevated,
        "touches_governance_digest_keys": touches_digest,
        "requires_owner_elevation": requires_owner,
        "requires_governance_confirmation": requires_confirmation,
    }


def sanitize_feasibility_reason(raw: object) -> str:
    """Collapse any non-allowlisted or non-opaque reason to a safe constant."""
    if not isinstance(raw, str):
        return "quorum_feasibility_unavailable"
    normalized = raw.strip().lower()
    if normalized in ALLOWED_FEASIBILITY_REASONS and bool(OPAQUE_REASON_RE.fullmatch(normalized)):
        return normalized
    return "quorum_feasibility_unavailable"
