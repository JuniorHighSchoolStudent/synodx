"""Layer 2: pure long-horizon orchestration policy defaults and validation.

Stdlib only, no filesystem or network IO, and no Layer >= 3 imports.
"""

from __future__ import annotations

from collections.abc import Mapping

LONG_HORIZON_POLICY_SCHEMA = "long-horizon-policy/1"
LONG_HORIZON_MODES = frozenset({"goal_persistent_hybrid", "goal", "persistent"})
LOOKBACK_TRIGGER_SCOPES = frozenset({
    "milestone_and_long_horizon",
    "always",
    "manual",
})

DEFAULT_LONG_HORIZON_POLICY = {
    "mode": "goal_persistent_hybrid",
    "require_stage_exit_receipt": True,
    "max_review_stall_rounds": 3,
    "auto_emit_handoff_pack_on_rotate": True,
    "lookback_trigger_scope": "milestone_and_long_horizon",
}

_POLICY_KEYS = frozenset(DEFAULT_LONG_HORIZON_POLICY)


class LongHorizonPolicyError(ValueError):
    """Policy validation failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _bool_field(raw: Mapping, key: str) -> bool:
    value = raw.get(key, DEFAULT_LONG_HORIZON_POLICY[key])
    if type(value) is not bool:
        raise LongHorizonPolicyError("long_horizon_policy_invalid")
    return value


def _stall_rounds_field(raw: Mapping) -> int:
    value = raw.get(
        "max_review_stall_rounds",
        DEFAULT_LONG_HORIZON_POLICY["max_review_stall_rounds"],
    )
    if type(value) is not int or not (1 <= value <= 10):
        raise LongHorizonPolicyError("long_horizon_policy_invalid")
    return value


def _choice_field(raw: Mapping, key: str, allowed: frozenset[str], code: str) -> str:
    value = raw.get(key, DEFAULT_LONG_HORIZON_POLICY[key])
    if not isinstance(value, str) or value not in allowed:
        raise LongHorizonPolicyError(code)
    return value


def normalize_long_horizon_policy(raw=None) -> dict:
    """Return validated long-horizon policy defaults, failing closed on invalid input."""
    if raw is None:
        return dict(DEFAULT_LONG_HORIZON_POLICY)
    if not isinstance(raw, Mapping):
        raise LongHorizonPolicyError("long_horizon_policy_invalid")
    if "schema" in raw and raw.get("schema") != LONG_HORIZON_POLICY_SCHEMA:
        raise LongHorizonPolicyError("long_horizon_policy_schema_invalid")
    if set(raw) - (_POLICY_KEYS | {"schema"}):
        raise LongHorizonPolicyError("long_horizon_policy_unknown_field")
    return {
        "mode": _choice_field(
            raw, "mode", LONG_HORIZON_MODES, "long_horizon_mode_invalid"),
        "require_stage_exit_receipt": _bool_field(
            raw, "require_stage_exit_receipt"),
        "max_review_stall_rounds": _stall_rounds_field(raw),
        "auto_emit_handoff_pack_on_rotate": _bool_field(
            raw, "auto_emit_handoff_pack_on_rotate"),
        "lookback_trigger_scope": _choice_field(
            raw, "lookback_trigger_scope", LOOKBACK_TRIGGER_SCOPES,
            "lookback_trigger_scope_invalid"),
    }
