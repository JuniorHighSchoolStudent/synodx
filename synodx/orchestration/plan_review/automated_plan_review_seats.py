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
    DispatchProfileError,
    effective_entry,
    evaluate_semantic_state,
    match_executor_profile,
    resolve_entry_for_mode,
    semantic_failure_patterns,
    validate_executor_model_identity,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor import (
    load_turn_executors,
    run_declarative_executor,
)
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError
from synodx.orchestration.projects.project_capability_matrix import (
    fallback_runtime_paths,
    sync_project_capability_matrix,
)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest,
    load_effective_config,
    load_public_prior_for_config,
)
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.policy.routing.selection_audit_and_roles import resolve_audit_capability_requirement
from synodx.runtime.discovery.runtime_model_probe import probe_all_pools
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_active_cooldowns,
    load_project_capability_matrix,
    load_project_known_quota,
    resolve_project_matrix_path,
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
    fallbacks = fallback_runtime_paths(
        "model-probes.json", global_config_path=global_config_path, target_root=root
    )
    probes = probe_all_pools(root, force=False, fallback_paths=fallbacks, effective_config=dict(effective))
    models: list[dict] = []
    for pool, item in (probes or {}).items():
        if isinstance(item, Mapping) and item.get("status") == "ok" and isinstance(item.get("models"), list):
            for row in item["models"]:
                if isinstance(row, Mapping):
                    models.append({**row, "pool": str(row.get("pool") or pool).strip()})
    if models:
        return models
    disc_file = resolve_project_runtime_dir(root) / "discovered-models.json"
    if disc_file.is_file():
        import json
        try:
            doc = json.loads(disc_file.read_text(encoding="utf-8-sig"))
            if isinstance(doc, Mapping) and isinstance(doc.get("models"), list):
                return list(doc["models"])
        except Exception:
            return None
    return None


def _formal_roles_for_config(effective: Mapping, audit_roles: Sequence[str] | None) -> tuple[str, ...]:
    if audit_roles:
        cleaned = tuple(str(r).strip() for r in audit_roles if str(r).strip() and not ADVISORY_ROLE_RE.fullmatch(str(r).strip()))
        if len(cleaned) >= 2:
            return cleaned
    resolved, _ = resolve_audit_seats(
        {"effective": dict(effective)},
        explicit_roles=None,
    )
    return tuple(r for r in resolved if not ADVISORY_ROLE_RE.fullmatch(r))


def _extract_allocated_plan_seats(selection: Mapping) -> tuple[list[dict], list[dict]]:
    if not isinstance(selection, Mapping) or selection.get("ok") is not True:
        code = str((selection or {}).get("reason") or (selection or {}).get("code") or "insufficient_cross_family_plan_review_pool")
        raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool", code)
    formal_seats: list[dict] = []
    for row in (selection.get("audit_seats") or ()):
        if not isinstance(row, Mapping) or ADVISORY_ROLE_RE.fullmatch(str(row.get("role") or "")):
            continue
        norm_tier = normalize_capability_tier(
            row.get("tier") or row.get("capability_tier"), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION
        )
        if norm_tier != "tier_s1":
            raise PlanCrossReviewEngineError(
                "insufficient_cross_family_plan_review_pool",
                f"formal plan-review seat {row.get('role')} requires tier_s1, got {norm_tier!r}",
            )
        formal_seats.append({
            "seat": str(row["role"]), "pool": str(row["pool"]),
            "model": str(row.get("model") or row["model_id"]),
            "origin_family": str(row.get("family") or row.get("origin_family") or "").strip().lower(),
            "capability_tier": norm_tier, "credit_multiplier": row.get("credit_multiplier"),
            "is_advisory": False,
        })
    if len(formal_seats) < 2:
        raise PlanCrossReviewEngineError(
            "insufficient_cross_family_plan_review_pool",
            "at least 2 disjoint cross-family formal seats are required for plan dual-review",
        )
    advisory_seats = [
        {
            "seat": str(row["role"]), "pool": str(row["pool"]),
            "model": str(row.get("model") or row["model_id"]),
            "origin_family": str(row.get("family") or row.get("origin_family") or "").strip().lower(),
            "capability_tier": normalize_capability_tier(
                row.get("tier") or row.get("capability_tier"), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION
            ) or "tier_e1",
            "credit_multiplier": row.get("credit_multiplier"), "is_advisory": True,
        }
        for row in (selection.get("advisory_seats") or ())
        if isinstance(row, Mapping) and ADVISORY_ROLE_RE.fullmatch(str(row.get("role") or ""))
    ]
    return formal_seats, advisory_seats


