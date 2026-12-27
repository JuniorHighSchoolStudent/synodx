"""Extracted submodule ``trace_review_targets`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from synodx.policy.plan_review.plan_cross_review_policy import (
    PlanCrossReviewPolicyError,
    round_visibility,
)
from synodx.policy.trace.trace_unified_helpers import _text
from synodx.telemetry.trace.trace_audit_hydration import (
    _trace_attach_review_evidence,
    _trace_audit_record_id,
    _trace_audit_span_id,
    _trace_audit_verdict_status,
)

from synodx.telemetry.trace.trace_lane_constants import (
    _apply_advisory_span_fields,
    _is_advisory_role,
)
from synodx.telemetry.trace.trace_manifest_text_parsers import _read_catalog_json
from synodx.telemetry.trace.trace_git_ancestry import (
    _HEX40_RE,
    _manifest_commit_dispatch_id,
    _trace_git_fn,
)
from synodx.telemetry.trace.trace_audit_failover_spans import (
    _trace_append_audit_failover_nodes,
    _trace_match_audit_telemetry,
)


def _trace_append_review_edge(
    target_id: str, span_id: str, edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
) -> None:
    key = (target_id, span_id, "reviews")
    if key not in existing_edges:
        existing_edges.add(key)
        edges.append({
            "flow_id": f"rev:{target_id}->{span_id}",
            "from_endpoint_id": target_id,
            "to_endpoint_id": span_id,
            "relation_type": "reviews",
            "state": "satisfied",
            "evidence_version": "wp-audit-receipt/1",
        })


def _trace_add_review_node(
    receipt: Mapping,
    receipt_role: str,
    wp_key: str,
    anchor_sha: str,
    task_key: str,
    target_span: Mapping,
    spans: list[dict],
    edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
    *,
    advisory: bool = False,
    telemetry: Mapping[str, list[dict]] | None = None,
    slice_id: str = "",
    plan_id: str | None = None,
    plan_anchor_digest: str | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
    seat: Mapping | None = None,
    req_dir: Path | None = None,
    root: Path | None = None,
    budget: dict | None = None,
) -> None:
    record_id = _trace_audit_record_id(
        receipt_role, wp_key, anchor_sha, receipt)
    span_id = _trace_audit_span_id(
        task_key, receipt_role, wp_key, anchor_sha, receipt)
    is_advisory = advisory or _is_advisory_role(receipt_role)
    if is_advisory:
        track_id = "cli_dispatch:advisory"
    elif receipt_role.upper().startswith("SUP-"):
        track_id = "cli_dispatch:supervision"
    else:
        track_id = "cli_dispatch:review"
    verdict = _text(receipt.get("verdict"))
    status = _trace_audit_verdict_status(verdict)
    seat_obj = receipt.get("seat") if isinstance(receipt.get("seat"), Mapping) else {}
    pool = _text(seat_obj.get("pool"))
    model = _text(seat_obj.get("model_id")) or _text(seat_obj.get("model"))
    observed_model = _text(seat_obj.get("observed_model_id"))
    span: dict = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": track_id,
        "source_kind": "cli_dispatch",
        "source_record_id": record_id,
        "wp_id": wp_key,
        "slice_id": slice_id or _text(receipt.get("slice_id")),
        "plan_id": plan_id,
        "plan_anchor_digest": plan_anchor_digest,
        "receipt_role": receipt_role,
        "ts_ms": None,
        "duration_ms": None,
        "status": status,
        "label": f"Advisory {receipt_role}" if is_advisory else f"Audit {receipt_role}",
        "is_model_call": True,
        "pool": pool,
        "configured_model": model,
        "selected_model": model,
        "observed_model_id": observed_model,
    }
    if verdict:
        span["audit_verdict"] = verdict
    matched = _trace_match_audit_telemetry(telemetry, receipt, slice_id, wp_key, receipt_role)
    _trace_attach_review_evidence(
        span, matched, receipt=receipt, seat=seat, receipt_role=receipt_role,
        wp_key=wp_key, slice_id=slice_id, verdict=verdict, pool=pool,
        model=model, observed_model=observed_model, catalog=catalog,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback, req_dir=req_dir,
        root=root, budget=budget, is_advisory=is_advisory)
    if is_advisory:
        span["role_label"] = "顾问席（0 票权）"
        _apply_advisory_span_fields(span, receipt_role, force=True)
    spans.append(span)
    _trace_append_audit_failover_nodes(
        receipt, receipt_role, wp_key, anchor_sha, task_key,
        span_id, track_id, spans, edges, existing_edges,
        slice_id=slice_id, plan_id=plan_id,
        plan_anchor_digest=plan_anchor_digest, telemetry=telemetry,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    _trace_append_review_edge(target_span["span_id"], span_id, edges, existing_edges)


def _trace_unique_tip_commit(
    root: Path,
    matched_commits: list[Mapping],
) -> Mapping | None:
    if len(matched_commits) < 2:
        return matched_commits[0] if len(matched_commits) == 1 else None
    pairs: list[tuple[Mapping, str]] = []
    for item in matched_commits:
        sha = (_text(item.get("commit")) or "").lower()
        if not _HEX40_RE.match(sha):
            return None
        pairs.append((item, sha))
    git_fn = _trace_git_fn()
    if git_fn is None:
        return None
    tips: list[Mapping] = []
    for idx, (commit, cand_sha) in enumerate(pairs):
        if all(
            git_fn(root, "merge-base", "--is-ancestor", other_sha, cand_sha) is not None
            for other_idx, (_, other_sha) in enumerate(pairs)
            if other_idx != idx
        ):
            tips.append(commit)
    return tips[0] if len(tips) == 1 else None


def _trace_audit_target(
    req_dir: Path,
    root: Path,
    budget: dict,
    commits: list,
    wp_key: str,
    anchor_sha: str,
    candidates: list[dict],
    *,
    manifest_code_anchor: str | None = None,
) -> dict | None:
    norm_anchor = (anchor_sha or "").strip().lower()
    if not norm_anchor:
        return None
    matched_commits: list[Mapping] = []
    for c in commits:
        if not isinstance(c, Mapping):
            continue
        wp = _text(c.get("wp_id")) or _text(c.get("work_package"))
        sha = (_text(c.get("commit")) or "").lower()
        if wp == wp_key and sha == norm_anchor:
            matched_commits.append(c)
    if len(matched_commits) > 1:
        return None
    commit: Mapping | None = matched_commits[0] if matched_commits else None
    if commit is None:
        manifest_anchor = (_text(manifest_code_anchor) or "").lower()
        if not (_HEX40_RE.match(manifest_anchor) and norm_anchor == manifest_anchor):
            return None
        for c in commits:
            if not isinstance(c, Mapping):
                continue
            if wp_key == "__integration__":
                sha = (_text(c.get("commit")) or "").lower()
                if sha == manifest_anchor:
                    matched_commits.append(c)
            else:
                wp = _text(c.get("wp_id")) or _text(c.get("work_package"))
                if wp == wp_key:
                    matched_commits.append(c)
        if wp_key == "__integration__":
            commit = matched_commits[0] if len(matched_commits) == 1 else None
        else:
            commit = _trace_unique_tip_commit(root, matched_commits)
        if commit is None:
            return None
    did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
    if not did:
        return None
    filtered = [sp for sp in candidates if _text(sp.get("source_record_id")) == did]
    if "attempt_index" in commit:
        attempt = commit.get("attempt_index")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            return None
        suffix = f":{attempt}"
        filtered = [
            sp for sp in filtered
            if isinstance(_text(sp.get("span_id")), str) and _text(sp.get("span_id")).endswith(suffix)
        ]
    if len(filtered) != 1:
        return None
    return filtered[0]


def _trace_audit_visible(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    seat: Mapping,
) -> bool:
    if seat.get("disclosed") is False:
        return False
    if not bool(seat.get("blind")):
        return True
    if seat.get("disclosed") is not True:
        return False
    plan_id = _text(manifest.get("plan_id"))
    plan_sha256 = _text(manifest.get("plan_sha256"))
    if not plan_id or not plan_sha256:
        return False
    ledger = _read_catalog_json(req_dir / "plan-review-ledger.json", root, budget)
    if not isinstance(ledger, Mapping):
        return False
    if ledger.get("schema") != "plan-cross-review-ledger/1":
        return False
    plans = ledger.get("plans")
    if not isinstance(plans, Mapping):
        return False
    record = plans.get(plan_id)
    if not isinstance(record, dict):
        return False
    if _text(record.get("plan_id")) != plan_id:
        return False
    if _text(record.get("superseded_by")):
        return False
    anchor = record.get("anchor")
    if not isinstance(anchor, Mapping):
        return False
    if _text(anchor.get("plan_sha256")) != plan_sha256:
        return False
    sealed_at = record.get("r1_sealed_at")
    if isinstance(sealed_at, bool) or not isinstance(sealed_at, int) or sealed_at <= 0:
        return False
    try:
        visibility = round_visibility(record, actor_role="viewer")
    except PlanCrossReviewPolicyError:
        return False
    if not isinstance(visibility, Mapping):
        return False
    return visibility.get("blind_isolated") is False


def _trace_wp_review_seats(
    wp_cfg: Mapping,
) -> list[tuple[Mapping, bool]]:
    out: list[tuple[Mapping, bool]] = []
    formal = wp_cfg.get("audit_seats")
    if isinstance(formal, list):
        out.extend((seat, False) for seat in formal if isinstance(seat, Mapping))
    advisory = wp_cfg.get("advisory_audit_seats")
    if isinstance(advisory, list):
        out.extend((seat, True) for seat in advisory if isinstance(seat, Mapping))
    return out


def plan_sha256(record: Mapping) -> str:
    """Public contract helper: primary plan digest from record or anchor."""
    sha = _text(record.get("plan_sha256"))
    if sha:
        return sha
    anchor = record.get("anchor")
    if isinstance(anchor, Mapping):
        sha = _text(anchor.get("plan_sha256"))
        if sha:
            return sha
    return ""
