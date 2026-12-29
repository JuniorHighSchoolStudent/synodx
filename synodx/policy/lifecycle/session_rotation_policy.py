"""Layer 2: pure session rotation policy defaults, validation and triggers.

Stdlib only, no filesystem or network IO, and no Layer >= 3 imports.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

SESSION_ROTATION_POLICY_SCHEMA = "session-rotation-policy/1"
DEFAULT_SAFE_REQUEST_BYTE_CAP = 24 * 1024 * 1024  # 24 MiB escape valve (< 30 MB API cap)
MIN_RECOMMENDED_COMPACTION_RATIO = 0.60
MIN_RECOMMENDED_SESSION_TURNS = 24

DEFAULT_SESSION_ROTATION_POLICY = {
    "enabled": False,
    "rotate_on_stage_boundary": True,
    "max_session_wall_sec": 3600,
    "max_session_turns": 24,
    "max_context_ratio": 0.80,
    "stall_convergence_threshold": 3,
}

_POLICY_KEYS = frozenset(DEFAULT_SESSION_ROTATION_POLICY) | {"max_request_bytes"}


class SessionRotationPolicyError(ValueError):
    """Policy validation failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _bool_field(raw: Mapping, key: str) -> bool:
    value = raw.get(key, DEFAULT_SESSION_ROTATION_POLICY[key])
    if type(value) is not bool:
        raise SessionRotationPolicyError("session_rotation_policy_invalid")
    return value


def _positive_int_field(raw: Mapping, key: str) -> int:
    value = raw.get(key, DEFAULT_SESSION_ROTATION_POLICY[key])
    if type(value) is not int or value <= 0:
        raise SessionRotationPolicyError("session_rotation_policy_invalid")
    return value


def _ratio_field(raw: Mapping) -> float:
    default = DEFAULT_SESSION_ROTATION_POLICY["max_context_ratio"]
    value = raw.get("max_context_ratio", default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SessionRotationPolicyError("session_rotation_policy_invalid")
    try:
        ratio = float(value)
    except (OverflowError, ValueError):
        raise SessionRotationPolicyError("session_rotation_policy_invalid") from None
    if not math.isfinite(ratio) or not 0.1 <= ratio <= 0.99:
        raise SessionRotationPolicyError("session_rotation_policy_invalid")
    return ratio


def normalize_session_rotation_policy(raw=None) -> dict:
    """Return validated policy defaults, failing closed on malformed input."""
    if raw is None:
        return dict(DEFAULT_SESSION_ROTATION_POLICY)
    if not isinstance(raw, Mapping):
        raise SessionRotationPolicyError("session_rotation_policy_invalid")
    if "schema" in raw and raw.get("schema") != SESSION_ROTATION_POLICY_SCHEMA:
        raise SessionRotationPolicyError("session_rotation_policy_schema_invalid")
    if set(raw) - (_POLICY_KEYS | {"schema"}):
        raise SessionRotationPolicyError("session_rotation_policy_unknown_field")
    result = {
        "enabled": _bool_field(raw, "enabled"),
        "rotate_on_stage_boundary": _bool_field(raw, "rotate_on_stage_boundary"),
        "max_session_wall_sec": _positive_int_field(raw, "max_session_wall_sec"),
        "max_session_turns": _positive_int_field(raw, "max_session_turns"),
        "max_context_ratio": _ratio_field(raw),
        "stall_convergence_threshold": _positive_int_field(
            raw, "stall_convergence_threshold"),
    }
    if "max_request_bytes" in raw:
        val = raw["max_request_bytes"]
        if type(val) is not int or not (65536 <= val <= 31457280):
            raise SessionRotationPolicyError("session_rotation_policy_invalid")
        result["max_request_bytes"] = val
    return result


def _metric_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _resource_reasons(metrics: Mapping, policy: Mapping) -> list[str]:
    reasons: list[str] = []
    wall_sec = _metric_number(metrics.get("wall_sec"))
    if wall_sec is not None and wall_sec >= policy["max_session_wall_sec"]:
        reasons.append("wall_time_limit")
    turns = _metric_number(metrics.get("turns"))
    if turns is not None and turns >= policy["max_session_turns"]:
        reasons.append("turn_count_limit")
    context_ratio = _metric_number(metrics.get("context_ratio"))
    if (context_ratio is not None
            and context_ratio >= policy["max_context_ratio"]):
        reasons.append("context_ratio_limit")
    request_bytes = _metric_number(metrics.get("request_bytes"))
    byte_cap = policy.get("max_request_bytes", DEFAULT_SAFE_REQUEST_BYTE_CAP)
    if request_bytes is not None and request_bytes >= byte_cap:
        reasons.append("request_byte_limit")
    return reasons


def evaluate_harness_compaction_priors(policy: Mapping | None) -> list[str]:
    """Return empirical HarnessTax warnings when compaction acts as an early savings button."""
    norm = normalize_session_rotation_policy(policy)
    if not norm["enabled"]:
        return []
    warnings: list[str] = []
    if norm["max_context_ratio"] < MIN_RECOMMENDED_COMPACTION_RATIO:
        warnings.append("early_compaction_sawtooth_risk")
    if norm["max_session_turns"] < MIN_RECOMMENDED_SESSION_TURNS:
        warnings.append("early_turn_rotation_cache_invalidation_risk")
    return warnings


def _convergence_reasons(checkpoint_eval, threshold: int) -> list[str]:
    if not isinstance(checkpoint_eval, Mapping):
        return []
    status = checkpoint_eval.get("status")
    zero_delta = _metric_number(checkpoint_eval.get("consecutive_zero_delta"))
    stalled = status == "stalled" or (
        zero_delta is not None and zero_delta >= threshold)
    drift = status in ("drift_detected", "semantic_drift_detected")
    reasons: list[str] = []
    if stalled:
        reasons.append("convergence_stalled")
    if drift:
        reasons.append("semantic_drift_detected")
    return reasons


def evaluate_rotation_trigger(session_metrics: dict,
                              checkpoint_eval: dict | None,
                              policy: dict | None) -> dict:
    """Evaluate all rotation trigger classes without spinning on idle sessions."""
    norm = normalize_session_rotation_policy(policy)
    if norm["enabled"] is not True:
        return {
            "should_rotate": False,
            "reasons": [],
            "policy_enabled": False,
            "idle_skipped": False,
        }
    metrics = session_metrics if isinstance(session_metrics, Mapping) else {}
    if metrics.get("status") != "active":
        return {
            "should_rotate": False,
            "reasons": [],
            "policy_enabled": True,
            "idle_skipped": True,
        }
    reasons: list[str] = []
    if (norm["rotate_on_stage_boundary"]
            and bool(metrics.get("stage_boundary_reached"))):
        reasons.append("stage_boundary")
    reasons.extend(_resource_reasons(metrics, norm))
    reasons.extend(_convergence_reasons(
        checkpoint_eval, norm["stall_convergence_threshold"]))
    return {
        "should_rotate": bool(reasons),
        "reasons": reasons,
        "policy_enabled": True,
        "idle_skipped": False,
    }
