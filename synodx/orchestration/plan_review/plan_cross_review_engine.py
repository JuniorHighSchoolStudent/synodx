"""Layer 4: plan cross-review workflow engine and fail-closed approval gate.

The state-machine entry points live here; primitives, receipt/roster helpers and
the approval gate checker are re-exported from ``orchestration/`` submodules so
existing callers keep the exact same symbol identities.
"""

from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.policy.quorum.role_handshake_policy import validate_no_raw_cot_text
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat, expand_seat_min_tiers, resolve_record_role_min_tiers
from synodx.orchestration.plan_review.plan_review_gate_checker import (
    _blocked, _check_receipt_ledger, _family_set, _record_status_blocked, _validate_gate_advisory_seats,
    _validate_gate_formal_seats, _validate_gate_receipt, _validate_ledger_hash_bindings, _validate_record_formal_tiers, check_plan_approval_gate,
)
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _canonical_roster_tier_for_write, _confine_project_output_path, _formal_seat_tier_ok,
    _normalized_roster_tier, _now_ts, _require_plan, _require_text, _resolve_project_config_path,
    _validate_formal_submission_tiers, _validate_r2_roster_tiers, discover_project_config_for_plan_review, resolve_plan_cross_review_mode,
)
from synodx.orchestration.plan_review.plan_review_roster_and_receipt import (
    _advisory_reserved_finding_ids, _apply_r2_replacement_mutation, _build_approval_receipt, _formal_finding_ids,
    _r1_roster_assignments, _receipt_advisory_seat_refs, _receipt_seat_refs, _resolve_roster_actor_id, _roster_assignment, _validate_r2_roster_claim,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    evaluate_plan_convergence, normalize_advisory_submission, normalize_r2_submission, round_visibility, select_cross_review_seats, validate_state_transition,
)
from synodx.policy.plan_review.plan_review_stall import (
    _has_owner_stall_resume, _valid_stall_rounds, evaluate_plan_review_stall, evaluate_plan_stall_blocked, format_stall_escalation_message, resolve_plan_stall_rounds,
)
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event
from synodx.storage.ledgers.store_plan_cross_review import (
    load_plan_review_ledger, mutate_plan_review_ledger, write_plan_approval_receipt,
)
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import (
    _run_with_stall_config_context, freeze_plan_candidate, seal_r1_and_start_r2,
    start_blind_round1, submit_r1_review,
)
from synodx.orchestration.plan_review import plan_cross_review_engine_helpers as _plan_cross_review_engine_helpers
from synodx.runtime.facade_bridge import install_facade_bridge


