"""Layer 4: heterogeneous flagship seat allocation and read-only execution for automated plan review."""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA,
)

from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, effective_entry, evaluate_semantic_state, match_executor_profile,
    resolve_entry_for_mode, semantic_failure_patterns, validate_executor_model_identity,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, run_declarative_executor
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _extract_allocated_plan_seats, build_plan_review_allocation_snapshot,
)
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths, sync_project_capability_matrix
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.config.layered_config_manager import load_public_prior_for_config
from synodx.policy.plan_review.review_scope_cascade_rules import (
    RoutineReviewScopePolicyError,
    validate_formal_plan_seats,
)
from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.policy.routing.selection_audit_and_roles import (
    evaluate_pool_role_allowed, resolve_audit_capability_requirement,
)
from synodx.runtime.discovery.runtime_model_probe import probe_all_pools
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError, load_project_active_cooldowns, load_project_capability_matrix,
    load_project_known_quota, resolve_project_matrix_path,
)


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
    if isinstance(existing, Mapping) and (existing.get("models") or {}):
        return
    try:
        sync_project_capability_matrix(
            root, effective_config=dict(config_view), global_config_path=global_config_path,
            project_config_path=project_config_path, now_ts=now_ts, allow_live_probe=False,
            use_global_fallbacks=True,
            scanned_models=list(scanned_models) if scanned_models else None,
        )
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return


def _advisory_kwargs(effective: Mapping) -> dict:
    raw_strategy = str(effective.get("audit_quorum_shortage_strategy") or "strict_hold")
    strategy = "advisory_plus_1r1s" if raw_strategy == "advisory_plus_2r1s_degraded" else raw_strategy
    return {
        "audit_quorum_shortage_strategy": strategy,
        "quorum_shortage_min_reviewers": int(effective.get("quorum_shortage_min_reviewers", 1)),
        "quorum_shortage_min_supervisors": int(effective.get("quorum_shortage_min_supervisors", 1)),
        "degraded_audit_fallback_tiers": tuple(effective.get("degraded_audit_fallback_tiers") or ("tier_s2",)),
        "advisory_seats_enabled": bool(effective.get("advisory_seats_enabled", True)),
        "advisory_seat_count": int(effective.get("advisory_seat_count", 1)),
    }


def _discover_models_for_plan_review(
    root: Path, effective: Mapping, global_config_path: Path | None = None,
) -> list[dict] | None:
    fallbacks = fallback_runtime_paths("model-probes.json", global_config_path=global_config_path, target_root=root)
    probes = probe_all_pools(root, force=False, fallback_paths=fallbacks, effective_config=dict(effective))
    models = [
        {**row, "pool": str(row.get("pool") or pool).strip()}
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
) -> dict:
    audit_policy = effective.get("audit_capability_policy")
    reqs = {
        role: resolve_audit_capability_requirement(
            role, audit_purpose="plan_review", audit_policy=audit_policy
        )
        for role in formal_roles
    }
    req_ro = any(r.get("required_tool_access") == "readonly_repo" for r in reqs.values())
    adv_kw = _advisory_kwargs(effective) if include_advisory else {"advisory_seats_enabled": False}
    return select_seats(
        root, models=scanned_models, selection_policy=selection_policy,
        executors=executors, exec_roles=(), audit_roles=tuple(formal_roles),
        author_families=tuple(tainted_families), now_ts=now_ts, refresh_stale=refresh_stale,
        evidence_policy=ev_policy, quota_evidence=load_project_known_quota(root),
        pool_concurrency_limits=effective.get("pool_concurrency_limits") or None,
        model_credit_multipliers=effective.get("model_credit_multipliers"),
        active_cooldowns=load_project_active_cooldowns(root, now_ts=now_ts),
        pool_coverage_probe=allow_probe, ondemand_probe=allow_probe, eager_background_probe=False,
        probe_budget=probe_budget if allow_probe else 0,
        public_prior=load_public_prior_for_config(root, effective),
        audit_role_requirements=reqs, required_tool_access="readonly_repo" if req_ro else "any",
        **adv_kw,
    )


