"""Free-first cascade routing policy normalization and floor planning."""
import math
from collections.abc import Mapping, Sequence

from synodx.policy.routing.selection_policy_primitives import DEFAULT_TRAIT_MIN_EXEC_RANKS, HARD_FLOOR_TRAITS, VALID_TASK_TRAITS, SelectionPolicyError, _is_nonbool_int

_CASCADE_POLICY_FIELDS = frozenset({
    "free_first_try_traits", "trait_min_exec_ranks",
    "max_free_trials_per_dispatch", "escalate_on_verify_failure",
    "suppress_prompt_length_for_packages", "circuit_breaker_enabled",
    "circuit_min_samples", "circuit_min_pass_rate",
    "circuit_half_open_cooldown_sec", "handoff_max_chars",
})
_BOOL_CASCADE_FIELDS = (
    "escalate_on_verify_failure", "suppress_prompt_length_for_packages",
    "circuit_breaker_enabled",
)
_COMPLEXITY_MIN_RANKS = {"simple": 1, "medium": 2, "complex": 3}
def default_cascade_routing_policy() -> dict:
    return {
        "free_first_try_traits": [
            "test_scaffold",
            "fixture_generation",
            "domain_module",
            "adapter_integration",
        ],
        "trait_min_exec_ranks": dict(DEFAULT_TRAIT_MIN_EXEC_RANKS),
        "max_free_trials_per_dispatch": 1,
        "escalate_on_verify_failure": True,
        "suppress_prompt_length_for_packages": True,
        "circuit_breaker_enabled": True,
        "circuit_min_samples": 5,
        "circuit_min_pass_rate": 0.2,
        "circuit_half_open_cooldown_sec": 86400,
        "handoff_max_chars": 4000,
    }


def _cascade_invalid():
    raise SelectionPolicyError("cascade_routing_policy_invalid")
def _normalize_cascade_traits(value) -> list[str]:
    if not isinstance(value, list):
        _cascade_invalid()
    seen = set()
    result = []
    for item in value:
        if (not isinstance(item, str) or item not in VALID_TASK_TRAITS
                or item in HARD_FLOOR_TRAITS or item in seen):
            _cascade_invalid()
        seen.add(item)
        result.append(item)
    return result
def _normalize_cascade_ranks(value) -> dict[str, int]:
    if not isinstance(value, Mapping):
        _cascade_invalid()
    ranks = dict(DEFAULT_TRAIT_MIN_EXEC_RANKS)
    for trait, rank in value.items():
        if not isinstance(trait, str) or trait not in VALID_TASK_TRAITS:
            _cascade_invalid()
        if not _is_nonbool_int(rank) or not 1 <= rank <= 3:
            _cascade_invalid()
        if trait in HARD_FLOOR_TRAITS and rank < 3:
            _cascade_invalid()
        ranks[trait] = rank
    return ranks
def normalize_cascade_routing_policy(raw) -> dict:
    if raw is None:
        return default_cascade_routing_policy()
    if not isinstance(raw, Mapping):
        raise SelectionPolicyError("cascade_routing_policy_invalid")
    if set(raw) - _CASCADE_POLICY_FIELDS:
        raise SelectionPolicyError("cascade_routing_policy_unknown_field")
    result = default_cascade_routing_policy()
    if "free_first_try_traits" in raw:
        result["free_first_try_traits"] = _normalize_cascade_traits(
            raw["free_first_try_traits"])
    if "trait_min_exec_ranks" in raw:
        result["trait_min_exec_ranks"] = _normalize_cascade_ranks(
            raw["trait_min_exec_ranks"])
    if "max_free_trials_per_dispatch" in raw:
        value = raw["max_free_trials_per_dispatch"]
        if not _is_nonbool_int(value) or value not in (0, 1):
            _cascade_invalid()
        result["max_free_trials_per_dispatch"] = value
    for field in _BOOL_CASCADE_FIELDS:
        if field in raw:
            if type(raw[field]) is not bool:
                _cascade_invalid()
            result[field] = raw[field]
    if "circuit_min_samples" in raw:
        value = raw["circuit_min_samples"]
        if not _is_nonbool_int(value) or value < 1:
            _cascade_invalid()
        result["circuit_min_samples"] = value
    if "circuit_min_pass_rate" in raw:
        value = raw["circuit_min_pass_rate"]
        try:
            number = float(value)
            valid = (isinstance(value, (int, float))
                     and not isinstance(value, bool)
                     and math.isfinite(number) and 0.0 <= number <= 1.0)
        except (OverflowError, TypeError, ValueError):
            valid = False
        if not valid:
            _cascade_invalid()
        result["circuit_min_pass_rate"] = float(value)
    if "circuit_half_open_cooldown_sec" in raw:
        value = raw["circuit_half_open_cooldown_sec"]
        if not _is_nonbool_int(value) or value < 0:
            _cascade_invalid()
        result["circuit_half_open_cooldown_sec"] = value
    if "handoff_max_chars" in raw:
        value = raw["handoff_max_chars"]
        if not _is_nonbool_int(value) or not 256 <= value <= 32000:
            _cascade_invalid()
        result["handoff_max_chars"] = value
    return result
