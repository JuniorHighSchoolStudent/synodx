"""Layer 5: audit dispatch-receipt hydration, attribution and display-title helpers."""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
from synodx.runtime.paths import reject_reparse_chain
from synodx.policy.trace.trace_unified_helpers import _duration_value, _number, _optional_valid_ms, _text

_S5_EVIDENCE_KEYS = (
    "acceptance_receipt", "local_merge_commit", "published_ref", "archive_receipt",
)


def _trace_audit_verdict_status(verdict: object) -> str:
    token = (_text(verdict) or "").upper()
    if token in {"PASS", "SUPPORT", "APPROVE", "APPROVED", "CLEAR", "CONCERNS"}:
        return "ok"
    if token in {"FAIL", "REJECT", "CHANGES_REQUESTED"}:
        return "failed"
    if token in {"HOLD", "BLOCKED", "BLOCK"}:
        return "blocked"
    return "unknown"


def _trace_audit_record_id(
    receipt_role: str, wp_key: str, anchor_sha: str, receipt: Mapping,
) -> str:
    audit_id = f"{receipt_role}+{wp_key}+{anchor_sha}"
    if not isinstance(receipt, Mapping):
        return audit_id
    parts = []
    for key in ("dispatch_id", "logical_audit_id", "raw_receipt_sha256"):
        value = _text(receipt.get(key))
        if value is not None:
            parts.append(value)
    if not parts:
        return audit_id
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
    return f"{audit_id}:{digest}"


def _trace_audit_span_id(
    task_key: str, receipt_role: str, wp_key: str, anchor_sha: str,
    receipt: Mapping,
) -> str:
    record_id = _trace_audit_record_id(
        receipt_role, wp_key, anchor_sha, receipt)
    return f"manifest:{task_key}:audit:{record_id}"


def _trace_receipt_dispatch_id(receipt: Mapping) -> str | None:
    did = _text(receipt.get("dispatch_id"))
    if did:
        return did
    execution = receipt.get("execution")
    if isinstance(execution, Mapping):
        did = _text(execution.get("dispatch_id"))
        if did:
            return did
    nested = receipt.get("audit_dispatch_receipt")
    if isinstance(nested, Mapping):
        did = _text(nested.get("dispatch_id"))
        if did:
            return did
        nested_execution = nested.get("execution")
        if isinstance(nested_execution, Mapping):
            return _text(nested_execution.get("dispatch_id"))
    return None


def _trace_audit_record_verdict(record: Mapping) -> str | None:
    return _text(record.get("audit_verdict")) or _text(record.get("verdict"))


def _trace_audit_candidate_score(
    record: Mapping, receipt: Mapping,
) -> tuple[bool, bool, bool]:
    seat = receipt.get("seat") if isinstance(receipt.get("seat"), Mapping) else {}
    seat_pool = _text(seat.get("pool"))
    seat_model = _text(seat.get("model_id")) or _text(seat.get("model"))
    verdict = _text(receipt.get("verdict"))
    rec_verdict = _trace_audit_record_verdict(record)
    return (
        seat_pool is not None and _text(record.get("pool")) == seat_pool,
        seat_model is not None and _text(record.get("model")) == seat_model,
        (
            verdict is not None
            and rec_verdict is not None
            and rec_verdict.upper() == verdict.upper()
        ),
    )


def _trace_resolve_request_relpath(req_dir, root, ref):
    text = str(ref).replace("\\", "/").strip() if ref is not None else ""
    if not text or "\x00" in text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    try:
        rel = Path(text)
    except (OSError, ValueError):
        return None
    if rel.is_absolute() or ".." in text.split("/"):
        return None
    candidate = Path(req_dir) / rel
    try:
        reject_reparse_chain(candidate)
        resolved = candidate.resolve()
        req_real = Path(req_dir).resolve()
        root_real = Path(root).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not resolved.is_relative_to(root_real) or not resolved.is_relative_to(req_real):
        return None
    if not resolved.is_file():
        return None
    return candidate


def _trace_read_audit_dispatch_receipt(req_dir, root, budget, seat, receipt):
    from synodx.telemetry.trace.trace_lane_registry import _read_catalog_json
    ref = None
    if isinstance(seat, Mapping):
        ref = _text(seat.get("dispatch_receipt_path"))
    if ref is None and isinstance(receipt, Mapping):
        ref = _text(receipt.get("audit_dispatch_receipt_path"))
    if ref is None:
        return None
    path = _trace_resolve_request_relpath(req_dir, root, ref)
    if path is None:
        return None
    data = _read_catalog_json(path, root, budget)
    if not isinstance(data, Mapping) or data.get("schema") != "dispatch-receipt/1":
        return None
    audit_did = _trace_receipt_dispatch_id(receipt) if isinstance(receipt, Mapping) else None
    dispatch_did = _trace_receipt_dispatch_id(data)
    if audit_did and dispatch_did and audit_did != dispatch_did:
        return None
    return data


