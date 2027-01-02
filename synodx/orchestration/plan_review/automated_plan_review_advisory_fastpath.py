"""Layer 4: opt-in advisory-only fast-path for routine small-package plan reviews."""

from __future__ import annotations

import hashlib, json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.plan_review.automated_plan_review_seats import (
    _discover_models_for_plan_review, _ensure_matrix_synced,
    _load_executors_with_fallback, _resolve_readonly_runnable, execute_readonly_plan_seat,
)
from synodx.orchestration.plan_review.plan_binding_verifier import emit_plan_review_progress
from synodx.orchestration.plan_review.plan_cross_review_engine import PlanCrossReviewEngineError
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import _stamp_frozen_plan
from synodx.orchestration.plan_review.plan_review_primitives import _confine_project_output_path, _publish_exclusive_frozen_plan, build_plan_review_allocation_snapshot
from synodx.orchestration.plan_review.plan_review_scope_binding import validate_gate_project_binding
from synodx.orchestration.plan_review.plan_review_seat_metadata import project_executors_for_plan_effort
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_public_prior_for_config
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA, build_plan_r1_blind_prompt,
    build_plan_review_shared_prefix, compute_shared_prefix_sha256, parse_plan_r1_reply,
)
from synodx.policy.plan_review.routine_review_scope_policy import resolve_effective_review_scope, validate_raw_write_set
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file
from synodx.storage.ledgers.store_plan_cross_review import PlanCrossReviewCorruptError, PlanCrossReviewLockError, write_immutable_json_receipt
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns, load_project_known_quota

_CLEAN_ADVISORY_VERDICTS = frozenset({"CLEAR", "PASS"})
_BLOCKING_SEVERITIES = frozenset({"blocker", "major"})
PLAN_ADVISORY_APPROVAL_RECEIPT_SCHEMA = "plan-advisory-approval-receipt/1"
ADVISORY_APPROVALS_LEDGER_SCHEMA = "plan-advisory-approvals-ledger/1"
ADVISORY_APPROVALS_LEDGER_NAME = "plan-advisory-approvals-ledger.json"


def is_advisory_plan_receipt_bytes(raw: bytes) -> bool:
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(doc, Mapping) and doc.get("schema") == PLAN_ADVISORY_APPROVAL_RECEIPT_SCHEMA


def resolve_advisory_ledger_path(root: Path | str, ledger_path: str | Path | None) -> Path:
    """Resolve and confine the advisory approvals ledger strictly inside project_root or runtime dir."""
    proj = Path(root).resolve()
    if ledger_path is None or not str(ledger_path).strip():
        cand = resolve_project_runtime_dir(proj) / ADVISORY_APPROVALS_LEDGER_NAME
    else:
        confined = _confine_project_output_path(proj, Path(str(ledger_path).strip()), "invalid_ledger_path")
        cand = confined if confined.name == ADVISORY_APPROVALS_LEDGER_NAME else (confined.parent / ADVISORY_APPROVALS_LEDGER_NAME)
    return _confine_project_output_path(proj, cand, "invalid_ledger_path")


