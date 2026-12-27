"""Extracted submodule ``trace_plan_ledger_ingest`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.ledgers.store_plan_cross_review import PLAN_LEDGER_SCHEMA
from synodx.policy.trace.trace_unified_helpers import _duration_value, _number, _text

from synodx.telemetry.trace.trace_lane_constants import _PLAN_STATE_PRIORITY, _PLAN_TS_FIELDS
from synodx.telemetry.trace.trace_mobile_session_collector import _safe_resolve
from synodx.telemetry.trace.trace_review_targets import plan_sha256


def _collect_request_dirs(root_real: Path, diagnostics: dict) -> list:
    requests_dir = root_real / "coordination" / "requests"
    try:
        exists = requests_dir.exists() or requests_dir.is_symlink()
    except OSError:
        exists = False
    if not exists:
        return []
    resolved_requests = _safe_resolve(requests_dir, root_real)
    if resolved_requests is None or not resolved_requests.is_dir():
        diagnostics["unsafe_paths"].append(str(requests_dir))
        return []
    try:
        children = list(resolved_requests.iterdir())
    except OSError:
        diagnostics["unreadable"] += 1
        return []
    safe = []
    for child in children:
        try:
            is_link = child.is_symlink()
            is_dir = child.is_dir()
        except OSError:
            continue
        if not is_dir and not is_link:
            continue
        resolved = _safe_resolve(child, root_real)
        if resolved is None or not resolved.is_dir():
            diagnostics["unsafe_paths"].append(str(child))
            continue
        try:
            mtime_ns = resolved.stat().st_mtime_ns
        except OSError:
            diagnostics["unreadable"] += 1
            continue
        safe.append((-mtime_ns, child.name, resolved))
    safe.sort(key=lambda item: (item[0], item[1]))
    return [(name, resolved) for _mtime, name, resolved in safe]


def _receipt_plan_sha(receipt: Mapping) -> str | None:
    sha = _text(receipt.get("plan_sha256"))
    if sha:
        return sha
    anchor = receipt.get("anchor")
    if isinstance(anchor, Mapping):
        return _text(anchor.get("plan_sha256"))
    return None


def _plan_match_digests(record: Mapping) -> set:
    values = set()
    for raw in (record.get("plan_sha256"), record.get("anchor_digest")):
        text = _text(raw)
        if text:
            values.add(text)
    anchor = record.get("anchor")
    if isinstance(anchor, Mapping):
        text = _text(anchor.get("plan_sha256"))
        if text:
            values.add(text)
    receipt = record.get("approval_receipt")
    if isinstance(receipt, Mapping):
        for raw in (receipt.get("plan_sha256"), receipt.get("anchor_digest")):
            text = _text(raw)
            if text:
                values.add(text)
    return values


def _append_plan_warning(diagnostics: dict, warning: str) -> None:
    warnings = diagnostics.setdefault("warnings", [])
    if isinstance(warnings, list) and warning not in warnings:
        warnings.append(warning)


def _verify_plan_receipt(receipt: object, plan_id: str, plan_sha: str,
                         diagnostics: dict, origin: str) -> dict | None:
    if not isinstance(receipt, Mapping):
        return None
    if _text(receipt.get("plan_id")) != plan_id:
        return None
    receipt_sha = _receipt_plan_sha(receipt)
    if (receipt.get("status") == "approved" and bool(plan_sha)
            and receipt_sha == plan_sha):
        return copy.deepcopy(dict(receipt))
    diagnostics["receipt_mismatches"].append({
        "code": "plan_receipt_mismatch",
        "plan_id": plan_id,
        "plan_sha256": plan_sha,
        "receipt_plan_sha256": receipt_sha,
        "status": receipt.get("status"),
        "source": origin,
    })
    _append_plan_warning(diagnostics, "plan_receipt_mismatch")
    return None


def _record_unmatched_receipt(receipt: Mapping, plan_ids: set[str],
                              diagnostics: dict, origin: str) -> None:
    receipt_pid = _text(receipt.get("plan_id"))
    diagnostics["receipt_mismatches"].append({
        "code": "plan_receipt_mismatch",
        "plan_id": receipt_pid,
        "receipt_plan_id": receipt_pid,
        "ledger_plan_ids": sorted(plan_ids),
        "plan_sha256": None,
        "receipt_plan_sha256": _receipt_plan_sha(receipt),
        "status": receipt.get("status"),
        "source": origin,
        "reason": "receipt_plan_id_not_in_ledger",
    })
    _append_plan_warning(diagnostics, "plan_receipt_mismatch")


def _plan_state_priority(record: Mapping) -> int:
    state = (_text(record.get("state")) or "").lower()
    return _PLAN_STATE_PRIORITY.get(state, 0)


def plan_activity_ms(record: Mapping) -> float:
    """Public contract helper: latest plan activity timestamp in milliseconds."""
    values = []
    raw_ts = record.get("ts_ms")
    if _number(raw_ts) and float(raw_ts) >= 0:
        values.append(float(raw_ts))
    for key in _PLAN_TS_FIELDS:
        value = record.get(key)
        if _number(value) and float(value) >= 0:
            values.append(float(value) * 1000.0)
    for round_key in ("r1_submissions", "r2_submissions"):
        for submission in record.get(round_key) or []:
            if not isinstance(submission, Mapping):
                continue
            value = submission.get("submitted_at")
            if _number(value) and float(value) >= 0:
                values.append(float(value) * 1000.0)
    return max(values) if values else 0.0


def _plan_last_submitted_at(record: Mapping) -> float | None:
    values = []
    direct = record.get("submitted_at")
    if _number(direct) and float(direct) >= 0:
        values.append(float(direct))
    for round_key in ("r1_submissions", "r2_submissions"):
        for submission in record.get(round_key) or []:
            if not isinstance(submission, Mapping):
                continue
            value = submission.get("submitted_at")
            if _number(value) and float(value) >= 0:
                values.append(float(value))
    return max(values) if values else None


def _plan_duration_ms(record: Mapping) -> int | float | None:
    explicit = _duration_value(record.get("duration_ms"))
    if explicit is not None:
        return explicit
    start = record.get("frozen_at")
    end = record.get("finalized_at")
    if not (_number(end) and float(end) >= 0):
        end = _plan_last_submitted_at(record)
    if (_number(start) and _number(end)
            and float(start) >= 0 and float(end) >= 0):
        return max(0.0, (float(end) - float(start)) * 1000.0)
    return None


def _ledger_entry_rank(info: Mapping) -> tuple:
    entry = info.get("entry")
    entry = entry if isinstance(entry, Mapping) else {}
    has_receipt = 1 if isinstance(entry.get("approval_receipt"), Mapping) else 0
    return (
        _plan_state_priority(entry),
        plan_activity_ms(entry),
        plan_sha256(entry),
        has_receipt,
    )


def _choose_ledger_entry(first: dict, second: dict) -> dict:
    if first["primary"] != second["primary"]:
        chosen, other = (
            (first, second) if first["primary"] else (second, first)
        )
    elif _ledger_entry_rank(second) > _ledger_entry_rank(first):
        chosen, other = second, first
    else:
        chosen, other = first, second
    entry = dict(chosen["entry"])
    other_receipt = other["entry"].get("approval_receipt")
    if "approval_receipt" not in entry and isinstance(
            other_receipt, Mapping):
        entry["approval_receipt"] = copy.deepcopy(other_receipt)
    merged = dict(chosen)
    merged["entry"] = entry
    return merged


def _ingest_plan_ledger(payload: object, origin: str, *, is_primary: bool,
                        receipt: object, receipt_origin: str,
                        diagnostics: dict, collected: dict) -> None:
    if (not isinstance(payload, Mapping)
            or payload.get("schema") not in (None, PLAN_LEDGER_SCHEMA)
            or not isinstance(payload.get("plans"), Mapping)):
        diagnostics["corrupt"] += 1
        return
    if receipt is not None and not isinstance(receipt, Mapping):
        diagnostics["corrupt"] += 1
        receipt = None
    plans = payload.get("plans") or {}
    plan_ids = {str(raw_id) for raw_id in plans}
    receipt_pid = _text(receipt.get("plan_id")) if receipt is not None else None
    receipt_unmatched = receipt is not None and (
        receipt_pid is None or receipt_pid not in plan_ids)
    if receipt_unmatched:
        _record_unmatched_receipt(
            receipt, plan_ids, diagnostics, receipt_origin or origin)
    for raw_plan_id, raw_record in plans.items():
        if not isinstance(raw_record, Mapping):
            diagnostics["corrupt"] += 1
            continue
        plan_id = str(raw_plan_id)
        entry = copy.deepcopy(dict(raw_record))
        entry.setdefault("plan_id", plan_id)
        sha = plan_sha256(entry)
        if receipt_unmatched:
            if (_text(entry.get("state")) or "").lower() == "approved":
                entry["approval_receipt_mismatch"] = True
        elif receipt is not None:
            verified = _verify_plan_receipt(
                receipt, plan_id, sha, diagnostics,
                receipt_origin or origin)
            if verified is not None:
                entry["approval_receipt"] = verified
            elif receipt_pid == plan_id:
                entry["approval_receipt_mismatch"] = True
        candidate = {
            "entry": entry, "primary": bool(is_primary), "sha": sha,
        }
        key = (plan_id, sha)
        existing = collected.get(key)
        collected[key] = (
            candidate if existing is None
            else _choose_ledger_entry(existing, candidate)
        )
