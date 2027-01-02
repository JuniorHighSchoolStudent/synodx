"""Blind seat isolation, frozen plan recovery and single-writer coordination."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from concurrent.futures import as_completed
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from functools import wraps
from pathlib import Path

from synodx.orchestration.plan_review.automated_plan_review_seats import (
    execute_readonly_plan_seat, select_r2_replacement_candidate,
)
from synodx.orchestration.plan_review.plan_binding_verifier import emit_plan_review_progress, run_seat_with_progress
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    register_r2_replacement_seat, submit_advisory_review, submit_r1_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import _derive_plan_id
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _confine_project_output_path,
)
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    build_plan_r1_blind_prompt, parse_plan_r1_reply,
)
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.io_primitives import atomic_write_bytes
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger


def _review_lock(root, pid):
    path = resolve_project_runtime_dir(root) / "plan-reviews" / pid / "run"
    _confine_project_output_path(root, path.with_suffix(".lock"), "invalid_plan_artifact_dir")
    return locked_file(path, timeout_sec=0, lock_error_factory=lambda: PlanCrossReviewEngineError("plan_review_busy"))


def review_is_running(root, pid):
    """Pending ledger entries remain in-flight while the plan worker owns the run lock."""
    try:
        with _review_lock(Path(root).resolve(), _derive_plan_id(pid, "", 0)):
            return False
    except PlanCrossReviewEngineError as exc:
        if exc.code != "plan_review_busy":
            raise
        return True


def serialized_review(fn):
    @wraps(fn)
    def run(project_root, **kwargs):
        if (metadata := kwargs.get("review_metadata")) is not None:
            from synodx.orchestration.plan_review.review_trigger import route_plan_request
            if kwargs.get("resume"):
                raise PlanCrossReviewEngineError("resume_uses_frozen_metadata")
            decision = route_plan_request(
                project_root, metadata, kwargs.get("write_set"), core_gate_files=kwargs.get("core_gate_files"),
                global_config_path=kwargs.get("global_config_path"), project_config_path=kwargs.get("project_config_path"))
            if decision is not None:
                return decision
            kwargs.update(review_scope="major", cross_review_mode="always")
        pid = kwargs.get("plan_id")
        if not isinstance(pid, str) or not pid.strip():
            if kwargs.get("resume"):
                raise PlanCrossReviewEngineError("resume_plan_id_required")
            if pid is not None:
                raise PlanCrossReviewEngineError("invalid_plan_id")
            return fn(project_root, **kwargs)
        root = Path(project_root).resolve()
        pid = _derive_plan_id(pid, "", 0)
        with _review_lock(root, pid):
            if metadata is not None:
                from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
                ledger = Path(kwargs.get("ledger_path") or default_plan_review_ledger_path(root))
                if ledger.is_file() and pid in load_plan_review_ledger(ledger)["plans"]:
                    raise PlanCrossReviewEngineError("plan_already_exists")
            return fn(project_root, **kwargs)
    return run


def blocked_review(pid, ledger_path, code):
    plan = load_plan_review_ledger(ledger_path)["plans"][pid]
    field = "r1_submissions" if plan["state"] == "r1_blind" else "r2_submissions"
    submitted = {s["seat"] for s in plan[field]}
    return {
        "ok": False, "approved": False, "plan_id": pid, "state": "blocked", "code": code,
        "recoverable": True, "phase": plan["state"], "submitted_count": len(submitted),
        "missing_seats": [s for s in plan["required_seats"] if s not in submitted],
    }


def resume_plan(root, ledger, pid, quorum, plan_sha, base, authors, goal, criteria,
                non_goals, write_set, scope, supersedes):
    plan = load_plan_review_ledger(ledger)["plans"].get(pid)
    if not plan or plan["state"] not in ("r1_blind", "r2_cross"):
        raise PlanCrossReviewEngineError("resume_plan_not_pending")
    anchor = plan["anchor"]
    frozen = _confine_project_output_path(
        root, resolve_project_runtime_dir(root) / "plan-reviews" / pid / "frozen-plan.md",
        "invalid_plan_artifact_dir",
    )
    sr = quorum.get("scope_resolution") or {}
    if (anchor["plan_sha256"] != plan_sha or hashlib.sha256(frozen.read_bytes()).hexdigest() != plan_sha
            or anchor["base_commit"] != base or set(authors) != set(plan["tainted_families"])
            or anchor["goal_digest"] != goal or criteria != anchor["acceptance_criteria"]
            or list(non_goals or ()) != anchor["non_goals"] or write_set != anchor.get("write_set", [])
            or plan.get("requested_review_scope") != scope or plan.get("supersedes") != supersedes
            or plan["cross_review_mode"] != quorum.get("effective_cross_review_mode", "always")
            or plan["review_scope"] != sr.get("effective_scope", "major")
            or (sr and plan["effective_audit_role_min_tiers"] != sr["effective_audit_role_min_tiers"])
            or set(plan["required_seats"]) != {s["seat"] for s in quorum["formal_seats"]}):
        raise PlanCrossReviewEngineError("resume_binding_mismatch")
    _align_roster(quorum, plan)
    if plan.get("s1_review_decision") and plan["state"] == "r2_cross":
        _register_missing_cross_seats(ledger, plan, quorum)
    return plan, frozen


def refresh_cross_roster(allocate, ledger, previous, sealed, blind_votes, quorum):
    """Recheck every R2 actor after recovering R1, without charging a second probe budget."""
    cross = dict(previous, **sealed, r1_submissions=blind_votes)
    fresh = allocate(resume_record=cross, probe_budget=0, refresh_stale=False)
    if fresh["policy_digest"] != quorum["policy_digest"]:
        raise PlanCrossReviewEngineError("plan_policy_digest_drift")
    _align_roster(fresh, cross)
    _register_missing_cross_seats(ledger, cross, fresh)
    quorum.update(fresh)
    return cross


def _register_missing_cross_seats(ledger, plan, quorum):
    """Only a new scheduler selection on explicit resume may supersede an unfilled R2 slot."""
    submitted = {s["seat"] for s in plan["r2_submissions"]}
    for seat in quorum["formal_seats"]:
        name = seat["seat"]
        old = plan["r2_seat_roster"][name]
        if name in submitted or old["actor_id"] == f"{seat['pool']}:{seat['model']}":
            continue
        plan["r2_seat_roster"] = register_r2_replacement_seat(
            ledger, plan["plan_id"], failed_seat=name,
            candidates=[dict(seat, tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)],
            expected_actor_id=old["actor_id"], expected_origin_family=old["origin_family"],
            resume_missing=True,
        )


def _align_roster(quorum, plan):
    # Keep every previously submitted actor in its original slot, even if ranking changed.
    roster = plan.get("r2_seat_roster") or {s["seat"]: s for s in plan["r1_submissions"]}
    done = {s["seat"] for s in plan["r2_submissions"]}
    available = list(quorum["formal_seats"])
    pinned = {}
    for name, row in roster.items():
        match = next((s for s in available if f"{s['pool']}:{s['model']}" == row["actor_id"]
                      and s["origin_family"] == row["origin_family"]
                      and s["capability_tier"] == row["capability_tier"]
                      and s["seat"].split("-")[0] == name.split("-")[0]), None)
        if not match:
            if plan.get("s1_review_decision") and plan["state"] == "r2_cross" and name not in done:
                continue
            raise PlanCrossReviewEngineError("resume_roster_unavailable")
        available.remove(match)
        pinned[name] = dict(match, seat=name, replacement=row.get("replacement", False))
    for name in plan["required_seats"]:
        if name not in pinned:
            if plan.get("s1_review_decision"):
                from synodx.policy.plan_review.plan_shortage import expected_tier
                tier = expected_tier(name, plan["s1_review_decision"]["mixed"])
                peers = {s["origin_family"] for s in plan["r1_submissions"] if s["seat"] != name}
                match = next((s for s in available if s["capability_tier"] == tier
                              and s["origin_family"] not in peers), None)
            else:
                match = next((s for s in available if s["seat"].split("-")[0] == name.split("-")[0]), None)
            if not match:
                raise PlanCrossReviewEngineError("resume_roster_unavailable")
            available.remove(match)
            pinned[name] = dict(match, seat=name, replacement=True)
    quorum["formal_seats"] = list(pinned.values())
    quorum["advisory_seats"] = [
        dict(row, pool=row["actor_id"].split(":", 1)[0], model=row["actor_id"].split(":", 1)[1],
             is_advisory=True) for row in plan.get("advisory_submissions", ())
    ]


def _replacement(quorum, failed, tainted, *, reserved=()):
    occupied = {s["origin_family"] for s in quorum["formal_seats"] if s["seat"] != failed["seat"]}
    occupied.update(set(reserved) - {failed["origin_family"]})
    # The failed family can still supply another qualified model. Never repeat the failed actor.
    remaining = [r for r in quorum.get("scanned_models", ())
                 if (r.get("pool") or r.get("backend_pool_id"), r.get("model_id") or r.get("model"))
                 != (failed["pool"], failed["model"])]
    if not remaining and quorum.get("project_root"):
        return None
    cand = select_r2_replacement_candidate(
        {**quorum, "scanned_models": remaining}, failed_seat=failed["seat"],
        occupied_families=occupied, tainted_families=tainted,
    )
    if cand and (cand["pool"], cand["model"]) != (failed["pool"], failed["model"]):
        return cand
    return None


def _collect_blind(seats, execute, quorum, tainted, unavailable, *, allow_replacement=True):
    """Yield completed receipts to the single ledger writer immediately."""
    failed = []
    with ContextPropagatingPool(max_workers=max(1, len(seats))) as pool:
        futures = {pool.submit(execute, s): s for s in seats}
        for future in as_completed(futures):
            seat = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                if seat["is_advisory"]:
                    unavailable.append(dict(seat, verdict="UNAVAILABLE", voting_weight=0,
                                            advisory_only=True, error=getattr(exc, "code", type(exc).__name__)))
                else:
                    failed.append(seat)
                continue
            yield result
    if not allow_replacement:
        return
    for seat in failed:
        try:
            cand = _replacement(quorum, seat, tainted)
            if cand is None:
                continue
            result = execute(cand)
        except Exception as exc:
            emit_plan_review_progress(f"[R1] replacement failed {seat['seat']} error={type(exc).__name__}")
            continue
        quorum["formal_seats"][quorum["formal_seats"].index(seat)] = cand
        yield result


def _publish_blind_replies(folder, submissions):
    """Only release committed raw replies after the blind barrier, including on resume."""
    for row in submissions:
        digest = row.get("raw_receipt_sha256")
        if not digest:
            continue
        name = f"R1-{row['seat']}-raw.md"
        pending = folder / f".{name}.pending"
        target = folder / name
        source = pending if pending.exists() else target
        if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise PlanCrossReviewEngineError("plan_review_r1_reply_mismatch")
        if source == pending:
            pending.replace(target)


def run_blind_wave(
    root: Path, *, quorum: Mapping, shared_prefix: str, ledger_path: Path, plan_id: str,
    plan_sha256: str, artifact_dir: Path, project_id: str, ts: int, executor_runner,
    execute_seat=execute_readonly_plan_seat, tainted=(), previous=None,
    prefix_cache_sha256: str | None = None, seat_run_metadata: dict | None = None,
    task_id: str | None = None,
) -> tuple[list[dict], list[dict]]:
    all_seats = [*quorum["formal_seats"], *quorum["advisory_seats"]]
    sr = quorum.get("scope_resolution") if isinstance(quorum.get("scope_resolution"), Mapping) else {}
    review_depth, single_reviewer = str(sr.get("review_depth") or "deep"), len(quorum["formal_seats"]) == 1
    eff_scope = str(sr.get("effective_scope") or "major")
    audit_policy = (quorum.get("effective") or {}).get("audit_capability_policy")

    def _one_r1(seat: Mapping) -> tuple[Mapping, str, str, dict, dict]:
        def _exec():
            prompt = build_plan_r1_blind_prompt(
                shared_prefix, seat=seat["seat"], is_advisory=seat["is_advisory"],
                review_depth=review_depth, single_reviewer=single_reviewer,
            )
            out = execute_seat(
                root, seat=seat, executors=quorum["executors"], prompt=prompt,
                evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
                project_id=project_id, plan_id=plan_id, round_label="R1", now_ts=ts,
                executor_runner=executor_runner, audit_policy=audit_policy,
                review_scope=eff_scope, prefix_cache_sha256=prefix_cache_sha256,
                **({"task_id": task_id} if task_id else {}),
            )
            meta = {k: out.get(k) for k in ("reasoning_effort", "effort_resolution_reason", "quota_origin")}
            try:
                parsed = parse_plan_r1_reply(out["reply_text"], seat=seat["seat"], is_advisory=seat["is_advisory"])
            except PlanCrossReviewPolicyError as parse_err:
                if not seat["is_advisory"]:
                    raise
                return seat, prompt, out["reply_text"], {
                    "advisory_parse_error": getattr(parse_err, "code", str(parse_err)),
                }, meta
            return seat, prompt, out["reply_text"], parsed, meta
        return run_seat_with_progress("R1", seat, _exec)

    formal_subs = list((previous or {}).get("r1_submissions", ()))
    advisory_subs = list((previous or {}).get("advisory_submissions", ()))
    done = {s["seat"] for s in formal_subs + advisory_subs}
    pending = [s for s in all_seats if s["seat"] not in done]
    results = _collect_blind(pending, _one_r1, quorum, tainted, advisory_subs, allow_replacement=previous is None)
    for seat, prompt_text, raw_reply, parsed, meta in results:
        if isinstance(seat_run_metadata, dict):
            seat_run_metadata[seat["seat"]] = meta
        atomic_write_bytes(artifact_dir / f"R1-{seat['seat']}-prompt.md", prompt_text.encode("utf-8"))
        atomic_write_bytes(artifact_dir / f".R1-{seat['seat']}-raw.md.pending", raw_reply.encode("utf-8"))
        base_sub = {
            "seat": seat["seat"], "origin_family": seat["origin_family"],
            "actor_id": f"{seat['pool']}:{seat['model']}", "capability_tier": seat["capability_tier"],
        }
        if seat["is_advisory"] and "advisory_parse_error" in parsed:
            advisory_subs.append({
                **base_sub, "voting_weight": 0, "advisory_only": True,
                "verdict": "UNAVAILABLE", "error": parsed["advisory_parse_error"],
            })
            continue
        sub_body = {
            **base_sub, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "plan_sha256": plan_sha256, "verdict": parsed["verdict"],
            "summary": parsed["summary"], "findings": parsed["findings"],
            "raw_receipt_sha256": hashlib.sha256(raw_reply.encode("utf-8")).hexdigest(),
        }
        if seat["is_advisory"]:
            advisory_subs.append(submit_advisory_review(
                ledger_path, plan_id=plan_id, now_ts=ts,
                submission={**sub_body, "voting_weight": 0, "advisory_only": True},
            ))
        else:
            formal_subs.append(submit_r1_review(
                ledger_path, plan_id=plan_id, now_ts=ts, submission=sub_body,
                scheduler_replacement=seat.get("replacement") is True,
            ))
        emit_plan_review_progress(f"[R1] done {seat['seat']} committed verdict={parsed['verdict']}")
    if len(formal_subs) == len(quorum["formal_seats"]):
        _publish_blind_replies(artifact_dir, formal_subs + advisory_subs)
    return formal_subs, advisory_subs