def _trace_review_attribution(receipt, seat, dispatch_receipt):
    units = []
    execution = (
        dispatch_receipt.get("execution")
        if isinstance(dispatch_receipt, Mapping) else None
    )
    executed = execution.get("executed_seat") if isinstance(execution, Mapping) else None
    for value in (
        seat,
        receipt.get("seat") if isinstance(receipt, Mapping) else None,
        executed,
    ):
        if isinstance(value, Mapping):
            units.append(value)
    family = tier = None
    for unit in units:
        if family is None:
            family = _text(unit.get("family")) or _text(unit.get("origin_family"))
        if tier is None:
            tier = _text(unit.get("tier")) or _text(unit.get("capability_tier"))
    return family, tier


def _trace_apply_review_attribution(span, receipt, seat, dispatch_receipt):
    family, tier = _trace_review_attribution(receipt, seat, dispatch_receipt)
    if family:
        span["origin_family"] = family
    if tier:
        span["tier"] = tier
    execution = (
        dispatch_receipt.get("execution")
        if isinstance(dispatch_receipt, Mapping) else None
    )
    executed = execution.get("executed_seat") if isinstance(execution, Mapping) else None
    if not isinstance(executed, Mapping):
        return
    if not _text(span.get("pool")):
        span["pool"] = _text(executed.get("pool"))
    model = _text(executed.get("model_id")) or _text(executed.get("model"))
    if model and not _text(span.get("selected_model")):
        span["configured_model"] = model
        span["selected_model"] = model


def _trace_review_finished_ms(dispatch_receipt):
    if not isinstance(dispatch_receipt, Mapping):
        return None
    renewal = dispatch_receipt.get("evidence_renewal")
    if not isinstance(renewal, Mapping):
        return None
    for key in ("recorded_at", "last_invoked_at"):
        value = renewal.get(key)
        if _number(value) and float(value) >= 0:
            return int(round(float(value) * 1000))
    return None


def _trace_apply_dispatch_receipt_telemetry(
    span, dispatch_receipt, *, pricing_table=None, public_prior=None,
    allow_prior_fallback=True,
):
    execution = dispatch_receipt.get("execution") if isinstance(dispatch_receipt, Mapping) else None
    execution = execution if isinstance(execution, Mapping) else {}
    duration = _duration_value(execution.get("duration_ms"))
    finished = _trace_review_finished_ms(dispatch_receipt)
    span["duration_ms"] = duration
    if finished is not None:
        span["ts_ms"] = max(0, finished - duration) if duration is not None else finished
        span["finished_ts_ms"] = finished
    else:
        span["ts_ms"] = None
        span.pop("finished_ts_ms", None)
    usage = dispatch_receipt.get("token_usage")
    span["token_usage"] = copy.deepcopy(usage) if isinstance(usage, Mapping) else None
    effective_prior = public_prior if allow_prior_fallback else None
    cost_est = resolve_effective_record_cost(
        dispatch_receipt, pricing_table=pricing_table, prior=effective_prior)
    span["cost_estimate"] = cost_est
    span["cost_source"] = _text(cost_est.get("cost_source")) or "unknown"


def _trace_audit_display_title(span, receipt_role, wp_key, is_advisory):
    from synodx.telemetry.trace.trace_lane_registry import _INTEGRATION_DISPLAY_TITLE, _clean_display_title_text, _semantic_role_label
    role_label = "顾问席" if is_advisory else _semantic_role_label(receipt_role)
    used_wp_title = False
    if wp_key == "__integration__":
        subject = _INTEGRATION_DISPLAY_TITLE
    else:
        subject = _clean_display_title_text(span.get("wp_title"))
        if subject and not subject.lower().startswith(("audit ", "advisory ")):
            used_wp_title = True
        else:
            subject = _clean_display_title_text(span.get("wp_id"))
        if not subject or subject.lower().startswith(("audit ", "advisory ")):
            subject = "任务核查"
    if not role_label or subject == role_label:
        base = subject
    elif subject.startswith(f"{role_label} · "):
        base = subject
    else:
        base = f"{role_label} · {subject}"
    untimed_fallback = (
        not used_wp_title
        and wp_key != "__integration__"
        and span.get("ts_ms") is None
    )
    role_tag = _text(receipt_role)
    if untimed_fallback and role_tag:
        prefix = "Advisory" if is_advisory else "Audit"
        suffix = f"{prefix} {role_tag}"
        if not base.endswith(suffix):
            return f"{base} · {suffix}"
    return base


def _trace_enrich_review_span(span, enrich_rec, catalog, receipt_role, wp_key, is_advisory):
    from synodx.telemetry.trace.trace_lane_registry import _enrich_span_semantics, _semantic_titles_from_sha
    if isinstance(catalog, Mapping) and isinstance(enrich_rec, dict):
        digest = _text(span.get("plan_anchor_digest"))
        if digest and not enrich_rec.get("wp_title"):
            found = _semantic_titles_from_sha(
                catalog, _text(span.get("plan_id")) or "", digest, wp_key)
            for key in ("task_title", "wp_title", "slice_title"):
                if found.get(key) and not enrich_rec.get(key):
                    enrich_rec[key] = found[key]
    _enrich_span_semantics(span, enrich_rec, catalog)
    span["display_title"] = _trace_audit_display_title(
        span, receipt_role, wp_key, is_advisory)
    return span