def _cascade_policy_body(policy):
    if isinstance(policy, Mapping) and "cascade_routing_policy" in policy:
        return policy["cascade_routing_policy"]
    return policy
def resolve_trait_min_rank(task_trait: str | None,
                           policy: Mapping | None = None) -> int:
    if task_trait is None:
        return 1
    if not isinstance(task_trait, str) or task_trait not in VALID_TASK_TRAITS:
        raise SelectionPolicyError("unknown_task_trait")
    norm = normalize_cascade_routing_policy(_cascade_policy_body(policy))
    return norm["trait_min_exec_ranks"][task_trait]
def _complexity_rank(value) -> int:
    return _COMPLEXITY_MIN_RANKS.get(value, 1) if isinstance(value, str) else 1
def resolve_cascade_floor_plan(
    *, task_trait: str | None, cost_balance_mode: str | None,
    auto_escalate: bool, explicit_complexity: str | None,
    prompt_declared_complexity: str | None, explicit_exec_roles: str | None,
    policy: Mapping | None = None
) -> dict:
    norm = normalize_cascade_routing_policy(_cascade_policy_body(policy))
    trait_rank = resolve_trait_min_rank(task_trait, norm)
    hard_min = max(_complexity_rank(explicit_complexity),
                   _complexity_rank(prompt_declared_complexity))
    baseline = max(trait_rank, hard_min)
    roles_explicit = (
        isinstance(explicit_exec_roles, str)
        and bool(explicit_exec_roles.strip())
        and explicit_exec_roles.strip().lower() != "auto")
    if (roles_explicit or explicit_complexity not in (None, "auto")
            or prompt_declared_complexity is not None):
        eligible, free_rank, reason = False, None, "explicit_override"
    elif cost_balance_mode != "free_first_weighted":
        eligible, free_rank, reason = False, None, "mode_not_free_first"
    elif auto_escalate is not True:
        eligible, free_rank, reason = False, None, "auto_escalate_disabled"
    elif baseline >= 3:
        eligible, free_rank, reason = False, None, "hard_floor_trait"
    elif baseline == 1:
        eligible, free_rank, reason = False, None, "natural_e3_floor"
    elif norm["max_free_trials_per_dispatch"] < 1:
        eligible, free_rank, reason = False, None, "max_free_trials_zero"
    elif task_trait in norm["free_first_try_traits"]:
        eligible, free_rank, reason = True, 1, "free_first_try_trait"
    else:
        eligible, free_rank, reason = False, None, "trait_not_in_free_try_list"
    effective_start = 1 if (free_rank == 1 or baseline == 1) else baseline
    return {
        "trait_min_exec_rank": trait_rank,
        "hard_min_exec_rank": hard_min,
        "baseline_min_rank": baseline,
        "free_trial_min_rank": free_rank,
        "effective_start_min_rank": effective_start,
        "escalation_min_rank": baseline,
        "free_trial_eligible": eligible,
        "free_trial_reason": reason,
        "max_free_trials": norm["max_free_trials_per_dispatch"],
    }
def _fingerprint_changed(current, last) -> bool:
    if not (isinstance(current, str) and isinstance(last, str)):
        return False
    if not current.strip() or not last.strip():
        return False
    return current.strip() != last.strip()
def evaluate_free_trial_circuit(
    samples: Sequence[Mapping], *, policy: Mapping | None = None,
    now_ts: int | None = None, current_fingerprint: str | None = None
) -> dict:
    norm = normalize_cascade_routing_policy(_cascade_policy_body(policy))
    sample_count = 0
    pass_count = 0
    last_ts = None
    last_fingerprint = None
    latest_seen = False
    for item in samples or ():
        if not isinstance(item, Mapping):
            continue
        passed = item.get("passed")
        if not isinstance(passed, bool):
            continue
        ts, fingerprint = item.get("ts"), item.get("fingerprint")
        if not latest_seen:
            last_ts, last_fingerprint, latest_seen = ts, fingerprint, True
        elif _is_nonbool_int(ts) and (
                not _is_nonbool_int(last_ts) or ts > last_ts):
            last_ts, last_fingerprint = ts, fingerprint
        sample_count += 1
        if passed:
            pass_count += 1
    pass_rate = (pass_count / sample_count) if sample_count else None
    if (not norm["circuit_breaker_enabled"]
            or sample_count < norm["circuit_min_samples"]
            or (pass_rate is not None
                and pass_rate >= norm["circuit_min_pass_rate"])):
        state, skip, reason = "closed", False, None
    elif _fingerprint_changed(current_fingerprint, last_fingerprint):
        state, skip, reason = "half_open", False, "fingerprint_changed"
    elif (norm["circuit_half_open_cooldown_sec"] > 0
          and _is_nonbool_int(now_ts) and _is_nonbool_int(last_ts)
          and now_ts - last_ts >= norm["circuit_half_open_cooldown_sec"]):
        state, skip, reason = "half_open", False, "cooldown_elapsed"
    else:
        state, skip, reason = "open", True, "free_trial_circuit_open"
    return {
        "state": state,
        "skip_free_trial": skip,
        "reason": reason,
        "sample_count": sample_count,
        "pass_count": pass_count,
        "pass_rate": pass_rate,
        "last_ts": last_ts,
        "last_fingerprint": last_fingerprint,
    }
