"""Layer 4: heterogeneous flagship seat allocation and read-only execution for automated plan review."""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.plan_review.plan_review_grounding_and_prompts import AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA
from synodx.policy.plan_review.plan_shortage import filter_scoped_review_models

from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, effective_entry, evaluate_semantic_state, match_executor_profile,
    resolve_entry_for_mode, semantic_failure_patterns, validate_executor_model_identity)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, run_declarative_executor
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _extract_allocated_plan_seats, build_plan_review_allocation_snapshot)
from synodx.orchestration.plan_review.plan_review_seat_metadata import (
    _prepare_frozen_plan_run, build_automated_review_summary, enrich_plan_seat_metadata, executor_has_effort_slot,
    extract_plan_reply_audit_verdict, load_plan_review_cost_context, project_executors_for_plan_effort,
    resolve_seat_runnable_effort)
from synodx.orchestration.projects.project_capability_matrix import (
    fallback_runtime_paths, inspect_model_alignment, sync_project_capability_matrix)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.config.layered_config_manager import load_public_prior_for_config
from synodx.policy.plan_review.review_scope_cascade_rules import RoutineReviewScopePolicyError, validate_formal_plan_seats
from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.policy.routing.selection_audit_and_roles import evaluate_pool_role_allowed, resolve_audit_capability_requirement
from synodx.runtime.discovery.runtime_model_probe import probe_all_pools_cache_first
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.analytics.analytics_task_cost import extract_outcome_usage_and_cost
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError, load_project_active_cooldowns, load_project_capability_matrix,
    load_project_known_quota, resolve_project_matrix_path, record_project_model_cooldown)
from synodx.orchestration.plan_review.plan_shortage_allocation import _advisory_kwargs, choose_plan_seats


def _load_executors_with_fallback(root: Path, global_config_path: Path | None = None) -> list[dict]:
    local = load_turn_executors(root)
    if local:
        return list(local)
    for candidate in fallback_runtime_paths(
        "turn-executors.json", global_config_path=global_config_path, target_root=root
    ):
        if candidate.parent != root:
            rows = load_turn_executors(candidate.parent, executors_path=candidate)
            if rows:
                return list(rows)
    return []


def _ensure_matrix_synced(
    root: Path, config_view: Mapping, *, scanned_models: Sequence[Mapping] | None = None,
    global_config_path: Path | None = None, project_config_path: Path | None = None,
    now_ts: int | None = None,
) -> None:
    m_path = resolve_project_matrix_path(root)
    existing = load_project_capability_matrix(root) if m_path.is_file() else None
    if existing and existing.get("models"):
        prior = load_public_prior_for_config(root, config_view["effective"])
        if inspect_model_alignment(existing, config_view, list(scanned_models or ()), prior=prior)["aligned"]:
            return
    try:
        sync_project_capability_matrix(
            root, effective_config=dict(config_view), global_config_path=global_config_path,
            project_config_path=project_config_path, now_ts=now_ts, allow_live_probe=False,
            use_global_fallbacks=True,
            scanned_models=list(scanned_models) if scanned_models else None,
        )
    except (ProjectCapabilityMatrixError, OSError, ValueError) as exc:
        if existing and existing.get("models"):
            raise PlanCrossReviewEngineError("plan_review_matrix_refresh_failed") from exc


def _discover_models_for_plan_review(
    root: Path, effective: Mapping, global_config_path: Path | None = None,
) -> list[dict] | None:
    fallbacks = fallback_runtime_paths("model-probes.json", global_config_path=global_config_path, target_root=root)
    probes, _origin = probe_all_pools_cache_first(
        root, force=False, fallback_paths=fallbacks, effective_config=dict(effective),
        allow_live_probe=True, allow_stale_fallback=False,
    )
    models = [
        {**row, "pool": str(row.get("pool") or pool).strip(),
         "source": "live_probe" if _origin == "live_probe" else "cached_probe"}
        for pool, item in (probes or {}).items()
        if isinstance(item, Mapping) and item.get("status") == "ok" and isinstance(item.get("models"), list)
        for row in item["models"] if isinstance(row, Mapping)
    ]
    if models:
        return models
    disc_file = resolve_project_runtime_dir(root) / "discovered-models.json"
    if disc_file.is_file():
        import json
        try:
            doc = json.loads(disc_file.read_text(encoding="utf-8-sig"))
            return list(doc["models"]) if isinstance(doc, Mapping) and isinstance(doc.get("models"), list) else None
        except Exception:
            return None
    return None


