"""Wave policy snapshot, cooldown filtering and seat preparation (Layer 6)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.storage.ledgers.store_project_capability_matrix import lookup_active_cooldown
from synodx.interfaces.cli.dispatch_wave_validation import WaveConfigDrift


class _PreparedWavePolicy(dict):
    """Dict subclass carrying private snapshot context without accepting forged flags."""

    def __init__(self, mapping=None, *, snapshot_context=None):
        clean = {k: v for k, v in dict(mapping or {}).items() if k != "_prepared_snapshot"}
        super().__init__(clean)
        self._snapshot_context = snapshot_context


def _strip_engine_owned_kwargs(kwargs: dict) -> dict:
    try:
        from synodx.orchestration.dispatch import business_dag_orchestrator as _bdo
        owned = getattr(_bdo, "_ENGINE_OWNED_KWARGS", ()) or ()
    except Exception:
        owned = ()
    return {k: v for k, v in kwargs.items() if k not in owned}


def _executors_digest(executors) -> str:
    canonical = json.dumps(executors or (), sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _candidates_digest(candidates) -> str:
    items = list(candidates or ())
    normalized = []
    for idx, c in enumerate(items):
        if isinstance(c, Mapping):
            pid = str(c.get("profile_id") or "")
            serialized = json.dumps(c, sort_keys=True, default=str)
        else:
            pid = str(getattr(c, "profile_id", "") or "")
            serialized = json.dumps(repr(c), sort_keys=True, default=str)
        normalized.append((pid, idx, serialized))
    normalized.sort(key=lambda entry: (entry[0], entry[2], entry[1]))
    canonical = json.dumps(normalized, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _effective_policy_digest(dc_mod, root: Path, args) -> str:
    cfg_view = dc_mod._config_view_for_args(root, args)
    effective_cfg = cfg_view.get("effective") if isinstance(cfg_view, Mapping) else None
    return dc_mod.compute_effective_governance_policy_digest(effective_cfg)


def _validate_prepared_policy_snapshot(
    policy: _PreparedWavePolicy,
    policy_kwargs: dict,
    local_requests: dict,
    candidates,
) -> dict[str, str] | None:
    snap = policy._snapshot_context or {}
    now_ts = int(time.time())
    expires_at = snap.get("expires_at")
    if isinstance(expires_at, int) and now_ts > expires_at:
        return {sid: "snapshot_expired" for sid in local_requests}

    policy_digest = hashlib.sha256(
        json.dumps(policy_kwargs, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    if snap.get("policy_digest") and snap.get("policy_digest") != policy_digest:
        return {sid: "policy_drift" for sid in local_requests}

    expected_cand_digest = snap.get("candidates_digest")
    if expected_cand_digest and expected_cand_digest != _candidates_digest(candidates):
        return {sid: "candidate_drift" for sid in local_requests}

    expected_cand_ids = snap.get("candidate_ids")
    if isinstance(expected_cand_ids, list):
        actual_ids = sorted(
            str(c.get("profile_id") if isinstance(c, Mapping) else getattr(c, "profile_id", ""))
            for c in (candidates or ())
        )
        if sorted(str(x) for x in expected_cand_ids) != actual_ids:
            return {sid: "candidate_drift" for sid in local_requests}

    from synodx.interfaces.cli import dispatch_command as dc_mod

    expected_root = snap.get("project_root")
    expected_exec_digest = snap.get("executors_digest")
    expected_eff_policy = snap.get("effective_policy_digest")

    for sid, req_args in local_requests.items():
        root = Path(getattr(req_args, "project_root")).resolve()
        if expected_root != str(root):
            return {s: "executor_identity_drift" for s in local_requests}
        use_global = bool(dc_mod._use_global_executor_fallbacks(root))
        executors = dc_mod._load_executors(req_args, root, use_global)
        if expected_exec_digest != _executors_digest(executors):
            return {s: "executor_identity_drift" for s in local_requests}
        if expected_eff_policy is not None:
            current_eff_policy = _effective_policy_digest(dc_mod, root, req_args)
            if current_eff_policy != expected_eff_policy:
                return {s: "policy_drift" for s in local_requests}

    if isinstance(expires_at, int) and now_ts <= expires_at:
        for req_args in local_requests.values():
            setattr(req_args, "probe_budget", "0")
    return None


def prepare_dispatch_wave(args) -> tuple[list, dict]:
    """Build trusted wave candidates and policy snapshot using existing discovery/probe flow."""
    from synodx.interfaces.cli import dispatch_command as dc_mod
    from synodx.orchestration.dispatch import dispatch_seats as ds_mod
    from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id
    from synodx.orchestration.dispatch.dispatch_seats import select_seats

    root = Path(getattr(args, "project_root")).resolve()
    v = dc_mod._config_view_for_args(root, args)
    e = v["effective"] if isinstance(v, Mapping) else {}
    s = dc_mod._scan_project(root, e, dc_mod._use_global_probe_fallbacks(root))
    x = dc_mod._load_executors(args, root, dc_mod._use_global_executor_fallbacks(root))
    p, _meta = dc_mod.with_dispatch_evidence_defaults(
        dc_mod.resolve_evidence_policy(e), cli_ttl_seconds=None
    )
    prior, audit, _source = dc_mod._prior_pool_usage(args, root)
    role = tuple(dc_mod.ROLE_RANK)
    now_ts = getattr(args, "now_ts", None) or int(time.time())
    audit_roles = dc_mod.resolve_audit_seats(v, explicit_roles=getattr(args, "audit_roles", None))[0]
    quota_evidence = dc_mod._resolve_quota(args, root)[0]
    probe_budget = dc_mod._resolve_probe_budget(args, e)

    # Original config/executor snapshot taken before seat selection.  Seat
    # selection may probe live pools, so any policy or executor drift observed
    # while it runs must reject the wave rather than re-bind stale candidates
    # to a freshly recomputed digest.
    before_exec_digest = _executors_digest(x)
    before_eff_policy = _effective_policy_digest(dc_mod, root, args)

    captured: list = []
    token = ds_mod._ALLOCATION_CAPTURE_CTX.set(captured)
    try:
        opts = dict(
            models=s.get("models") if isinstance(s, Mapping) else None,
            selection_policy=v.get("selection_policy") if isinstance(v, Mapping) else None,
            executors=x,
            exec_roles=(),
            eligible_exec_roles=role,
            prior_pool_usage=prior,
            prior_audit_usage=audit,
            min_exec_rank=1,
            purpose="work",
            recent_records=dc_mod._recent_telemetry(root),
            project_id=resolve_telemetry_project_id(root, config_view=v),
            audit_roles=audit_roles,
            author_families=tuple(getattr(args, "author_family", ()) or ()),
            now_ts=now_ts,
            active_cooldowns=dc_mod._load_active_cooldowns(root, now_ts),
            probe_budget=probe_budget,
            pool_coverage_probe=True,
            ondemand_probe=True,
            evidence_policy=p,
            quota_evidence=quota_evidence,
            public_prior=dc_mod._load_public_prior(root, v),
            model_credit_multipliers=e.get("model_credit_multipliers") if isinstance(e, Mapping) else None,
            pool_concurrency_limits=e.get("pool_concurrency_limits") if isinstance(e, Mapping) else None,
            enforce_exec_le_audit_default=dc_mod._enforce_default(p),
            prior_exec_deficits=(None if getattr(args, "prior_pool_usage", None) is not None
                                 else dc_mod._load_pool_deficits(root, "exec")),
            prior_audit_deficits=(None if getattr(args, "prior_pool_usage", None) is not None
                                  else dc_mod._load_pool_deficits(root, "audit")),
            online_calibration_policy=(e.get("online_calibration_policy") if isinstance(e, Mapping) else None),
            **dc_mod._p1_policy_kwargs(e),
            # P3-R1-005: forward the shortage/advisory policy so the wave path
            # cannot silently fall back to strict_hold.
            **dc_mod._advisory_policy_kwargs(e),
        )
        from synodx.policy.plan_review.plan_shortage import allocate_review_group, enabled
        if enabled(e) and getattr(args, "audit_roles", None) is None:
            def select_group(group, tiers, budget):
                policy = dict(opts["selection_policy"], audit_role_min_tiers=tiers)
                return select_seats(root, **dict(
                    opts, audit_roles=group, selection_policy=policy, probe_budget=budget,
                    audit_quorum_shortage_strategy="strict_hold", advisory_seats_enabled=False,
                    advisory_seat_count=0, ondemand_probe=budget != 0,
                ))
            o, audit_roles, _ = allocate_review_group(select_group, e["s1_review_mode"], probe_budget)
        else:
            o = select_seats(root, **opts)
    finally:
        ds_mod._ALLOCATION_CAPTURE_CTX.reset(token)

    # Re-read the same config and executors after selection and reject on any
    # drift, before any candidate is handed to a real dispatch.
    after_exec_digest = _executors_digest(
        dc_mod._load_executors(args, root, dc_mod._use_global_executor_fallbacks(root))
    )
    after_eff_policy = _effective_policy_digest(dc_mod, root, args)
    if before_exec_digest != after_exec_digest:
        raise WaveConfigDrift("executor_drift_during_prepare")
    if before_eff_policy != after_eff_policy:
        raise WaveConfigDrift("policy_drift_during_prepare")

    return _build_prepared_wave_policy(
        dc_mod, captured, o, root, now_ts, before_exec_digest, before_eff_policy, p
    )


def _build_prepared_wave_policy(
    dc_mod, captured, o, root, now_ts, before_exec_digest, before_eff_policy, p
) -> tuple[list, _PreparedWavePolicy]:
    """Assemble cooled candidates and the trusted snapshot from the selection result."""
    candidates: list = []
    policy_base: dict = {}
    if captured:
        last_cands, last_kwargs = captured[-1]
        candidates = list(last_cands)
        policy_base = _strip_engine_owned_kwargs(dict(last_kwargs))
    elif isinstance(o, Mapping):
        raw_cands = o.get("candidates")
        if isinstance(raw_cands, (list, tuple)):
            candidates = list(raw_cands)
        if isinstance(o.get("policy"), Mapping):
            policy_base = _strip_engine_owned_kwargs(dict(o["policy"]))

    cooldowns = dc_mod._load_active_cooldowns(root, now_ts)
    candidates = _filter_cooled_candidates(candidates, cooldowns)

    ttl = int(p.get("ttl_seconds", 3600) or 3600) if isinstance(p, Mapping) else 3600
    cand_ids = sorted(
        str(c.get("profile_id") if isinstance(c, Mapping) else getattr(c, "profile_id", ""))
        for c in candidates
    )
    snapshot_ctx = {
        "project_root": str(root),
        "policy_digest": hashlib.sha256(
            json.dumps(policy_base, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
        "effective_policy_digest": before_eff_policy,
        "executors_digest": before_exec_digest,
        "candidate_ids": cand_ids,
        "candidates_digest": _candidates_digest(candidates),
        "prepared_at": now_ts,
        "expires_at": now_ts + ttl,
    }
    policy = _PreparedWavePolicy(policy_base, snapshot_context=snapshot_ctx)
    return candidates, policy


def _cooldown_pair_keys(cooldowns) -> dict:
    keys = {}
    if not isinstance(cooldowns, Mapping):
        return keys
    entries = cooldowns.get("entries") if isinstance(cooldowns.get("entries"), Mapping) else cooldowns
    for key, val in entries.items():
        if isinstance(key, tuple) and len(key) in (2, 4):
            keys[key] = val
        elif isinstance(val, Mapping):
            pool = val.get("pool") or val.get("provider")
            model = val.get("model_id") or val.get("model")
            if pool is not None and model is not None:
                tier, fingerprint = val.get("evidence_tier"), val.get("fingerprint")
                scope = (tier or "*", fingerprint or "*") if tier or fingerprint else ()
                keys[(str(pool), str(model), *scope)] = val
    return keys


def _filter_cooled_candidates(candidates, cooldowns) -> list:
    cooled = _cooldown_pair_keys(cooldowns)
    if not cooled:
        return list(candidates or ())
    filtered = []
    for c in (candidates or ()):
        if isinstance(c, Mapping):
            pool = c.get("backend_pool_id") or c.get("pool") or c.get("provider") or ""
            model = c.get("model_id") or c.get("model") or ""
        else:
            pool = (
                getattr(c, "backend_pool_id", None)
                or getattr(c, "pool", None)
                or getattr(c, "provider", None)
                or ""
            )
            model = getattr(c, "model_id", None) or getattr(c, "model", None) or ""
        tier = c.get("evidence_tier") if isinstance(c, Mapping) else getattr(c, "evidence_tier", None)
        fingerprint = (c.get("executor_fingerprint") or c.get("fingerprint")) if isinstance(c, Mapping) else (
            getattr(c, "executor_fingerprint", None) or getattr(c, "fingerprint", None))
        if lookup_active_cooldown(cooled, str(pool), str(model),
                                  evidence_tier=tier, fingerprint=fingerprint) is not None:
            continue
        filtered.append(c)
    return filtered