def load_advisory_plan_ledger(ledger_file: Path) -> dict:
    """Strictly load plan-advisory-approvals-ledger/1; fail closed on missing or corrupt data."""
    if not ledger_file.is_file():
        raise PlanCrossReviewEngineError("plan_ledger_missing_or_unverifiable")
    try:
        loaded = json.loads(ledger_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PlanCrossReviewEngineError("plan_advisory_ledger_corrupt", str(exc)) from None
    if (not isinstance(loaded, dict)
            or loaded.get("schema") != ADVISORY_APPROVALS_LEDGER_SCHEMA
            or not isinstance(loaded.get("plans"), dict)):
        raise PlanCrossReviewEngineError("plan_advisory_ledger_corrupt")
    return loaded


def _freeze_advisory_plan_entry(
    ledger_file: Path, *, pid: str, anchor: Mapping, tainted: Sequence[str], supersedes: str | None, ts: int,
    task_id: str | None = None,
) -> str | None:
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(ledger_file, lock_error_factory=lambda: PlanCrossReviewEngineError("plan_ledger_lock_failed")):
        cur = load_advisory_plan_ledger(ledger_file) if ledger_file.exists() else {"schema": ADVISORY_APPROVALS_LEDGER_SCHEMA, "plans": {}}
        plans = cur["plans"]
        if pid in plans:
            raise PlanCrossReviewEngineError("plan_already_exists", pid)
        eff_tid = task_id
        if supersedes is not None:
            prior = plans.get(supersedes)
            if not isinstance(prior, dict):
                raise PlanCrossReviewEngineError("supersedes_plan_not_found", supersedes)
            if prior.get("state") == "superseded" or prior.get("superseded_by") is not None:
                raise PlanCrossReviewEngineError("plan_already_superseded", supersedes)
            if isinstance(prior.get("task_id"), str) and prior["task_id"].strip():
                if eff_tid is not None and eff_tid != prior["task_id"].strip():
                    raise PlanCrossReviewEngineError("plan_task_id_mismatch")
                eff_tid = prior["task_id"].strip()
            prior["state"], prior["superseded_by"], prior["superseded_at"] = "superseded", pid, ts
        plans[pid] = {
            "plan_id": pid, "state": "frozen", "anchor": dict(anchor),
            "plan_sha256": anchor["plan_sha256"], "base_commit": anchor["base_commit"],
            "write_set": list(anchor["write_set"]), "tainted_families": list(tainted),
            "review_scope": "routine", "plan_review_mode": "advisory_only",
            "cross_review_mode": "on_disagreement", "required_seats": [],
            "r1_submissions": [], "r2_submissions": [], "approval_receipt_digest": None,
            "receipt_digest": None, "frozen_at": ts, "supersedes": supersedes, "superseded_by": None,
            **({"task_id": eff_tid} if eff_tid else {}),
        }
        atomic_write_json(ledger_file, cur)
        return eff_tid


def _finalize_advisory_plan_entry(
    ledger_file: Path, pid: str, *, approved: bool, receipt_digest: str | None,
    open_blocker_ids: Sequence[str], findings: Sequence[Mapping], ts: int,
) -> None:
    with locked_file(ledger_file, lock_error_factory=lambda: PlanCrossReviewEngineError("plan_ledger_lock_failed")):
        cur = load_advisory_plan_ledger(ledger_file)
        entry = cur["plans"].get(pid)
        if not isinstance(entry, dict):
            raise PlanCrossReviewEngineError("plan_not_found", pid)
        entry["state"], entry["finalized_at"] = ("approved" if approved else "changes_requested"), ts
        entry["open_blocker_ids"] = list(open_blocker_ids)
        entry["advisory_findings"] = [dict(f) for f in findings]
        if approved and receipt_digest:
            entry["approval_receipt_digest"] = entry["receipt_digest"] = receipt_digest
        atomic_write_json(ledger_file, cur)


def _advisory_seats_available(cfg: Mapping) -> bool:
    if cfg.get("advisory_seats_enabled") is False:
        return False
    cnt = cfg.get("advisory_seat_count", 1)
    return cnt is None or (type(cnt) is int and cnt >= 1)


def _pick_free_advisory_seat(
    root: Path, effective: Mapping, selection_policy: Mapping, scanned_models: Sequence[Mapping],
    executors: Sequence[Mapping], tainted: Sequence[str], ev_policy: Mapping, ts: int,
    *, require_executor: bool = True,
) -> dict:
    """Select one genuinely free (0.0), evidence-verified advisory seat via real select_seats."""
    if not _advisory_seats_available(effective):
        raise PlanCrossReviewEngineError("advisory_seats_disabled")
    sel = select_seats(
        root, models=list(scanned_models or ()), selection_policy=selection_policy,
        executors=list(executors or ()), exec_roles=(), audit_roles=(),
        author_families=tuple(tainted), now_ts=ts, max_credit_multiplier=0.0,
        evidence_policy=ev_policy, quota_evidence=load_project_known_quota(root, include_credit_metadata=True, include_quota_origin=True),
        pool_concurrency_limits=effective.get("pool_concurrency_limits") or None,
        model_credit_multipliers=effective.get("model_credit_multipliers"),
        active_cooldowns=load_project_active_cooldowns(root, now_ts=ts),
        pool_coverage_probe=False, ondemand_probe=False, eager_background_probe=False, probe_budget=0,
        public_prior=load_public_prior_for_config(root, effective),
        advisory_seats_enabled=True, advisory_seat_count=1, online_calibration_policy=effective.get("online_calibration_policy"),
    )
    adv_rows = [
        r for r in (sel.get("advisory_seats") or ())
        if isinstance(r, Mapping) and float(r.get("credit_multiplier") if r.get("credit_multiplier") is not None else 1.0) == 0.0
    ]
    if not adv_rows:
        raise PlanCrossReviewEngineError("insufficient_free_advisory_plan_review_pool", "no_free_verified_advisory_seat")
    row = adv_rows[0]
    seat = {
        "seat": "ADVISORY-1", "pool": str(row["pool"]), "model": str(row["model"]),
        "actor_id": f"{row['pool']}:{row['model']}", "origin_family": str(row.get("family") or "").strip().lower(),
        "capability_tier": str(row.get("tier") or "tier_s1"), "credit_multiplier": 0.0, "is_advisory": True,
    }
    if require_executor:
        _resolve_readonly_runnable(executors, seat)
    return seat


def _build_and_persist_advisory_receipt(
    *, pid: str, anchor: Mapping, reply: str, tainted: list[str], ts: int, sr: Mapping,
    adv_ref: Mapping, findings: Sequence[Mapping], target_receipt: Path, adv_ledger: Path, task_id: str | None = None,
) -> dict:
    body = {
        "schema": PLAN_ADVISORY_APPROVAL_RECEIPT_SCHEMA, "plan_id": pid, "plan_sha256": anchor["plan_sha256"],
        **({"task_id": task_id} if task_id else {}),
        "base_commit": anchor["base_commit"], "anchor_digest": canonical_digest(anchor),
        "r1_bundle_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest(), "cross_review_mode": "on_disagreement",
        "plan_review_mode": "advisory_only", "tainted_families": list(tainted), "required_seats": [], "r1_seats": [],
        "r2_seats": [], "status": "approved", "open_blocker_ids": [], "consensus_findings": [], "disputed_findings": [],
        "finalized_at": ts, "review_scope": "routine", "requested_review_scope": "routine",
        "escalated_from_routine": False, "escalated_to_major": False, "escalation_reason": None,
        "effective_audit_role_min_tiers": dict(sr["effective_audit_role_min_tiers"]), "review_depth": "lightweight",
        "min_formal_seats": 0, "write_set": list(anchor["write_set"]), "advisory_seats": [dict(adv_ref)],
    }
    receipt = {**body, "receipt_digest": canonical_digest(body)}
    try:
        write_immutable_json_receipt(target_receipt, receipt)
    except (PlanCrossReviewCorruptError, PlanCrossReviewLockError) as exc:
        raise PlanCrossReviewEngineError(str(exc) or "immutable_receipt_conflict", str(exc)) from None
    _finalize_advisory_plan_entry(adv_ledger, pid, approved=True, receipt_digest=receipt["receipt_digest"], open_blocker_ids=[], findings=findings, ts=ts)
    return receipt


def maybe_run_routine_advisory_only_plan_review(
    root: Path, *, pid: str, raw_plan: str, plan_rel: str | None, priors: Mapping,
    goal: str, criteria: list[str], resolved_base: str, tainted: list[str],
    write_set: object, core_gate_files, review_scope: str, cross_review_mode: str | None,
    audit_roles: Sequence[str] | None = None, supersedes: str | None = None, ts: int,
    ledger_path, receipt_output, global_config_path: Path | None, project_config_path: Path | None,
    executor_runner: Callable | None, task_id: str | None = None,
) -> dict | None:
    """Short-circuit routine plans to a single free advisory seat when explicitly opted in."""
    if review_scope != "routine" or cross_review_mode == "always":
        return None
    if audit_roles and any(isinstance(r, str) and r.strip() and not ADVISORY_ROLE_RE.fullmatch(r.strip()) for r in audit_roles):
        return None
    snap = build_plan_review_allocation_snapshot(
        root, review_scope="routine", raw_write_set=write_set, core_gate_files=core_gate_files,
        cross_review_mode=cross_review_mode, global_config_path=global_config_path, project_config_path=project_config_path,
    )
    sr, effective = snap["scope_resolution"], snap["effective"]
    if (sr.get("effective_scope") != "routine" or snap.get("effective_cross_review_mode") == "always"
            or sr.get("routine_plan_review_mode") != "advisory_only"
            or int(sr.get("plan_min_formal_seats", 2)) != 0 or not _advisory_seats_available(effective)):
        return None
    adv_ledger = resolve_advisory_ledger_path(root, ledger_path)
    art_default = resolve_project_runtime_dir(root) / "plan-reviews" / pid / "plan-approval-receipt.json"
    target_receipt = _confine_project_output_path(root, Path(receipt_output) if receipt_output is not None else art_default, "plan_receipt_path_outside_project")
    formal_ledgers = {adv_ledger.resolve(strict=False), (resolve_project_runtime_dir(root) / "plan-cross-review-ledger.json").resolve(strict=False), (root / ".synodx" / "plan-cross-review-ledger.json").resolve(strict=False)}
    if target_receipt.resolve(strict=False) in formal_ledgers:
        raise PlanCrossReviewEngineError("output_path_collides_with_ledger")
    scanned = _discover_models_for_plan_review(root, effective, global_config_path=global_config_path)
    _ensure_matrix_synced(root, snap["config_view"], scanned_models=scanned, global_config_path=global_config_path, project_config_path=project_config_path, now_ts=ts)
    raw_exec = _load_executors_with_fallback(root, global_config_path=global_config_path)
    executors = project_executors_for_plan_effort(raw_exec, scanned_models=scanned, audit_policy=effective.get("audit_capability_policy"))
    ev_policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(effective))
    adv_seat = _pick_free_advisory_seat(
        root, effective, snap["scoped_selection_policy"], scanned or (), executors, tainted, ev_policy, ts,
        require_executor=(executor_runner is None),
    )
    norm_ws, _ = validate_raw_write_set(write_set)
    stamped, stamped_bytes, plan_sha = _stamp_frozen_plan(raw_plan, snap["policy_digest"], priors)
    anchor = {"plan_id": pid, "plan_sha256": plan_sha, "base_commit": resolved_base, "goal_digest": goal, "acceptance_criteria": list(criteria), "write_set": list(norm_ws)}
    eff_tid = _freeze_advisory_plan_entry(adv_ledger, pid=pid, anchor=anchor, tainted=tainted, supersedes=supersedes, ts=ts, task_id=task_id)
    art_dir, frozen_file, target_receipt = _publish_exclusive_frozen_plan(root, pid, stamped_bytes, plan_sha, target_receipt)
    emit_plan_review_progress(f"plan_id={pid} routine advisory_only fast-path formal=[] advisory=[ADVISORY-1={adv_seat['pool']}:{adv_seat['model']}({adv_seat['origin_family']})]")
    project_id = str(effective.get("project_id") or root.name)
    prefix = build_plan_review_shared_prefix(project_id=project_id, plan_id=pid, plan_sha256=plan_sha, base_commit=resolved_base, goal_digest=goal, acceptance_criteria=criteria, write_set=norm_ws or None, external_priors=priors["entries"], plan_markdown=stamped)
    prefix_sha = compute_shared_prefix_sha256(prefix)
    prompt = build_plan_r1_blind_prompt(prefix, seat="ADVISORY-1", is_advisory=True, review_depth="lightweight", single_reviewer=True)
    exec_res = execute_readonly_plan_seat(root, seat=adv_seat, executors=executors, prompt=prompt, evidence_policy=ev_policy, policy_digest=snap["policy_digest"], project_id=project_id, plan_id=pid, round_label="R1", now_ts=ts, executor_runner=executor_runner, audit_policy=effective.get("audit_capability_policy"), review_scope="routine", prefix_cache_sha256=prefix_sha, task_id=eff_tid)
    reply = str(exec_res.get("reply_text") or "") if isinstance(exec_res, Mapping) else str(exec_res or "")
    (art_dir / "R1-ADVISORY-1-raw.md").write_text(reply, encoding="utf-8")
    parsed = parse_plan_r1_reply(reply, seat="ADVISORY-1", is_advisory=True)
    verdict = str(parsed.get("verdict") or "CONCERNS").upper()
    findings = [f for f in (parsed.get("findings") or ()) if isinstance(f, Mapping)]
    open_blockers = [str(f.get("finding_id") or "") for f in findings if str(f.get("severity") or "").strip().lower() in _BLOCKING_SEVERITIES]
    approved = verdict in _CLEAN_ADVISORY_VERDICTS and not open_blockers
    adv_ref = {"seat": "ADVISORY-1", "origin_family": adv_seat["origin_family"], "capability_tier": adv_seat["capability_tier"], "voting_weight": 0, "advisory_only": True, "verdict": verdict, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION}
    if approved:
        receipt = _build_and_persist_advisory_receipt(pid=pid, anchor=anchor, reply=reply, tainted=tainted, ts=ts, sr=sr, adv_ref=adv_ref, findings=findings, target_receipt=target_receipt, adv_ledger=adv_ledger, task_id=eff_tid)
    else:
        _finalize_advisory_plan_entry(adv_ledger, pid, approved=False, receipt_digest=None, open_blocker_ids=open_blockers, findings=findings, ts=ts)
        receipt = None
    return {
        "schema": AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA, "ok": approved, "approved": approved,
        "project_id": project_id, "plan_id": pid, "state": "approved" if approved else "changes_requested",
        "review_scope": "routine", "requested_review_scope": "routine", "review_depth": "lightweight",
        "plan_review_mode": "advisory_only", "min_formal_seats": 0, "cross_review_mode": "on_disagreement",
        "rounds_executed": 1, "plan_sha256": plan_sha, "base_commit": resolved_base,
        "plan_source_file": plan_rel, "frozen_plan_path": str(frozen_file),
        "ledger_path": str(adv_ledger), "approval_receipt_path": str(target_receipt) if approved else None,
        "tainted_families": list(tainted), "external_priors": dict(priors),
        "formal_seats": [], "advisory_seats": [adv_seat],
        "r1_verdicts": {}, "r2_verdicts": {}, "advisory_verdicts": {"ADVISORY-1": verdict},
        "open_blocker_ids": open_blockers, "advisory_findings": findings,
        "approval_receipt": receipt, "prefix_cache_sha256": prefix_sha,
    }


