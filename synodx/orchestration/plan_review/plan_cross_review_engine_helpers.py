"""Extracted submodule ``plan_cross_review_engine_helpers`` from ``plan_cross_review_engine.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress as _suppress_oserror
import copy
import hashlib
import re
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _normalize_required_seats, _normalize_tainted_families,
    _now_ts, _require_plan, _require_text, _resolve_freeze_cross_review_mode,
    discover_project_config_for_plan_review, resolve_plan_review_scope_and_mode,
)
from synodx.orchestration.plan_review.plan_review_roster_and_receipt import (
    _advisory_reserved_finding_ids, _build_r2_seat_roster,
)
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError, compute_effective_governance_policy_digest,
    default_project_config_path, load_effective_config, locked_config_read_scope,
    read_project_layer_config,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    SEMANTIC_ANCHOR_SCHEMA, evaluate_plan_convergence, normalize_r1_submission,
    normalize_semantic_anchor, should_trigger_r2, validate_state_transition,
)
from synodx.policy.plan_review.plan_review_stall import (
    evaluate_plan_stall_blocked, find_stalled_prior_task_plan,
    format_stall_escalation_message, resolve_plan_stall_rounds,
)
from synodx.policy.plan_review.review_scope_cascade_rules import (
    RoutineReviewScopePolicyError, validate_plan_scope_invariants,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    allowed_tiers_for_seat, compute_review_scope_binding_digest, resolve_record_role_min_tiers,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import mutate_plan_review_ledger


_SAFE_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


from synodx.orchestration.plan_review.plan_review_roster_and_receipt import _build_frozen_plan_record
from synodx.orchestration.plan_review.plan_shortage_allocation import ShortageDecision


def _derive_plan_id(plan_id: str | None, goal_digest: str, ts: int) -> str:
    if isinstance(plan_id, str) and plan_id.strip():
        raw = plan_id.strip()
        if ".." in raw or not _SAFE_PLAN_ID_RE.fullmatch(raw):
            raise PlanCrossReviewEngineError("invalid_plan_id")
        return raw
    slug = re.sub(r"[^a-z0-9-]+", "-", goal_digest.lower()).strip("-")[:32] or "arch-plan"
    return f"plan-{slug}-{ts}"


def _derive_goal_and_criteria(plan_text: str, goal_digest: str | None, criteria: Sequence[str] | None) -> tuple[str, list[str]]:
    goal = goal_digest.strip() if isinstance(goal_digest, str) and goal_digest.strip() else ""
    if not goal:
        goal = next((s[:200] for ln in plan_text.splitlines() if (s := ln.lstrip("#").strip()) and not s.startswith("---")), "")
    goal = goal or "Architecture & multi-file implementation plan"
    items = [str(c).strip() for c in (criteria or ()) if isinstance(c, str) and str(c).strip()] or [
        "Architecture boundaries, SOLID/SSOT invariants, and failure recovery hold without regression",
        "Aligned with latest community practices and OpenAI/Google/Anthropic/DeepSeek technical guidelines",
    ]
    return goal, items


def _normalize_authors(author_family: str | Sequence[str]) -> list[str]:
    if isinstance(author_family, str) and author_family.strip():
        items = [author_family.strip().lower()]
    elif isinstance(author_family, Sequence) and not isinstance(author_family, (str, bytes)):
        items = [str(x).strip().lower() for x in author_family if isinstance(x, str) and str(x).strip()]
    else:
        items = []
    cleaned = sorted({f for f in items if f and f != "unknown"})
    if not cleaned:
        raise PlanCrossReviewEngineError("author_family_required")
    return cleaned


def _stamp_frozen_plan(plan_text: str, policy_digest: str, priors: Mapping) -> tuple[str, bytes, str]:
    body = plan_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    prior_digest = hashlib.sha256("\n".join(f"{k}:{v}" for k, v in sorted((priors.get("entries") or {}).items())).encode("utf-8")).hexdigest()
    stamped = f"effective_policy_digest: {policy_digest}\nexternal_priors_sha256: {prior_digest}\n\n{body}\n"
    stamped_bytes = stamped.encode("utf-8")
    return stamped, stamped_bytes, hashlib.sha256(stamped_bytes).hexdigest()


def _discover_stall_project_context(ledger_path: str | Path) -> tuple[Path | None, Path | None]:
    root, cfg = discover_project_config_for_plan_review(ledger_path)
    if root is not None or cfg is not None:
        return root, cfg
    try:
        current = Path(ledger_path).resolve().parent
    except (OSError, TypeError, ValueError):
        return None, None
    for cand in (current, *current.parents):
        if (cand / ".git").exists():
            return cand, None
    return None, None


def _resolve_stall_config_context(
    ledger_path: str | Path, *, project_root: Path | None = None,
    project_config_path: Path | None = None, global_config_path: Path | None = None,
) -> tuple[Path | None, Path | None, Path | None, bool]:
    root = None if project_root is None else Path(project_root)
    cfg = None if project_config_path is None else Path(project_config_path)
    gcfg = None if global_config_path is None else Path(global_config_path)
    has_proj = root is not None or cfg is not None
    if not has_proj:
        root, cfg = _discover_stall_project_context(ledger_path)
        has_proj = root is not None or cfg is not None
    root = cfg.parent if (root is None and cfg is not None) else (Path(ledger_path).resolve().parent if (root is None and gcfg is not None) else root)
    if has_proj and root is not None and cfg is None:
        with _suppress_oserror(OSError):
            default_project_config_path(root).parent.mkdir(parents=True, exist_ok=True)
    return root, cfg, gcfg, has_proj


def _read_project_stall_config(
    lock_root: Path | None, *, project_config_path: Path | None, global_config_path: Path | None,
) -> tuple[dict | None, int | None, int | None]:
    if lock_root is None and project_config_path is None and global_config_path is None:
        return None, None, None
    if project_config_path is not None and not Path(project_config_path).is_file():
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable", f"missing project config: {project_config_path}")
    try:
        view = load_effective_config(lock_root, global_config_path=global_config_path, project_config_path=project_config_path)
        raw_proj, p_sha = read_project_layer_config(lock_root, project_config_path=project_config_path)
        if p_sha is None and project_config_path is None and lock_root is not None:
            leg_p = Path(lock_root) / "coordination" / "project-config.json"
            if leg_p.is_file():
                raw_proj, _ = read_project_layer_config(lock_root, project_config_path=leg_p)
    except (LayeredConfigError, OSError, ValueError, TypeError) as exc:
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable", str(exc)) from None
    eff = view["effective"]
    raw = (eff.get("long_horizon_policy") or {}).get("max_review_stall_rounds")
    eff_rounds = max(1, min(10, raw)) if type(raw) is int else 3
    raw_lhp = raw_proj.get("long_horizon_policy") if isinstance(raw_proj, Mapping) else None
    exp_rounds = eff_rounds if ((isinstance(raw_lhp, Mapping) and "max_review_stall_rounds" in raw_lhp) or (view.get("provenance") or {}).get("long_horizon_policy") == "global") else None
    return eff, exp_rounds, eff_rounds


def _run_with_stall_config_context(
    ledger_path: str | Path, fn, *, project_root: Path | None = None,
    project_config_path: Path | None = None, global_config_path: Path | None = None,
    lazy: bool = False,
):
    lock_root, cfg, gcfg, _ = _resolve_stall_config_context(
        ledger_path, project_root=project_root, project_config_path=project_config_path, global_config_path=global_config_path,
    )
    lock_ctx = locked_config_read_scope(lock_root, global_config_path=gcfg, project_config_path=cfg) if lock_root is not None else nullcontext()
    with lock_ctx:
        reader = lambda: _read_project_stall_config(lock_root, project_config_path=cfg, global_config_path=gcfg)[1 if lazy else 2]
        return fn(reader if lazy else reader())


def _resolve_freeze_scope_inputs(
    ledger_path: str | Path, *, eff: dict | None, resolve_root: Path | None,
    review_scope: str | None, cross_review_mode: str | None, raw_write_set: object,
    write_set: list[str] | None, core_gate_files, project_root: Path | None,
    project_config_path: Path | None, global_config_path: Path | None,
    expected_policy_digest: str | None, expected_scope_binding_digest: str | None,
) -> tuple[dict | None, str]:
    if review_scope is not None or expected_policy_digest is not None or expected_scope_binding_digest is not None:
        if eff is None:
            resolve_root = resolve_root or Path(ledger_path).resolve().parent
            eff = _read_project_stall_config(
                resolve_root, project_config_path=None if project_config_path is None else Path(project_config_path),
                global_config_path=None if global_config_path is None else Path(global_config_path),
            )[0]
        live_gov = compute_effective_governance_policy_digest(eff)
        if expected_policy_digest is not None and live_gov != expected_policy_digest:
            raise PlanCrossReviewEngineError("plan_policy_digest_drift")
        live_scope_dg = compute_review_scope_binding_digest(eff, governance_digest=live_gov, core_gate_files=core_gate_files)
        if expected_scope_binding_digest is not None and live_scope_dg != expected_scope_binding_digest:
            raise PlanCrossReviewEngineError("plan_policy_digest_drift")
        if review_scope is not None:
            return resolve_plan_review_scope_and_mode(
                eff, review_scope=review_scope, explicit_mode=cross_review_mode,
                raw_write_set=raw_write_set if raw_write_set is not None else write_set,
                core_gate_files=core_gate_files, project_root=resolve_root,
            )
    return None, _resolve_freeze_cross_review_mode(
        ledger_path, cross_review_mode, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )


def _freeze_cfg_lock_context(
    ledger_path: str | Path, *, review_scope: str | None, required_seats,
    expected_policy_digest: str | None, expected_scope_binding_digest: str | None,
    project_root: Path | None, project_config_path: Path | None, global_config_path: Path | None,
):
    lock_root, cfg, gcfg, has_proj = _resolve_stall_config_context(
        ledger_path, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    if (not has_proj or lock_root is None) and (
        review_scope == "milestone"
        or (review_scope is not None and isinstance(required_seats, (list, tuple)) and len(required_seats) == 1)
    ):
        raise PlanCrossReviewEngineError("plan_cross_review_mode_unverifiable")
    lock_ctx = locked_config_read_scope(lock_root, global_config_path=gcfg, project_config_path=cfg) if lock_root is not None else nullcontext()
    return lock_ctx, lock_root, cfg, gcfg


def freeze_plan_candidate(
    ledger_path: str | Path, *, plan_id: str, plan_sha256: str, base_commit: str,
    goal_digest: str, acceptance_criteria: list[str], required_seats: list[str] | tuple[str, ...],
    tainted_families: list[str] | set[str], non_goals: list[str] | None = None,
    write_set: list[str] | None = None, execution_roster_intent: dict | None = None,
    cross_review_mode: str | None = None, review_scope: str | None = None, core_gate_files=None,
    expected_policy_digest: str | None = None, expected_scope_binding_digest: str | None = None,
    shortage_decision: ShortageDecision | None = None,
    expected_max_review_stall_rounds: int | None = None, max_review_stall_rounds: int | None = None,
    raw_write_set: object = None, supersedes: str | None = None, cross_ledger_supersedes_ok: bool = False,
    task_id: str | None = None, now_ts: int | None = None, project_root: Path | None = None,
    project_config_path: Path | None = None, global_config_path: Path | None = None,
) -> dict:
    """Freeze a new plan candidate with an immutable semantic anchor."""
    key = _require_text(plan_id, "invalid_plan_id")
    tainted = _normalize_tainted_families(tainted_families)
    supersedes_id = None if supersedes is None else _require_text(supersedes, "invalid_supersedes")
    clean_tid = None if task_id is None else _require_text(task_id, "invalid_task_id")
    ts = _now_ts(now_ts)
    anchor_payload = {
        "schema": SEMANTIC_ANCHOR_SCHEMA, "plan_id": key, "plan_sha256": plan_sha256,
        "base_commit": base_commit, "goal_digest": goal_digest,
        "acceptance_criteria": acceptance_criteria, "non_goals": [] if non_goals is None else non_goals,
    }
    if write_set is not None:
        anchor_payload["write_set"] = write_set
    if execution_roster_intent is not None:
        anchor_payload["execution_roster_intent"] = execution_roster_intent
    anchor = normalize_semantic_anchor(anchor_payload)
    cfg_ctx, lock_root, cfg, gcfg = _freeze_cfg_lock_context(
        ledger_path, review_scope=review_scope, required_seats=required_seats,
        expected_policy_digest=expected_policy_digest,
        expected_scope_binding_digest=expected_scope_binding_digest,
        project_root=project_root, project_config_path=project_config_path, global_config_path=global_config_path,
    )
    with cfg_ctx:
        live_eff, exp_stall_rounds, live_eff_rounds = _read_project_stall_config(
            lock_root, project_config_path=cfg, global_config_path=gcfg,
        )
        effective_live = live_eff_rounds if live_eff_rounds is not None else 3
        if expected_max_review_stall_rounds is not None and effective_live != int(expected_max_review_stall_rounds):
            raise PlanCrossReviewEngineError("plan_policy_digest_drift")
        bound_stall_rounds = resolve_plan_stall_rounds(
            None, config_rounds=exp_stall_rounds, explicit_rounds=max_review_stall_rounds,
        )
        scope_res, resolved_mode = _resolve_freeze_scope_inputs(
            ledger_path, eff=live_eff, resolve_root=lock_root,
            review_scope=review_scope, cross_review_mode=cross_review_mode,
            raw_write_set=raw_write_set, write_set=write_set, core_gate_files=core_gate_files,
            project_root=project_root, project_config_path=project_config_path,
            global_config_path=global_config_path, expected_policy_digest=expected_policy_digest,
            expected_scope_binding_digest=expected_scope_binding_digest,
        )
        min_seats = int(scope_res.get("min_formal_seats") or 2) if scope_res is not None else 2
        require_sup = bool(scope_res and scope_res["effective_scope"] == "major" and shortage_decision is None)
        seats = _normalize_required_seats(required_seats, min_seats=min_seats, require_supervisor=require_sup)

        def _mutate(ledger: dict) -> dict:
            if key in ledger["plans"]:
                raise PlanCrossReviewEngineError("plan_already_exists")
            eff_tid = clean_tid
            if supersedes_id is not None:
                prior = ledger["plans"].get(supersedes_id)
                if not isinstance(prior, dict):
                    if not cross_ledger_supersedes_ok:
                        raise PlanCrossReviewEngineError("supersedes_plan_not_found")
                else:
                    prior_tid = prior.get("task_id")
                    if isinstance(prior_tid, str) and prior_tid.strip():
                        if eff_tid is not None and eff_tid != prior_tid.strip():
                            raise PlanCrossReviewEngineError("plan_task_id_mismatch")
                        eff_tid = prior_tid.strip()
                    elif eff_tid is None:
                        eff_tid = supersedes_id
                    validate_state_transition(prior["state"], "superseded")
                    gate = evaluate_plan_stall_blocked(ledger["plans"], supersedes_id, bound_rounds=prior.get("effective_max_review_stall_rounds"), live_rounds=live_eff_rounds)
                    if gate["blocked"]:
                        raise PlanCrossReviewEngineError("plan_review_stall_escalation_required", format_stall_escalation_message(supersedes_id, gate))
                    prior["state"], prior["superseded_by"], prior["superseded_at"] = "superseded", key, ts
            elif eff_tid is not None and (hit := find_stalled_prior_task_plan(ledger["plans"], eff_tid, live_rounds=live_eff_rounds)):
                raise PlanCrossReviewEngineError("plan_review_stall_escalation_required", format_stall_escalation_message(*hit))
            plan = _build_frozen_plan_record(
                key, anchor, tainted, seats, resolved_mode, supersedes_id, ts, scope_res,
                effective_max_review_stall_rounds=bound_stall_rounds, task_id=eff_tid,
            )
            if shortage_decision is not None:
                if not isinstance(shortage_decision, ShortageDecision):
                    raise PlanCrossReviewEngineError("invalid_plan_s1_shortage")
                shortage_decision.freeze(plan, live_eff)
            ledger["plans"][key] = plan
            return copy.deepcopy(plan)

        return mutate_plan_review_ledger(ledger_path, _mutate)[1]


def start_blind_round1(ledger_path: str | Path, *, plan_id: str, now_ts: int | None = None) -> dict:
    """Transition a frozen plan into blind R1 review."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        validate_state_transition(plan["state"], "r1_blind")
        plan["state"], plan["r1_started_at"] = "r1_blind", ts
        return copy.deepcopy(plan)

    return mutate_plan_review_ledger(ledger_path, _mutate)[1]


