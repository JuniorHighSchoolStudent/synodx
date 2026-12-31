"""Layer 5: controlled bootstrap optimization engine (L0-L3 orchestration).

Consumes read-only runtime evidence, the WP-T1 lesson/trial store and existing
Layer 1-5 contracts.  Unknown costs and malformed evidence fail closed; it
never imports Layer 6 interface modules.

Observation collectors, holdout verification and cost upper bound estimation
live in ``synodx/telemetry/`` and are re-exported here for compatibility.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from synodx.policy.lifecycle.bootstrap_eval_policy import (
    L2_ALLOWED_PARAM_KEYS,
    BootstrapPolicyError,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate
from synodx.storage.ledgers.store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    get_active_l2_trial,
    get_bootstrap_summary,
    mark_evidence_consumed,
    reserve_l2_trial_slot,
    settle_l2_trial_slot,
)
from synodx.storage.ledgers.store_plan_cross_review import (
    PlanCrossReviewCorruptError,
    load_plan_review_ledger,
)
from synodx.telemetry.bootstrap.bootstrap_cost_upper_bound import (
    estimate_predispatch_cost_upper_bound,
)

from synodx.telemetry.bootstrap.bootstrap_optimization_helpers import (
    _built_selection_policy,
    _config_effective,
    _l2_skip,
    _special_l2_estimate_skip,
    _valid_candidate_params,
    ingest_runtime_observations,
)

from synodx.telemetry.bootstrap import (
    bootstrap_optimization_helpers as _bootstrap_optimization_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def prepare_dispatch_l2_trial_snapshot(
    project_root, config_view: dict, *, pricing_table: dict | None = None,
    candidate_models: list[dict] | None = None, now_ts: int | None = None,
    prompt_bytes: int | None = None,
    executor_enforces_token_cap: bool | None = None,
) -> dict:
    """Reserve one L2 trial slot and freeze a trial config view or baseline."""
    base_config = dict(config_view) if isinstance(config_view, Mapping) else {}
    try:
        trial = get_active_l2_trial(project_root)
    except BootstrapLedgerCorruptError as error:
        return _l2_skip(
            config_view, None, "skipped_ledger_corrupt",
            getattr(error, "code", "bootstrap_ledger_corrupt"))
    if trial is None:
        return _l2_skip(config_view, None, "no_active_trial")
    trial_id = trial.get("trial_id")
    effective = copy.deepcopy(_config_effective(config_view))
    candidate_params = trial.get("candidate_params") if isinstance(
        trial.get("candidate_params"), Mapping) else {}
    if not _valid_candidate_params(candidate_params):
        return _l2_skip(
            config_view, trial_id, "skipped_invalid_probe_budget",
            "invalid_probe_budget_per_dispatch")
    for key in L2_ALLOWED_PARAM_KEYS:
        if key in candidate_params:
            effective[key] = copy.deepcopy(candidate_params[key])
    rebuilt = _built_selection_policy(effective)
    if rebuilt is None:
        return _l2_skip(
            config_view, trial_id, "skipped_invalid_effective_config",
            "invalid_trial_selection_policy")
    estimate = estimate_predispatch_cost_upper_bound(
        effective, trial, pricing_table=pricing_table,
        candidate_models=candidate_models, prompt_bytes=prompt_bytes,
        executor_enforces_token_cap=executor_enforces_token_cap)
    special = _special_l2_estimate_skip(estimate)
    if special is not None:
        return _l2_skip(config_view, trial_id, special[0], special[1], estimate)
    if not estimate.get("known"):
        return _l2_skip(
            config_view, trial_id, "skipped_unknown_cost_upper_bound",
            estimate.get("reason"), estimate)
    reserved_cost = estimate.get("reserved_cost")
    if estimate.get("exceeds_sample_cap") or reserved_cost is None:
        return _l2_skip(
            config_view, trial_id, "skipped_exceeds_sample_cap",
            estimate.get("reason"), estimate)
    reserved_cost = float(reserved_cost)
    if not math.isfinite(reserved_cost) or reserved_cost <= 0:
        return _l2_skip(
            config_view, trial_id, "skipped_unknown_cost_upper_bound",
            "unknown_predispatch_cost_upper_bound", estimate)
    reservation = reserve_l2_trial_slot(
        project_root, trial_id, reserved_cost=reserved_cost, now_ts=now_ts)
    if not reservation.get("reserved"):
        return _l2_skip(
            config_view, trial_id, "skipped_reservation_rejected",
            reservation.get("reason"), {"estimate": estimate,
                                        "reservation": reservation})
    trial_config = {
        **base_config,
        "effective": effective,
        "selection_policy": rebuilt,
    }
    receipt_info = {
        "trial_id": trial_id,
        "reservation_id": reservation.get("reservation_id"),
        "reserved_cost": reserved_cost,
        "computed_upper_bound": estimate.get("computed_upper_bound"),
        "max_cost_per_sample": float(trial.get("max_cost_per_sample")),
        "max_tokens_per_sample": trial.get("max_tokens_per_sample"),
        "output_tokens_cap": estimate.get("output_tokens_cap"),
        "applied_param_keys": sorted(
            key for key in L2_ALLOWED_PARAM_KEYS if key in candidate_params),
    }
    return {
        "applied": True,
        "status": "applied",
        "trial_id": trial_id,
        "reservation_id": reservation.get("reservation_id"),
        "reserved_cost": reserved_cost,
        "output_tokens_cap": estimate.get("output_tokens_cap"),
        "config_view": trial_config,
        "effective": effective,
        "receipt_info": receipt_info,
        "settled": False,
    }


def settle_dispatch_l2_trial_snapshot(
    project_root, snapshot: dict, *, actual_cost: float | None,
    regressed: bool = False, now_ts: int | None = None,
) -> dict | None:
    """Atomically settle a previously applied L2 snapshot (idempotent)."""
    if not isinstance(snapshot, Mapping) or snapshot.get("applied") is not True:
        return None
    if snapshot.get("settled") is True:
        return None
    trial_id = snapshot.get("trial_id")
    reservation_id = snapshot.get("reservation_id")
    if not isinstance(trial_id, str) or not isinstance(reservation_id, str):
        return None
    try:
        result = settle_l2_trial_slot(
            project_root, trial_id, reservation_id, actual_cost=actual_cost,
            regressed=bool(regressed), now_ts=now_ts)
    except BootstrapPolicyError as error:
        if getattr(error, "code", None) == "unknown_reservation_id":
            if isinstance(snapshot, dict):
                snapshot["settled"] = True
            return None
        raise
    if isinstance(snapshot, dict):
        snapshot["settled"] = True
        snapshot["settlement"] = {
            key: result.get(key) for key in (
                "settled", "cost_accounting", "charged_cost", "actual_cost",
                "samples_used", "budget_used", "regressions", "status",
                "should_stop", "stop_reasons")
        }
    return result


def _normalize_rel_posix(value) -> str | None:
    if not isinstance(value, str):
        return None
    rel = value.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or ":" in rel:
        return None
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return rel


def propose_l3_evolution(
    project_root, *, target_paths: list[str], approval_receipt_path,
    ledger_path, expected_plan_id: str, expected_plan_sha256: str,
    expected_base_commit: str,
) -> dict:
    """Gate L3 source evolution proposals on approved plan write_set."""
    gate = check_plan_approval_gate(
        receipt_path=approval_receipt_path, ledger_path=ledger_path,
        plan_id=expected_plan_id,
        expected_plan_sha256=expected_plan_sha256,
        expected_base_commit=expected_base_commit, require_ledger=True,
        expected_review_scope="major",
        expected_audit_role_min_tiers={"REVIEW": "tier_s1", "SUP": "tier_s1"},
        expected_require_r2=True,
        expected_min_formal_seats=2,
        project_root=project_root,
    )
    if not isinstance(gate, dict) or gate.get("ok") is not True:
        code = gate.get("code") if isinstance(gate, dict) else None
        reason = gate.get("reason") if isinstance(gate, dict) else None
        return {
            "allowed": False,
            "code": code or "plan_approval_blocked",
            "reason": reason,
            "gate": gate,
        }
    if not isinstance(target_paths, (list, tuple)) or not target_paths:
        return {
            "allowed": False,
            "code": "l3_target_paths_empty",
            "outside_paths": [],
        }
    try:
        ledger = load_plan_review_ledger(ledger_path)
    except (PlanCrossReviewCorruptError, OSError, ValueError) as error:
        return {
            "allowed": False,
            "code": "l3_plan_ledger_unreadable",
            "reason": type(error).__name__,
        }
    plans = ledger.get("plans") if isinstance(ledger, Mapping) else None
    plan = plans.get(expected_plan_id) if isinstance(plans, Mapping) else None
    anchor = plan.get("anchor") if isinstance(plan, Mapping) else None
    raw_write_set = anchor.get("write_set") if isinstance(anchor, Mapping) else None
    approved = set()
    for item in raw_write_set if isinstance(raw_write_set, list) else []:
        rel = _normalize_rel_posix(item)
        if rel is not None:
            approved.add(rel)
    normalized, outside, seen = [], [], set()
    for item in target_paths:
        rel = _normalize_rel_posix(item)
        if rel is None:
            label = str(item)
            if label not in outside:
                outside.append(label)
            continue
        if rel not in seen:
            seen.add(rel)
            normalized.append(rel)
        if rel not in approved and rel not in outside:
            outside.append(rel)
    if outside:
        return {
            "allowed": False,
            "code": "l3_target_outside_approved_write_set",
            "outside_paths": outside,
            "plan_id": expected_plan_id,
        }
    return {
        "allowed": True,
        "code": "ok",
        "plan_id": expected_plan_id,
        "target_paths": normalized,
        "approved_write_set": sorted(approved),
        "gate": gate,
    }


def build_hub_bootstrap_job_descriptor(
    project_root, *, now_ts: int | None = None,
) -> dict:
    """Return the low-priority hub descriptor with a zero-idle guard."""
    try:
        summary = get_bootstrap_summary(project_root, now_ts=now_ts)
    except BootstrapLedgerCorruptError:
        return {
            "job_kind": "bootstrap_eval_cycle",
            "should_run": False,
            "ingested_evidence_digest": None,
            "consumed_evidence_digest": None,
            "reason": "ledger_corrupt",
        }
    ingested = summary.get("ingested_evidence_digest")
    consumed = summary.get("consumed_evidence_digest")
    should_run = bool(
        isinstance(ingested, str) and ingested and ingested != consumed)
    return {
        "job_kind": "bootstrap_eval_cycle",
        "should_run": should_run,
        "ingested_evidence_digest": ingested,
        "consumed_evidence_digest": consumed,
        "reason": "pending_new_evidence" if should_run else "no_new_evidence",
    }


def mark_bootstrap_evidence_consumed(
    project_root, digest: str, *, now_ts: int | None = None,
) -> dict:
    """Mark the ingested evidence digest as consumed."""
    return mark_evidence_consumed(project_root, digest, now_ts=now_ts)


from synodx.telemetry.bootstrap.bootstrap_cost_upper_bound import (
    _PRICING_KEYS,
    _candidate_model,
    _candidate_pool,
    _candidate_worst_cost,
    _explicit_free_cost,
    _extract_cost_context,
    _policy_views,
    _pricing_entry_like,
    _prompt_exceeds_cap_bound,
    _resolve_candidate_rates,
    _unenforced_token_cap_bound,
    _unknown_upper_bound,
    _valid_max_rates,
    _validated_prompt_bytes,
)
from synodx.telemetry.bootstrap.bootstrap_holdout_evaluator import (
    _build_holdout_spec,
    _evaluator_material_digests,
    _load_dispatch_receipt,
    _normalize_digest,
    _pick_field,
    _precheck_improver_receipt_reuse,
    _read_bytes,
    _read_json_file,
    _receipt_family,
    _validate_bound_artifacts,
    run_offline_holdout_eval,
)
from synodx.telemetry.bootstrap.bootstrap_observation_collectors import (
    _SLOW_SPAN_MS,
    _TRACE_SOURCE_FILTER,
    _make_observation,
    _project_id_for_trace,
    _span_error_code,
    _stable_fingerprint,
    _telemetry_cost,
    _telemetry_tokens,
)


install_facade_bridge(__name__, (_bootstrap_optimization_helpers,))