def _blk(reason: str, pid: str) -> dict:
    return {"ok": False, "code": "blocked_by_plan_review", "reason": reason, "plan_id": pid}


def _verify_advisory_frozen_plan_binding(root: Path, effective_config: Mapping, pid: str, expected_sha256: str) -> dict | None:
    rt_dir = resolve_project_runtime_dir(root).resolve()
    frozen_path = rt_dir / "plan-reviews" / pid / "frozen-plan.md"
    try:
        reject_reparse_chain(frozen_path)
        if is_reparse_point(frozen_path) or not frozen_path.is_file():
            return _blk("frozen_plan_sha256_mismatch", pid)
        if not frozen_path.resolve().is_relative_to(rt_dir):
            return _blk("frozen_plan_sha256_mismatch", pid)
        raw_bytes = frozen_path.read_bytes()
    except (OSError, ValueError):
        return _blk("frozen_plan_sha256_mismatch", pid)
    if hashlib.sha256(raw_bytes).hexdigest() != expected_sha256:
        return _blk("frozen_plan_sha256_mismatch", pid)
    text = raw_bytes.decode("utf-8", errors="replace")
    digest_lines = [
        ln.split(":", 1)[1].strip().lower()
        for ln in text.splitlines()[:8]
        if ln.strip().lower().startswith("effective_policy_digest:")
    ]
    expected_digest = compute_effective_governance_policy_digest(effective_config).lower()
    if len(digest_lines) != 1 or digest_lines[0] != expected_digest:
        return _blk("plan_policy_digest_drift", pid)
    return None