def _formal_roles_for_config(
    effective: Mapping, audit_roles: Sequence[str] | None, *,
    min_formal_seats: int = 2, effective_scope: str = "major",
) -> tuple[str, ...]:
    if audit_roles:
        cleaned = [str(r).strip() for r in audit_roles if str(r).strip() and not ADVISORY_ROLE_RE.fullmatch(str(r).strip())]
        try:
            return tuple(validate_formal_plan_seats(
                cleaned, min_formal_seats=min_formal_seats, require_supervisor=(effective_scope == "major"),
            ))
        except RoutineReviewScopePolicyError as exc:
            raise PlanCrossReviewEngineError(exc.code) from None
    if min_formal_seats == 1 and effective_scope in ("routine", "milestone"):
        return ("REVIEW-1",)
    resolved, _ = resolve_audit_seats({"effective": dict(effective)}, explicit_roles=None)
    return tuple(r for r in resolved if not ADVISORY_ROLE_RE.fullmatch(r))


def _call_plan_review_select_seats(
    root: Path, *, effective: Mapping, selection_policy: Mapping, scanned_models,
    executors: Sequence[Mapping], ev_policy: Mapping, formal_roles: Sequence[str],
    tainted_families: Sequence[str], now_ts: int, refresh_stale: bool,
    probe_budget: int, allow_probe: bool, include_advisory: bool,
    quota_evidence: Mapping | None = None,
) -> dict:
    audit_policy = effective.get("audit_capability_policy")
    reqs = {role: resolve_audit_capability_requirement(role, audit_purpose="plan_review", audit_policy=audit_policy) for role in formal_roles}
    req_ro = any(r.get("required_tool_access") == "readonly_repo" for r in reqs.values())
    adv_kw = _advisory_kwargs(effective) if include_advisory else {"advisory_seats_enabled": False}
    known_quota = (
        quota_evidence if isinstance(quota_evidence, Mapping)
        else load_project_known_quota(root, include_credit_metadata=True, include_quota_origin=True)
    )
    cost_ctx = load_plan_review_cost_context(root, effective)
    return select_seats(
        root, models=scanned_models, selection_policy=selection_policy,
        executors=executors, exec_roles=(), audit_roles=tuple(formal_roles),
        author_families=tuple(tainted_families), now_ts=now_ts, refresh_stale=refresh_stale,
        evidence_policy=ev_policy, quota_evidence=known_quota,
        pool_concurrency_limits=effective.get("pool_concurrency_limits") or None,
        model_credit_multipliers=effective.get("model_credit_multipliers"),
        active_cooldowns=load_project_active_cooldowns(root, now_ts=now_ts),
        pool_coverage_probe=allow_probe, ondemand_probe=allow_probe, eager_background_probe=False,
        probe_budget=probe_budget if allow_probe else 0,
        public_prior=load_public_prior_for_config(root, effective),
        audit_role_requirements=reqs, required_tool_access="readonly_repo" if req_ro else "any",
        online_calibration_policy=effective.get("online_calibration_policy"),
        **cost_ctx, **adv_kw,
    )