def submit_r1_review(
    ledger_path: str | Path, *, plan_id: str, submission: dict, now_ts: int | None = None,
    scheduler_replacement: bool = False,
) -> dict:
    """Validate and append one blind R1 review submission."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r1_blind":
            raise PlanCrossReviewEngineError("plan_not_in_r1_blind")
        seat_name = submission.get("seat") if isinstance(submission, dict) else ""
        normalized = normalize_r1_submission(
            submission, expected_plan_sha256=plan["anchor"]["plan_sha256"],
            tainted_families=set(plan["tainted_families"]), existing_submissions=plan["r1_submissions"],
            required_seats=plan["required_seats"], reserved_finding_ids=_advisory_reserved_finding_ids(plan),
            allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), resolve_record_role_min_tiers(plan)),
        )
        normalized["submitted_at"] = ts
        if scheduler_replacement:
            from synodx.policy.plan_review.plan_shortage import bind_first_replacement
            bind_first_replacement(plan, "r1", normalized)
        plan["r1_submissions"].append(normalized)
        return copy.deepcopy(normalized)

    return mutate_plan_review_ledger(ledger_path, _mutate)[1]


def seal_r1_and_start_r2(
    ledger_path: str | Path, *, plan_id: str, replacement_candidates: list[dict] | None = None,
    failed_seats: list[str] | None = None, role_min_tiers: dict[str, str] | None = None,
    now_ts: int | None = None,
) -> dict:
    """Seal the complete R1 bundle and start R2 if required by policy."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        key, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r1_blind":
            raise PlanCrossReviewEngineError("plan_not_in_r1_blind")
        submitted = {item["seat"] for item in plan["r1_submissions"]}
        missing = [seat for seat in plan["required_seats"] if seat not in submitted]
        if missing:
            raise PlanCrossReviewEngineError("r1_seats_incomplete", f"missing R1 seats: {', '.join(missing)}")
        bundle_sha = canonical_digest(sorted(plan["r1_submissions"], key=lambda item: item["seat"]))
        plan["r1_bundle_sha256"], plan["r1_sealed_at"] = bundle_sha, ts
        if len(plan["required_seats"]) == 1:
            try:
                validate_plan_scope_invariants(
                    review_scope=plan.get("review_scope"), review_depth=plan.get("review_depth"),
                    min_formal_seats=plan.get("min_formal_seats"), cross_review_mode=plan.get("cross_review_mode"),
                    required_seats=plan["required_seats"], state=plan["state"],
                    has_r2_roster=bool(plan.get("r2_seat_roster")), has_r2_data=bool(plan.get("r2_submissions")),
                    role_min_tiers=resolve_record_role_min_tiers(plan),
                )
            except RoutineReviewScopePolicyError as exc:
                raise PlanCrossReviewEngineError(exc.code) from None
            trigger_r2, reason = False, "single_reviewer_r1_complete"
        else:
            trigger_r2, reason = should_trigger_r2(plan["r1_submissions"], plan["cross_review_mode"])
        if trigger_r2:
            validate_state_transition("r1_blind", "r2_cross")
            roster = _build_r2_seat_roster(
                plan, replacement_candidates=replacement_candidates,
                failed_seats=failed_seats, role_min_tiers=role_min_tiers,
            )
            plan["state"], plan["r2_seat_roster"] = "r2_cross", roster
            return {
                "plan_id": key, "state": "r2_cross", "r1_bundle_sha256": bundle_sha,
                "r2_triggered": True, "trigger_reason": reason, "r2_seat_roster": copy.deepcopy(roster),
            }
        plan["r2_skipped_reason"] = reason
        return {
            "plan_id": key, "state": plan["state"], "r1_bundle_sha256": bundle_sha,
            "r2_triggered": False, "trigger_reason": reason, "convergence": evaluate_plan_convergence(plan),
        }

    return mutate_plan_review_ledger(ledger_path, _mutate)[1]