def register_r2_replacement_seat(
    ledger_path: str | Path, plan_id: str, *, failed_seat: str, candidates: list[dict],
    role_min_tiers: dict[str, str] | None = None, expected_actor_id: str | None = None,
    expected_origin_family: str | None = None, now_ts: int | None = None,
    resume_missing: bool = False,
) -> dict:
    """Authorize one R2 replacement seat and atomically update the roster."""
    seat = _require_text(failed_seat, "invalid_failed_seat")
    _now_ts(now_ts)
    if not isinstance(candidates, (list, tuple)):
        raise PlanCrossReviewEngineError("invalid_replacement_candidates")

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        roster = _apply_r2_replacement_mutation(
            plan, seat, list(candidates), role_min_tiers=role_min_tiers,
            expected_actor_id=expected_actor_id, expected_origin_family=expected_origin_family,
            resume_missing=resume_missing,
        )
        return copy.deepcopy(roster)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def submit_r2_cross_review(
    ledger_path: str | Path, *, plan_id: str, submission: dict, now_ts: int | None = None,
) -> dict:
    """Validate and append one R2 cross-review submission."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r2_cross":
            raise PlanCrossReviewEngineError("plan_not_in_r2_cross")
        bundle_sha = plan.get("r1_bundle_sha256")
        if not isinstance(bundle_sha, str) or not bundle_sha.strip():
            raise PlanCrossReviewEngineError("r1_not_sealed")
        roster = plan.get("r2_seat_roster")
        if not isinstance(roster, dict):
            raise PlanCrossReviewEngineError("r2_seat_roster_missing")
        scoped = plan.get("review_scope") is not None
        _validate_r2_roster_claim(roster, submission, scoped=scoped)
        known_finding_ids = {f["finding_id"]: item["seat"] for item in plan["r1_submissions"] for f in item.get("findings") or ()}
        r1_seat_owners = {item["seat"]: item["origin_family"] for item in plan["r1_submissions"]}
        seat_name = submission.get("seat") if isinstance(submission, dict) else ""
        normalized = normalize_r2_submission(
            submission, expected_plan_sha256=plan["anchor"]["plan_sha256"],
            expected_r1_bundle_sha256=bundle_sha, known_finding_ids=known_finding_ids,
            r1_seat_owners=r1_seat_owners, tainted_families=set(plan["tainted_families"]),
            existing_r2=plan["r2_submissions"], allowed_seats=plan["required_seats"],
            reserved_finding_ids=_advisory_reserved_finding_ids(plan),
            allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), resolve_record_role_min_tiers(plan)),
        )
        _validate_r2_roster_claim(roster, normalized, scoped=scoped)
        normalized["submitted_at"] = ts
        plan["r2_submissions"].append(normalized)
        return copy.deepcopy(normalized)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def submit_advisory_review(
    ledger_path: str | Path, *, plan_id: str, submission: dict, now_ts: int | None = None,
) -> dict:
    """Validate and append one 0-vote advisory submission while plan is open."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] not in ("frozen", "r1_blind", "r2_cross"):
            raise PlanCrossReviewEngineError("plan_not_open_for_advisory")
        seat_name = submission.get("seat") if isinstance(submission, dict) else ""
        normalized = normalize_advisory_submission(
            submission, expected_plan_sha256=plan["anchor"]["plan_sha256"],
            existing_advisory_submissions=plan.get("advisory_submissions") or [],
            existing_formal_finding_ids=_formal_finding_ids(plan),
            allowed_formal_seats=plan["required_seats"],
            allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), resolve_record_role_min_tiers(plan)),
        )
        normalized["submitted_at"] = ts
        plan.setdefault("advisory_submissions", []).append(normalized)
        return copy.deepcopy(normalized)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def finalize_plan_review(
    ledger_path: str | Path, *, plan_id: str, receipt_path: str | Path | None = None,
    owner_resolutions: list[dict] | None = None, now_ts: int | None = None,
    max_review_stall_rounds: int | None = None, project_root: Path | None = None,
    project_config_path: Path | None = None, global_config_path: Path | None = None,
) -> dict:
    """Evaluate convergence, transition to terminal state, and emit receipt if approved."""
    ts = _now_ts(now_ts)
    if owner_resolutions is not None and (
        not isinstance(owner_resolutions, list) or not all(isinstance(item, dict) for item in owner_resolutions)
    ):
        raise PlanCrossReviewEngineError("invalid_owner_resolutions")
    if receipt_path is not None:
        if not isinstance(receipt_path, (str, Path)) or not str(receipt_path).strip():
            raise PlanCrossReviewEngineError("invalid_receipt_path")
        if Path(receipt_path).resolve() == Path(ledger_path).resolve():
            raise PlanCrossReviewEngineError("invalid_receipt_path")

    def _run_locked(read_live_rounds) -> dict:
        def _mutate(ledger: dict) -> dict:
            key, plan = _require_plan(ledger, plan_id)
            if plan["state"] not in ("r1_blind", "r2_cross"):
                raise PlanCrossReviewEngineError("r1_not_sealed" if plan["state"] == "frozen" else "invalid_state_transition")
            if not plan.get("r1_bundle_sha256"):
                raise PlanCrossReviewEngineError("r1_not_sealed")
            if plan["state"] == "r2_cross":
                submitted_r2 = {item["seat"] for item in plan["r2_submissions"]}
                missing_r2 = [seat for seat in plan["required_seats"] if seat not in submitted_r2]
                if missing_r2:
                    raise PlanCrossReviewEngineError("r2_seats_incomplete", f"missing R2 seats: {', '.join(missing_r2)}")
            _validate_formal_submission_tiers(plan)
            _validate_r2_roster_tiers(plan)
            if plan.get("review_scope") is not None and (plan["state"] == "r2_cross" or bool(plan.get("r2_submissions"))):
                roster = plan.get("r2_seat_roster")
                if not isinstance(roster, dict) or set(roster) != set(plan["required_seats"]):
                    raise PlanCrossReviewEngineError("r2_seat_roster_missing")
                for sub in plan.get("r2_submissions") or ():
                    _validate_r2_roster_claim(roster, sub, scoped=True)
            if owner_resolutions is not None:
                base = list(plan["owner_resolutions"]) if isinstance(plan.get("owner_resolutions"), list) else []
                plan["owner_resolutions"] = base + copy.deepcopy(owner_resolutions)
            conv = evaluate_plan_convergence(plan)
            target_state = conv["converged_status"]
            validate_state_transition(plan["state"], target_state)
            plan["state"], plan["finalized_at"], plan["convergence"] = target_state, ts, conv
            bound = _valid_stall_rounds(plan.get("effective_max_review_stall_rounds"))
            eff_rounds = bound if bound is not None else resolve_plan_stall_rounds(
                plan, config_rounds=read_live_rounds(), explicit_rounds=max_review_stall_rounds,
            )
            stall_eval = evaluate_plan_review_stall(ledger["plans"], key, max_review_stall_rounds=eff_rounds)
            plan["stall_evaluation"] = stall_eval
            receipt = None
            if target_state == "approved":
                receipt = _build_approval_receipt(key, plan, conv, ts)
                ledger["receipts"][key] = receipt
                plan["approval_receipt_digest"] = receipt["receipt_digest"]
            return {
                "plan_id": key, "state": plan["state"], "convergence": copy.deepcopy(conv),
                "stall_evaluation": copy.deepcopy(stall_eval),
                "receipt": copy.deepcopy(receipt) if receipt is not None else None,
            }

        _, res = mutate_plan_review_ledger(ledger_path, _mutate)
        return res

    result = _run_with_stall_config_context(
        ledger_path, _run_locked, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path, lazy=True,
    )
    if result["receipt"] is not None and receipt_path is not None:
        write_plan_approval_receipt(receipt_path, result["receipt"])
    if project_root is not None:
        publish_project_cursor_event(project_root, "plan_review_finalized", {"plan_id": result["plan_id"], "state": result["state"]})
    return result


