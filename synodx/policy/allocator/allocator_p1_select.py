"""Layer 2 ???P1 ???????????????????"""

from __future__ import annotations

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.config.model_selection_config_helper import preferred_model_bonus
from synodx.policy.routing.user_selection_policy import decay_pool_deficits, normalize_pool_usage_weights, normalize_prior_pool_usage, pool_pressure_metrics
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _P1_CAP_EPS, _audit_rec_bonus, _pressure_usage
from synodx.policy.allocator.allocator_p1_scoring import _feasible_topologies, _p1_exec_probability_impl, _p1_params, _p1_topology_rows_impl, _topology_row_impl
from synodx.policy.allocator.allocator_shortage_policy import AllocationHoldError, ROLE_RANK, _profile_id, _tier, execution_rank


def _p1_band(rows, mode, eps, eps_abs):
    """Free bucket hard priority and three-mode tolerance band B_t."""
    if not rows:
        return []
    if mode == "free_first_weighted":
        free_bucket = [
            r for r in rows
            if (r["c_e"] == 0.0 if r.get("exec_count", 1) > 0
                else r["formal_cost"] == 0.0)
        ]
    else:
        free_bucket = []
    first = free_bucket if free_bucket else rows
    c_min = min(r["c_tilde"] for r in first)
    if mode == "cost_first":
        return [r for r in first if r["c_tilde"] <= c_min + _P1_CAP_EPS]
    if mode == "free_first_weighted":
        limit = (1.0 + eps) * c_min + eps_abs + _P1_CAP_EPS
        return [r for r in first if r["c_tilde"] <= limit]
    return list(first)


def _p1_pool_tier_reps(band, exec_count, cap_kwargs):
    """Keep the preferred-model rep per (pool, tier) tuple under capability_first."""
    groups = {}
    for row in band:
        sel = row["selected"]
        adv = row.get("advisory") or ()
        sig = (
            tuple((c["backend_pool_id"], _tier(c)) for c in sel),
            len(adv),
            sum(1 for c in adv if float(c["credit_multiplier"]) == 0.0),
        )
        bonus = preferred_model_bonus({str(i): c for i, c in enumerate(sel)})
        rec = _audit_rec_bonus(
            sel[exec_count:], audit_roles=cap_kwargs["audit_roles"],
            audit_role_requirements=cap_kwargs["audit_role_requirements"],
            audit_purpose=cap_kwargs["audit_purpose"])
        families = len({c["origin_family"] for c in sel[:exec_count]})
        gen = sum(int(c.get("generation_rank", 1)) for c in sel)
        ids = tuple(_profile_id(c) for c in sel)
        key = (families, *bonus, -round(row["c_tilde"], 6), rec, gen,
               tuple(-ord(ch) for ch in "".join(ids)))
        prev = groups.get(sig)
        if prev is None or key > prev[0]:
            groups[sig] = (key, row)
    return [row for _k, row in groups.values()]


def _p1_competing_sets(band, seat_roles, weights):
    """Role-domain competing sets and per-seat competing pool mapping."""
    e_exec = sorted({p for r in band for p in r["exec_pools"]})
    e_audit = sorted({p for r in band for p in r["audit_pools"]})
    def _norm(pools):
        total = sum(weights.get(p, 1.0) for p in pools)
        return {p: (weights.get(p, 1.0) / total if total > 0 else 0.0)
                for p in pools}
    by_seat = {
        role: sorted({row["selected"][idx]["backend_pool_id"] for row in band})
        for idx, role in enumerate(seat_roles)
    }
    return e_exec, e_audit, _norm(e_exec), _norm(e_audit), by_seat