def allocate_plan_review_quorum(
    project_root: Path, *, tainted_families: Sequence[str],
    audit_roles: Sequence[str] | None = None, probe_budget: int | None = None,
    refresh_stale: bool = False, now_ts: int | None = None,
    global_config_path: Path | None = None, project_config_path: Path | None = None,
    review_scope: str = "major", raw_write_set: object = None,
    core_gate_files=None, cross_review_mode: str | None = None, resume_record: Mapping | None = None,
) -> dict:
    """Select disjoint cross-family seats for automated plan review from one immutable snapshot."""
    root, ts = Path(project_root).resolve(), (int(time.time()) if now_ts is None else int(now_ts))
    snap = build_plan_review_allocation_snapshot(
        root, review_scope=review_scope, raw_write_set=raw_write_set,
        core_gate_files=core_gate_files, cross_review_mode=cross_review_mode,
        global_config_path=global_config_path, project_config_path=project_config_path,
    )
    config_view, effective = snap["config_view"], snap["effective"]
    sr = snap["scope_resolution"]
    scanned_models = _discover_models_for_plan_review(root, effective, global_config_path=global_config_path)
    _ensure_matrix_synced(root, config_view, scanned_models=scanned_models, global_config_path=global_config_path, project_config_path=project_config_path, now_ts=ts)
    raw_executors = _load_executors_with_fallback(root, global_config_path=global_config_path)
    if not raw_executors:
        raise PlanCrossReviewEngineError("plan_review_executors_missing", "no turn-executors.json configured")
    executors = project_executors_for_plan_effort(
        raw_executors, scanned_models=scanned_models,
        audit_policy=effective.get("audit_capability_policy"),
    )
    ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
    eff_scope, min_seats = str(sr.get("effective_scope") or "major"), int(sr.get("min_formal_seats") or 2)
    if eff_scope in ("routine", "milestone") and (sr.get("effective_tier_policy", "legacy") != "legacy" or sr.get("allow_paid") is False) and scanned_models:
        scanned_models = filter_scoped_review_models(scanned_models, snap["scoped_selection_policy"], effective, scope=eff_scope, prior=load_public_prior_for_config(root, effective))
    formal_roles = _formal_roles_for_config(effective, audit_roles, min_formal_seats=min_seats, effective_scope=eff_scope)
    budget = effective.get("probe_budget_per_dispatch", 2) if probe_budget is None else int(probe_budget)
    known_quota = load_project_known_quota(root, include_credit_metadata=True, include_quota_origin=True)
    arguments = dict(
        root=root, effective=effective, selection_policy=snap["scoped_selection_policy"],
        scanned_models=scanned_models, executors=executors, ev_policy=ev_policy,
        formal_roles=formal_roles, tainted_families=tainted_families, now_ts=ts,
        refresh_stale=refresh_stale, probe_budget=budget, allow_probe=True,
        include_advisory=True, quota_evidence=known_quota,
    )
    selection, shortage = choose_plan_seats(
        _call_plan_review_select_seats, arguments, snap, audit_roles=audit_roles, review_scope=review_scope,
        resume_record=resume_record,
    )
    role_min_tiers = sr["effective_audit_role_min_tiers"]
    min_seats = int(sr.get("min_formal_seats") or 2)
    raw_formal, raw_advisory = _extract_allocated_plan_seats(
        selection, role_min_tiers=role_min_tiers, min_formal_seats=min_seats, require_supervisor=(eff_scope == "major" and shortage is None),
    )
    formal_seats = [enrich_plan_seat_metadata(s, scanned_models=scanned_models, selection=selection) for s in raw_formal]
    advisory_seats = [enrich_plan_seat_metadata(s, scanned_models=scanned_models, selection=selection) for s in raw_advisory]
    cb_mode = str((snap["scoped_selection_policy"] or {}).get("cost_balance_mode") or effective.get("cost_balance_mode") or "").strip() or None
    for item in (*formal_seats, *advisory_seats):
        if cb_mode and "cost_balance_mode" not in item:
            item["cost_balance_mode"] = cb_mode
    return {
        "project_root": str(root), "now_ts": ts, "scoped_selection_policy": snap["scoped_selection_policy"],
        "config_view": config_view, "effective": effective, "scope_resolution": sr,
        "effective_cross_review_mode": snap["effective_cross_review_mode"],
        "policy_digest": snap["policy_digest"], "scope_binding_digest": snap["scope_binding_digest"],
        "evidence_policy": ev_policy, "executors": executors, "scanned_models": list(scanned_models or ()),
        "shortage_decision": shortage,
        "formal_seats": formal_seats, "advisory_seats": advisory_seats, "selection": selection,
    }


def _cand_from_row(row: Mapping, failed_seat: str, allowed: tuple[str, ...], executors: Sequence[Mapping]) -> dict | None:
    pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
    model = str(row.get("model_id") or row.get("model") or "").strip()
    family = str(row.get("origin_family") or row.get("family") or "").strip().lower()
    if not pool or not model or not family or family == "unknown":
        return None
    src_ver = resolve_item_taxonomy_version(row, None, default=1)
    norm_tier = normalize_capability_tier(row.get("capability_tier") or row.get("tier"), taxonomy_version=src_ver)
    if norm_tier not in allowed:
        return None
    cand = {
        "seat": failed_seat, "pool": pool, "model": model, "actor_id": f"{pool}:{model}",
        "origin_family": family, "capability_tier": norm_tier,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "credit_multiplier": row.get("credit_multiplier"), "is_advisory": False, "replacement": True,
    }
    try:
        _resolve_readonly_runnable(executors, cand)
    except PlanCrossReviewEngineError:
        return None
    return cand


