"""Extracted submodule ``trace_manifest_reviews`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
from synodx.policy.trace.trace_unified_helpers import _number, _text
from synodx.telemetry.trace.trace_audit_hydration import _trace_audit_span_id

from synodx.telemetry.trace.trace_lane_constants import (
    _apply_advisory_span_fields,
    _dispatch_scheduling,
    _dispatch_status,
    _dispatch_track,
    _is_advisory_role,
)
from synodx.telemetry.trace.trace_semantic_titles import _enrich_span_semantics
from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _read_catalog_json,
    _resolve_dual_base_relpath,
)
from synodx.telemetry.trace.trace_manifest_work_packages import _trace_record_diag_note
from synodx.telemetry.trace.trace_review_targets import (
    _trace_add_review_node,
    _trace_audit_target,
    _trace_audit_visible,
    _trace_wp_review_seats,
)


def _trace_load_visible_audit_receipt(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    by_source: dict,
    seat: Mapping,
    advisory: bool,
    *,
    slice_id: str,
    wp_key: str,
    policy_digest: str,
    superseded_paths: set[str],
) -> tuple[Mapping, str, str] | None:
    """Validate and load one non-superseded audit receipt bound to the manifest seat."""
    if not _trace_audit_visible(req_dir, root, manifest, budget, seat):
        return None
    if bool(seat.get("absent")) or seat.get("present") is False:
        return None
    rel_path = seat.get("audit_receipt_path")
    if not rel_path:
        return None
    norm_rel = str(rel_path).replace("\\", "/").strip()
    if norm_rel in superseded_paths:
        return None
    r_path = _resolve_dual_base_relpath(req_dir, root, rel_path, budget=budget)
    if r_path is None:
        _trace_record_diag_note(by_source, "unsafe_paths", str(rel_path))
        return None
    receipt = _read_catalog_json(r_path, root, budget)
    if not isinstance(receipt, Mapping) or receipt.get("schema") != "wp-audit-receipt/1":
        return None
    if receipt.get("superseded") or _text(receipt.get("superseded_by")):
        return None
    if _text(receipt.get("slice_id")) != slice_id or _text(receipt.get("wp_id")) != wp_key:
        return None
    seat_role = _text(seat.get("role")) or (_text(seat.get("seat")) if advisory else None)
    seat_obj = receipt.get("seat")
    receipt_role = _text(seat_obj.get("role")) if isinstance(seat_obj, Mapping) else None
    if not seat_role or not receipt_role or receipt_role != seat_role:
        return None
    if _text(receipt.get("effective_policy_digest")) != policy_digest:
        return None
    anchor_sha = (_text(receipt.get("code_anchor_commit")) or "").lower()
    return receipt, receipt_role, anchor_sha


def _trace_manifest_review_entries(
    manifest: Mapping,
) -> list[tuple[str, list[tuple[Mapping, bool]]]]:
    entries: list[tuple[str, list[tuple[Mapping, bool]]]] = []
    integration_seats: list[tuple[Mapping, bool]] = []
    wps = manifest.get("work_packages")
    if isinstance(wps, Mapping):
        for wp_id, wp_cfg in sorted(wps.items()):
            if not isinstance(wp_cfg, Mapping):
                continue
            wp_key = _text(wp_id)
            seats = _trace_wp_review_seats(wp_cfg)
            if not wp_key or not seats:
                continue
            if wp_key == "__integration__":
                integration_seats.extend(seats)
            else:
                entries.append((wp_key, seats))
    top_integration = manifest.get("integration_audit_seats")
    if isinstance(top_integration, list):
        integration_seats.extend(
            (seat, False) for seat in top_integration if isinstance(seat, Mapping)
        )
    for adv_key in ("integration_advisory_audit_seats", "advisory_audit_seats"):
        top_adv = manifest.get(adv_key)
        if isinstance(top_adv, list):
            integration_seats.extend(
                (seat, True) for seat in top_adv if isinstance(seat, Mapping)
            )
    if integration_seats:
        entries.append(("__integration__", integration_seats))
    return entries


def _trace_index_review_targets(spans: list[dict]) -> tuple[dict, set[str]]:
    spans_by_wp: dict[str, list[dict]] = {}
    seen_span_ids: set[str] = set()
    for span in spans:
        span_id = _text(span.get("span_id"))
        if span_id:
            seen_span_ids.add(span_id)
        wp = _text(span.get("wp_id"))
        if wp:
            spans_by_wp.setdefault(wp, []).append(span)
    return spans_by_wp, seen_span_ids


def _trace_append_audit_reviews(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    slice_id: str,
    task_key: str,
    spans: list[dict],
    edges: list[dict],
    by_source: dict,
    *,
    telemetry: Mapping[str, list[dict]] | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> None:
    review_entries = _trace_manifest_review_entries(manifest)
    if not review_entries:
        return
    policy_digest = _text(manifest.get("effective_policy_digest"))
    if not policy_digest:
        return
    superseded_paths = {
        p.replace("\\", "/").strip()
        for p in (manifest.get("superseded_audit_receipt_paths") or [])
        if isinstance(p, str) and p.strip()
    }
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    manifest_code_anchor = _text(manifest.get("code_anchor_commit"))
    plan_id = _text(manifest.get("plan_id"))
    plan_sha = _text(manifest.get("plan_sha256"))
    exec_spans = list(spans)
    spans_by_wp, seen_span_ids = _trace_index_review_targets(exec_spans)
    existing_edges = {
        (e.get("from_endpoint_id"), e.get("to_endpoint_id"), e.get("relation_type")) for e in edges
    }
    for wp_key, seats in review_entries:
        if budget.get("exhausted"):
            continue
        candidates = exec_spans if wp_key == "__integration__" else (spans_by_wp.get(wp_key) or [])
        for seat, advisory in seats:
            loaded = _trace_load_visible_audit_receipt(
                req_dir,
                root,
                manifest,
                budget,
                by_source,
                seat,
                advisory,
                slice_id=slice_id,
                wp_key=wp_key,
                policy_digest=policy_digest,
                superseded_paths=superseded_paths,
            )
            if loaded is None:
                continue
            receipt, receipt_role, anchor_sha = loaded
            audit_span_id = _trace_audit_span_id(
                task_key, receipt_role, wp_key, anchor_sha, receipt)
            if audit_span_id in seen_span_ids:
                continue
            target_span = _trace_audit_target(
                req_dir,
                root,
                budget,
                commits,
                wp_key,
                anchor_sha,
                candidates,
                manifest_code_anchor=manifest_code_anchor,
            )
            if not target_span:
                continue
            seen_span_ids.add(audit_span_id)
            _trace_add_review_node(
                receipt,
                receipt_role,
                wp_key,
                anchor_sha,
                task_key,
                target_span,
                spans,
                edges,
                existing_edges,
                advisory=advisory,
                telemetry=telemetry,
                slice_id=slice_id,
                plan_id=plan_id,
                plan_anchor_digest=plan_sha,
                catalog=catalog,
                pricing_table=pricing_table,
                public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
                seat=seat, req_dir=req_dir, root=root, budget=budget,
            )


def _trace_manifest_span_from_record(
    rec: Mapping,
    task_key: str,
    slice_id: str,
    plan_id: str | None,
    anchor: str | None,
    *,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> dict:
    kind, did, attempt = rec["source_kind"], rec["dispatch_id"], rec["attempt_index"]
    role = _text(rec.get("role"))
    pool = _text(rec.get("pool"))
    model = _text(rec.get("model"))
    is_watched = kind == "watched_exec"
    is_model_call = (
        False if is_watched
        else (bool(rec.get("is_model_call")) if "is_model_call" in rec else True)
    )
    track_id = "watched_exec" if is_watched else _dispatch_track(role)[0]
    span_id = f"manifest:{task_key}:{kind}:{did}:{attempt}"
    effective_prior = public_prior if allow_prior_fallback else None
    cost_est = resolve_effective_record_cost(
        rec, pricing_table=pricing_table, prior=effective_prior,
    )
    credit = rec.get("credit_multiplier")
    norm = _dispatch_analytics.normalize_telemetry_timestamps(rec)
    span_item: dict = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": track_id,
        "source_kind": kind,
        "source_record_id": did,
        "wp_id": rec.get("wp_id"),
        "slice_id": _text(rec.get("slice_id")) or slice_id,
        "plan_id": _text(rec.get("plan_id")) or plan_id,
        "plan_anchor_digest": _text(rec.get("plan_anchor_digest")) or anchor,
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "status": _dispatch_status(rec),
        "label": f"{role or kind} #{attempt}",
        "pool": pool,
        "configured_model": None if is_watched else (_text(rec.get("configured_model")) or model),
        "selected_model": None if is_watched else (_text(rec.get("selected_model")) or model),
        "observed_model_id": None if is_watched else _text(rec.get("observed_model_id")),
        "is_model_call": is_model_call,
        "token_usage": (
            copy.deepcopy(rec.get("token_usage"))
            if isinstance(rec.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "cost_source": _text(cost_est.get("cost_source")) or _text(rec.get("cost_source")) or "unknown",
        "scheduling_decision": _dispatch_scheduling(rec, pool, attempt),
        "credit_multiplier": credit if (_number(credit) and float(credit) >= 0) else None,
        "raw_detail": {
            "role": rec.get("role"),
            "ok": rec.get("ok"),
            "semantic_state": rec.get("semantic_state"),
            "error_code": rec.get("error_code"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span_item["finished_ts_ms"] = norm["finished_at_ms"]
    if _is_advisory_role(role):
        span_item["role_label"] = "顾问席（0 票权）"
    _apply_advisory_span_fields(span_item, role)
    return _enrich_span_semantics(span_item, rec, catalog)
