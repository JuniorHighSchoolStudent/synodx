"""Layer 4: automated 2-round (Blind R1 + Cross-Review R2) cross-family plan review runner."""

from __future__ import annotations

import hashlib, time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
    seal_r1_and_start_r2, start_blind_round1, submit_advisory_review,
    submit_r1_review, submit_r2_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import (
    _derive_goal_and_criteria, _derive_plan_id, _normalize_authors, _stamp_frozen_plan,
)
from synodx.orchestration.plan_review.plan_review_primitives import _confine_project_output_path, _publish_exclusive_frozen_plan
from synodx.policy.config.layered_config_manager import (
    default_project_config_path, load_effective_config, read_project_layer_config,
)
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    build_plan_r1_blind_prompt, build_plan_r2_cross_prompt, build_plan_review_shared_prefix,
    compute_shared_prefix_sha256, parse_plan_r1_reply, parse_plan_r2_reply,
    validate_architecture_external_priors, verify_r1_r2_prefix_byte_identity,
)
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.paths import resolve_project_runtime_dir


def default_plan_review_ledger_path(project_root: Path | str) -> Path:
    base = Path(project_root)
    primary = resolve_project_runtime_dir(base) / "plan-cross-review-ledger.json"
    fallback = base / ".synodx" / "plan-cross-review-ledger.json"
    return primary if primary.is_file() else (fallback if fallback.is_file() else primary)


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