def select_r2_replacement_candidate(
    quorum: Mapping, *, failed_seat: str,
    occupied_families: set[str] | frozenset[str], tainted_families: Sequence[str],
) -> dict | None:
    """Pick one disjoint cross-family readonly standby via Scheduler eligibility rules."""
    role_min_tiers = (quorum.get("scope_resolution") or {}).get("effective_audit_role_min_tiers")
    allowed = allowed_tiers_for_seat(failed_seat, role_min_tiers)
    decision = quorum.get("shortage_decision")
    if decision is not None:
        from synodx.policy.plan_review.plan_shortage import expected_tier
        allowed = (expected_tier(failed_seat, decision.mixed),)
    blocked = {str(f).strip().lower() for f in (*occupied_families, *tainted_families) if str(f).strip()}
    executors = quorum.get("executors") or ()
    effective = quorum.get("effective") if isinstance(quorum.get("effective"), Mapping) else {}
    scoped_policy = quorum.get("scoped_selection_policy")
    root_raw = quorum.get("project_root")
    if root_raw and isinstance(scoped_policy, Mapping) and isinstance(quorum.get("evidence_policy"), Mapping):
        known_quota = load_project_known_quota(Path(root_raw), include_credit_metadata=True, include_quota_origin=True)
        sel = _call_plan_review_select_seats(
            Path(root_raw), effective=effective, selection_policy=scoped_policy,
            scanned_models=quorum.get("scanned_models"), executors=executors,
            ev_policy=quorum["evidence_policy"], formal_roles=(failed_seat,),
            tainted_families=tuple(sorted(blocked)),
            now_ts=int(quorum.get("now_ts") or time.time()),
            refresh_stale=False, probe_budget=0, allow_probe=False,
            include_advisory=False, quota_evidence=known_quota,
        )
        assigned = ((sel.get("allocation") or {}).get("audit_assignments") or {}).get(failed_seat)
        if not isinstance(assigned, Mapping):
            return None
        cand = _cand_from_row(assigned, failed_seat, allowed, executors)
        return (None if cand is None else enrich_plan_seat_metadata(
            cand, scanned_models=quorum.get("scanned_models"), selection=sel, assigned_candidate=assigned,
        ))
    sel = quorum.get("selection") if isinstance(quorum.get("selection"), Mapping) else {}
    pool_rows = list(quorum.get("scanned_models") or ())
    for key in ("selected_profiles", "classified_candidates", "advisory_seats"):
        rows = sel.get(key)
        if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
            pool_rows.extend(r for r in rows if isinstance(r, Mapping))
    for row in pool_rows:
        if not isinstance(row, Mapping) or row.get("available") is False or row.get("quota_exhausted") is True:
            continue
        pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
        family = str(row.get("origin_family") or row.get("family") or "").strip().lower()
        if not pool or not family or family in blocked:
            continue
        if effective and (not evaluate_pool_gate(pool, effective)["allowed"]
                          or not evaluate_pool_role_allowed(pool, failed_seat, effective)):
            continue
        cand = _cand_from_row(row, failed_seat, allowed, executors)
        if cand is not None:
            return cand
    return None


def _resolve_readonly_runnable(executors: Sequence[Mapping], seat: Mapping) -> dict:
    entry = match_executor_profile(executors, seat["pool"], seat["model"], mode="ask")
    if entry is None:
        raise PlanCrossReviewEngineError("plan_review_profile_unavailable", f"{seat['pool']}:{seat['model']}")
    resolved_mode = resolve_entry_for_mode(entry, "ask")
    if resolved_mode.get("declared_readonly") is not True:
        raise PlanCrossReviewEngineError("plan_review_profile_not_readonly", f"{seat['pool']}:{seat['model']}")
    try:
        validate_executor_model_identity(resolved_mode, seat["model"])
    except DispatchProfileError as exc:
        raise PlanCrossReviewEngineError("plan_review_profile_identity_mismatch", str(exc)) from exc
    runnable, capability = effective_entry(resolved_mode)
    if capability.get("status") == "unsupported":
        raise PlanCrossReviewEngineError("plan_review_non_interactive_unsupported", f"{seat['pool']}:{seat['model']}")
    return {**runnable, "mode": "ask", "resolved_model": seat["model"], "model_id": seat["model"]}