def _trace_attach_review_evidence(
    span, matched, *, receipt, seat, receipt_role, wp_key, slice_id, verdict,
    pool, model, observed_model, catalog, pricing_table, public_prior,
    allow_prior_fallback, req_dir, root, budget, is_advisory,
):
    from synodx.telemetry.trace.trace_lane_registry import _trace_apply_review_telemetry
    family, tier = _trace_review_attribution(receipt, seat, None)
    dispatch_receipt = None
    if (matched is None or family is None or tier is None) and (
            req_dir is not None and root is not None and budget is not None):
        dispatch_receipt = _trace_read_audit_dispatch_receipt(
            req_dir, root, budget, seat, receipt)
    enrich_rec = _trace_apply_review_telemetry(
        span, matched, receipt_role=receipt_role, wp_key=wp_key,
        slice_id=slice_id, verdict=verdict, pool=pool, model=model,
        observed_model=observed_model, pricing_table=pricing_table,
        public_prior=public_prior, allow_prior_fallback=allow_prior_fallback)
    if matched is None and dispatch_receipt is not None:
        _trace_apply_dispatch_receipt_telemetry(
            span, dispatch_receipt, pricing_table=pricing_table,
            public_prior=public_prior, allow_prior_fallback=allow_prior_fallback)
    _trace_apply_review_attribution(span, receipt, seat, dispatch_receipt)
    return _trace_enrich_review_span(
        span, enrich_rec, catalog, receipt_role, wp_key, is_advisory)


def _trace_public_s5_evidence(value):
    if not isinstance(value, Mapping):
        return None
    refs = {}
    for key in _S5_EVIDENCE_KEYS:
        raw = value.get(key)
        if isinstance(raw, str) and raw.strip():
            refs[key] = raw.strip()
    return refs or None


def _trace_manifest_s5_evidence(req_dir, root, manifest, budget):
    from synodx.telemetry.trace.trace_lane_registry import _decode_utf8_head_strict, _read_result_md_cached, _trace_result_md_parse
    out = {}
    raw = _trace_public_s5_evidence(manifest.get("s5_evidence"))
    if raw:
        out.update(raw)
    def _exists(rel):
        return _trace_resolve_request_relpath(req_dir, root, rel) is not None
    acceptance = _text(manifest.get("acceptance_receipt"))
    if not acceptance:
        receipt_rel = _text(manifest.get("plan_approval_receipt_path")) or "plan-approval-receipt.json"
        if _exists(receipt_rel):
            acceptance = receipt_rel
    if not acceptance and _exists("result.md"):
        acceptance = "result.md"
    if acceptance:
        out.setdefault("acceptance_receipt", acceptance)
    merge = _text(manifest.get("local_merge_commit"))
    if not merge and _exists("result.md"):
        raw_result = _read_result_md_cached(req_dir, root, budget)
        if raw_result:
            try:
                text = _decode_utf8_head_strict(raw_result, truncated=False)
            except UnicodeDecodeError:
                text = ""
            merged, shas = _trace_result_md_parse(text) if text else (False, [])
            if merged and shas:
                merge = shas[0]
    if not merge:
        merge = _text(manifest.get("code_anchor_commit"))
    if merge:
        out.setdefault("local_merge_commit", merge)
    for key in ("published_ref", "archive_receipt"):
        value = _text(manifest.get(key))
        if value:
            out.setdefault(key, value)
    if "archive_receipt" not in out and _exists("archive-manifest.json"):
        out["archive_receipt"] = "archive-manifest.json"
    return out or None


def _trace_task_duration_ms(started, finished, observed):
    start_ms = _optional_valid_ms(started)
    finish_ms = _optional_valid_ms(finished)
    if start_ms is not None and finish_ms is not None and float(finish_ms) >= float(start_ms):
        return int(round(float(finish_ms) - float(start_ms)))
    obs_ms = _optional_valid_ms(observed)
    return int(round(float(obs_ms))) if obs_ms is not None else None


def _trace_detail_group_fields(
    sp: Mapping, raw_wp: str | None, is_viewer: bool,
) -> tuple[str, str, str]:
    explicit_group = _text(sp.get("group_id"))
    if explicit_group and _text(sp.get("stage_id")) == "plan":
        group_kind = "restricted" if is_viewer else "plan"
        return explicit_group, group_kind, _text(sp.get("group_label")) or "方案评审"
    if raw_wp:
        group_kind = "restricted" if is_viewer else "wp"
        wp_title = _text(sp.get("wp_title"))
        if wp_title and not wp_title.startswith(raw_wp):
            group_label = f"{raw_wp} · {wp_title}"
        else:
            group_label = f"WP {raw_wp}"
        return f"group:{raw_wp}", group_kind, group_label
    group_kind = "restricted" if is_viewer else "unassigned"
    return "group:unassigned", group_kind, "Unassigned"