def allocate_plan_review_quorum(
    project_root: Path,
    *,
    tainted_families: Sequence[str],
    audit_roles: Sequence[str] | None = None,
    probe_budget: int | None = None,
    refresh_stale: bool = False,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    """Select disjoint cross-family tier_s1 seats for automated R1+R2 plan review."""
    root = Path(project_root).resolve()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    config_view = load_effective_config(
        root, global_config_path=global_config_path, project_config_path=project_config_path
    )
    effective = config_view["effective"]
    scanned_models = _discover_models_for_plan_review(root, effective, global_config_path=global_config_path)
    _ensure_matrix_synced(
        root, config_view, scanned_models=scanned_models,
        global_config_path=global_config_path, project_config_path=project_config_path, now_ts=ts,
    )
    executors = _load_executors_with_fallback(root, global_config_path=global_config_path)
    if not executors:
        raise PlanCrossReviewEngineError("plan_review_executors_missing", "no turn-executors.json configured")
    ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
    formal_roles = _formal_roles_for_config(effective, audit_roles)
    audit_policy = effective.get("audit_capability_policy")
    reqs = {
        role: resolve_audit_capability_requirement(
            role, audit_purpose="plan_review", audit_policy=audit_policy
        )
        for role in formal_roles
    }
    req_ro = any(r.get("required_tool_access") == "readonly_repo" for r in reqs.values())
    budget = effective.get("probe_budget_per_dispatch", 2) if probe_budget is None else int(probe_budget)
    selection = select_seats(
        root,
        models=scanned_models,
        selection_policy=config_view.get("selection_policy") or {},
        executors=executors,
        exec_roles=(),
        audit_roles=formal_roles,
        author_families=tuple(tainted_families),
        now_ts=ts,
        refresh_stale=refresh_stale,
        evidence_policy=ev_policy,
        quota_evidence=load_project_known_quota(root),
        pool_concurrency_limits=effective.get("pool_concurrency_limits") or None,
        model_credit_multipliers=effective.get("model_credit_multipliers"),
        active_cooldowns=load_project_active_cooldowns(root, now_ts=ts),
        pool_coverage_probe=True,
        ondemand_probe=True,
        eager_background_probe=False,
        probe_budget=budget,
        public_prior=load_public_prior_for_config(root, effective),
        audit_role_requirements=reqs,
        required_tool_access="readonly_repo" if req_ro else "any",
        **_advisory_kwargs(effective),
    )
    formal_seats, advisory_seats = _extract_allocated_plan_seats(selection)
    return {
        "config_view": config_view,
        "effective": effective,
        "policy_digest": compute_effective_governance_policy_digest(effective),
        "evidence_policy": ev_policy,
        "executors": executors,
        "formal_seats": formal_seats,
        "advisory_seats": advisory_seats,
        "selection": selection,
    }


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
    return {
        **runnable,
        "mode": "ask",
        "resolved_model": seat["model"],
        "model_id": seat["model"],
    }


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
            duration_ms=(outcome or {}).get("duration_ms"),
            credit_multiplier=seat.get("credit_multiplier"),
            initial_role=seat["seat"], escalated=False, dispatch_id=dispatch_id,
            attempt_index=1, now_ts=now_ts, project_id=project_id, anchor_id=plan_id,
            origin_family=seat["origin_family"], policy_digest=policy_digest,
            source_kind="automated_plan_review", task_terminal=True,
        )
    except (OSError, ValueError):
        pass
    if not ok:
        raise PlanCrossReviewEngineError(
            "plan_review_seat_execution_failed",
            f"{seat['seat']} ({seat['pool']}:{seat['model']}) failed: {error_code or semantic}",
        )
    return {
        "seat": seat["seat"], "pool": seat["pool"], "model": seat["model"],
        "origin_family": seat["origin_family"], "reply_text": reply,
        "duration_ms": (outcome or {}).get("duration_ms"), "dispatch_id": dispatch_id,
    }


def build_automated_review_summary(
    *, project_id: str, pid: str, effective_mode: str, plan_sha: str, resolved_base: str,
    plan_rel: str | None, frozen_file: Path, target_ledger: Path, target_receipt: Path,
    tainted: list[str], priors: dict, quorum: Mapping, sealed: Mapping,
    r1_subs: Sequence[Mapping], r2_subs: Sequence[Mapping], adv_subs: Sequence[Mapping],
    finalized: Mapping,
) -> dict:
    approved = finalized["state"] == "approved" and finalized.get("receipt") is not None
    return {
        "schema": AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA,
        "ok": approved,
        "approved": approved,
        "project_id": project_id,
        "plan_id": pid,
        "state": finalized["state"],
        "cross_review_mode": effective_mode,
        "rounds_executed": 2 if sealed.get("r2_triggered") else 1,
        "plan_sha256": plan_sha,
        "base_commit": resolved_base,
        "plan_source_file": plan_rel,
        "frozen_plan_path": str(frozen_file),
        "ledger_path": str(target_ledger),
        "approval_receipt_path": str(target_receipt) if approved else None,
        "tainted_families": tainted,
        "external_priors": priors,
        "formal_seats": [
            {"seat": s["seat"], "pool": s["pool"], "model": s["model"], "origin_family": s["origin_family"]}
            for s in quorum["formal_seats"]
        ],
        "advisory_seats": [
            {"seat": s["seat"], "pool": s["pool"], "model": s["model"], "origin_family": s["origin_family"]}
            for s in quorum["advisory_seats"]
        ],
        "r1_bundle_sha256": sealed["r1_bundle_sha256"],
        "r1_verdicts": {s["seat"]: s["verdict"] for s in r1_subs},
        "r2_verdicts": {s["seat"]: s["verdict"] for s in r2_subs},
        "advisory_verdicts": {s["seat"]: s["verdict"] for s in adv_subs},
        "convergence": finalized["convergence"],
        "approval_receipt": finalized["receipt"],
    }