def execute_readonly_plan_seat(
    project_root: Path, *, seat: Mapping, executors: Sequence[Mapping], prompt: str,
    evidence_policy: Mapping, policy_digest: str, project_id: str, plan_id: str,
    round_label: str, now_ts: int, executor_runner=None,
    audit_policy: Mapping | None = None, review_scope: str | None = None,
    prefix_cache_sha256: str | None = None, task_id: str | None = None,
) -> dict:
    """Invoke one read-only external reviewer CLI seat and record dispatch telemetry."""
    raw_entry = match_executor_profile(executors, seat["pool"], seat["model"], mode="ask")
    base_runnable = _resolve_readonly_runnable(executors, seat)
    runnable, eff_effort, eff_reason = resolve_seat_runnable_effort(
        base_runnable, seat, audit_policy, project_root=Path(project_root),
        now_ts=now_ts, raw_entry=raw_entry,
    )
    runner = run_declarative_executor if executor_runner is None else executor_runner
    dispatch_id = f"plan-{round_label.lower()}-{uuid.uuid4().hex[:10]}"
    started_at_ms = int(time.time() * 1000)
    try:
        outcome = runner(runnable, prompt, Path(project_root), evidence_policy=dict(evidence_policy), evidence_now_ts=now_ts)
    except TimeoutError:
        outcome = {"error_code": "timeout", "exit_code": None}
    finished_at_ms = int(time.time() * 1000)
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    reply = str(outcome_map.get("reply_text") or "")
    semantic = evaluate_semantic_state(outcome_map, semantic_failure_patterns(runnable))
    exit_code, error_code = outcome_map.get("exit_code"), outcome_map.get("error_code")
    observed = str(outcome_map.get("observed_model_id") or "").strip() or None
    if observed is not None and observed != seat["model"]:
        semantic, error_code = "observed_model_mismatch", error_code or f"observed_model_mismatch:{observed}"
    elif not reply.strip() and semantic == "ok":
        semantic, error_code = "semantic_error", error_code or "empty_reply"
    timed_out = bool(outcome_map.get("killed_tree") or outcome_map.get("stall_reason")
                     or outcome_map.get("timed_out") or "timeout" in str(error_code).lower())
    ok = not timed_out and exit_code == 0 and semantic == "ok" and bool(reply.strip())
    quota_origin = seat.get("quota_origin") if isinstance(seat.get("quota_origin"), str) else None
    sched_decision: dict = {}
    if type(seat.get("quota_exhausted")) is bool:
        sched_decision["quota_exhausted"] = seat["quota_exhausted"]
    if quota_origin:
        sched_decision["quota_origin"] = quota_origin
    cb_mode = seat.get("cost_balance_mode") if isinstance(seat.get("cost_balance_mode"), str) else None
    if cb_mode:
        sched_decision["cost_balance_mode"] = cb_mode
    verdict = (
        extract_plan_reply_audit_verdict(reply, seat=str(seat["seat"]), is_advisory=bool(seat.get("is_advisory")))
        if ok else None
    )
    token_usage, cost_estimate = extract_outcome_usage_and_cost(
        Path(project_root), pool=seat["pool"], model=seat["model"], outcome=outcome_map)
    try:
        record_dispatch_telemetry(
            Path(project_root), pool=seat["pool"], model=seat["model"], role=seat["seat"],
            ok=ok, semantic_state=semantic, error_code=error_code, timed_out=timed_out,
            duration_ms=outcome_map.get("duration_ms"), credit_multiplier=seat.get("credit_multiplier"),
            initial_role=seat["seat"], escalated=False, dispatch_id=dispatch_id, attempt_index=1,
            now_ts=now_ts, project_id=project_id, anchor_id=plan_id, origin_family=seat["origin_family"],
            policy_digest=policy_digest, source_kind="cli_dispatch", plan_id=plan_id, task_terminal=True,
            token_usage=token_usage, cost_estimate=cost_estimate, audit_verdict=verdict,
            cost_source=(cost_estimate or {}).get("cost_source"), cost_balance_mode=cb_mode,
            scheduling_decision=sched_decision or None, review_scope=review_scope,
            reasoning_effort=eff_effort, prefix_cache_sha256=prefix_cache_sha256,
            quota_origin=quota_origin, started_at_ms=started_at_ms, finished_at_ms=finished_at_ms,
            task_id=task_id, stage_id=f"plan_review_{round_label.lower()}",
            tier=seat.get("capability_tier"))
    except (OSError, ValueError):
        pass
    if timed_out:
        record_project_model_cooldown(project_root, seat["pool"], seat["model"], reason="timeout")
    if not ok:
        raise PlanCrossReviewEngineError("plan_review_seat_execution_failed", f"{seat['seat']} ({seat['pool']}:{seat['model']}) failed: {error_code or semantic}")
    return {
        "seat": seat["seat"], "pool": seat["pool"], "model": seat["model"], "origin_family": seat["origin_family"],
        "reply_text": reply, "duration_ms": (outcome or {}).get("duration_ms"), "dispatch_id": dispatch_id,
        "reasoning_effort": eff_effort, "effort_resolution_reason": eff_reason, "quota_origin": quota_origin,
    }
