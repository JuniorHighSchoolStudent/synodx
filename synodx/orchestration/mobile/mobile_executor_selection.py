"""Layer 4: mobile turn executor loading, eligibility, and model selection."""
from __future__ import annotations
from collections.abc import Mapping, Sequence
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, derive_tier
from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.routing.cost_routing_policy import order_models_by_credit, resolve_config_credit, satisfies_exec_tier
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, effective_entry, non_interactive_capability, resolve_entry_for_mode, validate_readonly_tool_access, validate_work_approval_mode
from synodx.policy.config.layered_config_manager import load_effective_config, load_public_prior_for_config
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.policy.config.model_selection_config_helper import _role_binding_matches, binding_explicitly_targets_pool, parse_role_binding_target, resolve_effective_pool_model_controls
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.orchestration.projects.project_capability_matrix import executor_command_ready, load_exhausted_models, load_model_metadata_index, resolve_effective_executor_rows
from synodx.runtime.discovery.runtime_model_probe import cached_pool_models
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixCorruptError, encode_model_key,
    load_project_active_cooldowns, lookup_active_cooldown,
)
from synodx.policy.routing.selection_audit_and_roles import SelectionPolicyError, resolve_audit_role_min_rank
from synodx.policy.routing.user_selection_policy import evaluate_model_selection_block, evaluate_pool_role_allowed, normalize_pool_preferred_models as norm_prefs, normalize_pool_usage_weights as norm_weights

_SPEC = "invalid_executor_spec"
def resolve_turn_executors_path(project_root: Path) -> Path:
    return resolve_project_runtime_dir(project_root) / "turn-executors.json"
def load_turn_executors(project_root: Path, *, executors_path: Path | None = None,
                        fallback_paths: Sequence[Path] | tuple[Path, ...] = (),
                        enabled_pools: set[str] | Sequence[str] | None = None) -> list[dict]:
    try:
        return resolve_effective_executor_rows(
            project_root, executors_path=executors_path, fallback_paths=fallback_paths,
            enabled_pools=enabled_pools, strict_local=True)
    except ValueError:
        raise TaskTurnError(_SPEC, status_code=400) from None
def _str_set(value) -> set:
    items = (list, tuple, set, frozenset)
    return {s.strip() for s in value if isinstance(s, str) and s.strip()} if isinstance(value, items) else set()