def supersede_plan_review(
    ledger_path: str | Path, *, plan_id: str, superseded_by: str,
    now_ts: int | None = None, max_review_stall_rounds: int | None = None,
    project_root: Path | None = None, project_config_path: Path | None = None,
    global_config_path: Path | None = None,
) -> dict:
    """Transition a plan into superseded state and record its successor link."""
    next_plan_id = _require_text(superseded_by, "invalid_superseded_by")
    ts = _now_ts(now_ts)

    def _run_locked(live_cfg_rounds: int | None) -> dict:
        def _mutate(ledger: dict) -> dict:
            key, plan = _require_plan(ledger, plan_id)
            if next_plan_id == key:
                raise PlanCrossReviewEngineError("invalid_superseded_by")
            validate_state_transition(plan["state"], "superseded")
            gate = evaluate_plan_stall_blocked(
                ledger["plans"], key,
                bound_rounds=plan.get("effective_max_review_stall_rounds"), live_rounds=live_cfg_rounds,
            )
            if gate["blocked"]:
                raise PlanCrossReviewEngineError(
                    "plan_review_stall_escalation_required",
                    format_stall_escalation_message(key, gate),
                )
            plan["state"], plan["superseded_by"], plan["superseded_at"] = "superseded", next_plan_id, ts
            return copy.deepcopy(plan)

        _, res = mutate_plan_review_ledger(ledger_path, _mutate)
        return res

    res = _run_with_stall_config_context(
        ledger_path, _run_locked, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    if project_root is not None:
        publish_project_cursor_event(project_root, "plan_review_superseded", {"plan_id": str(plan_id), "superseded_by": next_plan_id})
    return res


def resume_stalled_plan_review(
    ledger_path: str | Path, *, plan_id: str, actor_id: str, reason: str,
    added_rounds: int | None = None, added_cost_usd: float | None = None,
    now_ts: int | None = None, max_review_stall_rounds: int | None = None,
    project_root: Path | None = None, project_config_path: Path | None = None,
    global_config_path: Path | None = None,
) -> dict:
    """Append an owner-authenticated, version-bound stall-breaker resume record."""
    import math
    clean_actor = _require_text(actor_id, "invalid_actor_id")
    clean_reason = _require_text(reason, "invalid_resume_reason")
    if added_rounds is not None and (type(added_rounds) is not int or not 1 <= added_rounds <= 10):
        raise PlanCrossReviewEngineError("invalid_added_rounds")
    if added_cost_usd is not None and (
        isinstance(added_cost_usd, bool) or not isinstance(added_cost_usd, (int, float))
        or not math.isfinite(float(added_cost_usd)) or float(added_cost_usd) < 0.0
    ):
        raise PlanCrossReviewEngineError("invalid_added_cost_usd")
    ts = _now_ts(now_ts)

    def _run_locked(live_cfg_rounds: int | None) -> dict:
        def _mutate(ledger: dict) -> dict:
            key, plan = _require_plan(ledger, plan_id)
            if plan.get("state") != "changes_requested":
                raise PlanCrossReviewEngineError("plan_not_resumable")
            if _has_owner_stall_resume(plan, key):
                raise PlanCrossReviewEngineError("plan_stall_already_resumed")
            gate = evaluate_plan_stall_blocked(
                ledger["plans"], key,
                bound_rounds=plan.get("effective_max_review_stall_rounds"), live_rounds=live_cfg_rounds,
            )
            if not gate["blocked"]:
                raise PlanCrossReviewEngineError("plan_not_stalled")
            plan_sha = (plan.get("anchor") or {}).get("plan_sha256")
            entry: dict = {
                "actor_id": clean_actor,
                "reason": clean_reason,
                "resumed_at": ts,
                "target_plan_id": key,
            }
            if isinstance(plan_sha, str) and plan_sha.strip():
                entry["target_plan_sha256"] = plan_sha.strip()
            if added_rounds is not None:
                entry["added_rounds"] = added_rounds
            if added_cost_usd is not None:
                entry["added_cost_usd"] = round(float(added_cost_usd), 6)
            resumes = plan.setdefault("owner_stall_resumes", [])
            resumes.append(entry)
            eff_rounds = gate.get("effective_threshold") or resolve_plan_stall_rounds(
                plan, config_rounds=live_cfg_rounds, explicit_rounds=max_review_stall_rounds,
            )
            fresh_eval = evaluate_plan_review_stall(ledger["plans"], key, max_review_stall_rounds=eff_rounds)
            plan["stall_evaluation"] = {**fresh_eval, "resumed_by": clean_actor}
            return {
                "plan_id": key, "owner_stall_resumes": copy.deepcopy(resumes),
                "stall_evaluation": copy.deepcopy(plan["stall_evaluation"]),
            }

        _, res = mutate_plan_review_ledger(ledger_path, _mutate)
        return res

    res = _run_with_stall_config_context(
        ledger_path, _run_locked, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    if project_root is not None:
        publish_project_cursor_event(project_root, "plan_review_stall_resumed", {"plan_id": str(plan_id), "actor_id": clean_actor})
    return res


def preflight_plan_review_supersedes_stall(
    ledger_path: str | Path, *, supersedes: str, project_root: Path | None = None,
    project_config_path: Path | None = None, global_config_path: Path | None = None,
) -> int | None:
    """Fail-closed preflight stall check before allocating any quorum probes/auditors."""
    sup_id = _require_text(supersedes, "invalid_supersedes")
    target = Path(ledger_path)

    def _check(live_rounds: int | None) -> int | None:
        if not target.is_file():
            raise PlanCrossReviewEngineError("supersedes_plan_not_found")
        ledger = load_plan_review_ledger(target)
        prior = ledger["plans"].get(sup_id)
        if not isinstance(prior, dict):
            raise PlanCrossReviewEngineError("supersedes_plan_not_found")
        gate = evaluate_plan_stall_blocked(
            ledger["plans"], sup_id,
            bound_rounds=prior.get("effective_max_review_stall_rounds"), live_rounds=live_rounds,
        )
        if gate["blocked"]:
            raise PlanCrossReviewEngineError(
                "plan_review_stall_escalation_required",
                format_stall_escalation_message(sup_id, gate),
            )
        return live_rounds if live_rounds is not None else 3

    return _run_with_stall_config_context(
        target, _check, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )


def get_visible_plan_review(
    ledger_path: str | Path, *, plan_id: str, actor_role: str,
    actor_family: str | None = None, actor_seat: str | None = None,
) -> dict:
    """Return the fail-closed visibility projection for one plan review."""
    ledger = load_plan_review_ledger(ledger_path)
    _, plan = _require_plan(ledger, plan_id)
    return round_visibility(plan, actor_role=actor_role, actor_family=actor_family, actor_seat=actor_seat)


install_facade_bridge(__name__, (_plan_cross_review_engine_helpers,))

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_PLAN_MARKDOWN_BYTES = 262_144


def _resolve_base_commit(root: Path, explicit_base: str | None) -> str:
    if isinstance(explicit_base, str) and explicit_base.strip():
        cand = explicit_base.strip().lower()
        if not _HEX40_RE.fullmatch(cand) or cand == "0" * 40:
            raise PlanCrossReviewEngineError("invalid_base_commit")
        return cand
    head = _git_text(root, ["rev-parse", "HEAD"]).strip().lower()
    if _HEX40_RE.fullmatch(head) and head != "0" * 40:
        return head
    raise PlanCrossReviewEngineError("invalid_base_commit", "unable to resolve valid 40-hex git HEAD")


def _load_plan_text(root: Path, plan_markdown: str | None, plan_file: str | Path | None) -> tuple[str, str | None]:
    if isinstance(plan_file, (str, Path)) and str(plan_file).strip():
        target = _confine_project_output_path(root, Path(str(plan_file).strip()), "invalid_plan_file")
        if not target.is_file():
            raise PlanCrossReviewEngineError("invalid_plan_file")
        text = target.read_text(encoding="utf-8-sig")
        rel = target.resolve().relative_to(root).as_posix()
        return validate_no_raw_cot_text(text, "plan_file", max_bytes=MAX_PLAN_MARKDOWN_BYTES), rel
    if isinstance(plan_markdown, str) and plan_markdown.strip():
        return validate_no_raw_cot_text(plan_markdown, "plan_markdown", max_bytes=MAX_PLAN_MARKDOWN_BYTES), None
    raise PlanCrossReviewEngineError("plan_markdown_or_plan_file_required")
