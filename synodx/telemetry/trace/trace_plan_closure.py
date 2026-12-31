"""Layer 5: plan-approval closure stitching, depends_on state and produces edges."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError, round_visibility
from synodx.policy.trace.trace_unified_helpers import _number, _optional_valid_ms, _text, _trace_consumes_producers, _trace_manifest_producer_wps, _trace_plan_seconds_ms, _trace_span_finished_ms, _trace_wp_exports
from synodx.telemetry.trace.trace_audit_hydration import _trace_resolve_request_relpath


def _trace_depends_on_state(src_spans: list[dict], dst_spans: list[dict]) -> str:
    completed = [
        sp for sp in src_spans
        if isinstance(sp, Mapping)
        and not sp.get("_pending_wp")
        and _text(sp.get("status")) in ("ok", "succeeded")
    ]
    if not completed:
        return "pending"
    finishes = [
        value for sp in completed
        if (value := _trace_span_finished_ms(sp)) is not None
        and math.isfinite(float(value)) and float(value) >= 0
    ]
    dst = dst_spans[0] if dst_spans else None
    dst_ts = _optional_valid_ms(dst.get("ts_ms")) if isinstance(dst, Mapping) else None
    if not finishes or dst_ts is None:
        return "unknown"
    return "satisfied" if max(float(v) for v in finishes) <= float(dst_ts) else "unknown"


def _trace_append_produces_edges(manifest, spans, edges):
    producers = _trace_manifest_producer_wps(manifest)
    if not producers:
        return
    audit_tracks = ("cli_dispatch:review", "cli_dispatch:supervision", "cli_dispatch:advisory")
    integration_spans = [
        sp for sp in spans
        if isinstance(sp, Mapping)
        and _text(sp.get("wp_id")) == "__integration__"
        and _text(sp.get("track_id")) in audit_tracks
    ]
    wp_reviews = {}
    for sp in spans:
        if not isinstance(sp, Mapping):
            continue
        wp = _text(sp.get("wp_id"))
        if not wp or wp == "__integration__" or wp not in producers:
            continue
        if _text(sp.get("track_id")) not in audit_tracks:
            continue
        wp_reviews.setdefault(wp, []).append(sp)
    if not integration_spans or not wp_reviews:
        return
    existing = {
        (e.get("from_endpoint_id"), e.get("to_endpoint_id"), e.get("relation_type"))
        for e in edges if isinstance(e, Mapping)
    }
    for target in integration_spans:
        target_id = _text(target.get("span_id"))
        target_role = (_text(target.get("receipt_role")) or "").upper()
        to_ts = _optional_valid_ms(target.get("ts_ms"))
        if not target_id or to_ts is None:
            continue
        for wp in sorted(wp_reviews):
            for source in wp_reviews[wp]:
                source_id = _text(source.get("span_id"))
                if not source_id:
                    continue
                source_role = (_text(source.get("receipt_role")) or "").upper()
                if target_role and source_role and target_role != source_role:
                    continue
                from_finish = _trace_span_finished_ms(source)
                if (from_finish is None or not math.isfinite(float(from_finish))
                        or float(from_finish) > float(to_ts)):
                    continue
                key = (source_id, target_id, "produces")
                if key in existing:
                    continue
                existing.add(key)
                edges.append({
                    "flow_id": f"produces:{wp}:{source_id}->{target_id}",
                    "from_endpoint_id": source_id,
                    "to_endpoint_id": target_id,
                    "relation_type": "produces",
                    "state": "satisfied",
                    "evidence_version": "manifest-consumes-contracts/1",
                })


def _trace_plan_candidate_record(plans, manifest, req_dir, receipt_pid):
    from synodx.telemetry.trace.trace_lane_registry import _plan_state_priority, plan_activity_ms
    manifest_pid = _text(manifest.get("plan_id"))
    if manifest_pid:
        record = plans.get(manifest_pid) if isinstance(plans, Mapping) else None
        return manifest_pid, dict(record) if isinstance(record, Mapping) else None
    candidates = []
    if receipt_pid and isinstance(plans, Mapping) and isinstance(plans.get(receipt_pid), Mapping):
        candidates.append((receipt_pid, plans[receipt_pid]))
    manifest_sha = _text(manifest.get("plan_sha256"))
    if not candidates and manifest_sha and isinstance(plans, Mapping):
        for pid, rec in plans.items():
            if not isinstance(rec, Mapping):
                continue
            anchor = rec.get("anchor") if isinstance(rec.get("anchor"), Mapping) else {}
            if manifest_sha in (_text(rec.get("plan_sha256")), _text(anchor.get("plan_sha256"))):
                candidates.append((str(pid), rec))
    if not candidates and isinstance(plans, Mapping):
        keys = {
            value for value in (
                req_dir.name, _text(manifest.get("slice_id")), manifest_pid)
            if _text(value)
        }
        for pid, rec in plans.items():
            if not isinstance(rec, Mapping):
                continue
            base = re.sub(r"-v\d+(?:\.\d+)*$", "", str(pid))
            if str(pid) in keys or base in keys:
                candidates.append((str(pid), rec))
    if not candidates:
        return receipt_pid or manifest_pid, None
    if len(candidates) == 1:
        pid, rec = candidates[0]
        return _text(pid), dict(rec)
    scored = sorted(
        ((_plan_state_priority(rec), plan_activity_ms(rec), str(pid), rec)
         for pid, rec in candidates),
        reverse=True,
    )
    return _text(scored[0][2]), dict(scored[0][3])


def _trace_resolve_plan_inputs(req_dir, root, manifest, budget):
    from synodx.telemetry.trace.trace_lane_registry import _read_catalog_json
    ledger_ref = _text(manifest.get("plan_ledger_path")) or "plan-review-ledger.json"
    receipt_ref = _text(manifest.get("plan_approval_receipt_path")) or "plan-approval-receipt.json"
    ledger_path = _trace_resolve_request_relpath(req_dir, root, ledger_ref)
    receipt_path = _trace_resolve_request_relpath(req_dir, root, receipt_ref)
    ledger = _read_catalog_json(ledger_path, root, budget) if ledger_path is not None else None
    plans = None
    if isinstance(ledger, Mapping) and isinstance(ledger.get("plans"), Mapping):
        plans = ledger.get("plans")
    receipt = _read_catalog_json(receipt_path, root, budget) if receipt_path is not None else None
    receipt_pid = _text(receipt.get("plan_id")) if isinstance(receipt, Mapping) else None
    candidate_id, record = _trace_plan_candidate_record(
        plans, manifest, req_dir, receipt_pid) if isinstance(plans, Mapping) else (
        _text(manifest.get("plan_id")) or receipt_pid, None)
    return {
        "ledger_path": ledger_path,
        "receipt_path": receipt_path,
        "candidate_id": candidate_id,
        "record": record,
    }


def _trace_check_manifest_plan_gate(req_dir, manifest, inputs, *, root=None):
    from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate
    from synodx.orchestration.plan_review.plan_review_scope_binding import resolve_project_bound_gate_context
    from synodx.policy.plan_review.review_scope_cascade_rules import inspect_manifest_write_set
    from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope

    ledger_arg, receipt_arg = inputs.get("ledger_path"), inputs.get("receipt_path")
    if ledger_arg is None or receipt_arg is None:
        return {"ok": False, "code": "plan_gate_missing_required_artifact"}
    declared_ws, scope_ws, ws_reasons = inspect_manifest_write_set(manifest)
    if ws_reasons:
        return {"ok": False, "code": "blocked_by_plan_review", "reason": ws_reasons[0]}
    resolved_root, live_eff, ctx_err = resolve_project_bound_gate_context(
        root, ledger_path=ledger_arg, receipt_path=receipt_arg,
    )
    if ctx_err is not None:
        return {"ok": False, "code": "blocked_by_plan_review", "reason": ctx_err}
    extra = {"require_ledger": True, "effective_config": live_eff, "project_root": resolved_root}
    if scope_ws and isinstance(live_eff, Mapping):
        req = resolve_minimum_required_review_scope(live_eff, scope_ws, project_root=resolved_root)
        extra.update({
            "expected_review_scope": req["effective_scope"], "expected_write_set": scope_ws,
            "expected_audit_role_min_tiers": req["effective_audit_role_min_tiers"],
            "expected_require_r2": (req["effective_cross_review_mode"] == "always"),
            "expected_min_formal_seats": req.get("plan_min_formal_seats", req["min_formal_seats"]),
            "allow_legacy_unbound_plan": (declared_ws is None),
        })
    plan_id = _text(manifest.get("plan_id")) or inputs.get("candidate_id")
    try:
        result = check_plan_approval_gate(
            receipt_path=receipt_arg, ledger_path=ledger_arg, plan_id=plan_id,
            expected_plan_sha256=manifest.get("plan_sha256"),
            expected_base_commit=manifest.get("base_commit"), **extra,
        )
    except Exception:
        return {"ok": False, "code": "plan_gate_error"}
    return result if isinstance(result, Mapping) else {"ok": False, "code": "plan_gate_invalid"}


def _trace_plan_stage_root_span(plan_id, record, visibility, context, span_key, gate_ok):
    from synodx.telemetry.trace.trace_lane_registry import _plan_root_span
    root = _plan_root_span(plan_id, record, visibility, context, span_key)
    frozen_ms = _trace_plan_seconds_ms(record.get("frozen_at"))
    finalized_ms = _trace_plan_seconds_ms(record.get("finalized_at"))
    root["stage_id"], root["stage_label"] = "plan", "方案评审"
    root["group_id"], root["group_label"] = "plan", "方案评审"
    root["status"] = "ok" if gate_ok else "unknown"
    root["ts_ms"] = frozen_ms if frozen_ms is not None else finalized_ms
    root["duration_ms"] = max(0.0, float(finalized_ms) - float(frozen_ms)) if (frozen_ms is not None and finalized_ms is not None) else None
    if finalized_ms is not None:
        root["finished_ts_ms"] = finalized_ms
    else:
        root.pop("finished_ts_ms", None)
    return root


def _trace_plan_stage_reviews(plan_id, record, visibility, context, span_key, root_span):
    from synodx.telemetry.trace.trace_lane_registry import _flow, _plan_evidence_version, _plan_review_span
    spans, edges = [], []
    if not isinstance(visibility, Mapping):
        return spans, edges
    state = _text(record.get("state")) or "unknown"
    evidence = _plan_evidence_version(record, state)
    for round_key, round_label in (
        ("r1_submissions", "r1"), ("r2_submissions", "r2"),
    ):
        submissions = visibility.get(round_key)
        if not isinstance(submissions, list):
            continue
        for index, submission in enumerate(submissions):
            if not isinstance(submission, Mapping):
                continue
            review = _plan_review_span(
                plan_id, round_label, index, submission, record, context, span_key)
            review["stage_id"], review["stage_label"] = "plan", "方案评审"
            review["group_id"], review["group_label"] = "plan", "方案评审"
            spans.append(review)
            edges.append(_flow(
                f"plan-stage:{span_key}:{round_label}:{index}:reviews",
                "reviews", root_span["span_id"], review["span_id"], evidence))
    return spans, edges


def _trace_exec_wp_spans(spans):
    out = {}
    for span in spans:
        if not isinstance(span, Mapping) or span.get("source_kind") == "plan_review":
            continue
        wp = _text(span.get("wp_id"))
        sid = _text(span.get("span_id"))
        if not wp or not sid or sid.startswith("pending-wp:"):
            continue
        if wp == "__integration__" or ":audit:" in sid:
            continue
        role = str(span.get("role") or "").strip().lower()
        if role in ("review", "reviewer", "sup", "supervisor",
                    "audit", "advisory", "advisor"):
            continue
        if span.get("receipt_role") or span.get("audit_verdict"):
            continue
        out.setdefault(wp, []).append(span)
    return out


def _trace_plan_root_wps(exec_by_wp, edges):
    dep_targets = set()
    dep_present = False
    for edge in edges:
        if not isinstance(edge, Mapping) or edge.get("relation_type") != "depends_on":
            continue
        dep_present = True
        target = _text(edge.get("to_endpoint_id"))
        if target:
            dep_targets.add(target)
    if dep_present:
        targets_wp = {
            wp for wp, items in exec_by_wp.items()
            if any(_text(sp.get("span_id")) in dep_targets for sp in items)
        }
        return [wp for wp in sorted(exec_by_wp) if wp not in targets_wp]
    starts = {}
    for wp, items in exec_by_wp.items():
        values = [
            value for sp in items
            if (value := _optional_valid_ms(sp.get("ts_ms"))) is not None
        ]
        if values:
            starts[wp] = min(values)
    if not starts:
        return sorted(exec_by_wp)[:1]
    earliest = min(starts.values())
    return sorted(wp for wp, ts in starts.items() if ts == earliest)


def _trace_plan_trigger_edges(root_span, finish_ms, exec_by_wp, edges,
                              plan_id, gate_ok, evidence_version):
    if not gate_ok:
        return []
    out = []
    existing = {
        (e.get("from_endpoint_id"), e.get("to_endpoint_id"), e.get("relation_type"))
        for e in edges if isinstance(e, Mapping)
    }
    for wp in _trace_plan_root_wps(exec_by_wp, edges):
        items = exec_by_wp.get(wp) or []
        target_id = _text(items[0].get("span_id")) if items else None
        if not target_id:
            continue
        key = (root_span["span_id"], target_id, "triggers")
        if key in existing:
            continue
        existing.add(key)
        wp_ts = _optional_valid_ms(items[0].get("ts_ms"))
        state = "satisfied" if (
            finish_ms is not None and wp_ts is not None
            and float(finish_ms) <= float(wp_ts)) else "unknown"
        out.append({
            "flow_id": f"triggers:plan:{plan_id}->{wp}", "from_endpoint_id": root_span["span_id"],
            "to_endpoint_id": target_id, "relation_type": "triggers",
            "state": state, "evidence_version": evidence_version,
        })
    return out


def _trace_append_plan_stage(req_dir, root, manifest, budget, spans, edges, *,
                             catalog=None, project_id=None):
    from synodx.telemetry.trace.trace_lane_registry import _plan_evidence_version
    inputs = _trace_resolve_plan_inputs(req_dir, root, manifest, budget)
    record = inputs.get("record")
    if not isinstance(record, Mapping):
        return
    gate = _trace_check_manifest_plan_gate(req_dir, manifest, inputs, root=root)
    gate_ok = gate.get("ok") is True
    plan_id = _text(gate.get("plan_id")) if gate_ok else inputs.get("candidate_id")
    if not plan_id:
        return
    record = dict(record)
    record.setdefault("plan_id", plan_id)
    context = {
        "project_id": project_id or _text(manifest.get("project_id")) or "",
        "semantic_catalog": catalog,
        "actor_role": "operator",
    }
    try:
        visibility = round_visibility(record, actor_role="operator")
    except PlanCrossReviewPolicyError:
        visibility = {}
    span_key = plan_id
    exec_by_wp = _trace_exec_wp_spans(spans)
    root_span = _trace_plan_stage_root_span(
        plan_id, record, visibility, context, span_key, gate_ok)
    review_spans, review_edges = [], []
    if gate_ok:
        review_spans, review_edges = _trace_plan_stage_reviews(
            plan_id, record, visibility, context, span_key, root_span)
    spans.append(root_span)
    spans.extend(review_spans)
    edges.extend(review_edges)
    finish_ms = _trace_plan_seconds_ms(record.get("finalized_at"))
    digest = _text(gate.get("receipt_digest"))
    evidence = digest or _plan_evidence_version(
        record, _text(record.get("state")) or "unknown")
    edges.extend(_trace_plan_trigger_edges(
        root_span, finish_ms, exec_by_wp, edges, plan_id, gate_ok, evidence))


def _plan_collection_count(value) -> int:
    if isinstance(value, (dict, list, tuple)):
        return len(value)
    return 0


def _normalize_plan_review_counts(projection: dict, record) -> None:
    source = record if isinstance(record, dict) else {}
    for field, source_key in (
        ("r1_count", "r1_submissions"),
        ("r2_count", "r2_submissions"),
        ("required_seat_count", "required_seats"),
    ):
        existing = projection.get(field)
        if type(existing) is int and existing >= 0:
            projection[field] = existing
            continue
        projection[field] = _plan_collection_count(source.get(source_key))


def _project_plan(record, plan_id: str, role: str, *,
                  conflicting: bool = False) -> dict:
    entry = dict(record) if isinstance(record, dict) else {}
    entry.setdefault("plan_id", plan_id)
    has_receipt = isinstance(entry.get("approval_receipt"), dict)
    projection = round_visibility(entry, actor_role=role)
    if role == "viewer":
        for key in ("source_path", "approval_receipt", "r1_submissions",
                    "r2_submissions", "r1_reviews", "r2_reviews"):
            projection.pop(key, None)
        projection["redacted"] = True
    _normalize_plan_review_counts(projection, entry)
    projection["has_approval_receipt"] = bool(has_receipt)
    projection["conflicting"] = bool(conflicting)
    return projection