def _named_model(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
def _credit_multipliers(config: dict) -> dict:
    table = config.get("model_credit_multipliers")
    return table if isinstance(table, dict) else {}
def _tier_overrides(config: dict) -> dict:
    table = config.get("model_tier_overrides")
    if not isinstance(table, dict):
        return {}
    return {model: tier.strip() for model, tier in table.items() if isinstance(tier, str) and tier.strip()}
def _probed_tiers(probed: dict | None, pool: str) -> dict:
    pool = str(pool or "").strip()
    return {m["model_id"]: m["capability_tier"].strip() for m in (probed or {}).get(pool, ())
            if isinstance(m, dict) and isinstance(m.get("model_id"), str) and isinstance(m.get("capability_tier"), str) and m["capability_tier"].strip()}
def _effective_role(exec_tier, role) -> str | None:
    if isinstance(role, str) and role.strip():
        return role.strip()
    return {"tier_e1": "EXEC-E1", "tier_e2": "EXEC-E2", "tier_e3": "EXEC-E3"}.get(exec_tier)
def _cost_balance_mode(config: dict) -> str:
    return config.get("cost_balance_mode") or "weighted_then_cost"
def _cost_ordering_active(config: dict, exec_tier) -> bool:
    mode_bal = _cost_balance_mode(config)
    return (exec_tier is not None
            or mode_bal in ("free_first_weighted", "cost_first")
            or config.get("ranking_preference") == "cost_first")
def _audit_min_rank(config: dict, mode: str | None, exec_tier, eff_role: str | None) -> int | None:
    if exec_tier is not None or mode != "ask" or not eff_role:
        return None
    upper = eff_role.upper()
    raw_tiers = config.get("audit_role_min_tiers")
    explicit = isinstance(raw_tiers, Mapping) and bool(raw_tiers)
    if not (upper == "REVIEW" or upper.startswith("REVIEW-") or upper == "SUP" or upper.startswith("SUP-") or explicit):
        return None
    try:
        ranks = resolve_audit_role_min_rank((eff_role,), raw_tiers if explicit else {})
    except SelectionPolicyError:
        return None
    return ranks.get(eff_role)
def _audit_tier_ok(model: str | None, config: dict, min_rank: int | None, probed_tiers: dict | None = None,
                   *, pool: str | None = None, prior=None) -> bool:
    if min_rank is None:
        return True
    tier = _model_tier(model, config, probed_tiers, pool=pool, prior=prior)
    return AUDIT_RANK.get(tier, 0) >= min_rank
def _cooldown_ev_tier(mode: str | None) -> str | None:
    return "verified_readonly_invocation" if mode == "ask" else ("verified_isolated_write" if mode == "work" else None)
def _is_cooled(cooldowns: Mapping | None, pool: str, model: str | None, mode: str | None) -> bool:
    if not cooldowns or not isinstance(model, str) or not model.strip():
        return False
    return lookup_active_cooldown(cooldowns, pool, model.strip(), evidence_tier=_cooldown_ev_tier(mode)) is not None
def _public_prior(project_root, config: dict):
    return load_public_prior_for_config(project_root, config) if config.get("public_prior_path") else None
def _pool_model_list(config: dict, field: str, pool: str) -> list:
    table = config.get(field)
    if not isinstance(table, dict):
        return []
    items = table.get(pool)
    return [item.strip() for item in items if isinstance(item, str) and item.strip()] if isinstance(items, (list, tuple, set, frozenset)) else []
def _binding_for_role(config: dict, eff_role: str | None):
    bindings = config.get("role_model_bindings")
    if not eff_role or not isinstance(bindings, dict) or eff_role not in bindings:
        return None
    raw = bindings.get(eff_role)
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""
def _binding_matches(pool: str, model: str | None, raw: str) -> bool:
    if not raw or not isinstance(model, str) or not model.strip():
        return False
    model = model.strip()
    profile = encode_model_key(pool, model)
    try:
        kind, target = parse_role_binding_target(raw)
    except ValueError:
        return False
    return profile == raw or _role_binding_matches(kind, target, model, profile)
def _model_tier(model: str | None, config: dict, probed_tiers: dict | None = None, *,
                pool: str | None = None, prior=None) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    tiers = probed_tiers or {}
    probed = tiers.get(model) or tiers.get(model.strip())
    try:
        return derive_tier(model.strip(), model_tier_overrides=_tier_overrides(config),
                           probed_tier=probed, pool=pool, prior=prior)
    except ValueError:
        return None
def _global_excluded(config: dict) -> set:
    return _str_set(config.get("exclude_models"))
def _exec_tier_ok(model: str | None, config: dict, exec_tier: str | None, probed_tiers: dict | None = None,
                  *, pool: str | None = None, prior=None) -> bool:
    return True if exec_tier is None else satisfies_exec_tier(
        _model_tier(model, config, probed_tiers, pool=pool, prior=prior), exec_tier)
def _uses_model_slot(entry: dict) -> bool:
    argv = entry.get("argv_template") or []
    if any(isinstance(part, str) and "{model}" in part for part in argv):
        return True
    env = entry.get("env")
    if not isinstance(env, dict):
        return False
    return any(isinstance(value, str) and "{model}" in value for value in env.values())
def _candidate_list(pool: str, entry: dict, config: dict, candidate_models, probed: dict | None = None) -> list:
    pool, named = str(pool or "").strip(), _named_model(entry.get("model_id"))
    if candidate_models is not None:
        return [str(model) for model in candidate_models]
    if not _uses_model_slot(entry):
        return [named] if named else []
    prefs = norm_prefs(config.get("pool_preferred_models") or {}).get(pool) or []
    included = _pool_model_list(config, "pool_include_models", pool)
    discovered = [m["model_id"] for m in (probed or {}).get(pool, ()) if isinstance(m, dict) and isinstance(m.get("model_id"), str)]
    base = list(dict.fromkeys([*prefs, *([named] if named else []), *discovered]))
    return base if base else list(dict.fromkeys(included))
def resolve_pool_model(pool: str, entry: dict, config: dict, *,
                       exec_tier: str | None = None,
                       candidate_models: list | None = None,
                       probed: dict | None = None,
                       model_meta: dict | None = None,
                       exhausted_models: set | None = None,
                       role: str | None = None,
                       prior=None,
                       mode: str | None = None,
                       active_cooldowns: Mapping | None = None) -> str | None:
    pool = str(pool or "").strip()
    named, pt, exhausted = _named_model(entry.get("model_id")), _probed_tiers(probed, pool), exhausted_models or ()
    eff_role = _effective_role(exec_tier, role)
    binding = _binding_for_role(config, eff_role)
    bindings = config.get("role_model_bindings")
    audit_floor = _audit_min_rank(config, mode, exec_tier, eff_role)
    if model_meta is None:
        model_meta = {(str(p).strip(), m["model_id"].strip()): m for p, rows in (probed or {}).items()
                      for m in rows if isinstance(m, dict) and isinstance(m.get("model_id"), str) and m["model_id"].strip()}
    if not _uses_model_slot(entry):
        meta = model_meta.get((pool, named.strip())) if named else None
        if named is None or (pool, named) in exhausted or _is_cooled(active_cooldowns, pool, named, mode):
            return None
        explicit = binding_explicitly_targets_pool(eff_role, pool, named, bindings)
        if evaluate_model_selection_block(pool, named, config, meta, explicit_binding=explicit) is not None:
            return None
        if binding is not None and not _binding_matches(pool, named, binding):
            return None
        if candidate_models is not None and named not in {str(m) for m in candidate_models}:
            return None
        if exec_tier is not None and (named in _global_excluded(config) or not _exec_tier_ok(named, config, exec_tier, pt, pool=pool, prior=prior)):
            return None
        if not _audit_tier_ok(named, config, audit_floor, pt, pool=pool, prior=prior):
            return None
        return named
    candidates = []
    for model in _candidate_list(pool, entry, config, candidate_models, probed):
        if not model or (pool, model.strip()) in exhausted or _is_cooled(active_cooldowns, pool, model, mode):
            continue
        explicit = binding_explicitly_targets_pool(eff_role, pool, model, bindings)
        meta = model_meta.get((pool, model.strip()))
        if evaluate_model_selection_block(pool, model, config, meta, explicit_binding=explicit) is None:
            candidates.append(model)
    if binding is not None:
        candidates = [model for model in candidates if _binding_matches(pool, model, binding)]
    if exec_tier is not None:
        blocked = _global_excluded(config)
        candidates = [model for model in candidates if model not in blocked and _exec_tier_ok(model, config, exec_tier, pt, pool=pool, prior=prior)]
    if audit_floor is not None:
        candidates = [model for model in candidates if _audit_tier_ok(model, config, audit_floor, pt, pool=pool, prior=prior)]
    if _cost_ordering_active(config, exec_tier):
        tier_map = {model: tier for model in candidates
                    if (tier := _model_tier(model, config, pt, pool=pool, prior=prior))}
        candidates = order_models_by_credit(candidates, _credit_multipliers(config), tier_map, pool=pool, prior=prior)
    return next(iter(candidates), None)
def _with_resolved_model(entry: dict, config: dict, exec_tier=None, candidate_models=None, probed=None, model_meta=None, exhausted_models=None, role=None, prior=None, mode=None, active_cooldowns=None) -> dict:
    chosen, raw_pool = dict(entry), entry.get("pool")
    pool = raw_pool.strip() if isinstance(raw_pool, str) else raw_pool
    if isinstance(entry.get("pool"), str):
        chosen["pool"] = pool
    slotted = isinstance(pool, str) and _uses_model_slot(chosen)
    chosen["resolved_model"] = (resolve_pool_model(pool, chosen, config, exec_tier=exec_tier, candidate_models=candidate_models,
                                                   probed=probed, model_meta=model_meta, exhausted_models=exhausted_models,
                                                   role=role, prior=prior, mode=mode, active_cooldowns=active_cooldowns) if slotted else _named_model(chosen.get("model_id")))
    return chosen
def _annotate_cost(chosen: dict, config: dict, exec_tier, probed=None, role=None, prior=None) -> dict:
    """Selected model credit stays visible, unknown stays None, never 0 or 1."""
    if not _cost_ordering_active(config, exec_tier):
        return chosen
    model, pool = chosen.get("resolved_model") or chosen.get("model_id"), str(chosen.get("pool") or "").strip()
    if isinstance(model, str) and model:
        tier = _model_tier(model, config, _probed_tiers(probed, pool), pool=pool, prior=prior)
        cost, source = resolve_config_credit(_credit_multipliers(config), model, tier, pool=pool, prior=prior)
        chosen["resolved_model_credit"], chosen["resolved_model_cost_source"] = cost, source
    return chosen
def _command_ready(entry: dict, check_executable: bool) -> bool:
    return executor_command_ready(entry, check_executable)
def _resolve_turn_mode_entry(entry: Mapping, mode: str | None) -> dict | None:
    if not isinstance(entry, Mapping):
        return None
    if isinstance(mode, str) and mode in ("ask", "work"):
        view = resolve_entry_for_mode(entry, mode)
        if view is None:
            return None
        try:
            cap = non_interactive_capability(view)
            if cap["status"] == "unsupported":
                return None
            if mode == "ask":
                validate_readonly_tool_access(view)
            else:
                validate_work_approval_mode(view)
            view, _ = effective_entry(view)
            if isinstance(entry.get("mode_overrides"), Mapping):
                view.pop("mode_overrides", None)
                view["mode"] = mode
        except DispatchProfileError:
            return None
        return view
    return dict(entry)
def _eligible(entry: dict, mode: str, config: dict, check_executable: bool,
              exec_tier=None, candidate_models=None, probed=None,
              require_bound_model: bool = False, require_readonly: bool = False,
              model_meta: dict | None = None, exhausted_models: set | None = None,
              role: str | None = None, prior=None, active_cooldowns: Mapping | None = None) -> bool:
    resolved = _resolve_turn_mode_entry(entry, mode)
    if resolved is None:
        return False
    modes, raw_pool = resolved.get("modes", ["ask", "work"]), resolved.get("pool")
    if not isinstance(modes, (list, tuple)) or mode not in modes or not isinstance(raw_pool, str):
        return False
    pool = raw_pool.strip()
    inc_p, exc_p = _str_set(config.get("include_pools")), _str_set(config.get("exclude_pools"))
    if not pool or (inc_p and pool not in inc_p) or pool in exc_p:
        return False
    if not evaluate_pool_gate(pool, config).get("allowed"):
        return False
    eff_role = _effective_role(exec_tier, role)
    if not evaluate_pool_role_allowed(pool, eff_role, config):
        return False
    if norm_weights(config.get("pool_usage_weights") or None).get(pool, 1.0) <= 0.0:
        return False
    if require_readonly and resolved.get("declared_readonly") is not True:
        return False
    bindings = config.get("role_model_bindings") or {}
    bound_role = isinstance(bindings, dict) and eff_role in bindings
    optional = _named_model(resolved.get("model_id")) is None and not _uses_model_slot(resolved)
    pool_inc = config.get("pool_include_models")
    allowlist_active = bool(_str_set(config.get("include_models"))) or (
        isinstance(pool_inc, Mapping) and bool(_str_set(pool_inc.get(pool))))
    if optional:
        try:
            ctrl = resolve_effective_pool_model_controls(config).get(pool) or {}
        except ValueError:
            return False
        if bool(ctrl.get("allowed_models")):
            allowlist_active = True
        if ctrl.get("default_auto_call") is False:
            return False
    if optional and (exec_tier is not None or require_bound_model or bound_role or allowlist_active):
        return False
    if resolve_pool_model(pool, resolved, config, exec_tier=exec_tier, candidate_models=candidate_models, probed=probed, model_meta=model_meta, exhausted_models=exhausted_models, role=role, prior=prior, mode=mode, active_cooldowns=active_cooldowns) is None and not optional:
        return False
    return _command_ready(resolved, check_executable)
def _credit_keys(rows: list, config: dict, exec_tier, candidate_models, probed=None, model_meta=None, exhausted_models=None, role=None, prior=None, mode=None, active_cooldowns=None) -> list:
    """Known credit of each row's effective model, unknown sorts after known."""
    if not _cost_ordering_active(config, exec_tier):
        return [0.0] * len(rows)
    multipliers = _credit_multipliers(config)
    keys = []
    for row in rows:
        pool = str(row.get("pool") or "").strip()
        model = resolve_pool_model(pool, row, config, exec_tier=exec_tier, candidate_models=candidate_models, probed=probed, model_meta=model_meta, exhausted_models=exhausted_models, role=role, prior=prior, mode=mode, active_cooldowns=active_cooldowns)
        tier = _model_tier(model, config, _probed_tiers(probed, pool), pool=pool, prior=prior) if model else None
        cost = resolve_config_credit(multipliers, model, tier, pool=pool, prior=prior)[0] if model else None
        keys.append((free_first_cost_bucket(cost), float("inf") if cost is None else cost))
    return keys
def _exhausted_models(project_root) -> set:
    try:
        return load_exhausted_models(project_root)
    except ProjectCapabilityMatrixCorruptError:
        raise TaskTurnError("project_capability_matrix_corrupt", status_code=503) from None
def _active_cooldowns(project_root) -> dict:
    try:
        return load_project_active_cooldowns(project_root)
    except ProjectCapabilityMatrixCorruptError:
        raise TaskTurnError("project_capability_matrix_corrupt", status_code=503) from None
def select_turn_executor(project_root: Path, *, mode: str = "ask", preferred_pool: str | None = None,
                         effective_config: dict | None = None, executors: list[dict] | None = None,
                         prior_usage: dict[str, int] | None = None, check_executable: bool = True,
                         exclude_pools: set[str] | tuple[str, ...] | list[str] | None = None,
                         exec_tier: str | None = None,
                         candidate_models: list[str] | None = None, require_readonly: bool = False,
                         require_bound_model: bool = False,
                         fallback_paths: Sequence[Path] | tuple[Path, ...] = (),
                         role: str | None = None) -> dict:
    config = effective_config if effective_config is not None else load_effective_config(project_root)["effective"]
    prior = _public_prior(project_root, config)
    mode_bal = _cost_balance_mode(config)
    rows = list(executors) if executors is not None else load_turn_executors(project_root, fallback_paths=fallback_paths)
    if not rows:
        raise TaskTurnError("executor_not_configured", status_code=503)
    probed = cached_pool_models(project_root) if candidate_models is None else {}
    model_meta = load_model_metadata_index(project_root)
    exhausted = _exhausted_models(project_root)
    cooldowns = _active_cooldowns(project_root)
    blocked = {str(pool).strip() for pool in exclude_pools if str(pool).strip()} if isinstance(exclude_pools, (set, frozenset, tuple, list)) else set()
    resolved_rows = [view for row in rows if (view := _resolve_turn_mode_entry(row, mode)) is not None]
    eligible = [row for row in resolved_rows if _eligible(row, mode, config, check_executable, exec_tier, candidate_models, probed, require_bound_model, require_readonly, model_meta, exhausted_models=exhausted, role=role, prior=prior, active_cooldowns=cooldowns)
                and str(row.get("pool") or "").strip() not in blocked]
    if require_readonly and not eligible:
        raise TaskTurnError("executor_readonly_not_declared", status_code=503)
    if pref_pool := (preferred_pool.strip() if isinstance(preferred_pool, str) and preferred_pool.strip() else None):
        eligible = [row for row in eligible if str(row.get("pool") or "").strip() == pref_pool]
    if not eligible:
        raise TaskTurnError("preferred_pool_unavailable" if pref_pool else "no_eligible_executor", status_code=503)
    weights = norm_weights(config.get("pool_usage_weights") or None)
    preferred, usage = norm_prefs(config.get("pool_preferred_models") or {}), prior_usage or {}
    rows = [_with_resolved_model(row, config, exec_tier, candidate_models, probed, model_meta, exhausted_models=exhausted, role=role, prior=prior, mode=mode, active_cooldowns=cooldowns) for row in eligible]
    costs = _credit_keys(rows, config, exec_tier, candidate_models, probed, model_meta, exhausted_models=exhausted, role=role, prior=prior, mode=mode, active_cooldowns=cooldowns)
    cost_active = _cost_ordering_active(config, exec_tier)
    def score(item):
        index, row = item
        pool, model = str(row.get("pool") or ""), row.get("resolved_model") or row.get("model_id")
        used, weight = int(usage.get(pool, 0) or 0), float(weights.get(pool, 1.0))
        pressure = (1.0 + used) / weight if weight > 0 else float("inf")
        prefs = preferred.get(pool) or []
        pref_key = (0, prefs.index(model)) if isinstance(model, str) and model in prefs else (1, 0)
        if not cost_active:
            return pressure, used, costs[index], pref_key, index
        cost_bucket, cost_val = costs[index]
        if mode_bal == "free_first_weighted":
            return cost_bucket, pressure, used, cost_val, pref_key, index
        if mode_bal == "cost_first":
            return cost_bucket, cost_val, pressure, used, pref_key, index
        return pressure, used, cost_val, pref_key, index
    chosen = min(enumerate(rows), key=score)[1]
    return _annotate_cost(chosen, config, exec_tier, probed, role=role, prior=prior)
