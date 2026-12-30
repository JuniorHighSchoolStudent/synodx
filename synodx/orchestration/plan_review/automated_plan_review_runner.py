"""Layer 4: automated 2-round (Blind R1 + Cross-Review R2) cross-family plan review runner."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.orchestration.plan_review.plan_binding_verifier import (
    emit_plan_review_progress, format_quorum_progress,
    load_supersedes_convergence_context, run_seat_with_progress,
)
from synodx.orchestration.plan_review.automated_plan_review_seats import (
    allocate_plan_review_quorum, build_automated_review_summary, execute_readonly_plan_seat,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    PlanCrossReviewEngineError, finalize_plan_review, freeze_plan_candidate,
    seal_r1_and_start_r2, start_blind_round1, submit_advisory_review,
    submit_r1_review, submit_r2_cross_review,
)
from synodx.policy.config.layered_config_manager import (
    default_project_config_path, load_effective_config, read_project_layer_config,
)
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    build_plan_r1_blind_prompt, build_plan_r2_cross_prompt, build_plan_review_shared_prefix,
    parse_plan_r1_reply, parse_plan_r2_reply, validate_architecture_external_priors,
)
from synodx.policy.quorum.role_handshake_policy import validate_no_raw_cot_text
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json

_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SAFE_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_PLAN_MARKDOWN_BYTES = 262_144


def default_plan_review_ledger_path(project_root: Path | str) -> Path:
    base = Path(project_root)
    primary = resolve_project_runtime_dir(base) / "plan-cross-review-ledger.json"
    fallback = base / ".synodx" / "plan-cross-review-ledger.json"
    if primary.is_file():
        return primary
    return fallback if fallback.is_file() else primary


def _confine_project_output_path(root: Path, candidate: Path, error_code: str) -> Path:
    rt_dir = resolve_project_runtime_dir(root).resolve()
    target = candidate if candidate.is_absolute() else (root / candidate)
    try:
        reject_reparse_chain(target)
    except ValueError as exc:
        raise PlanCrossReviewEngineError(error_code) from exc
    if is_reparse_point(target):
        raise PlanCrossReviewEngineError(error_code)
    resolved = target.resolve(strict=False)
    in_root = resolved != root and resolved.is_relative_to(root)
    in_rt = resolved != rt_dir and resolved.is_relative_to(rt_dir)
    if not (in_root or in_rt):
        raise PlanCrossReviewEngineError(error_code)
    return target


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
        raw_path = Path(str(plan_file).strip())
        target = _confine_project_output_path(root, raw_path, "invalid_plan_file")
        if not target.is_file():
            raise PlanCrossReviewEngineError("invalid_plan_file")
        text = target.read_text(encoding="utf-8-sig")
        rel = target.resolve().relative_to(root).as_posix()
        return validate_no_raw_cot_text(text, "plan_file", max_bytes=MAX_PLAN_MARKDOWN_BYTES), rel
    if isinstance(plan_markdown, str) and plan_markdown.strip():
        return validate_no_raw_cot_text(plan_markdown, "plan_markdown", max_bytes=MAX_PLAN_MARKDOWN_BYTES), None
    raise PlanCrossReviewEngineError("plan_markdown_or_plan_file_required")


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
        for line in plan_text.splitlines():
            stripped = line.lstrip("#").strip()
            if stripped and not stripped.startswith("---"):
                goal = stripped[:200]
                break
    goal = goal or "Architecture & multi-file implementation plan"
    items = [str(c).strip() for c in (criteria or ()) if isinstance(c, str) and str(c).strip()]
    if not items:
        items = [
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
    normalized_body = plan_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    prior_digest = hashlib.sha256(
        "\n".join(f"{k}:{v}" for k, v in sorted((priors.get("entries") or {}).items())).encode("utf-8")
    ).hexdigest()
    lines = [f"effective_policy_digest: {policy_digest}", f"external_priors_sha256: {prior_digest}"]
    stamped = "\n".join(lines) + "\n\n" + normalized_body + "\n"
    stamped_bytes = stamped.encode("utf-8")
    return stamped, stamped_bytes, hashlib.sha256(stamped_bytes).hexdigest()


def _enforce_prior_anti_downgrade(
    root: Path, require_external_priors: bool, global_config_path: Path | None, project_config_path: Path | None,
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
) -> tuple[list[dict], list[dict]]:
    all_seats = [*quorum["formal_seats"], *quorum["advisory_seats"]]

    def _one_r1(seat: Mapping) -> tuple[Mapping, str, str, dict]:
        def _exec():
            prompt = build_plan_r1_blind_prompt(shared_prefix, seat=seat["seat"], is_advisory=seat["is_advisory"])
            out = execute_readonly_plan_seat(
                root, seat=seat, executors=quorum["executors"], prompt=prompt,
                evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
                project_id=project_id, plan_id=plan_id, round_label="R1", now_ts=ts,
                executor_runner=executor_runner,
            )
            try:
                parsed = parse_plan_r1_reply(out["reply_text"], seat=seat["seat"], is_advisory=seat["is_advisory"])
            except PlanCrossReviewPolicyError as parse_err:
                if not seat["is_advisory"]:
                    raise
                return seat, prompt, out["reply_text"], {
                    "advisory_parse_error": getattr(parse_err, "code", str(parse_err)),
                }
            return seat, prompt, out["reply_text"], parsed
        return run_seat_with_progress("R1", seat, _exec)

    with ThreadPoolExecutor(max_workers=max(1, len(all_seats))) as pool:
        results = list(pool.map(_one_r1, all_seats))

    # Blind barrier closed: persist R1 transcripts only after all seats have finished executing.
    formal_subs: list[dict] = []
    advisory_subs: list[dict] = []
    for seat, prompt_text, raw_reply, parsed in results:
        (artifact_dir / f"R1-{seat['seat']}-prompt.md").write_bytes(prompt_text.encode("utf-8"))
        (artifact_dir / f"R1-{seat['seat']}-raw.md").write_bytes(raw_reply.encode("utf-8"))
        raw_sha = hashlib.sha256(raw_reply.encode("utf-8")).hexdigest()
        actor_id = f"{seat['pool']}:{seat['model']}"
        if seat["is_advisory"]:
            if "advisory_parse_error" in parsed:
                advisory_subs.append({
                    "seat": seat["seat"], "origin_family": seat["origin_family"],
                    "actor_id": actor_id, "capability_tier": seat["capability_tier"],
                    "voting_weight": 0, "advisory_only": True,
                    "verdict": "UNAVAILABLE", "error": parsed["advisory_parse_error"],
                })
                continue
            sub = submit_advisory_review(
                ledger_path, plan_id=plan_id, now_ts=ts,
                submission={
                    "seat": seat["seat"], "origin_family": seat["origin_family"],
                    "actor_id": actor_id, "capability_tier": seat["capability_tier"],
                    "plan_sha256": plan_sha256, "verdict": parsed["verdict"],
                    "summary": parsed["summary"], "findings": parsed["findings"],
                    "voting_weight": 0, "advisory_only": True, "raw_receipt_sha256": raw_sha,
                },
            )
            advisory_subs.append(sub)
        else:
            sub = submit_r1_review(
                ledger_path, plan_id=plan_id, now_ts=ts,
                submission={
                    "seat": seat["seat"], "origin_family": seat["origin_family"],
                    "actor_id": actor_id, "capability_tier": seat["capability_tier"],
                    "plan_sha256": plan_sha256, "verdict": parsed["verdict"],
                    "summary": parsed["summary"], "findings": parsed["findings"],
                    "raw_receipt_sha256": raw_sha,
                },
            )
            formal_subs.append(sub)
    return formal_subs, advisory_subs


def _run_r2_wave(
    root: Path, *, quorum: Mapping, shared_prefix: str, ledger_path: Path, plan_id: str,
    plan_sha256: str, r1_bundle_sha256: str, r1_subs: Sequence[Mapping], artifact_dir: Path,
    project_id: str, ts: int, executor_runner,
) -> list[dict]:
    r1_by_seat = {str(item["seat"]): item for item in r1_subs}
    formal_seats = quorum["formal_seats"]

    def _one_r2(seat: Mapping) -> tuple[Mapping, dict]:
        def _exec():
            sname = seat["seat"]
            own_r1 = r1_by_seat[sname]
            peers = [item for item in r1_subs if item.get("seat") != sname]
            peer_fids = [f["finding_id"] for p in peers for f in (p.get("findings") or ())]
            own_fids = [f["finding_id"] for f in (own_r1.get("findings") or ())]
            prompt = build_plan_r2_cross_prompt(
                shared_prefix, seat=sname, r1_bundle_sha256=r1_bundle_sha256,
                own_r1=own_r1, peer_r1_submissions=peers,
            )
            (artifact_dir / f"R2-{sname}-prompt.md").write_text(prompt, encoding="utf-8")
            out = execute_readonly_plan_seat(
                root, seat=seat, executors=quorum["executors"], prompt=prompt,
                evidence_policy=quorum["evidence_policy"], policy_digest=quorum["policy_digest"],
                project_id=project_id, plan_id=plan_id, round_label="R2", now_ts=ts,
                executor_runner=executor_runner,
            )
            (artifact_dir / f"R2-{sname}-raw.md").write_text(out["reply_text"], encoding="utf-8")
            parsed = parse_plan_r2_reply(
                out["reply_text"], seat=sname, peer_finding_ids=peer_fids, own_finding_ids=own_fids
            )
            return seat, parsed
        return run_seat_with_progress("R2", seat, _exec)

    with ThreadPoolExecutor(max_workers=max(1, len(formal_seats))) as pool:
        results = list(pool.map(_one_r2, formal_seats))

    r2_subs: list[dict] = []
    for seat, parsed in results:
        sub_payload = {
            "seat": seat["seat"], "origin_family": seat["origin_family"],
            "actor_id": f"{seat['pool']}:{seat['model']}",
            "capability_tier": seat["capability_tier"], "plan_sha256": plan_sha256,
            "r1_bundle_sha256": r1_bundle_sha256, "verdict": parsed["verdict"],
            "summary": parsed["summary"],
            "cross_examinations": parsed["cross_examinations"],
            "retracted_finding_ids": list(parsed["retracted_finding_ids"]),
            "new_findings": parsed["new_findings"],
        }
        r2_subs.append(submit_r2_cross_review(
            ledger_path, plan_id=plan_id, submission=sub_payload, now_ts=ts
        ))
    return r2_subs


def _publish_exclusive_frozen_plan(
    root: Path, pid: str, stamped_bytes: bytes, expected_sha: str, target_receipt: Path,
) -> tuple[Path, Path, Path]:
    artifact_dir = _confine_project_output_path(
        root, resolve_project_runtime_dir(root) / "plan-reviews" / pid, "invalid_plan_artifact_dir"
    )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    frozen_file = _confine_project_output_path(root, artifact_dir / "frozen-plan.md", "invalid_plan_artifact_dir")
    if frozen_file.exists():
        raise PlanCrossReviewEngineError("frozen_plan_artifact_already_exists", str(frozen_file))
    with open(frozen_file, "xb") as fh:
        fh.write(stamped_bytes)
        fh.flush()
    if hashlib.sha256(frozen_file.read_bytes()).hexdigest() != expected_sha:
        raise PlanCrossReviewEngineError("frozen_plan_digest_verification_failed")
    return artifact_dir, frozen_file, target_receipt


def run_automated_plan_cross_review(
    project_root: Path | str, *, author_family: str | Sequence[str],
    plan_markdown: str | None = None, plan_file: str | Path | None = None,
    plan_id: str | None = None, base_commit: str | None = None,
    goal_digest: str | None = None, acceptance_criteria: Sequence[str] | None = None,
    non_goals: Sequence[str] | None = None, write_set: Sequence[str] | None = None,
    external_priors: object = None, require_external_priors: bool = True,
    cross_review_mode: str = "always", supersedes: str | None = None,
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
    quorum = allocate_plan_review_quorum(
        root, tainted_families=tainted, audit_roles=audit_roles, probe_budget=probe_budget,
        refresh_stale=refresh_stale, now_ts=ts, global_config_path=global_config_path, project_config_path=project_config_path,
    )
    project_id = str(quorum["effective"].get("project_id") or root.name)
    stamped_plan, stamped_bytes, plan_sha = _stamp_frozen_plan(raw_plan, quorum["policy_digest"], priors)
    raw_ledger = Path(ledger_path) if ledger_path is not None else default_plan_review_ledger_path(root)
    target_ledger = _confine_project_output_path(root, raw_ledger, "invalid_ledger_path")
    prior_ctx = load_supersedes_convergence_context(target_ledger, supersedes)
    emit_plan_review_progress(format_quorum_progress(pid, quorum, prior_ctx))
    default_rec = resolve_project_runtime_dir(root) / "plan-reviews" / pid / "plan-approval-receipt.json"
    raw_receipt = Path(receipt_output) if receipt_output is not None else default_rec
    target_receipt = _confine_project_output_path(root, raw_receipt, "invalid_receipt_path")
    ws_clean = [str(p).strip() for p in (write_set or ()) if isinstance(p, str) and str(p).strip()]
    req_seats = [s["seat"] for s in quorum["formal_seats"]]
    effective_mode = "always" if cross_review_mode is None else cross_review_mode
    freeze_plan_candidate(
        target_ledger, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base,
        goal_digest=goal, acceptance_criteria=criteria, required_seats=req_seats,
        tainted_families=tainted, non_goals=list(non_goals or ()),
        write_set=ws_clean or None, cross_review_mode=effective_mode,
        supersedes=supersedes, now_ts=ts, project_root=root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    artifact_dir, frozen_file, target_receipt = _publish_exclusive_frozen_plan(
        root, pid, stamped_bytes, plan_sha, target_receipt
    )
    start_blind_round1(target_ledger, plan_id=pid, now_ts=ts)
    shared_prefix = build_plan_review_shared_prefix(
        project_id=project_id, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base,
        goal_digest=goal, acceptance_criteria=criteria, write_set=ws_clean or None,
        external_priors=priors["entries"], plan_markdown=stamped_plan,
        prior_convergence_context=prior_ctx,
    )
    r1_subs, adv_subs = _run_r1_wave(
        root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger,
        plan_id=pid, plan_sha256=plan_sha, artifact_dir=artifact_dir, project_id=project_id,
        ts=ts, executor_runner=executor_runner,
    )
    sealed = seal_r1_and_start_r2(target_ledger, plan_id=pid, now_ts=ts)
    emit_plan_review_progress(
        f"[R1] sealed bundle={str(sealed['r1_bundle_sha256'])[:12]} "
        f"r2_triggered={bool(sealed.get('r2_triggered'))} reason={sealed.get('trigger_reason')}"
    )
    r2_subs = (
        _run_r2_wave(
            root, quorum=quorum, shared_prefix=shared_prefix, ledger_path=target_ledger,
            plan_id=pid, plan_sha256=plan_sha, r1_bundle_sha256=sealed["r1_bundle_sha256"],
            r1_subs=r1_subs, artifact_dir=artifact_dir, project_id=project_id, ts=ts, executor_runner=executor_runner,
        )
        if sealed.get("r2_triggered") else []
    )
    stall_rounds = int(((quorum["effective"].get("long_horizon_policy") or {}).get("max_review_stall_rounds")) or 3)
    finalized = finalize_plan_review(
        target_ledger, plan_id=pid, receipt_path=target_receipt, owner_resolutions=owner_resolutions, now_ts=ts,
        max_review_stall_rounds=stall_rounds,
    )
    emit_plan_review_progress(
        f"finalized plan_id={pid} state={finalized['state']} "
        f"open_blockers={finalized['convergence'].get('open_blocker_ids')} approved={finalized['state'] == 'approved'}"
    )
    summary_doc = build_automated_review_summary(
        project_id=project_id, pid=pid, effective_mode=effective_mode, plan_sha=plan_sha,
        resolved_base=resolved_base, plan_rel=plan_rel, frozen_file=frozen_file,
        target_ledger=target_ledger, target_receipt=target_receipt, tainted=tainted,
        priors=priors, quorum=quorum, sealed=sealed, r1_subs=r1_subs, r2_subs=r2_subs,
        adv_subs=adv_subs, finalized=finalized,
    )
    if isinstance(finalized.get("stall_evaluation"), Mapping):
        summary_doc["stall_evaluation"] = dict(finalized["stall_evaluation"])
    atomic_write_json(artifact_dir / "automated-plan-review-receipt.json", summary_doc, prefix=".auto-plan-rev-")
    return summary_doc