def _p1_rank_score(row, *, exec_roles, weights, prior, prior_audit,
                   q_exec, q_audit, d_exec, d_audit, use_deficits,
                   low_pools, audit_roles, audit_role_requirements, audit_purpose,
                   credit_weighted_pressure=False, cost_balance_mode="weighted_then_cost",
                   prefer_higher_capability=True):
    """Higher-is-better unified ranking key within B_t."""
    selected = row["selected"]
    exec_count = len(exec_roles)
    execution, audits = selected[:exec_count], selected[exec_count:]
    families = len({c["origin_family"] for c in execution})
    exact = sum(execution_rank(_tier(c)) == ROLE_RANK[role]
                for role, c in zip(exec_roles, execution))
    audit_score = sum(AUDIT_RANK.get(_tier(c), 0) for c in audits)
    quota_penalty = -sum(1 for c in execution if c["backend_pool_id"] in low_pools)
    rec_bonus = _audit_rec_bonus(
        audits, audit_roles=audit_roles,
        audit_role_requirements=audit_role_requirements, audit_purpose=audit_purpose)
    bonus = preferred_model_bonus({str(i): c for i, c in enumerate(selected)})
    gen_score = sum(int(c.get("generation_rank", 1)) for c in selected)
    ids = tuple(_profile_id(c) for c in selected)
    if use_deficits:
        d_score = (
            sum(d_exec.get(p, 0.0) + q_exec.get(p, 0.0) for p in row["exec_pools"])
            + sum(d_audit.get(p, 0.0) + q_audit.get(p, 0.0) for p in row["audit_pools"]))
        d_min = min(
            [d_exec.get(c["backend_pool_id"], 0.0) for c in execution]
            + [d_audit.get(c["backend_pool_id"], 0.0) for c in audits] or [0.0])
        primary = (d_score, d_min)
    else:
        exec_u = _pressure_usage(
            execution, credit_weighted_pressure, cost_balance_mode=cost_balance_mode)
        aud_u = _pressure_usage(
            audits, credit_weighted_pressure, cost_balance_mode=cost_balance_mode)
        em = pool_pressure_metrics(exec_u, weights, prior) if exec_u else (0.0, 0.0, 0.0)
        am = pool_pressure_metrics(aud_u, weights, prior_audit) if aud_u else (0.0, 0.0, 0.0)
        primary = (families, *em, *am)
    advisory = row.get("advisory") or ()
    adv_free = sum(1 for c in advisory if float(c["credit_multiplier"]) == 0.0)
    cost_term = -round(row["c_tilde"], 6)
    if cost_balance_mode == "weighted_then_cost" and prefer_higher_capability:
        quality_cost = (exact, quota_penalty, audit_score, cost_term)
    else:
        quality_cost = (cost_term, exact, quota_penalty, audit_score)
    return (
        *primary, *quality_cost, len(advisory), adv_free, rec_bonus, *bonus,
        gen_score, tuple(-ord(ch) for ch in "".join(ids)),
    )


def _p1_band_payload(mode, eff_eps, eff_abs, c_min, band):
    return {
        "mode": mode, "eps": eff_eps, "eps_abs": eff_abs,
        "c_min": round(c_min, 6), "band_size": len(band),
    }


def _attach_p1_diagnostics(result, *, e_exec, e_audit, by_seat, band_payload,
                           params, d_exec=None, d_audit=None, topo=None):
    result["eligible_competing_exec_pools"] = list(e_exec)
    result["eligible_competing_audit_pools"] = list(e_audit)
    result["eligible_competing_pools_by_seat"] = {
        role: list(pools) for role, pools in by_seat.items()}
    result["cost_tolerance_band"] = dict(band_payload)
    diag = result.setdefault("selection_diagnostics", {})
    diag["eligible_competing_exec_pools"] = list(e_exec)
    diag["eligible_competing_audit_pools"] = list(e_audit)
    diag["eligible_competing_pools_by_seat"] = {
        role: list(pools) for role, pools in by_seat.items()}
    diag["cost_tolerance_band"] = dict(band_payload)
    diag["deficit_decay_half_life_sec"] = params["deficit_decay_half_life_sec"]
    diag["deficit_clamp_max"] = params["deficit_clamp_max"]
    if d_exec is not None:
        diag["decayed_exec_deficits"] = dict(d_exec)
    if d_audit is not None:
        diag["decayed_audit_deficits"] = dict(d_audit)
    if topo is not None:
        diag["topology_cost"] = {
            "c_formal": round(topo["c_formal"], 6),
            "c_adv": round(topo["c_adv"], 6),
            "c_tilde": round(topo["c_tilde"], 6),
        }
        if isinstance(topo.get("online_calibration"), dict):
            diag["online_calibration"] = dict(topo["online_calibration"])
    return result


def _p1_single_topology_diagnostics_impl(result, params, *, hooks: _AllocatorHooks):
    """Export P1 diagnostics for a single selected topology (legacy path)."""
    execution = tuple(result["exec_assignments"].values())
    audits = tuple(result["audit_assignments"].values())
    selected = execution + audits
    advisory = tuple(result.get("advisory_assignments") or ())
    count = len(execution)
    row = _topology_row_impl(selected, count, advisory,
                        params["advisory_paid_cost_cap_ratio"],
                        _p1_exec_probability_impl(selected, count, {}, hooks=hooks))
    if row is None:
        return
    by_seat = {
        **{role: [c["backend_pool_id"]] for role, c in result["exec_assignments"].items()},
        **{role: [c["backend_pool_id"]] for role, c in result["audit_assignments"].items()},
    }
    mode = params.get("mode", "weighted_then_cost")
    eff_eps = params["cost_tolerance_ratio"] if mode == "free_first_weighted" else 0.0
    eff_abs = params["cost_tolerance_abs"] if mode == "free_first_weighted" else 0.0
    payload = _p1_band_payload(mode, eff_eps, eff_abs, row["c_tilde"], [row])
    _attach_p1_diagnostics(result, e_exec=row["exec_pools"],
                           e_audit=row["audit_pools"], by_seat=by_seat,
                           band_payload=payload, params=params, topo=row)


