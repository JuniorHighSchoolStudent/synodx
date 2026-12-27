"""Extracted submodule ``trace_plan_ledger_spans`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from synodx.storage.ledgers.store_plan_cross_review import PLAN_LEDGER_SCHEMA
from synodx.policy.trace.trace_unified_helpers import _number, _text, _valid_ms

from synodx.telemetry.trace.trace_lane_constants import (
    _PLAN_STATE_STATUS,
    _PLAN_TS_FIELDS,
    _PLAN_VERDICT_STATUS,
    _apply_advisory_span_fields,
    _semantic_role_label,
)
from synodx.telemetry.trace.trace_semantic_titles import _enrich_span_semantics
from synodx.telemetry.trace.trace_manifest_text_parsers import _read_json_file
from synodx.telemetry.trace.trace_review_targets import plan_sha256
from synodx.telemetry.trace.trace_plan_ledger_ingest import (
    _append_plan_warning,
    _collect_request_dirs,
    _ingest_plan_ledger,
    _plan_duration_ms,
    _plan_match_digests,
    _plan_state_priority,
    _receipt_plan_sha,
    plan_activity_ms,
)


def _finalize_merged_ledger(collected: dict, diagnostics: dict,
                            source_files: list, *, complete_scan: bool,
                            truncated: bool, scanned_dirs: int,
                            total_request_dirs: int) -> dict:
    entries = []
    versions: dict[str, list] = {}
    primary_keys = set()
    for (plan_id, sha), info in collected.items():
        entry = info["entry"]
        if sha and not _text(entry.get("plan_sha256")):
            entry["plan_sha256"] = sha
        entries.append(entry)
        versions.setdefault(plan_id, []).append(entry)
        if info["primary"]:
            primary_keys.add((plan_id, sha))
    entries.sort(key=lambda item: (
        str(item.get("plan_id") or ""), plan_sha256(item)))
    conflicting = []
    for plan_id in sorted(versions):
        plan_entries = sorted(
            versions[plan_id], key=lambda item: plan_sha256(item))
        versions[plan_id] = plan_entries
        shas = sorted({plan_sha256(item) for item in plan_entries})
        if len(shas) > 1:
            conflicting.append(plan_id)
            diagnostics["version_conflicts"].append({
                "code": "plan_id_version_conflict",
                "plan_id": plan_id,
                "plan_sha256s": shas,
            })
    warnings = diagnostics["warnings"]
    if conflicting and "plan_id_version_conflict" not in warnings:
        warnings.append("plan_id_version_conflict")
    plans = {}
    for plan_id in sorted(versions):
        plan_entries = versions[plan_id]
        primary_entries = [
            entry for entry in plan_entries
            if (plan_id, plan_sha256(entry)) in primary_keys
        ]
        pool = primary_entries or plan_entries
        plans[plan_id] = max(pool, key=lambda entry: (
            _plan_state_priority(entry), plan_activity_ms(entry),
            plan_sha256(entry)))
    diagnostics["truncated"] = bool(truncated)
    if truncated:
        _append_plan_warning(diagnostics, "plan_ledger_scan_truncated")
    has_anomaly = (
        diagnostics["corrupt"] > 0
        or diagnostics["unreadable"] > 0
        or bool(diagnostics["unsafe_paths"])
    )
    if has_anomaly:
        _append_plan_warning(diagnostics, "plan_ledger_scan_incomplete")
    return {
        "schema": PLAN_LEDGER_SCHEMA,
        "plans": plans,
        "entries": entries,
        "versions_by_plan_id": versions,
        "conflicting_plan_ids": conflicting,
        "complete_scan": complete_scan,
        "scanned_dirs": scanned_dirs,
        "total_request_dirs": total_request_dirs,
        "source_files": list(source_files),
        "diagnostics": diagnostics,
    }


def load_merged_plan_review_ledger(
    project_root, *, primary_ledger_path=None, batch_size: int = 32,
    max_total_dirs: int = 512,
) -> dict:
    """Merge primary and request-directory plan ledgers with strict receipts."""
    root_real = Path(project_root).resolve(strict=True)
    diagnostics = {
        "corrupt": 0, "unreadable": 0, "unsafe_paths": [],
        "receipt_mismatches": [], "version_conflicts": [],
        "truncated": False, "warnings": [],
    }
    source_files: list[str] = []
    collected: dict = {}
    dirs = _collect_request_dirs(root_real, diagnostics)
    total = len(dirs)
    max_dirs = max(0, int(max_total_dirs))
    batch = max(1, int(batch_size))
    limit_dirs = min(total, max_dirs)
    truncated = total > max_dirs
    scanned = 0
    for start in range(0, limit_dirs, batch):
        for index in range(start, min(start + batch, limit_dirs)):
            _name, resolved = dirs[index]
            scanned += 1
            ledger_path = resolved / "plan-review-ledger.json"
            payload = _read_json_file(
                ledger_path, root_real, diagnostics, source_files,
                require_dict=True)
            if payload is None:
                continue
            receipt_path = resolved / "plan-approval-receipt.json"
            receipt = _read_json_file(
                receipt_path, root_real, diagnostics, source_files)
            _ingest_plan_ledger(
                payload, str(ledger_path), is_primary=False,
                receipt=receipt, receipt_origin=str(receipt_path),
                diagnostics=diagnostics, collected=collected)
    if primary_ledger_path is not None:
        primary_path = Path(primary_ledger_path)
        payload = _read_json_file(
            primary_path, None, diagnostics, source_files, require_dict=True)
        if payload is not None:
            receipt_path = primary_path.parent / "plan-approval-receipt.json"
            receipt = _read_json_file(
                receipt_path, None, diagnostics, source_files)
            _ingest_plan_ledger(
                payload, str(primary_path), is_primary=True,
                receipt=receipt, receipt_origin=str(receipt_path),
                diagnostics=diagnostics, collected=collected)
    complete_scan = (
        total <= max_dirs
        and diagnostics["corrupt"] == 0
        and diagnostics["unreadable"] == 0
        and len(diagnostics["unsafe_paths"]) == 0
    )
    return _finalize_merged_ledger(
        collected, diagnostics, source_files, complete_scan=complete_scan,
        truncated=truncated, scanned_dirs=scanned,
        total_request_dirs=total)


def _plan_ts_ms(record: Mapping) -> int | float:
    if "ts_ms" in record:
        return _valid_ms(record.get("ts_ms"))
    for key in _PLAN_TS_FIELDS:
        value = record.get(key)
        if value is not None and _number(value) and float(value) >= 0:
            return float(value) * 1000.0
    return 0


def _plan_evidence_version(record: Mapping, state: str) -> str:
    anchor = record.get("anchor")
    anchor_sha = anchor.get("plan_sha256") if isinstance(anchor, Mapping) else None
    return (
        _text(record.get("r1_bundle_sha256"))
        or _text(record.get("plan_sha256"))
        or _text(anchor_sha)
        or f"state:{state}"
    )


def _plan_trigger_eligible(record: Mapping, plan_id: str,
                           plan_sha: str) -> bool:
    state = _text(record.get("state")) or ""
    if state != "approved":
        return False
    finalized = record.get("finalized_at")
    if not (_number(finalized) and float(finalized) >= 0):
        return False
    if record.get("approval_receipt_mismatch"):
        return False
    receipt = record.get("approval_receipt")
    if receipt is None:
        return True
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("status") != "approved":
        return False
    if _text(receipt.get("plan_id")) != plan_id:
        return False
    return bool(plan_sha) and _receipt_plan_sha(receipt) == plan_sha


def _plan_root_span(plan_id: str, record: Mapping, visibility: Mapping,
                    context: Mapping, span_key: str | None = None) -> dict:
    state = _text(record.get("state")) or _text(visibility.get("state")) or "unknown"
    key = span_key or plan_id
    sha = plan_sha256(record)
    finalized = record.get("finalized_at")
    finalized_at = (
        float(finalized)
        if _number(finalized) and float(finalized) >= 0 else None
    )
    span = {
        "span_id": f"plan:{key}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "task_id": _text(record.get("task_id")),
        "stage_id": _text(record.get("stage_id")),
        "topology_node_id": _text(record.get("topology_node_id")),
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"Plan {plan_id} ({state})",
        "status": _PLAN_STATE_STATUS.get(state, "unknown"),
        "ts_ms": _plan_ts_ms(record),
        "duration_ms": _plan_duration_ms(record),
        "plan_id": plan_id,
        "raw_detail": {
            "is_plan_root": True,
            "plan_id": plan_id,
            "plan_state": state,
            "plan_sha256": sha,
            "finalized_at": finalized_at,
            "trigger_eligible": _plan_trigger_eligible(record, plan_id, sha),
            "plan_match_digests": sorted(_plan_match_digests(record)),
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    if finalized_at is not None:
        span["finished_ts_ms"] = finalized_at * 1000.0
    for field in ("slice_id", "wp_id"):
        text = _text(record.get(field))
        if text is not None:
            span[field] = text
    return _enrich_span_semantics(
        span, record, context.get("semantic_catalog"))


def _plan_review_span(plan_id: str, round_label: str, index: int,
                      submission: Mapping, record: Mapping,
                      context: Mapping, span_key: str | None = None) -> dict:
    seat = _text(submission.get("seat")) or f"seat-{index + 1}"
    verdict = _text(submission.get("verdict")) or "unknown"
    key = span_key or plan_id
    submitted = submission.get("submitted_at")
    if _number(submitted) and float(submitted) >= 0:
        ts_ms = float(submitted) * 1000.0
    else:
        ts_ms = _plan_ts_ms(record)
    sha = plan_sha256(record)
    span = {
        "span_id": f"plan:{key}:{round_label}:{seat}:{index}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"{round_label.upper()} {seat}: {verdict}",
        "status": _PLAN_VERDICT_STATUS.get(verdict, "unknown"),
        "ts_ms": ts_ms,
        "duration_ms": None,
        "plan_id": plan_id,
        "raw_detail": {
            "seat": seat,
            "origin_family": _text(submission.get("origin_family")),
            "verdict": verdict,
            "is_plan_root": False,
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    span["role_label"] = _semantic_role_label(seat)
    _apply_advisory_span_fields(span, seat)
    return _enrich_span_semantics(
        span, submission, context.get("semantic_catalog"))
