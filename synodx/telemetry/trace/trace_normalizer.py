"""Layer 5: Trace normalizer supporting replay_complete bundles, ledgers, and legacy_fixture."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.policy.trace.trace_dry_run_fixture_contract import TRACE_DRY_RUN_FIXTURE_SCHEMA
from synodx.policy.trace.trace_event_contract import build_trace_event, validate_trace_stream
from synodx.storage.ledgers.store_replay_bundles import REPLAY_BUNDLE_SCHEMA, load_replay_bundle
from synodx.storage.ledgers.store_trace_events import read_trace_events

NORMALIZED_TRACE_SCHEMA = "normalized-trace/1"


def _adapt_legacy_fixture(fixture: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only adapter for legacy `trace-dry-run-fixture/1` — NEVER promotes to replay_complete."""
    fid = str(fixture.get("fixture_id") or "legacy-fixture")
    events: list[dict[str, Any]] = []
    for idx, step in enumerate(fixture.get("steps") or (), start=1):
        if not isinstance(step, Mapping):
            continue
        action = str(step.get("action") or "exec_attempt")
        kind = "review.governance_action" if action == "audit_attempt" else "model.invocation"
        outcome = step.get("outcome") if isinstance(step.get("outcome"), Mapping) else {}
        events.append(
            build_trace_event(
                seq=idx,
                project_id=f"legacy-{fid}",
                trace_id=f"legacy-trace-{fid}",
                run_id=fid,
                logical_operation_id=str(step.get("step_id") or f"step-{idx}"),
                attempt_ordinal=max(1, int(step.get("attempt_epoch") or 1)),
                kind=kind,
                source_kind="legacy_fixture",
                policy_digest="0" * 64,
                actor={
                    "role_slot": step.get("role_slot"),
                    "pool": step.get("pool"),
                    "model": step.get("model"),
                    "origin_family": step.get("origin_family"),
                },
                payload={
                    "ok": outcome.get("ok", True),
                    "verdict": step.get("verdict"),
                    "credit_multiplier": step.get("credit_multiplier"),
                    "seat_class": "formal",
                    "formal_vote_weight": 1,
                },
            )
        )
    return {
        "schema": NORMALIZED_TRACE_SCHEMA,
        "run_id": fid,
        "completeness_level": "legacy_fixture",
        "replay_fidelity": "legacy_adapted",
        "events": events,
        "meta": {"complete": False, "missing_ranges": [], "dropped_count": 0, "write_errors": ["legacy_fixture_readonly_adapter"]},
        "viewer_outputs": None,
        "requires_viewer_audit": False,
    }


def normalize_trace_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize an in-memory bundle, harness result, normalized trace, or legacy fixture."""
    schema = raw.get("schema")
    if schema == NORMALIZED_TRACE_SCHEMA:
        return dict(raw)
    if schema == TRACE_DRY_RUN_FIXTURE_SCHEMA:
        return _adapt_legacy_fixture(raw)
    if schema == REPLAY_BUNDLE_SCHEMA:
        events = list(raw.get("events") or ())
        meta = dict(raw.get("events_meta") or {"complete": True})
        stream_check = validate_trace_stream(events)
        complete = bool(meta.get("complete", True) and stream_check["ok"])
        meta["complete"] = complete
        return {
            "schema": NORMALIZED_TRACE_SCHEMA,
            "run_id": str(raw.get("run_id") or "bundle-run"),
            "completeness_level": "replay_complete" if complete else "partial_ledger",
            "replay_fidelity": str(raw.get("replay_fidelity") or "exact"),
            "events": events,
            "meta": meta,
            "viewer_outputs": raw.get("viewer_outputs"),
            "requires_viewer_audit": bool(raw.get("requires_viewer_audit", raw.get("viewer_outputs") is not None)),
        }
    events = list(raw.get("events") or ())
    meta = dict(raw.get("events_meta") or raw.get("meta") or {})
    stream_check = validate_trace_stream(events)
    complete = bool(meta.get("complete", True) and stream_check["ok"])
    meta.setdefault("missing_ranges", stream_check["missing_ranges"])
    meta["complete"] = complete
    level = str(raw.get("completeness_level") or ("full_ledger" if complete else "partial_ledger"))
    return {
        "schema": NORMALIZED_TRACE_SCHEMA,
        "run_id": str(raw.get("run_id") or "trace-run"),
        "completeness_level": level,
        "replay_fidelity": str(raw.get("replay_fidelity") or "audit_only"),
        "events": events,
        "meta": meta,
        "viewer_outputs": raw.get("viewer_outputs"),
        "requires_viewer_audit": bool(raw.get("requires_viewer_audit", raw.get("viewer_outputs") is not None)),
    }


def normalize_trace_path(path: Path | str) -> dict[str, Any]:
    """Load and normalize a bundle JSON, legacy fixture JSON, or per-run JSONL trace file."""
    target = Path(path)
    if target.suffix.lower() == ".jsonl":
        run_id = target.stem
        project_root = target.parent.parent.parent if target.parent.name == "trace-events" else target.parent
        if target.parent.name == "trace-events" and (project_root / ".git").exists():
            loaded = read_trace_events(project_root, run_id)
            return normalize_trace_dict(loaded)
        events = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]
        return normalize_trace_dict({"run_id": run_id, "events": events, "meta": {"complete": True}})
    raw = json.loads(target.read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict) and raw.get("schema") == REPLAY_BUNDLE_SCHEMA:
        raw = load_replay_bundle(target)
    if not isinstance(raw, Mapping):
        raise ValueError(f"invalid_trace_document:{target}")
    return normalize_trace_dict(raw)
