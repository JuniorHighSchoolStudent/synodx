"""Layer 4: plan-review seat metadata enrichment, honest effort resolution, and summary assembly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint,
    match_executor_profile,
    resolve_entry_for_mode,
)
from synodx.policy.allocator.allocator_shortage_policy import P1_OBJECTIVE_POLICY_KEYS
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA,
    parse_plan_r1_reply,
)
from synodx.policy.routing.selection_audit_and_roles import (
    VALID_EFFORT_LEVELS,
    normalize_audit_capability_policy,
    resolve_honest_audit_effort,
)
from synodx.runtime.evidence.capability_evidence_ledger import read_valid_evidence
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json


def _model_supported_efforts(scanned_models, pool: str, model: str) -> list[str]:
    for row in scanned_models or ():
        if not isinstance(row, Mapping):
            continue
        r_pool = str(row.get("pool") or row.get("backend_pool_id") or "").strip()
        r_model = str(row.get("model_id") or row.get("model") or "").strip()
        if r_pool != pool or r_model != model:
            continue
        raw = row.get("supported_efforts")
        if not isinstance(raw, (list, tuple)):
            return []
        out, seen = [], set()
        for item in raw:
            level = item.strip().lower() if isinstance(item, str) else ""
            if level in VALID_EFFORT_LEVELS and level not in seen:
                seen.add(level)
                out.append(level)
        return out
    return []


def enrich_plan_seat_metadata(
    seat: Mapping, *, scanned_models=None, selection: Mapping | None = None,
    assigned_candidate: Mapping | None = None,
) -> dict:
    """Attach scanned supported_efforts and Scheduler-anchored quota_origin/quota_exhausted."""
    out = dict(seat)
    pool, model = str(out.get("pool") or "").strip(), str(out.get("model") or "").strip()
    out["supported_efforts"] = _model_supported_efforts(scanned_models, pool, model)
    cand = assigned_candidate if isinstance(assigned_candidate, Mapping) else None
    if cand is None and isinstance(selection, Mapping):
        alloc = selection.get("allocation") if isinstance(selection.get("allocation"), Mapping) else {}
        if out.get("is_advisory"):
            for item in alloc.get("advisory_assignments") or ():
                if (isinstance(item, Mapping)
                        and str(item.get("role") or "").strip() == str(out.get("seat") or "").strip()
                        and str(item.get("backend_pool_id") or item.get("pool") or "").strip() == pool
                        and str(item.get("model_id") or item.get("model") or "").strip() == model):
                    cand = item
                    break
        else:
            raw_cand = (alloc.get("audit_assignments") or {}).get(out.get("seat"))
            if isinstance(raw_cand, Mapping):
                cand = raw_cand
    if isinstance(cand, Mapping):
        if isinstance(cand.get("quota_origin"), str) and cand["quota_origin"].strip():
            out["quota_origin"] = cand["quota_origin"].strip()
        if type(cand.get("quota_exhausted")) is bool:
            out["quota_exhausted"] = cand["quota_exhausted"]
    return out


def executor_has_effort_slot(runnable: Mapping) -> bool:
    """Return True only when `{effort}` appears in argv_template or string env values."""
    if not isinstance(runnable, Mapping):
        return False
    argv = runnable.get("argv_template")
    if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)):
        if any(isinstance(tok, str) and "{effort}" in tok for tok in argv):
            return True
    env = runnable.get("env")
    return isinstance(env, Mapping) and any(isinstance(val, str) and "{effort}" in val for val in env.values())


def _with_effort_fields(entry: Mapping, effort: str | None) -> dict:
    updated = dict(entry)
    if effort is None:
        updated.pop("resolved_effort", None)
        updated.pop("frozen_effort", None)
    else:
        updated["resolved_effort"] = effort
        updated["frozen_effort"] = effort
    raw_mo = updated.get("mode_overrides")
    if isinstance(raw_mo, Mapping) and isinstance(raw_mo.get("ask"), Mapping):
        ask_ov = dict(raw_mo["ask"])
        if effort is None:
            ask_ov.pop("resolved_effort", None)
            ask_ov.pop("frozen_effort", None)
        else:
            ask_ov["resolved_effort"] = effort
            ask_ov["frozen_effort"] = effort
        updated["mode_overrides"] = {**raw_mo, "ask": ask_ov}
    return updated


def project_executors_for_plan_effort(
    executors: Sequence[Mapping], *, scanned_models=None,
    audit_policy: Mapping | None = None, audit_purpose: str = "plan_review",
) -> list[dict]:
    """Project ask executors with declared purpose effort so selection, probing and execution share one fingerprint."""
    raw_list = [dict(e) for e in (executors or ()) if isinstance(e, Mapping)]
    override = normalize_audit_capability_policy(audit_policy)["audit_purpose_effort_overrides"].get(audit_purpose)
    if not override or not raw_list or not scanned_models:
        return raw_list
    projected: list[dict] = []
    projected_exact: set[tuple[str, str]] = set()
    for row in scanned_models:
        if not isinstance(row, Mapping):
            continue
        pool = str(row.get("pool") or row.get("backend_pool_id") or "").strip()
        model = str(row.get("model_id") or row.get("model") or "").strip()
        if not pool or not model or (pool, model) in projected_exact:
            continue
        efforts = _model_supported_efforts([row], pool, model)
        if override not in efforts:
            continue
        entry = match_executor_profile(raw_list, pool, model, mode="ask")
        view = resolve_entry_for_mode(entry, "ask") if entry is not None else None
        if view is None or view.get("declared_readonly") is not True or not executor_has_effort_slot(view):
            continue
        cloned = _with_effort_fields(entry, override)
        cloned["model_id"] = model
        projected.append(cloned)
        projected_exact.add((pool, model))
    if not projected:
        return raw_list
    kept = [
        item for item in raw_list
        if (str(item.get("pool") or "").strip(), str(item.get("model_id") or "").strip()) not in projected_exact
    ]
    return [*projected, *kept]


def resolve_seat_runnable_effort(
    runnable: Mapping, seat: Mapping, audit_policy: Mapping | None = None, *,
    audit_purpose: str = "plan_review", project_root: Path | None = None,
    now_ts: int | None = None, valid_evidence: Mapping | None = None,
    raw_entry: Mapping | None = None,
) -> tuple[dict, str | None, str]:
    """Apply honest effort override via resolved_effort/frozen_effort with slot & fingerprint guards."""
    base = dict(runnable)
    effort, reason = resolve_honest_audit_effort(
        audit_purpose, supported_efforts=seat.get("supported_efforts"), audit_policy=audit_policy,
    )
    if effort is None:
        return _with_effort_fields(base, None), None, reason
    if not executor_has_effort_slot(base):
        return _with_effort_fields(base, None), None, "executor_effort_slot_missing"
    overridden = _with_effort_fields(base, effort)
    fp_source = raw_entry if isinstance(raw_entry, Mapping) else base
    base_fp = compute_executor_fingerprint(_with_effort_fields(fp_source, None), mode="ask")
    new_fp = compute_executor_fingerprint(_with_effort_fields(fp_source, effort), mode="ask")
    if new_fp != base_fp and (valid_evidence is not None or project_root is not None):
        ev_map = valid_evidence if valid_evidence is not None else read_valid_evidence(project_root, now_ts=now_ts)
        key = (seat["pool"], seat["model"], "verified_readonly_invocation")
        row = ev_map.get(key) if isinstance(ev_map, Mapping) else None
        pinned_fp = row.get("executor_fingerprint") if isinstance(row, Mapping) else None
        if not pinned_fp or pinned_fp != new_fp:
            return _with_effort_fields(base, None), None, "purpose_override_fingerprint_unverified"
    return overridden, effort, "purpose_override_applied"


def build_automated_review_summary(
    *, project_id: str, pid: str, effective_mode: str, plan_sha: str, resolved_base: str,
    plan_rel: str | None, frozen_file: Path, target_ledger: Path, target_receipt: Path,
    tainted: list[str], priors: dict, quorum: Mapping, sealed: Mapping,
    r1_subs: Sequence[Mapping], r2_subs: Sequence[Mapping], adv_subs: Sequence[Mapping],
    finalized: Mapping, prefix_cache_sha256: str | None = None,
    seat_run_metadata: Mapping[str, Mapping] | None = None,
) -> dict:
    approved = finalized["state"] == "approved" and finalized.get("receipt") is not None
    sr = quorum.get("scope_resolution") if isinstance(quorum.get("scope_resolution"), Mapping) else {}
    tiers = dict(sr.get("effective_audit_role_min_tiers") or {"REVIEW": "tier_s1", "SUP": "tier_s1"})
    meta_map = seat_run_metadata if isinstance(seat_run_metadata, Mapping) else {}

    def _seat_row(seat: Mapping) -> dict:
        row = {"seat": seat["seat"], "pool": seat["pool"], "model": seat["model"], "origin_family": seat["origin_family"]}
        extra = meta_map.get(seat["seat"]) if isinstance(meta_map.get(seat["seat"]), Mapping) else {}
        for key in ("quota_origin", "reasoning_effort", "effort_resolution_reason"):
            val = extra.get(key) if key in extra else seat.get(key)
            if isinstance(val, str) and val.strip():
                row[key] = val.strip()
        return row

    summary = {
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
        "formal_seats": [_seat_row(s) for s in quorum["formal_seats"]],
        "advisory_seats": [_seat_row(s) for s in quorum["advisory_seats"]],
        "r1_bundle_sha256": sealed["r1_bundle_sha256"],
        "r1_verdicts": {s["seat"]: s["verdict"] for s in r1_subs},
        "r2_verdicts": {s["seat"]: s["verdict"] for s in r2_subs},
        "advisory_verdicts": {s["seat"]: s["verdict"] for s in adv_subs},
        "convergence": finalized["convergence"], "approval_receipt": finalized["receipt"],
    }
    if isinstance(prefix_cache_sha256, str) and prefix_cache_sha256.strip():
        summary["prefix_cache_sha256"] = prefix_cache_sha256.strip()
    return summary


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


def finalize_and_emit_plan_summary(artifact_dir: Path, *, emit_fn, **kwargs) -> dict:
    """Emit final plan-review progress, attach stall metadata, and write summary receipt."""
    finalized = kwargs["finalized"]
    emit_fn(
        f"finalized plan_id={kwargs['pid']} state={finalized['state']} "
        f"open_blockers={finalized['convergence'].get('open_blocker_ids')} approved={finalized['state'] == 'approved'}"
    )
    summary_doc = build_automated_review_summary(**kwargs)
    if isinstance(finalized.get("stall_evaluation"), Mapping):
        summary_doc["stall_evaluation"] = dict(finalized["stall_evaluation"])
        summary_doc["stall_escalation_action"] = str(finalized["stall_evaluation"].get("stall_escalation_action") or "continue")
    atomic_write_json(artifact_dir / "automated-plan-review-receipt.json", summary_doc, prefix=".auto-plan-rev-")
    return summary_doc


def build_r2_sub_payload(
    seat: Mapping, parsed: Mapping, plan_sha256: str, r1_bundle_sha256: str, *, replacement: bool = False,
) -> dict:
    """Assemble one canonical Round 2 cross-review submission payload."""
    payload = {
        "seat": seat["seat"], "origin_family": seat["origin_family"],
        "actor_id": seat.get("actor_id") or f"{seat['pool']}:{seat['model']}",
        "capability_tier": seat["capability_tier"], "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "plan_sha256": plan_sha256, "r1_bundle_sha256": r1_bundle_sha256,
        "verdict": parsed["verdict"], "summary": parsed["summary"],
        "cross_examinations": parsed["cross_examinations"],
        "retracted_finding_ids": list(parsed["retracted_finding_ids"]), "new_findings": parsed["new_findings"],
    }
    if replacement:
        payload["replacement"] = True
    return payload


def resolve_advisory_supersedes_bridge(
    root: Path, *, supersedes: str | None, formal_ledger: Path, ledger_path: Path | None,
    global_config_path: Path | None, project_config_path: Path | None,
) -> dict | None:
    """Resolve an advisory-only prior plan when upgrading via supersedes into formal review."""
    if supersedes is None:
        return None
    if formal_ledger.is_file():
        from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
        if supersedes in (load_plan_review_ledger(formal_ledger).get("plans") or {}):
            return None
    from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import (
        load_advisory_plan_ledger, resolve_advisory_ledger_path,
    )
    adv_ledger = resolve_advisory_ledger_path(root, ledger_path)
    if not adv_ledger.is_file():
        return None
    adv_doc = load_advisory_plan_ledger(adv_ledger)
    prior = (adv_doc.get("plans") or {}).get(supersedes)
    if not isinstance(prior, Mapping):
        return None
    if prior.get("state") == "superseded" or prior.get("superseded_by") is not None:
        raise PlanCrossReviewEngineError("plan_already_superseded", supersedes)
    from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import _read_project_stall_config
    from synodx.policy.plan_review.plan_review_stall import evaluate_plan_stall_blocked, format_stall_escalation_message
    _eff, _exp_r, live_r = _read_project_stall_config(root, project_config_path=project_config_path, global_config_path=global_config_path)
    gate = evaluate_plan_stall_blocked(adv_doc["plans"], supersedes, live_rounds=live_r)
    if gate["blocked"]:
        raise PlanCrossReviewEngineError("plan_review_stall_escalation_required", format_stall_escalation_message(supersedes, gate))
    return {"adv_ledger": adv_ledger, "live_rounds": live_r, "prior_ctx": {
        "prior_plan_id": supersedes, "prior_state": prior.get("state"),
        "open_blocker_ids": list(prior.get("open_blocker_ids") or ()),
        "prior_findings": list(prior.get("advisory_findings") or ()),
    }}


def load_plan_review_cost_context(root: Path, effective: Mapping) -> dict:
    """Load historical pool usage, audit deficits, and P1 cost-tolerance controls."""
    from synodx.storage.ledgers.store_project_capability_matrix import (
        ProjectCapabilityMatrixError, load_project_capability_matrix,
        load_project_pool_deficits, resolve_project_matrix_path,
    )
    prior_exec: dict[str, int] = {}
    prior_audit: dict[str, int] = {}
    deficits: dict[str, dict] = {}
    try:
        if resolve_project_matrix_path(root).is_file():
            doc = load_project_capability_matrix(root) or {}
            for pool, row in (doc.get("historical_dispatches") or {}).items():
                if not isinstance(row, Mapping):
                    continue
                ex, au = row.get("exec"), row.get("audit")
                if type(ex) is int and ex > 0:
                    prior_exec[str(pool)] = ex
                if type(au) is int and au > 0:
                    prior_audit[str(pool)] = au
            deficits = load_project_pool_deficits(root, kind="audit")
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        pass
    p1_kw = {k: effective[k] for k in P1_OBJECTIVE_POLICY_KEYS if k in effective}
    return {
        "prior_pool_usage": prior_exec or None,
        "prior_audit_usage": prior_audit or None,
        "prior_audit_deficits": deficits,
        **p1_kw,
    }


def extract_plan_reply_audit_verdict(reply_text: str, *, seat: str, is_advisory: bool = False) -> str | None:
    """Best-effort parse of R1/R2 reply verdict for dispatch telemetry accounting."""
    if not isinstance(reply_text, str) or not reply_text.strip():
        return None
    try:
        parsed = parse_plan_r1_reply(reply_text, seat=seat, is_advisory=is_advisory)
        verdict = parsed.get("verdict")
        if isinstance(verdict, str) and verdict.strip():
            return verdict.strip()
    except Exception:
        pass
    import json
    start, end = reply_text.find("{"), reply_text.rfind("}")
    if 0 <= start < end:
        try:
            obj = json.loads(reply_text[start:end + 1])
            raw = obj.get("verdict") if isinstance(obj, Mapping) else None
            if isinstance(raw, str) and raw.strip() in ("PASS", "CHANGES_REQUESTED", "CLEAR", "ADVISORY_NOTES"):
                return raw.strip()
        except Exception:
            return None
    return None


def mark_advisory_plan_superseded(adv_ledger: Path, supersedes: str, *, new_pid: str, ts: int) -> None:
    """Mark an advisory-ledger prior plan superseded atomically without altering its frozen artifacts."""
    from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import load_advisory_plan_ledger
    from synodx.storage.ledgers.store_locked_json import locked_file
    with locked_file(adv_ledger, lock_error_factory=lambda: PlanCrossReviewEngineError("plan_ledger_lock_failed")):
        doc = load_advisory_plan_ledger(adv_ledger)
        prior = (doc.get("plans") or {}).get(supersedes)
        if not isinstance(prior, dict):
            raise PlanCrossReviewEngineError("supersedes_plan_not_found", supersedes)
        if prior.get("state") == "superseded" or prior.get("superseded_by") is not None:
            raise PlanCrossReviewEngineError("plan_already_superseded", supersedes)
        prior["state"], prior["superseded_by"], prior["superseded_at"] = "superseded", new_pid, ts
        atomic_write_json(adv_ledger, doc)
