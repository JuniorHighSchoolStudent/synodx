"""Layer 4: automated 2-round (Blind R1 + Cross-Review R2) cross-family plan review runner."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from concurrent.futures import as_completed
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from functools import partial
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_bytes
from synodx.orchestration.plan_review.plan_review_recovery import (
    run_blind_wave as _run_r1_wave, resume_plan, blocked_review, serialized_review, _replacement,
    refresh_cross_roster,
)
from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import maybe_run_routine_advisory_only_plan_review
from synodx.orchestration.plan_review.plan_binding_verifier import (
    emit_plan_review_progress, format_quorum_progress, load_supersedes_convergence_context, run_seat_with_progress,
)
from synodx.orchestration.plan_review.automated_plan_review_seats import (
    _prepare_frozen_plan_run, allocate_plan_review_quorum, build_automated_review_summary,
    execute_readonly_plan_seat, select_r2_replacement_candidate,
)
from synodx.orchestration.plan_review.plan_review_seat_metadata import (
    build_r2_sub_payload as _build_r2_sub_payload, finalize_and_emit_plan_summary,
    mark_advisory_plan_superseded, resolve_advisory_supersedes_bridge,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    MAX_PLAN_MARKDOWN_BYTES, PlanCrossReviewEngineError, _load_plan_text,
    _resolve_base_commit, finalize_plan_review, freeze_plan_candidate,
    preflight_plan_review_supersedes_stall, register_r2_replacement_seat,
    seal_r1_and_start_r2, start_blind_round1, submit_r2_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import (
    _derive_goal_and_criteria, _derive_plan_id, _normalize_authors, _stamp_frozen_plan,
)
from synodx.orchestration.plan_review.plan_review_primitives import _confine_project_output_path, _publish_exclusive_frozen_plan
from synodx.orchestration.scheduler.stage_budget_runtime_hook import begin_runtime_stage_budget, finish_runtime_stage_budget
from synodx.policy.config.layered_config_manager import default_project_config_path, load_effective_config, read_project_layer_config
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    build_plan_r2_cross_prompt, build_plan_review_shared_prefix, compute_shared_prefix_sha256,
    parse_plan_r2_reply, validate_architecture_external_priors, verify_r1_r2_prefix_byte_identity,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event


def default_plan_review_ledger_path(project_root: Path | str) -> Path:
    base = Path(project_root)
    primary = resolve_project_runtime_dir(base) / "plan-cross-review-ledger.json"
    fallback = base / ".synodx" / "plan-cross-review-ledger.json"
    return primary if primary.is_file() else (fallback if fallback.is_file() else primary)


def _pending_plan(root, path, pid, authors):
    from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
    ledger = _confine_project_output_path(
        root, Path(path) if path else default_plan_review_ledger_path(root), "invalid_ledger_path")
    record = load_plan_review_ledger(ledger)["plans"].get(pid)
    if not record or record["state"] not in ("r1_blind", "r2_cross"):
        raise PlanCrossReviewEngineError("resume_plan_not_pending")
    if set(authors) != set(record["tainted_families"]):
        raise PlanCrossReviewEngineError("resume_binding_mismatch")
    return record


def _enforce_prior_anti_downgrade(
    root: Path, require_external_priors: bool,
    global_config_path: Path | None, project_config_path: Path | None,
) -> bool:
    if require_external_priors:
        return True
    cfg_file = Path(project_config_path) if project_config_path is not None else default_project_config_path(root)
    if not cfg_file.is_file():
        return False
    eff = load_effective_config(root, global_config_path=global_config_path, project_config_path=cfg_file)["effective"]
    proj_layer, _ = read_project_layer_config(root, project_config_path=cfg_file)
    if bool(eff.get("require_plan_review")) or proj_layer.get("require_plan_review") is not False:
        raise PlanCrossReviewPolicyError("external_priors_downgrade_forbidden")
    return False


def _exec_one_r2_seat(
    root: Path, *, seat: Mapping, quorum: Mapping, shared_prefix: str, plan_id: str,
    r1_bundle_sha256: str, own_r1: Mapping, peers: list[Mapping], artifact_dir: Path,
    project_id: str, ts: int, executor_runner, suffix: str = "",
    prefix_cache_sha256: str | None = None, task_id: str | None = None,
) -> dict:
    sname = seat["seat"]
    peer_fids = [f["finding_id"] for p in peers for f in (p.get("findings") or ())]
    own_fids = [f["finding_id"] for f in (own_r1.get("findings") or ())]
    prompt = build_plan_r2_cross_prompt(
        shared_prefix, seat=sname, r1_bundle_sha256=r1_bundle_sha256, own_r1=own_r1, peer_r1_submissions=peers,
    )
    r1_file = artifact_dir / f"R1-{sname}-prompt.md"
    if not r1_file.is_file():
        raise PlanCrossReviewPolicyError("plan_review_r1_prompt_missing", f"missing R1 prompt artifact: {r1_file.name}")
    r1_prompt = r1_file.read_bytes().decode("utf-8")
    verified_sha = verify_r1_r2_prefix_byte_identity(r1_prompt, prompt, shared_prefix)
    sr = quorum.get("scope_resolution") if isinstance(quorum.get("scope_resolution"), Mapping) else {}
    atomic_write_bytes(artifact_dir / f"R2-{sname}{suffix}-prompt.md", prompt.encode("utf-8"))
    out = execute_readonly_plan_seat(
        root, seat=seat, executors=quorum["executors"], prompt=prompt,
        evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
        project_id=project_id, plan_id=plan_id, round_label="R2", now_ts=ts, executor_runner=executor_runner,
        audit_policy=(quorum.get("effective") or {}).get("audit_capability_policy"),
        review_scope=str(sr.get("effective_scope") or "major"),
        prefix_cache_sha256=prefix_cache_sha256 or verified_sha, **({"task_id": task_id} if task_id else {}),
    )
    atomic_write_bytes(artifact_dir / f"R2-{sname}{suffix}-raw.md", out["reply_text"].encode("utf-8"))
    return parse_plan_r2_reply(out["reply_text"], seat=sname, peer_finding_ids=peer_fids, own_finding_ids=own_fids)


def _run_r2_replacements(
    root: Path, failed: list[tuple[Mapping, Exception]], *, quorum: Mapping,
    shared_prefix: str, ledger_path: Path, plan_id: str, plan_sha256: str,
    r1_bundle_sha256: str, r1_subs: Sequence[Mapping], r1_by_seat: Mapping[str, Mapping],
    artifact_dir: Path, project_id: str, ts: int, executor_runner,
    occupied: set[str], tainted: Sequence[str], scoped: bool,
    prefix_cache_sha256: str | None = None, task_id: str | None = None,
) -> list[dict]:
    added: list[dict] = []
    for seat, orig_err in failed:
        sname = seat["seat"]
        if quorum.get("shortage_decision") is not None:
            cand = _replacement(quorum, seat, tainted, reserved=occupied)
        else:
            cand = select_r2_replacement_candidate(
                quorum, failed_seat=sname, occupied_families=occupied, tainted_families=tainted,
            )
        if cand is None:
            if quorum.get("shortage_decision") is not None:
                continue
            raise PlanCrossReviewEngineError("cross_review_seat_replacement_unavailable", str(orig_err)) from orig_err
        reg_kwargs: dict = {"failed_seat": sname, "candidates": [cand], "now_ts": ts}
        if scoped:
            reg_kwargs["expected_actor_id"] = f"{seat['pool']}:{seat['model']}"
            reg_kwargs["expected_origin_family"] = seat["origin_family"]
        try:
            register_r2_replacement_seat(ledger_path, plan_id, **reg_kwargs)
        except PlanCrossReviewEngineError as reg_err:
            if reg_err.code == "r2_seat_already_submitted":
                continue
            raise
        occupied.add(cand["origin_family"])
        peers = [item for item in r1_subs if item.get("seat") != sname]
        try:
            parsed = run_seat_with_progress("R2-REPLACE", cand, lambda: _exec_one_r2_seat(
                root, seat=cand, quorum=quorum, shared_prefix=shared_prefix,
                plan_id=plan_id, r1_bundle_sha256=r1_bundle_sha256,
                own_r1=r1_by_seat[sname], peers=peers, artifact_dir=artifact_dir,
                project_id=project_id, ts=ts, executor_runner=executor_runner, suffix="-replace",
                prefix_cache_sha256=prefix_cache_sha256, task_id=task_id,
            ))
        except Exception as rep_err:
            if quorum.get("shortage_decision") is not None:
                emit_plan_review_progress(f"[R2] replacement failed {sname} error={type(rep_err).__name__}")
                continue
            raise PlanCrossReviewEngineError("cross_review_seat_replacement_unavailable", str(rep_err)) from rep_err
        sub = _build_r2_sub_payload(cand, parsed, plan_sha256, r1_bundle_sha256, replacement=True)
        added.append(submit_r2_cross_review(ledger_path, plan_id=plan_id, submission=sub, now_ts=ts))
        emit_plan_review_progress(f"[R2-REPLACE] done {sname} committed verdict={parsed['verdict']}")
    return added


def _run_r2_wave(
    root: Path, *, quorum: Mapping, shared_prefix: str, ledger_path: Path, plan_id: str,
    plan_sha256: str, r1_bundle_sha256: str, r1_subs: Sequence[Mapping], artifact_dir: Path,
    project_id: str, ts: int, executor_runner, tainted: Sequence[str] = (),
    scoped: bool = True, prefix_cache_sha256: str | None = None, previous=None, task_id: str | None = None,
) -> list[dict]:
    r1_by_seat = {str(item["seat"]): item for item in r1_subs}
    r2_subs = list((previous or {}).get("r2_submissions", ()))
    done = {s["seat"] for s in r2_subs}
    formal_seats = [s for s in quorum["formal_seats"] if s["seat"] not in done]

    def _one_r2(seat: Mapping) -> tuple[Mapping, dict | None, Exception | None]:
        sname = seat["seat"]
        peers = [item for item in r1_subs if item.get("seat") != sname]
        try:
            parsed = run_seat_with_progress("R2", seat, lambda: _exec_one_r2_seat(
                root, seat=seat, quorum=quorum, shared_prefix=shared_prefix, plan_id=plan_id,
                r1_bundle_sha256=r1_bundle_sha256, own_r1=r1_by_seat[sname], peers=peers,
                artifact_dir=artifact_dir, project_id=project_id, ts=ts, executor_runner=executor_runner,
                prefix_cache_sha256=prefix_cache_sha256, task_id=task_id))
            return seat, parsed, None
        except Exception as exc:
            return seat, None, exc

    failed: list[tuple[Mapping, Exception]] = []
    occupied = {str(s["origin_family"]).strip().lower() for s in quorum["formal_seats"] if s.get("origin_family")}
    with ContextPropagatingPool(max_workers=max(1, len(formal_seats))) as pool:
        for future in as_completed([pool.submit(_one_r2, s) for s in formal_seats]):
            seat, parsed, err = future.result()
            if err is not None or parsed is None:
                failed.append((seat, err or PlanCrossReviewEngineError("plan_review_seat_execution_failed")))
                continue
            replaced = bool(previous and previous.get("r2_seat_roster") and seat.get("replacement"))
            sub = _build_r2_sub_payload(seat, parsed, plan_sha256, r1_bundle_sha256, replacement=replaced)
            r2_subs.append(submit_r2_cross_review(ledger_path, plan_id=plan_id, submission=sub, now_ts=ts))
            emit_plan_review_progress(f"[R2] done {seat['seat']} committed verdict={parsed['verdict']}")
    # Resume is a single collection of the missing seats, never a new search.
    if failed and previous is None:
        r2_subs.extend(_run_r2_replacements(
            root, failed, quorum=quorum, shared_prefix=shared_prefix, ledger_path=ledger_path,
            plan_id=plan_id, plan_sha256=plan_sha256, r1_bundle_sha256=r1_bundle_sha256,
            r1_subs=r1_subs, r1_by_seat=r1_by_seat, artifact_dir=artifact_dir,
            project_id=project_id, ts=ts, executor_runner=executor_runner,
            occupied=occupied, tainted=tainted, scoped=scoped,
            prefix_cache_sha256=prefix_cache_sha256, task_id=task_id,
        ))
    return r2_subs


def _preflight_supersedes_stall_gate(
    root: Path, *, supersedes: str | None, ledger_path: Path | None,
    global_config_path: Path | None, project_config_path: Path | None,
) -> tuple[int | None, dict | None]:
    if supersedes is None:
        return None, None
    target_ledger = default_plan_review_ledger_path(root) if ledger_path is None else _confine_project_output_path(root, Path(ledger_path), "invalid_ledger_path")
    adv_bridge = resolve_advisory_supersedes_bridge(
        root, supersedes=supersedes, formal_ledger=target_ledger, ledger_path=ledger_path,
        global_config_path=global_config_path, project_config_path=project_config_path,
    )
    if adv_bridge is not None:
        return adv_bridge["live_rounds"], adv_bridge
    rounds = preflight_plan_review_supersedes_stall(
        target_ledger, supersedes=supersedes, project_root=root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    return rounds, None


def _finalize_and_emit_summary(artifact_dir: Path, **kwargs) -> dict:
    return finalize_and_emit_plan_summary(artifact_dir, emit_fn=emit_plan_review_progress, **kwargs)


def _run_rounds(root, quorum, shared_prefix, target_ledger, pid, plan_sha, artifact_dir,
                project_id, ts, executor_runner, prefix_sha, seat_run_meta, previous, tainted, review_scope, allocate,
                task_id: str | None = None):
    r1_subs, adv_subs = _run_r1_wave(
        root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger,
        plan_id=pid, plan_sha256=plan_sha, artifact_dir=artifact_dir, project_id=project_id,
        ts=ts, executor_runner=executor_runner, prefix_cache_sha256=prefix_sha, seat_run_metadata=seat_run_meta,
        previous=previous, tainted=tainted, execute_seat=execute_readonly_plan_seat, **({"task_id": task_id} if task_id else {}),
    )
    if len(r1_subs) != len(quorum["formal_seats"]):
        return blocked_review(pid, target_ledger, "r1_seat_replacement_unavailable")
    if previous and previous["state"] == "r2_cross":
        sealed = dict(previous, r2_triggered=True, trigger_reason="resume")
    else:
        sealed = seal_r1_and_start_r2(target_ledger, plan_id=pid, now_ts=ts)
        if previous and previous.get("s1_review_decision") and sealed.get("r2_triggered"):
            try:
                previous = refresh_cross_roster(allocate, target_ledger, previous, sealed, r1_subs, quorum)
            except PlanCrossReviewEngineError as exc:
                if exc.code not in ("insufficient_cross_family_plan_review_pool", "resume_roster_unavailable"):
                    raise
                return blocked_review(pid, target_ledger, exc.code)
    emit_plan_review_progress(
        f"[R1] sealed bundle={str(sealed['r1_bundle_sha256'])[:12]} r2_triggered={bool(sealed.get('r2_triggered'))} reason={sealed.get('trigger_reason')}"
    )
    r2_subs = _run_r2_wave(
        root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger, plan_id=pid,
        plan_sha256=plan_sha, r1_bundle_sha256=sealed["r1_bundle_sha256"], r1_subs=r1_subs,
        artifact_dir=artifact_dir, project_id=project_id, ts=ts, executor_runner=executor_runner,
        tainted=tainted, scoped=(review_scope is not None), prefix_cache_sha256=prefix_sha, previous=previous, task_id=task_id,
    ) if sealed.get("r2_triggered") else []
    if sealed.get("r2_triggered") and len(r2_subs) != len(quorum["formal_seats"]):
        return blocked_review(pid, target_ledger, "r2_missing_seats")
    return r1_subs, adv_subs, sealed, r2_subs


def _prepare_review_artifacts(root, pid, raw_plan, priors, quorum, ledger, receipt, supersedes, write_set):
    return _prepare_frozen_plan_run(
        root, pid, raw_plan, priors, quorum, ledger, receipt, supersedes, write_set,
        default_ledger_fn=default_plan_review_ledger_path, confine_fn=_confine_project_output_path,
        stamp_fn=_stamp_frozen_plan, load_prior_fn=load_supersedes_convergence_context,
        emit_fn=emit_plan_review_progress, format_fn=format_quorum_progress,
    )


def _candidate_content(root, require_external_priors, global_config_path, project_config_path,
                       plan_markdown, plan_file, external_priors, goal_digest, acceptance_criteria):
    eff_req_priors = _enforce_prior_anti_downgrade(root, require_external_priors, global_config_path, project_config_path)
    raw_plan, plan_rel = _load_plan_text(root, plan_markdown, plan_file)
    priors = validate_architecture_external_priors(raw_plan, external_priors, require_external_priors=eff_req_priors)
    goal, criteria = _derive_goal_and_criteria(raw_plan, goal_digest, acceptance_criteria)
    return raw_plan, plan_rel, priors, goal, criteria


def _resolve_request_task_id(review_metadata: Mapping | None, task_id: str | None) -> str | None:
    meta_tid = review_metadata.get("task_id") if isinstance(review_metadata, Mapping) else None
    clean_meta = meta_tid.strip() if isinstance(meta_tid, str) and meta_tid.strip() else None
    clean_arg = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    if clean_meta and clean_arg and clean_meta != clean_arg:
        raise PlanCrossReviewEngineError("plan_task_id_mismatch")
    return clean_meta or clean_arg


def _settle_plan_budget(root: Path, b_tok: dict | None, pid: str, clean_eff_tid: str | None, finalized: Mapping) -> None:
    st_eval = finalized.get("stall_evaluation") or {}
    b_out = "passed" if finalized["state"] == "approved" else ("stalled" if st_eval.get("stalled") else "changes_requested")
    finish_runtime_stage_budget(root, b_tok, outcome=b_out)
    publish_project_cursor_event(root, "plan_review_completed", {"plan_id": pid, "state": finalized["state"], "task_id": clean_eff_tid})


@serialized_review
def run_automated_plan_cross_review(
    project_root: Path | str, *, author_family: str | Sequence[str],
    review_metadata: Mapping | None = None, task_id: str | None = None,
    plan_markdown: str | None = None, plan_file: str | Path | None = None,
    plan_id: str | None = None, base_commit: str | None = None,
    goal_digest: str | None = None, acceptance_criteria: Sequence[str] | None = None,
    non_goals: Sequence[str] | None = None, write_set: Sequence[str] | None = None,
    external_priors: object = None, require_external_priors: bool = True,
    cross_review_mode: str | None = None, review_scope: str = "major",
    core_gate_files=None, supersedes: str | None = None,
    owner_resolutions: list[dict] | None = None, audit_roles: Sequence[str] | None = None,
    probe_budget: int | None = None, refresh_stale: bool = False,
    ledger_path: Path | None = None, receipt_output: Path | None = None,
    now_ts: int | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, executor_runner=None, resume: bool = False,
) -> dict:
    """Run end-to-end 2-round (R1 Blind + R2 Cross-Review) cross-family plan dual-review."""
    root, ts = Path(project_root).resolve(), (int(time.time()) if now_ts is None else int(now_ts))
    tainted, req_tid = _normalize_authors(author_family), _resolve_request_task_id(review_metadata, task_id)
    raw_plan, plan_rel, priors, goal, criteria = _candidate_content(
        root, require_external_priors, global_config_path, project_config_path,
        plan_markdown, plan_file, external_priors, goal_digest, acceptance_criteria)
    pid, resolved_base = _derive_plan_id(plan_id, goal, ts), _resolve_base_commit(root, base_commit)
    if not resume and (adv_fast := maybe_run_routine_advisory_only_plan_review(
        root, pid=pid, raw_plan=raw_plan, plan_rel=plan_rel, priors=priors, goal=goal, criteria=criteria,
        resolved_base=resolved_base, tainted=tainted, write_set=write_set, core_gate_files=core_gate_files,
        review_scope=review_scope, cross_review_mode=cross_review_mode, audit_roles=audit_roles,
        supersedes=supersedes, ts=ts, ledger_path=ledger_path, receipt_output=receipt_output,
        global_config_path=global_config_path, project_config_path=project_config_path,
        executor_runner=executor_runner, task_id=req_tid,
    )) is not None:
        return adv_fast
    preflight_rounds, adv_bridge = (None, None) if resume else _preflight_supersedes_stall_gate(
        root, supersedes=supersedes, ledger_path=ledger_path, global_config_path=global_config_path, project_config_path=project_config_path)
    allocate = partial(allocate_plan_review_quorum, root, tainted_families=tainted, audit_roles=audit_roles, probe_budget=probe_budget,
                       refresh_stale=refresh_stale, now_ts=ts, global_config_path=global_config_path, project_config_path=project_config_path,
                       review_scope=review_scope, raw_write_set=write_set, core_gate_files=core_gate_files, cross_review_mode=cross_review_mode)
    quorum = allocate(resume_record=_pending_plan(root, ledger_path, pid, tainted) if resume else None)
    artifacts = _prepare_review_artifacts(root, pid, raw_plan, priors, quorum, ledger_path, receipt_output,
                                          None if adv_bridge is not None else supersedes, write_set)
    project_id, stamped_plan, stamped_bytes, plan_sha, target_ledger, target_receipt, prior_ctx, ws_clean = artifacts
    prior_ctx = prior_ctx or (adv_bridge["prior_ctx"] if adv_bridge is not None else None)
    effective_mode, previous, frozen_rec = str(quorum.get("effective_cross_review_mode") or "always"), None, None
    if resume:
        previous, frozen_file = resume_plan(root, target_ledger, pid, quorum, plan_sha, resolved_base, tainted, goal, criteria, non_goals, ws_clean, review_scope, supersedes)
        artifact_dir = frozen_file.parent
    else:
        frozen_rec = freeze_plan_candidate(
            target_ledger, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base, goal_digest=goal, acceptance_criteria=criteria,
            required_seats=[s["seat"] for s in quorum["formal_seats"]], tainted_families=tainted, non_goals=list(non_goals or ()),
            write_set=ws_clean or None, cross_review_mode=cross_review_mode, review_scope=review_scope, core_gate_files=core_gate_files,
            shortage_decision=quorum.get("shortage_decision"), expected_policy_digest=quorum.get("policy_digest"),
            expected_scope_binding_digest=quorum.get("scope_binding_digest"), expected_max_review_stall_rounds=preflight_rounds,
            raw_write_set=write_set, supersedes=supersedes, cross_ledger_supersedes_ok=(adv_bridge is not None),
            task_id=req_tid, now_ts=ts, project_root=root, project_config_path=project_config_path, global_config_path=global_config_path)
        if adv_bridge is not None:
            mark_advisory_plan_superseded(adv_bridge["adv_ledger"], str(supersedes), new_pid=pid, ts=ts)
        artifact_dir, frozen_file, target_receipt = _publish_exclusive_frozen_plan(root, pid, stamped_bytes, plan_sha, target_receipt)
        start_blind_round1(target_ledger, plan_id=pid, now_ts=ts)
    shared_prefix = build_plan_review_shared_prefix(
        project_id=project_id, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base, goal_digest=goal,
        acceptance_criteria=criteria, write_set=ws_clean or None, external_priors=priors["entries"], plan_markdown=stamped_plan, prior_convergence_context=prior_ctx)
    prefix_sha, seat_run_meta = compute_shared_prefix_sha256(shared_prefix), {}
    eff_tid = req_tid or ((previous or frozen_rec or {}).get("task_id"))
    clean_eff_tid = eff_tid.strip() if isinstance(eff_tid, str) and eff_tid.strip() else None
    b_tok = begin_runtime_stage_budget(root, task_id=clean_eff_tid, stage_id="plan_review", reservation_key=f"plan-{pid}-{'resume' if resume else 'run'}", is_revision=bool(supersedes))
    rounds = _run_rounds(root, quorum, shared_prefix, target_ledger, pid, plan_sha, artifact_dir, project_id, ts, executor_runner, prefix_sha, seat_run_meta, previous, tainted, review_scope, allocate, task_id=clean_eff_tid)
    if isinstance(rounds, dict):
        finish_runtime_stage_budget(root, b_tok, outcome="not_started")
        return rounds
    r1_subs, adv_subs, sealed, r2_subs = rounds
    finalized = finalize_plan_review(target_ledger, plan_id=pid, receipt_path=target_receipt, owner_resolutions=owner_resolutions, now_ts=ts, max_review_stall_rounds=None, project_root=root, project_config_path=project_config_path, global_config_path=global_config_path)
    _settle_plan_budget(root, b_tok, pid, clean_eff_tid, finalized)
    return _finalize_and_emit_summary(
        artifact_dir, project_id=project_id, pid=pid, effective_mode=effective_mode, plan_sha=plan_sha,
        resolved_base=resolved_base, plan_rel=plan_rel, frozen_file=frozen_file, target_ledger=target_ledger,
        target_receipt=target_receipt, tainted=tainted, priors=priors, quorum=quorum, sealed=sealed,
        r1_subs=r1_subs, r2_subs=r2_subs, adv_subs=adv_subs, finalized=finalized,
        prefix_cache_sha256=prefix_sha, seat_run_metadata=seat_run_meta,
    )