def _select_p1_topology_impl(options, seat_roles, exec_count, candidates, tainted,
                        formal_families, cap_kwargs, max_per_backend_pool, pool_caps,
                        enforce_exec_le_audit, wave_scoped_concurrency, low_pools, fwd,
                        *, hooks: _AllocatorHooks):
    """Unified P1 objective selection; returns None when enumeration is too large."""
    params = _p1_params(fwd)
    topologies = _feasible_topologies(
        options, exec_count, max_per_backend_pool, pool_caps,
        wave_scoped_concurrency, enforce_exec_le_audit)
    if topologies is None:
        return None
    if not topologies:
        if enforce_exec_le_audit:
            if not _feasible_topologies(options, exec_count, None, None,
                                        wave_scoped_concurrency, False):
                raise AllocationHoldError("execution_pool_starved_or_quorum_conflict")
            if ((max_per_backend_pool is not None or pool_caps)
                    and not _feasible_topologies(
                        options, exec_count, max_per_backend_pool, pool_caps,
                        wave_scoped_concurrency, False)):
                raise AllocationHoldError("backend_pool_capacity_exceeded")
            raise AllocationHoldError("exec_exceeds_audit")
        if ((max_per_backend_pool is not None or pool_caps)
                and _feasible_topologies(options, exec_count, None, None,
                                         wave_scoped_concurrency,
                                         enforce_exec_le_audit)):
            raise AllocationHoldError("backend_pool_capacity_exceeded")
        raise AllocationHoldError("execution_pool_starved_or_quorum_conflict")
    rows = _p1_topology_rows_impl(
        topologies, candidates, exec_count, tainted, formal_families, fwd, params,
        hooks=hooks)
    if not rows:
        raise AllocationHoldError("advisory_paid_cost_cap_exceeded")
    mode = fwd.get("cost_balance_mode", "weighted_then_cost")
    band = _p1_band(rows, mode, params["cost_tolerance_ratio"],
                    params["cost_tolerance_abs"])
    if not band:
        raise AllocationHoldError("execution_pool_starved_or_quorum_conflict")
    weights = normalize_pool_usage_weights(fwd.get("pool_usage_weights"))
    prior = normalize_prior_pool_usage(fwd.get("prior_pool_usage"))
    prior_audit = normalize_prior_pool_usage(fwd.get("prior_audit_usage"))
    e_exec, e_audit, q_exec, q_audit, by_seat = _p1_competing_sets(
        band, seat_roles, weights)
    use_deficits = (fwd.get("prior_exec_deficits") is not None
                    or fwd.get("prior_audit_deficits") is not None)
    d_exec = decay_pool_deficits(
        fwd.get("prior_exec_deficits"), now_ts=fwd.get("now_ts", 1000),
        half_life_sec=params["deficit_decay_half_life_sec"],
        clamp_max=params["deficit_clamp_max"]) if use_deficits else None
    d_audit = decay_pool_deficits(
        fwd.get("prior_audit_deficits"), now_ts=fwd.get("now_ts", 1000),
        half_life_sec=params["deficit_decay_half_life_sec"],
        clamp_max=params["deficit_clamp_max"]) if use_deficits else None
    prefer_cap = bool(fwd.get("prefer_higher_capability", True))
    rank_pool = (
        _p1_pool_tier_reps(band, exec_count, cap_kwargs)
        if (mode == "weighted_then_cost" and prefer_cap) else band
    )
    best = max(rank_pool, key=lambda r: _p1_rank_score(
        r, exec_roles=seat_roles[:exec_count], weights=weights, prior=prior,
        prior_audit=prior_audit, q_exec=q_exec, q_audit=q_audit,
        d_exec=d_exec or {}, d_audit=d_audit or {}, use_deficits=use_deficits,
        low_pools=low_pools, audit_roles=cap_kwargs["audit_roles"],
        audit_role_requirements=cap_kwargs["audit_role_requirements"],
        audit_purpose=cap_kwargs["audit_purpose"],
        credit_weighted_pressure=fwd.get("credit_weighted_pressure", False),
        cost_balance_mode=mode, prefer_higher_capability=prefer_cap))
    eff_eps = params["cost_tolerance_ratio"] if mode == "free_first_weighted" else 0.0
    eff_abs = params["cost_tolerance_abs"] if mode == "free_first_weighted" else 0.0
    meta = {
        "e_exec": e_exec, "e_audit": e_audit, "by_seat": by_seat,
        "band": _p1_band_payload(mode, eff_eps, eff_abs,
                                 min(r["c_tilde"] for r in band), band),
        "params": params, "d_exec": d_exec, "d_audit": d_audit, "topo": best,
    }
    return best["selected"], best["advisory"], meta