def _run_r1_wave(
    root: Path, *, quorum: Mapping, shared_prefix: str, ledger_path: Path, plan_id: str,
    plan_sha256: str, artifact_dir: Path, project_id: str, ts: int, executor_runner,
    prefix_cache_sha256: str | None = None, seat_run_metadata: dict | None = None,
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
            out = execute_readonly_plan_seat(
                root, seat=seat, executors=quorum["executors"], prompt=prompt,
                evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
                project_id=project_id, plan_id=plan_id, round_label="R1", now_ts=ts,
                executor_runner=executor_runner, audit_policy=audit_policy,
                review_scope=eff_scope, prefix_cache_sha256=prefix_cache_sha256,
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

    with ThreadPoolExecutor(max_workers=max(1, len(all_seats))) as pool:
        results = list(pool.map(_one_r1, all_seats))

    # Blind barrier closed: persist R1 transcripts only after all seats have finished executing.
    formal_subs: list[dict] = []
    advisory_subs: list[dict] = []
    for seat, prompt_text, raw_reply, parsed, meta in results:
        if isinstance(seat_run_metadata, dict):
            seat_run_metadata[seat["seat"]] = meta
        (artifact_dir / f"R1-{seat['seat']}-prompt.md").write_bytes(prompt_text.encode("utf-8"))
        (artifact_dir / f"R1-{seat['seat']}-raw.md").write_bytes(raw_reply.encode("utf-8"))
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
            formal_subs.append(submit_r1_review(ledger_path, plan_id=plan_id, now_ts=ts, submission=sub_body))
    return formal_subs, advisory_subs


def _exec_one_r2_seat(
    root: Path, *, seat: Mapping, quorum: Mapping, shared_prefix: str, plan_id: str,
    r1_bundle_sha256: str, own_r1: Mapping, peers: list[Mapping], artifact_dir: Path,
    project_id: str, ts: int, executor_runner, suffix: str = "",
    prefix_cache_sha256: str | None = None,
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
    (artifact_dir / f"R2-{sname}{suffix}-prompt.md").write_bytes(prompt.encode("utf-8"))
    out = execute_readonly_plan_seat(
        root, seat=seat, executors=quorum["executors"], prompt=prompt,
        evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
        project_id=project_id, plan_id=plan_id, round_label="R2", now_ts=ts, executor_runner=executor_runner,
        audit_policy=(quorum.get("effective") or {}).get("audit_capability_policy"),
        review_scope=str(sr.get("effective_scope") or "major"),
        prefix_cache_sha256=prefix_cache_sha256 or verified_sha,
    )
    (artifact_dir / f"R2-{sname}{suffix}-raw.md").write_bytes(out["reply_text"].encode("utf-8"))
    return parse_plan_r2_reply(out["reply_text"], seat=sname, peer_finding_ids=peer_fids, own_finding_ids=own_fids)


def _run_r2_replacements(
    root: Path, failed: list[tuple[Mapping, Exception]], *, quorum: Mapping,
    shared_prefix: str, ledger_path: Path, plan_id: str, plan_sha256: str,
    r1_bundle_sha256: str, r1_subs: Sequence[Mapping], r1_by_seat: Mapping[str, Mapping],
    artifact_dir: Path, project_id: str, ts: int, executor_runner,
    occupied: set[str], tainted: Sequence[str], scoped: bool,
    prefix_cache_sha256: str | None = None,
) -> list[dict]:
    added: list[dict] = []
    for seat, orig_err in failed:
        sname = seat["seat"]
        cand = select_r2_replacement_candidate(quorum, failed_seat=sname, occupied_families=occupied, tainted_families=tainted)
        if cand is None:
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
                prefix_cache_sha256=prefix_cache_sha256,
            ))
        except Exception as rep_err:
            raise PlanCrossReviewEngineError("cross_review_seat_replacement_unavailable", str(rep_err)) from rep_err
        sub = _build_r2_sub_payload(cand, parsed, plan_sha256, r1_bundle_sha256, replacement=True)
        added.append(submit_r2_cross_review(ledger_path, plan_id=plan_id, submission=sub, now_ts=ts))
    return added


def _run_r2_wave(
    root: Path, *, quorum: Mapping, shared_prefix: str, ledger_path: Path, plan_id: str,
    plan_sha256: str, r1_bundle_sha256: str, r1_subs: Sequence[Mapping], artifact_dir: Path,
    project_id: str, ts: int, executor_runner, tainted: Sequence[str] = (),
    scoped: bool = True, prefix_cache_sha256: str | None = None,
) -> list[dict]:
    r1_by_seat = {str(item["seat"]): item for item in r1_subs}
    formal_seats = quorum["formal_seats"]

    def _one_r2(seat: Mapping) -> tuple[Mapping, dict | None, Exception | None]:
        sname = seat["seat"]
        peers = [item for item in r1_subs if item.get("seat") != sname]
        try:
            parsed = run_seat_with_progress(
                "R2", seat, lambda: _exec_one_r2_seat(
                    root, seat=seat, quorum=quorum, shared_prefix=shared_prefix,
                    plan_id=plan_id, r1_bundle_sha256=r1_bundle_sha256,
                    own_r1=r1_by_seat[sname], peers=peers, artifact_dir=artifact_dir,
                    project_id=project_id, ts=ts, executor_runner=executor_runner,
                    prefix_cache_sha256=prefix_cache_sha256,
                )
            )
            return seat, parsed, None
        except Exception as exc:
            return seat, None, exc

    with ThreadPoolExecutor(max_workers=max(1, len(formal_seats))) as pool:
        results = list(pool.map(_one_r2, formal_seats))

    r2_subs: list[dict] = []
    failed: list[tuple[Mapping, Exception]] = []
    occupied = {str(s["origin_family"]).strip().lower() for s in formal_seats if s.get("origin_family")}
    for seat, parsed, err in results:
        if err is not None or parsed is None:
            failed.append((seat, err or PlanCrossReviewEngineError("plan_review_seat_execution_failed")))
            continue
        sub = _build_r2_sub_payload(seat, parsed, plan_sha256, r1_bundle_sha256)
        r2_subs.append(submit_r2_cross_review(ledger_path, plan_id=plan_id, submission=sub, now_ts=ts))
    if failed:
        r2_subs.extend(_run_r2_replacements(
            root, failed, quorum=quorum, shared_prefix=shared_prefix, ledger_path=ledger_path,
            plan_id=plan_id, plan_sha256=plan_sha256, r1_bundle_sha256=r1_bundle_sha256,
            r1_subs=r1_subs, r1_by_seat=r1_by_seat, artifact_dir=artifact_dir,
            project_id=project_id, ts=ts, executor_runner=executor_runner,
            occupied=occupied, tainted=tainted, scoped=scoped,
            prefix_cache_sha256=prefix_cache_sha256,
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


def run_automated_plan_cross_review(
    project_root: Path | str, *, author_family: str | Sequence[str],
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
    project_config_path: Path | None = None, executor_runner=None,
) -> dict:
    """Run end-to-end 2-round (R1 Blind + R2 Cross-Review) cross-family plan dual-review."""
    root = Path(project_root).resolve()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    tainted = _normalize_authors(author_family)
    eff_req_priors = _enforce_prior_anti_downgrade(root, require_external_priors, global_config_path, project_config_path)
    raw_plan, plan_rel = _load_plan_text(root, plan_markdown, plan_file)
    priors = validate_architecture_external_priors(raw_plan, external_priors, require_external_priors=eff_req_priors)
    goal, criteria = _derive_goal_and_criteria(raw_plan, goal_digest, acceptance_criteria)
    pid, resolved_base = _derive_plan_id(plan_id, goal, ts), _resolve_base_commit(root, base_commit)
    if (adv_fast := maybe_run_routine_advisory_only_plan_review(
        root, pid=pid, raw_plan=raw_plan, plan_rel=plan_rel, priors=priors, goal=goal, criteria=criteria,
        resolved_base=resolved_base, tainted=tainted, write_set=write_set, core_gate_files=core_gate_files,
        review_scope=review_scope, cross_review_mode=cross_review_mode, audit_roles=audit_roles,
        supersedes=supersedes, ts=ts, ledger_path=ledger_path, receipt_output=receipt_output,
        global_config_path=global_config_path, project_config_path=project_config_path,
        executor_runner=executor_runner,
    )) is not None:
        return adv_fast
    preflight_rounds, adv_bridge = _preflight_supersedes_stall_gate(
        root, supersedes=supersedes, ledger_path=ledger_path,
        global_config_path=global_config_path, project_config_path=project_config_path,
    )
    quorum = allocate_plan_review_quorum(
        root, tainted_families=tainted, audit_roles=audit_roles, probe_budget=probe_budget,
        refresh_stale=refresh_stale, now_ts=ts, global_config_path=global_config_path,
        project_config_path=project_config_path, review_scope=review_scope,
        raw_write_set=write_set, core_gate_files=core_gate_files, cross_review_mode=cross_review_mode,
    )
    (project_id, stamped_plan, stamped_bytes, plan_sha, target_ledger, target_receipt, prior_ctx, ws_clean) = _prepare_frozen_plan_run(
        root, pid, raw_plan, priors, quorum, ledger_path, receipt_output,
        None if adv_bridge is not None else supersedes, write_set,
        default_ledger_fn=default_plan_review_ledger_path, confine_fn=_confine_project_output_path,
        stamp_fn=_stamp_frozen_plan, load_prior_fn=load_supersedes_convergence_context,
        emit_fn=emit_plan_review_progress, format_fn=format_quorum_progress,
    )
    prior_ctx = prior_ctx or (adv_bridge["prior_ctx"] if adv_bridge is not None else None)
    effective_mode = str(quorum.get("effective_cross_review_mode") or "always")
    freeze_plan_candidate(
        target_ledger, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base,
        goal_digest=goal, acceptance_criteria=criteria, required_seats=[s["seat"] for s in quorum["formal_seats"]],
        tainted_families=tainted, non_goals=list(non_goals or ()), write_set=ws_clean or None,
        cross_review_mode=cross_review_mode, review_scope=review_scope, core_gate_files=core_gate_files,
        expected_policy_digest=quorum.get("policy_digest"), expected_scope_binding_digest=quorum.get("scope_binding_digest"),
        expected_max_review_stall_rounds=preflight_rounds, raw_write_set=write_set, supersedes=supersedes,
        cross_ledger_supersedes_ok=(adv_bridge is not None), now_ts=ts, project_root=root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    if adv_bridge is not None:
        mark_advisory_plan_superseded(adv_bridge["adv_ledger"], str(supersedes), new_pid=pid, ts=ts)
    artifact_dir, frozen_file, target_receipt = _publish_exclusive_frozen_plan(root, pid, stamped_bytes, plan_sha, target_receipt)
    start_blind_round1(target_ledger, plan_id=pid, now_ts=ts)
    shared_prefix = build_plan_review_shared_prefix(
        project_id=project_id, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base,
        goal_digest=goal, acceptance_criteria=criteria, write_set=ws_clean or None,
        external_priors=priors["entries"], plan_markdown=stamped_plan, prior_convergence_context=prior_ctx,
    )
    prefix_sha, seat_run_meta = compute_shared_prefix_sha256(shared_prefix), {}
    r1_subs, adv_subs = _run_r1_wave(
        root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger,
        plan_id=pid, plan_sha256=plan_sha, artifact_dir=artifact_dir, project_id=project_id,
        ts=ts, executor_runner=executor_runner, prefix_cache_sha256=prefix_sha, seat_run_metadata=seat_run_meta,
    )
    sealed = seal_r1_and_start_r2(target_ledger, plan_id=pid, now_ts=ts)
    emit_plan_review_progress(
        f"[R1] sealed bundle={str(sealed['r1_bundle_sha256'])[:12]} r2_triggered={bool(sealed.get('r2_triggered'))} reason={sealed.get('trigger_reason')}"
    )
    r2_subs = _run_r2_wave(
        root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger, plan_id=pid,
        plan_sha256=plan_sha, r1_bundle_sha256=sealed["r1_bundle_sha256"], r1_subs=r1_subs,
        artifact_dir=artifact_dir, project_id=project_id, ts=ts, executor_runner=executor_runner,
        tainted=tainted, scoped=(review_scope is not None), prefix_cache_sha256=prefix_sha,
    ) if sealed.get("r2_triggered") else []
    finalized = finalize_plan_review(
        target_ledger, plan_id=pid, receipt_path=target_receipt, owner_resolutions=owner_resolutions,
        now_ts=ts, max_review_stall_rounds=None, project_root=root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    return _finalize_and_emit_summary(
        artifact_dir, project_id=project_id, pid=pid, effective_mode=effective_mode, plan_sha=plan_sha,
        resolved_base=resolved_base, plan_rel=plan_rel, frozen_file=frozen_file, target_ledger=target_ledger,
        target_receipt=target_receipt, tainted=tainted, priors=priors, quorum=quorum, sealed=sealed,
        r1_subs=r1_subs, r2_subs=r2_subs, adv_subs=adv_subs, finalized=finalized,
        prefix_cache_sha256=prefix_sha, seat_run_metadata=seat_run_meta,
    )
