"""Extracted submodule ``bootstrap_optimization_helpers`` from ``bootstrap_optimization_engine.py``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from synodx.policy.lifecycle.bootstrap_eval_policy import LESSON_SCHEMA
from synodx.storage.analytics.dispatch_analytics import read_dispatch_telemetry_records
from synodx.policy.config.layered_config_manager import build_selection_policy_from_effective_config
from synodx.storage.ledgers.store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    append_observations,
    get_bootstrap_summary,
    read_bootstrap_ledger,
    upsert_lesson,
)
from synodx.telemetry.bootstrap.bootstrap_holdout_evaluator import _HEX64_RE
from synodx.telemetry.bootstrap.bootstrap_observation_collectors import (
    _semantic_observations,
    _collect_trace_spans as _boc_collect_trace_spans,
    _telemetry_observations as _boc_telemetry_observations,
    _trace_observations as _boc_trace_observations,
)
from synodx.telemetry.trace.trace_lane_registry import build_trace_timeline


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
