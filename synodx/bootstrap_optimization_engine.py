"""Layer 5: controlled bootstrap optimization engine (L0-L3 orchestration).

Consumes read-only runtime evidence, the WP-T1 lesson/trial store and existing
Layer 1-5 contracts.  Unknown costs and malformed evidence fail closed; it
never imports Layer 6 interface modules.

Observation collectors, holdout verification and cost upper bound estimation
live in ``synodx/telemetry/`` and are re-exported here for compatibility.
"""

from __future__ import annotations

import copy
import hashlib
import math
import re
from collections.abc import Mapping

from .bootstrap_eval_policy import (
    L2_ALLOWED_PARAM_KEYS,
    LESSON_SCHEMA,
    BootstrapPolicyError,
)
from .dispatch_analytics import read_dispatch_telemetry_records
from .layered_config_manager import build_selection_policy_from_effective_config
from .plan_cross_review_engine import check_plan_approval_gate
from .store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    append_observations,
    get_active_l2_trial,
    get_bootstrap_summary,
    mark_evidence_consumed,
    read_bootstrap_ledger,
    reserve_l2_trial_slot,
    settle_l2_trial_slot,
    upsert_lesson,
)
from .store_plan_cross_review import (
    PlanCrossReviewCorruptError,
    load_plan_review_ledger,
)
from .telemetry.bootstrap_cost_upper_bound import (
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
    estimate_predispatch_cost_upper_bound,
)
from .telemetry.bootstrap_holdout_evaluator import (
    _HEX64_RE,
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
from .telemetry.bootstrap_observation_collectors import (
    _SLOW_SPAN_MS,
    _TRACE_SOURCE_FILTER,
    _make_observation,
    _project_id_for_trace,
    _semantic_observations,
    _span_error_code,
    _stable_fingerprint,
    _telemetry_cost,
    _telemetry_tokens,
)
from .telemetry.bootstrap_observation_collectors import (
    _collect_trace_spans as _boc_collect_trace_spans,
)
from .telemetry.bootstrap_observation_collectors import (
    _telemetry_observations as _boc_telemetry_observations,
)
from .telemetry.bootstrap_observation_collectors import (
    _trace_observations as _boc_trace_observations,
)
from .trace_lane_registry import build_trace_timeline


def _telemetry_observations(project_root, diagnostics: list) -> list[dict]:
    return _boc_telemetry_observations(
        project_root, diagnostics,
        read_dispatch_telemetry_records_fn=read_dispatch_telemetry_records)


def _collect_trace_spans(project_root, project_id: str, diagnostics: list) -> list:
    return _boc_collect_trace_spans(
        project_root, project_id, diagnostics,
        build_trace_timeline_fn=build_trace_timeline)


def _trace_observations(project_root, diagnostics: list) -> list[dict]:
    return _boc_trace_observations(
        project_root, diagnostics,
        build_trace_timeline_fn=build_trace_timeline)


def _lesson_group_id(source_kind: str, fingerprint: str) -> str:
    safe_kind = re.sub(r"[^A-Za-z0-9_-]", "_", str(source_kind)) or "source"
    if _HEX64_RE.fullmatch(str(fingerprint or "")):
        suffix = str(fingerprint)[:24].lower()
    else:
        suffix = hashlib.sha256(
            str(fingerprint or "").encode("utf-8")).hexdigest()[:24]
    return f"lesson-{safe_kind}-{suffix}"


def _upsert_draft_lessons(project_root, observations: list, now_ts,
                          diagnostics: list) -> dict:
    grouped = {}
    for item in observations:
        if not isinstance(item, Mapping):
            continue
        source_kind = item.get("source_kind")
        if not isinstance(source_kind, str) or not source_kind.strip():
            continue
        fingerprint = str(item.get("failed_fingerprint") or "")
        group = grouped.setdefault((source_kind, fingerprint), {
            "event_ids": [], "summaries": [], "slice_id": "", "wp_id": ""})
        event_id = item.get("event_id")
        if isinstance(event_id, str) and event_id not in group["event_ids"]:
            group["event_ids"].append(event_id)
        summary = item.get("summary")
        if isinstance(summary, str) and summary and summary not in group["summaries"]:
            group["summaries"].append(summary)
        if not group["slice_id"] and isinstance(item.get("slice_id"), str):
            group["slice_id"] = item.get("slice_id")
        if not group["wp_id"] and isinstance(item.get("wp_id"), str):
            group["wp_id"] = item.get("wp_id")
    if not grouped:
        return {"upserted": 0, "skipped": 0, "lesson_ids": []}
    ledger = read_bootstrap_ledger(project_root)
    existing = ledger.get("lessons") if isinstance(
        ledger.get("lessons"), dict) else {}
    created, skipped = [], 0
    for (source_kind, fingerprint), group in sorted(grouped.items()):
        lesson_id = _lesson_group_id(source_kind, fingerprint)
        current = existing.get(lesson_id)
        if isinstance(current, dict):
            current_state = current.get("state")
            if current_state != "observation":
                skipped += 1
                continue
            previous_ids = current.get("evidence_event_ids")
            if isinstance(previous_ids, list):
                for event_id in previous_ids:
                    if isinstance(event_id, str) and event_id not in group["event_ids"]:
                        group["event_ids"].append(event_id)
        summary = "; ".join(sorted(group["summaries"]))[:500]
        if not summary:
            summary = f"{source_kind} failure pattern"
        lesson = {
            "schema": LESSON_SCHEMA,
            "lesson_id": lesson_id,
            "title": summary[:120],
            "level": "L0",
            "state": "draft",
            "summary": summary,
            "evidence_event_ids": sorted(group["event_ids"]),
            "created_at": "" if now_ts is None else now_ts,
            "updated_at": "" if now_ts is None else now_ts,
        }
        saved = upsert_lesson(project_root, lesson, now_ts=now_ts)
        existing[lesson_id] = saved
        created.append(lesson_id)
    if skipped:
        diagnostics.append({"code": "bootstrap_lesson_existing_state_preserved",
                            "count": skipped})
    return {"upserted": len(created), "skipped": skipped,
            "lesson_ids": created}


def ingest_runtime_observations(project_root, *, now_ts: int | None = None) -> dict:
    """Read three evidence sources and append new deterministic observations."""
    diagnostics = []
    observations = []
    observations.extend(_telemetry_observations(project_root, diagnostics))
    observations.extend(_semantic_observations(project_root, diagnostics))
    observations.extend(_trace_observations(project_root, diagnostics))
    unique, seen = [], set()
    for item in observations:
        event_id = item.get("event_id")
        if event_id in seen:
            continue
        seen.add(event_id)
        unique.append(item)
    new_observations = []
    if unique:
        try:
            existing_seen = set(
                read_bootstrap_ledger(project_root).get("seen_event_ids") or [])
        except BootstrapLedgerCorruptError:
            existing_seen = set()
        new_observations = [
            item for item in unique
            if item.get("event_id") not in existing_seen
        ]
        appended = append_observations(project_root, unique, now_ts=now_ts)
    else:
        summary = get_bootstrap_summary(project_root, now_ts=now_ts)
        appended = {
            "added": 0,
            "skipped_duplicates": 0,
            "total_observations": summary.get("observation_count", 0),
            "ingested_evidence_digest": summary.get("ingested_evidence_digest"),
            "consumed_evidence_digest": summary.get("consumed_evidence_digest"),
        }
    lessons = {"upserted": 0, "skipped": 0, "lesson_ids": []}
    if new_observations:
        lessons = _upsert_draft_lessons(
            project_root, new_observations, now_ts, diagnostics)
    return {
        "schema": "bootstrap-observation-ingest/1",
        **appended,
        "observed_candidates": len(unique),
        "ingested_evidence_digest_updated": bool(appended.get("added", 0) > 0),
        "bootstrap_lessons_upserted": lessons.get("upserted", 0),
        "bootstrap_lesson_ids": list(lessons.get("lesson_ids") or []),
        "diagnostics": diagnostics,
    }


def _config_effective(config_view) -> dict:
    if isinstance(config_view, Mapping):
        effective = config_view.get("effective")
        if isinstance(effective, Mapping):
            return effective
        return config_view
    return {}


def _valid_candidate_params(candidate_params: Mapping) -> bool:
    if "probe_budget_per_dispatch" not in candidate_params:
        return True
    value = candidate_params.get("probe_budget_per_dispatch")
    return type(value) is int and value >= 0


def _built_selection_policy(effective: dict) -> dict | None:
    try:
        rebuilt = build_selection_policy_from_effective_config(effective)
    except (KeyError, ValueError, TypeError):
        return None
    return rebuilt if isinstance(rebuilt, dict) else None


def _l2_skip(config_view, trial_id, status: str, reason=None, extra=None) -> dict:
    result = {
        "applied": False,
        "status": status,
        "trial_id": trial_id,
        "config_view": config_view,
    }
    if reason is not None:
        result["reason"] = reason
    if extra is not None:
        result["estimate"] = extra
    return result


def _special_l2_estimate_skip(estimate: Mapping) -> tuple[str, object] | None:
    if estimate.get("exceeds_token_cap"):
        return ("skipped_prompt_exceeds_token_cap", estimate.get("reason"))
    if estimate.get("unenforced_token_cap"):
        return ("skipped_unenforced_paid_token_cap", estimate.get("reason"))
    return None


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
    del project_root
    gate = check_plan_approval_gate(
        receipt_path=approval_receipt_path, ledger_path=ledger_path,
        plan_id=expected_plan_id,
        expected_plan_sha256=expected_plan_sha256,
        expected_base_commit=expected_base_commit, require_ledger=True)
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
