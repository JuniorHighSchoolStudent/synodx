"""Compatibility facade for user selection policy (thin re-export layer)."""
from .capability_evidence_tiers import (
    ACCEPTED_V2_INPUT_TIERS, ALL_TIERS, ALLOWED_DEGRADED_AUDIT_TIERS,
    AUDIT_RANK, CANONICAL_ALL_TIERS, CANONICAL_AUDIT_TIERS,
    CANONICAL_EXEC_TIERS, CURRENT_TIER_TAXONOMY_VERSION, EXEC_RANK,
    V1_TO_V2_TIER_MAP, V2_TIER_ALIASES, normalize_capability_tier,
    parse_tier_taxonomy_version, resolve_item_taxonomy_version,
)
from .cost_quota_policy import DEFAULT_COST_BALANCE_MODE, VALID_COST_BALANCE_MODES
from .model_family_generation import annotate_family_generations
from .model_selection_config_helper import (
    annotate_model_preferences, binding_explicitly_targets_pool,
    normalize_pool_model_controls, normalize_pool_model_lists,
    normalize_pool_preferred_models, normalize_role_model_bindings,
    resolve_effective_pool_model_controls,
)
from .policy.selection_audit_and_roles import (
    INLINE_FIRST_AUDIT_PURPOSES, VALID_ADVISORY_SEAT_TOOL_ACCESS,
    VALID_AUDIT_CONTEXT_MODES, VALID_AUDIT_PURPOSES, VALID_REQUIRED_TOOL_ACCESS,
    _AUDIT_CAPABILITY_POLICY_BOOL_FIELDS, _AUDIT_CAPABILITY_POLICY_CHOICES,
    _AUDIT_CAPABILITY_POLICY_FIELDS, _AUDIT_CAPABILITY_POLICY_INT_RANGES,
    _audit_capability_invalid, _role_rule_matches, _valid_role_rule,
    default_audit_capability_policy, evaluate_pool_role_allowed,
    normalize_audit_capability_policy, normalize_pool_allowed_roles,
    resolve_audit_capability_requirement, resolve_audit_role_min_rank,
)
from .policy.selection_cascade_policy import (
    _BOOL_CASCADE_FIELDS, _CASCADE_POLICY_FIELDS, _COMPLEXITY_MIN_RANKS,
    _cascade_invalid, _cascade_policy_body, _complexity_rank,
    _fingerprint_changed, _normalize_cascade_ranks, _normalize_cascade_traits,
    default_cascade_routing_policy, evaluate_free_trial_circuit,
    normalize_cascade_routing_policy, resolve_cascade_floor_plan,
    resolve_trait_min_rank,
)
from .policy.selection_policy_evaluator import (
    _check_pool_controls_conflict, _digest, _explicit_pool_bound_roles,
    _filtered, _model_preferences, _partition, _pool_lists, _pool_weight_blocked,
    _reason, _selection_result, _str_set, _with_preferences,
    apply_user_selection_policy, evaluate_model_selection_block,
    validate_selection_policy,
)
from .policy.selection_policy_primitives import (
    ADVISORY_ROLE_RE, DEFAULT_TRAIT_MIN_EXEC_RANKS,
    HARD_FLOOR_TRAITS, RANKING_PREFERENCES, SELECTION_POLICY_SCHEMA,
    SELECTION_RESULT_SCHEMA, UNKNOWN_FAMILY_SENTINELS, VALID_TASK_TRAITS,
    SelectionPolicyError, _ADVISORY_ROLE_RE, _DEFAULT_ADVISORY_PAID_COST_CAP_RATIO,
    _DEFAULT_COST_TOLERANCE_ABS, _DEFAULT_COST_TOLERANCE_RATIO,
    _DEFAULT_DEFICIT_CLAMP_MAX, _DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC,
    _FAMILY_TOKEN_RE, _FILTER_FIELDS, _POLICY_FLOAT_DEFAULTS,
    _POLICY_FLOAT_RANGES, _is_nonbool_int, _normalize_public_prior_path,
    _parse_policy_taxonomy_version, _string, _strings, _tier_mapping,
    is_protected_audit_seat, normalize_cost_balance_mode,
    normalize_family_tokens, resolve_effective_family,
)
from .policy.selection_pool_deficits import (
    _clip_deficit, _deficit_entry, _finite_deficit_number, decay_pool_deficits,
    normalize_pool_usage_weights, normalize_prior_pool_usage,
    pool_pressure_metrics, update_pool_deficits,
)
from .pool_gate_policy import (
    POOL_GATE_FIELDS, PoolGatePolicyError, disabled_pools_from_policy,
    evaluate_pool_gate, normalize_pool_gate_policy,
)
