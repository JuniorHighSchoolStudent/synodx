"""Append-only dispatch telemetry JSONL writers with idempotent locking (Layer 3)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.storage.analytics.analytics_pricing_catalog import _optional_str
from synodx.storage.analytics.analytics_record_filters import DISPATCH_TELEMETRY_SCHEMA, _AnalyticsHooks, _optional_non_negative_ms, _optional_non_negative_num, _record_source_kind, _require_non_empty_str, _validate_record_source_kind, resolve_dispatch_telemetry_path
from synodx.storage.analytics.analytics_semantic_titles import _attach_semantic_titles


def _telemetry_identity(record: Mapping) -> tuple:
    return (_record_source_kind(record), record.get("dispatch_id"), record.get("attempt_index"))


def _find_existing_telemetry(path: Path, identity: tuple) -> dict | None:
    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        return None
    with handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                existing = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(existing, dict) and _telemetry_identity(existing) == identity:
                return existing
    return None


def _append_telemetry_idempotent_impl(
    path: Path, record: dict, *, hooks: _AnalyticsHooks,
) -> dict:
    identity = _telemetry_identity(record) if record.get("dispatch_id") else None
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
    with hooks.locked_file(path, lock_error_factory=lambda: OSError(f"Failed to lock {path}")):
        if identity is not None:
            existing = _find_existing_telemetry(path, identity)
            if existing is not None:
                deduplicated = dict(existing)
                deduplicated["deduplicated"] = True
                return deduplicated
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    return record


def _scheduling_cost_balance_mode(decision: object) -> str | None:
    """Project a non-empty mode from a decision or its tolerance band."""
    if not isinstance(decision, dict):
        return None
    mode = decision.get("cost_balance_mode")
    if isinstance(mode, str) and mode.strip():
        return mode.strip()
    band = decision.get("cost_tolerance_band")
    if isinstance(band, Mapping):
        nested = band.get("mode")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def _apply_telemetry_scalar_fields(record: dict, fields: Mapping, *,
                                   task_terminal=None, cancelled=None,
                                   started_at_ms=None, finished_at_ms=None) -> None:
    for key, value in fields.items():
        normalized = _optional_str(value)
        if normalized is not None:
            record[key] = normalized
    if task_terminal is not None:
        record["task_terminal"] = bool(task_terminal)
    if cancelled is not None:
        record["cancelled"] = bool(cancelled)
    for key, value in (
        ("started_at_ms", _optional_non_negative_ms(started_at_ms, "started_at_ms")),
        ("finished_at_ms", _optional_non_negative_ms(finished_at_ms, "finished_at_ms")),
    ):
        if value is not None:
            record[key] = value


def _apply_trait_and_verification_projection(
    record: dict, *, task_trait: str | None, verification_ok: bool | None,
) -> None:
    """Project task_trait and tri-state verification_ok with explicit priority."""
    if verification_ok is not None and not isinstance(verification_ok, bool):
        raise ValueError("verification_ok must be a bool")
    decision = record.get("scheduling_decision")
    nested = decision if isinstance(decision, dict) else None
    explicit_trait = _optional_str(task_trait)
    nested_trait = (_optional_str(nested.get("task_trait"))
                    if nested is not None else None)
    resolved_trait = explicit_trait if explicit_trait is not None else nested_trait
    if resolved_trait is None:
        record.pop("task_trait", None)
    else:
        record["task_trait"] = resolved_trait
        if explicit_trait is not None and nested is not None:
            nested["task_trait"] = resolved_trait
    if verification_ok is not None:
        record["verification_ok"] = verification_ok
        if nested is not None:
            nested["verification_ok"] = verification_ok
        return
    nested_vok = nested.get("verification_ok") if nested is not None else None
    if isinstance(nested_vok, bool):
        record["verification_ok"] = nested_vok
    else:
        record.pop("verification_ok", None)


def _build_telemetry_record(
    *,
    pool, model, role, ok, semantic_state, error_code, timed_out, duration_ms,
    credit_multiplier, complexity, initial_role, escalated, dispatch_id,
    attempt_index, now_ts, project_id, anchor_id, token_usage, cost_estimate,
    scheduling_decision, origin_family, audit_verdict, slice_id, cost_source,
    policy_digest, source_kind, turn_id, wp_id=None, task_terminal=None,
    cancelled=None, plan_id=None, plan_anchor_digest=None, started_at_ms=None,
    finished_at_ms=None, logical_audit_id=None, wave_id=None,
    task_trait: str | None = None, verification_ok: bool | None = None,
    review_scope: str | None = None, reasoning_effort: str | None = None,
    prefix_cache_sha256: str | None = None, quota_origin: str | None = None,
    overflow_promoted: bool | None = None, cost_balance_mode: str | None = None,
    task_id: str | None = None, stage_id: str | None = None,
    tier: str | None = None,
) -> dict:
    idx = int(attempt_index)
    if idx < 1:
        raise ValueError("attempt_index must be >= 1")
    ts = int(time.time()) if now_ts is None else int(now_ts)
    record = {
        "schema": DISPATCH_TELEMETRY_SCHEMA,
        "ts": ts,
        "pool": _require_non_empty_str(pool, "pool"),
        "model": _require_non_empty_str(model, "model"),
        "role": _require_non_empty_str(role, "role"),
        "ok": bool(ok),
        "semantic_state": _optional_str(semantic_state),
        "error_code": _optional_str(error_code),
        "timed_out": bool(timed_out),
        "duration_ms": _optional_non_negative_num(duration_ms, "duration_ms"),
        "credit_multiplier": _optional_non_negative_num(credit_multiplier, "credit_multiplier"),
        "complexity": _optional_str(complexity),
        "initial_role": _optional_str(initial_role),
        "escalated": bool(escalated),
        "dispatch_id": _optional_str(dispatch_id),
        "attempt_index": idx,
    }
    normalized_source = _validate_record_source_kind(source_kind)
    if normalized_source is not None:
        record["source_kind"] = normalized_source
    _apply_telemetry_scalar_fields(
        record,
        {"turn_id": turn_id, "project_id": project_id, "anchor_id": anchor_id,
         "origin_family": origin_family, "audit_verdict": audit_verdict,
         "slice_id": slice_id, "cost_source": cost_source,
         "policy_digest": policy_digest, "wp_id": wp_id, "plan_id": plan_id,
         "plan_anchor_digest": plan_anchor_digest,
         "logical_audit_id": logical_audit_id, "wave_id": wave_id,
         "review_scope": review_scope, "reasoning_effort": reasoning_effort,
         "prefix_cache_sha256": prefix_cache_sha256, "quota_origin": quota_origin,
         "cost_balance_mode": cost_balance_mode,
         "task_id": task_id, "stage_id": stage_id, "tier": tier},
        task_terminal=task_terminal, cancelled=cancelled,
        started_at_ms=started_at_ms, finished_at_ms=finished_at_ms)
    if overflow_promoted is not None:
        if not isinstance(overflow_promoted, bool):
            raise ValueError("overflow_promoted must be a bool")
        record["overflow_promoted"] = overflow_promoted
    for key, value in (
        ("token_usage", token_usage),
        ("cost_estimate", cost_estimate),
        ("scheduling_decision", scheduling_decision),
    ):
        if value is None:
            continue
        if not isinstance(value, dict):
            raise ValueError(f"{key} must be a dict")
        record[key] = dict(value)
    if not record.get("cost_balance_mode"):
        projected = _scheduling_cost_balance_mode(record.get("scheduling_decision"))
        if projected is not None:
            record["cost_balance_mode"] = projected
    _apply_trait_and_verification_projection(
        record, task_trait=task_trait, verification_ok=verification_ok)
    return record


def record_dispatch_telemetry_impl(
    project_root: str | Path, *,
    pool: str, model: str, role: str, ok: bool,
    semantic_state: str | None = None, error_code: str | None = None,
    timed_out: bool = False, duration_ms: int | float | None = None,
    credit_multiplier: int | float | None = None, complexity: str | None = None,
    initial_role: str | None = None, escalated: bool = False,
    dispatch_id: str | None = None, attempt_index: int = 1,
    now_ts: int | float | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None, project_id: str | None = None,
    anchor_id: str | None = None, token_usage: dict | None = None,
    cost_estimate: dict | None = None, scheduling_decision: dict | None = None,
    origin_family: str | None = None, audit_verdict: str | None = None,
    slice_id: str | None = None, cost_source: str | None = None,
    policy_digest: str | None = None, source_kind: str | None = None,
    turn_id: str | None = None, wp_id: str | None = None,
    task_terminal: bool | None = None, cancelled: bool | None = None,
    plan_id: str | None = None, plan_anchor_digest: str | None = None,
    task_title: str | None = None, wp_title: str | None = None,
    slice_title: str | None = None, started_at_ms: int | float | None = None,
    finished_at_ms: int | float | None = None,
    logical_audit_id: str | None = None, wave_id: str | None = None,
    task_trait: str | None = None, verification_ok: bool | None = None,
    review_scope: str | None = None, reasoning_effort: str | None = None,
    prefix_cache_sha256: str | None = None, quota_origin: str | None = None,
    overflow_promoted: bool | None = None, cost_balance_mode: str | None = None,
    task_id: str | None = None, stage_id: str | None = None,
    tier: str | None = None,
    hooks: _AnalyticsHooks,
) -> dict:
    """Normalize and append one dispatch telemetry record under file lock."""
    record = _build_telemetry_record(
        pool=pool, model=model, role=role, ok=ok, semantic_state=semantic_state,
        error_code=error_code, timed_out=timed_out, duration_ms=duration_ms,
        credit_multiplier=credit_multiplier, complexity=complexity,
        initial_role=initial_role, escalated=escalated, dispatch_id=dispatch_id,
        attempt_index=attempt_index, now_ts=now_ts, project_id=project_id,
        anchor_id=anchor_id, token_usage=token_usage, cost_estimate=cost_estimate,
        scheduling_decision=scheduling_decision, origin_family=origin_family,
        audit_verdict=audit_verdict, slice_id=slice_id, cost_source=cost_source,
        policy_digest=policy_digest, source_kind=source_kind, turn_id=turn_id,
        wp_id=wp_id, task_terminal=task_terminal, cancelled=cancelled,
        plan_id=plan_id, plan_anchor_digest=plan_anchor_digest,
        started_at_ms=started_at_ms, finished_at_ms=finished_at_ms,
        logical_audit_id=logical_audit_id, wave_id=wave_id,
        task_trait=task_trait, verification_ok=verification_ok,
        review_scope=review_scope, reasoning_effort=reasoning_effort,
        prefix_cache_sha256=prefix_cache_sha256, quota_origin=quota_origin,
        overflow_promoted=overflow_promoted, cost_balance_mode=cost_balance_mode,
        task_id=task_id, stage_id=stage_id, tier=tier,
    )
    _attach_semantic_titles(
        record, task_title=task_title, wp_title=wp_title, slice_title=slice_title)
    path = resolve_dispatch_telemetry_path(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return _append_telemetry_idempotent_impl(path, record, hooks=hooks)


def _load_jsonl_entries(path: Path) -> list[tuple[str, dict | None]]:
    entries: list[tuple[str, dict | None]] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                entries.append((line, None))
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                entries.append((line, None))
                continue
            entries.append((line, item if isinstance(item, dict) else None))
    return entries


def _finalize_target_index(
    entries: list[tuple[str, dict | None]], source_kind: str,
    dispatch_id: str, attempt_index: int | None,
) -> int | None:
    matches: list[tuple[int, dict]] = []
    for idx, (_line, item) in enumerate(entries):
        if not isinstance(item, dict):
            continue
        if _record_source_kind(item) != source_kind or item.get("dispatch_id") != dispatch_id:
            continue
        if attempt_index is not None and item.get("attempt_index") != attempt_index:
            continue
        matches.append((idx, item))
    if not matches:
        return None
    if attempt_index is not None:
        return matches[-1][0]

    def _sort_key(pair: tuple[int, dict]) -> tuple[int, int]:
        idx, item = pair
        try:
            attempt = int(item.get("attempt_index") or 0)
        except (TypeError, ValueError):
            attempt = 0
        return (attempt, idx)

    return max(matches, key=_sort_key)[0]


def _finalize_needs_update(row: Mapping, cancelled, error_code) -> bool:
    if row.get("task_terminal") is not True:
        return True
    if cancelled is not None and bool(row.get("cancelled")) != bool(cancelled):
        return True
    if isinstance(error_code, str) and error_code.strip() and not row.get("error_code"):
        return True
    return False


def _write_entries_atomic(path: Path, entries: list[tuple[str, dict | None]]) -> None:
    lines = [
        line if item is None else json.dumps(item, separators=(",", ":"), ensure_ascii=False)
        for line, item in entries
    ]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def finalize_dispatch_telemetry_task_impl(
    project_root: str | Path, *,
    source_kind: str, dispatch_id: str, attempt_index: int | None = None,
    cancelled: bool | None = None, error_code: str | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    hooks: _AnalyticsHooks,
) -> bool:
    """Idempotently upgrade a matching telemetry row to task_terminal=True."""
    _validate_record_source_kind(source_kind)
    path = resolve_dispatch_telemetry_path(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path
    )
    if not path.is_file():
        return False
    with hooks.locked_file(path, lock_error_factory=lambda: OSError(f"Failed to lock {path}")):
        if not path.is_file():
            return False
        entries = _load_jsonl_entries(path)
        target = _finalize_target_index(entries, source_kind, dispatch_id, attempt_index)
        if target is None:
            return False
        row = entries[target][1]
        if row is None or not _finalize_needs_update(row, cancelled, error_code):
            return False
        row["task_terminal"] = True
        if cancelled is True:
            row["cancelled"] = True
        if isinstance(error_code, str) and error_code.strip() and not row.get("error_code"):
            row["error_code"] = error_code.strip()
        _write_entries_atomic(path, entries)
    return True
