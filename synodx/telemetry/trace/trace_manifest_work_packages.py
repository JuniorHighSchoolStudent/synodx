"""Extracted submodule ``trace_manifest_work_packages`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.policy.trace.trace_unified_helpers import _text
from synodx.telemetry.trace.trace_plan_closure import _trace_depends_on_state

from synodx.telemetry.trace.trace_lane_constants import _empty_diag
from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _read_catalog_json,
    _resolve_dual_base_relpath,
    _safe_read_catalog_bytes,
)
from synodx.telemetry.trace.trace_task_primitives import _trace_normalize_status
from synodx.telemetry.trace.trace_git_ancestry import (
    _manifest_commit_dispatch_id,
    _trace_has_valid_running_lease,
    _trace_manifest_unique_run,
    _trace_parse_terminal_at_ms,
)
from synodx.telemetry.trace.trace_result_verification import _trace_result_md_outcome


def _trace_manifest_outcome(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
    run_id: str,
    *,
    git_cache: Mapping | None = None,
) -> tuple[str, int | None, str | None]:
    status, finished_at_ms, term_src = "unknown", None, None
    res_path = req_dir / "result.json"
    try:
        res_present = res_path.exists() or res_path.is_symlink()
    except OSError:
        res_present = True
    if not res_present:
        if git_cache is None:
            return _trace_result_md_outcome(req_dir, root, manifest, budget)
        return _trace_result_md_outcome(
            req_dir, root, manifest, budget, git_cache=git_cache,
        )
    res = _read_catalog_json(res_path, root, budget)
    if not isinstance(res, Mapping) or _text(res.get("request_id")) != req_dir.name:
        return status, finished_at_ms, term_src
    if "superseded" in res or "superseded_by" in res:
        return status, finished_at_ms, term_src
    if _text(res.get("project_id")) not in (None, project_id):
        return status, finished_at_ms, term_src
    if "run_id" in res:
        # Explicit mismatch or empty value is always rejected.
        if _text(res.get("run_id")) != run_id:
            return status, finished_at_ms, term_src
    elif _trace_manifest_unique_run(
        req_dir, root, manifest, budget, telemetry, project_id, slice_id
    ) != run_id:
        # No run_id at all: only the manifest's own unique, fully bound run qualifies.
        return status, finished_at_ms, term_src
    raw_status, ts_ms = (
        (_text(res.get("status")) or "").lower(),
        _trace_parse_terminal_at_ms(res.get("terminal_at")),
    )
    start_ms = _trace_parse_terminal_at_ms(manifest.get("started_at"))
    if (
        raw_status in {"completed", "failed", "cancelled"}
        and ts_ms is not None
        and (start_ms is None or ts_ms >= start_ms)
    ):
        status, finished_at_ms, term_src = _trace_normalize_status(raw_status), ts_ms, "task_receipt"
    elif (
        raw_status in {"queued", "blocked", "paused", "awaiting_approval"}
        and res.get("terminal_at") is None
    ):
        status = _trace_normalize_status(raw_status)
    elif (
        raw_status == "running"
        and res.get("terminal_at") is None
        and _trace_has_valid_running_lease(
            res, req_dir, root, manifest, budget, telemetry, slice_id, run_id
        )
    ):
        status = "running"
    return status, finished_at_ms, term_src


def _trace_bind_commit_records(
    commit: Mapping,
    req_dir: Path,
    root: Path,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    anchor: str | None,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
    if not did:
        return []
    conflicted = conflicted_dispatch_ids or ()
    c_wp = _text(commit.get("wp_id")) or _text(commit.get("work_package"))
    matched: list[dict] = []
    for rec in telemetry.get(did, ()):
        r_wp = _text(rec.get("wp_id"))
        if c_wp and r_wp and c_wp != r_wp:
            continue
        r_slice = _text(rec.get("slice_id"))
        if r_slice is None:
            if did in conflicted:
                continue
        elif r_slice != slice_id:
            continue
        r_run = _text(rec.get("run_id"))
        if r_run and r_run != run_id:
            continue
        r_anchor = _text(rec.get("plan_anchor_digest"))
        if anchor and r_anchor and r_anchor != anchor:
            continue
        matched.append({**rec, "dispatch_id": did, "wp_id": r_wp or c_wp})
    return matched


def _trace_manifest_observed_bounds(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
) -> tuple[int | None, int | None, int | None, str | None]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    anchor = _text(manifest.get("plan_sha256"))
    starts: list[float] = []
    ends: list[float] = []
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        for rec in _trace_bind_commit_records(
            commit, req_dir, root, budget, telemetry, run_id, slice_id, anchor,
            conflicted_dispatch_ids=conflicted_dispatch_ids,
        ):
            norm = _dispatch_analytics.normalize_telemetry_timestamps(rec)
            start = norm.get("started_at_ms")
            end = norm.get("finished_at_ms")
            if start is None and end is None:
                display = norm.get("display_ts_ms")
                if display is None:
                    continue
                start = end = display
            elif start is None:
                start = end
            elif end is None:
                end = start
            starts.append(float(start))
            ends.append(float(end))
    if not starts:
        return None, None, None, None
    obs_start = int(round(min(starts)))
    obs_end = int(round(max(ends)))
    return obs_start, obs_end, max(0, obs_end - obs_start), "telemetry_bounds"


_IMPLEMENT_MATERIAL_RE = re.compile(r"^\.trellis/tasks/[^/]+/implement\.jsonl$")


def _trace_record_diag_note(by_source: dict, key: str, value: object) -> None:
    diag = by_source.setdefault("dispatch_telemetry", _empty_diag())
    bucket = diag.setdefault(key, [])
    if isinstance(bucket, list) and value not in bucket:
        bucket.append(value)


def _trace_parse_work_packages(raw: bytes) -> dict:
    try:
        from synodx.telemetry.bootstrap.trellis_dispatch_context import parse_trellis_work_packages
    except ImportError:
        return {}
    if not callable(parse_trellis_work_packages):
        return {}
    try:
        parsed = parse_trellis_work_packages(raw)
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _trace_collect_depends_on_edges(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    span_by_wp: dict[str, list[dict]],
    by_source: dict,
) -> list[dict]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    wp_materials: dict[str, tuple[str, dict]] = {}
    conflicted_wps: set[str] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        rel_receipt = commit.get("receipt_path")
        if not rel_receipt:
            continue
        receipt_path = _resolve_dual_base_relpath(req_dir, root, rel_receipt, budget=budget)
        if receipt_path is None:
            _trace_record_diag_note(by_source, "unsafe_paths", str(rel_receipt))
            continue
        receipt = _read_catalog_json(receipt_path, root, budget)
        if not isinstance(receipt, Mapping):
            _trace_record_diag_note(by_source, "receipt_mismatches", str(rel_receipt))
            continue
        materials = receipt.get("materials")
        if not isinstance(materials, list):
            continue
        for mat in materials:
            if not isinstance(mat, Mapping) or budget.get("exhausted"):
                continue
            m_rel = _text(mat.get("path"))
            m_sha = (_text(mat.get("sha256")) or "").lower()
            if not m_rel or not _IMPLEMENT_MATERIAL_RE.match(m_rel) or len(m_sha) != 64:
                continue
            mat_path = _resolve_dual_base_relpath(req_dir, root, m_rel, budget=budget)
            if mat_path is None:
                _trace_record_diag_note(by_source, "unsafe_paths", m_rel)
                continue
            got = _safe_read_catalog_bytes(mat_path, root, budget, max_bytes=budget["max_plan_bytes"])
            if got is None:
                _trace_record_diag_note(by_source, "warnings", f"unreadable_material:{m_rel}")
                continue
            raw, truncated = got
            if truncated or hashlib.sha256(raw).hexdigest().lower() != m_sha:
                _trace_record_diag_note(by_source, "receipt_mismatches", f"sha_mismatch:{m_rel}")
                continue
            wps = _trace_parse_work_packages(raw)
            for wp_id, spec in wps.items():
                wp_key = _text(wp_id)
                if not wp_key or not isinstance(spec, Mapping):
                    continue
                if wp_key in conflicted_wps:
                    continue
                prev = wp_materials.get(wp_key)
                if prev is not None and prev[0] != m_sha:
                    _trace_record_diag_note(by_source, "version_conflicts", f"conflict:{wp_key}")
                    wp_materials.pop(wp_key, None)
                    conflicted_wps.add(wp_key)
                    continue
                wp_materials[wp_key] = (m_sha, spec)
    for wp in sorted(wp_materials):
        if wp not in span_by_wp:
            span_by_wp[wp] = [{"span_id": "pending-wp:" + wp, "_pending_wp": True}]
    edges: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    for dst_wp, (m_sha, spec) in sorted(wp_materials.items()):
        deps = spec.get("depends_on")
        if not isinstance(deps, list):
            continue
        dst_spans = span_by_wp.get(dst_wp) or []
        if not dst_spans:
            continue
        dst_node = dst_spans[0]["span_id"]
        for raw_dep in deps:
            src_wp = _text(raw_dep)
            if not src_wp or src_wp == dst_wp or src_wp in conflicted_wps:
                continue
            src_spans = span_by_wp.get(src_wp) or []
            if not src_spans:
                continue
            src_node = src_spans[-1]["span_id"]
            pair = (src_node, dst_node)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            edges.append(
                {
                    "flow_id": f"dep:{src_wp}->{dst_wp}",
                    "from_endpoint_id": src_node,
                    "to_endpoint_id": dst_node,
                    "relation_type": "depends_on",
                    "state": _trace_depends_on_state(src_spans, dst_spans),
                    "evidence_version": f"trellis-implement-jsonl/1:{m_sha[:12]}",
                }
            )
    return edges


def _explicit_attempt_index(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _filter_explicit_attempt(
    records: list, attempt_index: int | None,
) -> list:
    if attempt_index is None:
        return records
    return [
        rec for rec in records
        if _explicit_attempt_index(rec.get("attempt_index")) in (None, attempt_index)
    ]