def allocate_plan_review_quorum(
    project_root: Path, *, tainted_families: Sequence[str],
    audit_roles: Sequence[str] | None = None, probe_budget: int | None = None,
    refresh_stale: bool = False, now_ts: int | None = None,
    global_config_path: Path | None = None, project_config_path: Path | None = None,
    review_scope: str = "major", raw_write_set: object = None,
    core_gate_files=None, cross_review_mode: str | None = None,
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
    role_min_tiers = sr["effective_audit_role_min_tiers"]
    scanned_models = _discover_models_for_plan_review(root, effective, global_config_path=global_config_path)
    _ensure_matrix_synced(root, config_view, scanned_models=scanned_models, global_config_path=global_config_path, project_config_path=project_config_path, now_ts=ts)
    executors = _load_executors_with_fallback(root, global_config_path=global_config_path)
    if not executors:
        raise PlanCrossReviewEngineError("plan_review_executors_missing", "no turn-executors.json configured")
    ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
    eff_scope, min_seats = str(sr.get("effective_scope") or "major"), int(sr.get("min_formal_seats") or 2)
    formal_roles = _formal_roles_for_config(effective, audit_roles, min_formal_seats=min_seats, effective_scope=eff_scope)
    budget = effective.get("probe_budget_per_dispatch", 2) if probe_budget is None else int(probe_budget)
    selection = _call_plan_review_select_seats(
        root, effective=effective, selection_policy=snap["scoped_selection_policy"],
        scanned_models=scanned_models, executors=executors, ev_policy=ev_policy,
        formal_roles=formal_roles, tainted_families=tainted_families, now_ts=ts,
        refresh_stale=refresh_stale, probe_budget=budget, allow_probe=True, include_advisory=True,
    )
    formal_seats, advisory_seats = _extract_allocated_plan_seats(
        selection, role_min_tiers=role_min_tiers, min_formal_seats=min_seats, require_supervisor=(eff_scope == "major"),
    )
    return {
        "project_root": str(root), "now_ts": ts, "scoped_selection_policy": snap["scoped_selection_policy"],
        "config_view": config_view, "effective": effective, "scope_resolution": sr,
        "effective_cross_review_mode": snap["effective_cross_review_mode"],
        "policy_digest": snap["policy_digest"], "scope_binding_digest": snap["scope_binding_digest"],
        "evidence_policy": ev_policy, "executors": executors, "scanned_models": list(scanned_models or ()),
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
    blocked = {str(f).strip().lower() for f in (*occupied_families, *tainted_families) if str(f).strip()}
    executors = quorum.get("executors") or ()
    effective = quorum.get("effective") if isinstance(quorum.get("effective"), Mapping) else {}
    scoped_policy = quorum.get("scoped_selection_policy")
    root_raw = quorum.get("project_root")
    if root_raw and isinstance(scoped_policy, Mapping) and isinstance(quorum.get("evidence_policy"), Mapping):
        sel = _call_plan_review_select_seats(
            Path(root_raw), effective=effective, selection_policy=scoped_policy,
            scanned_models=quorum.get("scanned_models"), executors=executors,
            ev_policy=quorum["evidence_policy"], formal_roles=(failed_seat,),
            tainted_families=tuple(sorted(blocked)),
            now_ts=int(quorum.get("now_ts") or time.time()),
            refresh_stale=False, probe_budget=0, allow_probe=False, include_advisory=False,
        )
        assigned = ((sel.get("allocation") or {}).get("audit_assignments") or {}).get(failed_seat)
        if not isinstance(assigned, Mapping):
            return None
        return _cand_from_row(assigned, failed_seat, allowed, executors)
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
) -> dict:
    """Invoke one read-only external reviewer CLI seat and record dispatch telemetry."""
    runnable = _resolve_readonly_runnable(executors, seat)
    runner = run_declarative_executor if executor_runner is None else executor_runner
    dispatch_id = f"plan-{round_label.lower()}-{uuid.uuid4().hex[:10]}"
    outcome = runner(
        runnable, prompt, Path(project_root),
        evidence_policy=dict(evidence_policy), evidence_now_ts=now_ts,
    )
    reply = str((outcome or {}).get("reply_text") or "")
    patterns = semantic_failure_patterns(runnable)
    semantic = evaluate_semantic_state(outcome or {}, patterns)
    exit_code = (outcome or {}).get("exit_code")
    error_code = (outcome or {}).get("error_code")
    observed = str((outcome or {}).get("observed_model_id") or "").strip() or None
    if observed is not None and observed != seat["model"]:
        semantic = "observed_model_mismatch"
        error_code = error_code or f"observed_model_mismatch:{observed}"
    elif not reply.strip() and semantic == "ok":
        semantic = "semantic_error"
        error_code = error_code or "empty_reply"
    ok = exit_code == 0 and semantic == "ok" and bool(reply.strip())
    timed_out = bool((outcome or {}).get("killed_tree") or (outcome or {}).get("stall_reason"))
    try:
        record_dispatch_telemetry(
            Path(project_root), pool=seat["pool"], model=seat["model"], role=seat["seat"],
            ok=ok, semantic_state=semantic, error_code=error_code, timed_out=timed_out,
            duration_ms=(outcome or {}).get("duration_ms"), credit_multiplier=seat.get("credit_multiplier"),
            initial_role=seat["seat"], escalated=False, dispatch_id=dispatch_id, attempt_index=1,
            now_ts=now_ts, project_id=project_id, anchor_id=plan_id, origin_family=seat["origin_family"],
            policy_digest=policy_digest, source_kind="automated_plan_review", task_terminal=True,
        )
    except (OSError, ValueError):
        pass
    if not ok:
        raise PlanCrossReviewEngineError("plan_review_seat_execution_failed", f"{seat['seat']} ({seat['pool']}:{seat['model']}) failed: {error_code or semantic}")
    return {
        "seat": seat["seat"], "pool": seat["pool"], "model": seat["model"], "origin_family": seat["origin_family"],
        "reply_text": reply, "duration_ms": (outcome or {}).get("duration_ms"), "dispatch_id": dispatch_id,
    }


def build_automated_review_summary(
    *, project_id: str, pid: str, effective_mode: str, plan_sha: str, resolved_base: str,
    plan_rel: str | None, frozen_file: Path, target_ledger: Path, target_receipt: Path,
    tainted: list[str], priors: dict, quorum: Mapping, sealed: Mapping,
    r1_subs: Sequence[Mapping], r2_subs: Sequence[Mapping], adv_subs: Sequence[Mapping],
    finalized: Mapping,
) -> dict:
    approved = finalized["state"] == "approved" and finalized.get("receipt") is not None
    sr = quorum.get("scope_resolution") if isinstance(quorum.get("scope_resolution"), Mapping) else {}
    tiers = dict(sr.get("effective_audit_role_min_tiers") or {"REVIEW": "tier_s1", "SUP": "tier_s1"})
    seat_row = lambda s: {"seat": s["seat"], "pool": s["pool"], "model": s["model"], "origin_family": s["origin_family"]}
    return {
        "schema": AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA, "ok": approved, "approved": approved,
        "project_id": project_id, "plan_id": pid, "state": finalized["state"],
        "review_scope": sr.get("effective_scope", "major"), "requested_review_scope": sr.get("requested_scope", "major"),
        "review_depth": sr.get("review_depth", "deep"), "min_formal_seats": int(sr.get("min_formal_seats", 2)),
        "escalated_from_routine": bool(sr.get("escalated_from_routine", False)),
        "escalated_to_major": bool(sr.get("escalated_to_major", sr.get("escalated_from_routine", False))),
        "escalation_reason": sr.get("escalation_reason"), "effective_audit_role_min_tiers": tiers,
        "cross_review_mode": effective_mode, "rounds_executed": 2 if sealed.get("r2_triggered") else 1,
        "plan_sha256": plan_sha, "base_commit": resolved_base, "plan_source_file": plan_rel,
        "frozen_plan_path": str(frozen_file), "ledger_path": str(target_ledger),
        "approval_receipt_path": str(target_receipt) if approved else None,
        "tainted_families": tainted, "external_priors": priors,
        "formal_seats": [seat_row(s) for s in quorum["formal_seats"]],
        "advisory_seats": [seat_row(s) for s in quorum["advisory_seats"]],
        "r1_bundle_sha256": sealed["r1_bundle_sha256"],
        "r1_verdicts": {s["seat"]: s["verdict"] for s in r1_subs},
        "r2_verdicts": {s["seat"]: s["verdict"] for s in r2_subs},
        "advisory_verdicts": {s["seat"]: s["verdict"] for s in adv_subs},
        "convergence": finalized["convergence"], "approval_receipt": finalized["receipt"],
    }


def _prepare_frozen_plan_run(
    root: Path, pid: str, raw_plan: str, priors: Mapping, quorum: Mapping,
    ledger_path: Path | None, receipt_output: Path | None, supersedes: str | None,
    write_set: Sequence[str] | None, *, default_ledger_fn, confine_fn, stamp_fn,
    load_prior_fn, emit_fn, format_fn,
) -> tuple[str, str, bytes, str, Path, Path, dict | None, list[str]]:
    project_id = str(quorum["effective"].get("project_id") or root.name)
    stamped_plan, stamped_bytes, plan_sha = stamp_fn(raw_plan, quorum["policy_digest"], priors)
    raw_ledger = Path(ledger_path) if ledger_path is not None else default_ledger_fn(root)
    target_ledger = confine_fn(root, raw_ledger, "invalid_ledger_path")
    prior_ctx = load_prior_fn(target_ledger, supersedes)
    emit_fn(format_fn(pid, quorum, prior_ctx))
    default_rec = resolve_project_runtime_dir(root) / "plan-reviews" / pid / "plan-approval-receipt.json"
    raw_receipt = Path(receipt_output) if receipt_output is not None else default_rec
    target_receipt = confine_fn(root, raw_receipt, "invalid_receipt_path")
    ws_clean = list((quorum.get("scope_resolution") or {}).get("normalized_write_set") or ())
    if not ws_clean and write_set is not None:
        ws_clean = [str(p).strip() for p in write_set if isinstance(p, str) and str(p).strip()]
    return project_id, stamped_plan, stamped_bytes, plan_sha, target_ledger, target_receipt, prior_ctx, ws_clean