def _verify_advisory_ledger_record(adv_ledger: Path, raw: Mapping, rec_pid: str, norm_rec_ws: Sequence[str]) -> dict | None:
    try:
        l_doc = load_advisory_plan_ledger(adv_ledger)
    except PlanCrossReviewEngineError:
        return _blk("plan_ledger_missing_or_unverifiable", rec_pid)
    rec = (l_doc.get("plans") or {}).get(rec_pid)
    if (not isinstance(rec, Mapping) or rec.get("state") != "approved" or rec.get("superseded_by") is not None
            or rec.get("approval_receipt_digest") != raw.get("receipt_digest") or rec.get("plan_sha256") != raw.get("plan_sha256")):
        return _blk("plan_superseded_or_not_approved" if isinstance(rec, Mapping) else "plan_ledger_missing_or_unverifiable", rec_pid)
    led_ws, led_err = validate_raw_write_set((rec.get("anchor") or {}).get("write_set"))
    if led_err is not None or {p.casefold() for p in led_ws} != {p.casefold() for p in norm_rec_ws}:
        return _blk("plan_write_set_mismatch", rec_pid)
    return None


def check_advisory_only_receipt_if_applicable(
    receipt_path: str | Path, pid: str | None, *, expected_review_scope: str | None,
    expected_write_set: object, effective_config: Mapping | None,
    expected_plan_sha256: str | None = None, expected_base_commit: str | None = None,
    expected_require_r2: bool | None = None, expected_min_formal_seats: int | None = None,
    expected_tainted_families: object = None, require_ledger: bool = False,
    ledger_path: str | Path | None = None, project_root: str | Path | None = None,
) -> dict | None:
    """Validate plan-advisory-approval-receipt/1 with live-policy, frozen-plan, ledger, and project checks."""
    try:
        raw = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, Mapping) or raw.get("schema") != PLAN_ADVISORY_APPROVAL_RECEIPT_SCHEMA:
        return None
    rec_pid = str(raw.get("plan_id") or "").strip()
    if not rec_pid or (pid is not None and rec_pid != pid):
        return _blk("plan_id_mismatch", pid or rec_pid)
    if raw.get("status") != "approved" or raw.get("open_blocker_ids") != []:
        return _blk("plan_receipt_not_approved", rec_pid)
    if raw.get("receipt_digest") != canonical_digest({k: v for k, v in raw.items() if k != "receipt_digest"}):
        return _blk("plan_receipt_digest_mismatch", rec_pid)
    if (expected_require_r2 is True or raw.get("review_scope") != "routine"
            or (expected_review_scope is not None and expected_review_scope != "routine")
            or (expected_min_formal_seats is not None and int(expected_min_formal_seats) > 0)):
        return _blk("advisory_only_plan_review_not_permitted", rec_pid)
    if not isinstance(effective_config, Mapping):
        return _blk("effective_policy_required_for_scoped_plan", rec_pid)
    if not _advisory_seats_available(effective_config):
        return _blk("advisory_seats_disabled", rec_pid)
    rec_ws, r_err = validate_raw_write_set(raw.get("write_set"))
    if r_err is not None or not rec_ws:
        return _blk("plan_write_set_mismatch", rec_pid)
    live = resolve_effective_review_scope(effective_config, requested_scope="routine", raw_write_set=rec_ws, project_root=project_root)
    if (live.get("effective_scope") != "routine" or live.get("routine_plan_review_mode") != "advisory_only"
            or int(live.get("plan_min_formal_seats", 2)) != 0):
        return _blk("advisory_only_plan_review_not_permitted", rec_pid)
    if expected_write_set is not None:
        exp_ws, err = validate_raw_write_set(expected_write_set)
        if err is not None or not exp_ws or not {p.casefold() for p in exp_ws}.issubset({p.casefold() for p in rec_ws}):
            return _blk("plan_write_set_mismatch", rec_pid)
    rec_tainted = raw.get("tainted_families")
    if not isinstance(rec_tainted, list) or not rec_tainted or any(not isinstance(f, str) or not f.strip() for f in rec_tainted):
        return _blk("tainted_family_overlap", rec_pid)
    if expected_tainted_families is not None:
        if isinstance(expected_tainted_families, str) or not isinstance(expected_tainted_families, (list, tuple, set, frozenset)):
            return _blk("tainted_family_overlap", rec_pid)
        exp_tf = {str(f).strip().lower() for f in expected_tainted_families if isinstance(f, str) and f.strip()}
        if not exp_tf.issubset({f.strip().lower() for f in rec_tainted}):
            return _blk("tainted_family_overlap", rec_pid)
    if expected_plan_sha256 is not None and raw.get("plan_sha256") != expected_plan_sha256:
        return _blk("stale_plan_sha256", rec_pid)
    if expected_base_commit is not None and raw.get("base_commit") != expected_base_commit:
        return _blk("stale_base_commit", rec_pid)
    adv = raw.get("advisory_seats")
    if not isinstance(adv, list) or not any(
        isinstance(s, Mapping) and s.get("advisory_only") is True and s.get("voting_weight") == 0
        and s.get("verdict") in _CLEAN_ADVISORY_VERDICTS for s in adv
    ):
        return _blk("advisory_only_plan_review_not_approved", rec_pid)
    adv_ledger: Path | None = None
    if project_root is not None:
        proj = Path(project_root).resolve()
        if (fp_blk := _verify_advisory_frozen_plan_binding(proj, effective_config, rec_pid, str(raw.get("plan_sha256") or ""))) is not None:
            return fp_blk
        try:
            adv_ledger = resolve_advisory_ledger_path(proj, ledger_path)
        except PlanCrossReviewEngineError:
            return _blk("plan_ledger_missing_or_unverifiable", rec_pid)
        if (proj_err := validate_gate_project_binding(proj, ledger_path=adv_ledger, receipt_path=receipt_path, require_confined=True)) is not None:
            return _blk(proj_err, rec_pid)
    elif ledger_path is not None:
        raw_l = Path(ledger_path)
        adv_ledger = raw_l if raw_l.name == ADVISORY_APPROVALS_LEDGER_NAME else (raw_l.parent / ADVISORY_APPROVALS_LEDGER_NAME)
    if require_ledger or adv_ledger is not None:
        if adv_ledger is None:
            return _blk("plan_ledger_missing_or_unverifiable", rec_pid)
        if (led_blk := _verify_advisory_ledger_record(adv_ledger, raw, rec_pid, rec_ws)) is not None:
            return led_blk
    return {"ok": True, "code": "ok", "plan_id": rec_pid, "plan_sha256": raw.get("plan_sha256"), "base_commit": raw.get("base_commit"), "receipt_digest": raw.get("receipt_digest")}
