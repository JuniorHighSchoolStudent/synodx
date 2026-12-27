"""Extracted submodule ``trace_semantic_dirs`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.paths import reject_reparse_chain
from synodx.policy.trace.trace_unified_helpers import _text
from synodx.telemetry.trace.trace_audit_hydration import _trace_public_s5_evidence
from synodx.telemetry.trace.trace_plan_closure import (
    _trace_append_plan_stage,
    _trace_append_produces_edges,
)

from synodx.telemetry.trace.trace_lane_constants import (
    _SEMANTIC_BUDGET_TUPLE,
    _SEMANTIC_CATALOG_CACHE,
    _SEMANTIC_RECENT_TARGET_LIMIT,
)
from synodx.telemetry.trace.trace_manifest_text_parsers import _record_fingerprint
from synodx.telemetry.trace.trace_task_primitives import _trace_opaque_key, _trace_task_error
from synodx.telemetry.trace.trace_manifest_work_packages import _trace_collect_depends_on_edges
from synodx.telemetry.trace.trace_manifest_reviews import _trace_append_audit_reviews
from synodx.telemetry.trace.trace_history_dag import (
    _semantic_budget,
    _trace_build_manifest_spans_and_edges,
)
from synodx.telemetry.trace.trace_semantic_indexer import (
    _semantic_cache_put,
    _semantic_fingerprint_current,
    _semantic_scan_request_dir,
    _semantic_slice_approved_shas,
)


def _trace_populate_selected_manifest_task(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    task_key: str,
    root_task: dict,
    req_by_source: dict,
    *,
    conflicted_dids: set[str],
    pricing_table: Mapping | None,
    public_prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> None:
    """Populate spans, pending WP markers, and dependency/review edges for a selected task."""
    plan_id = _text(manifest.get("plan_id"))
    catalog = _load_semantic_work_package_catalog(
        root,
        target_dispatch_ids=list(telemetry.keys())[:_SEMANTIC_RECENT_TARGET_LIMIT],
        target_plan_ids=[plan_id] if plan_id else [],
        target_slice_ids=[slice_id],
    )
    spans, edges = _trace_build_manifest_spans_and_edges(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
        conflicted_dispatch_ids=conflicted_dids,
        catalog=catalog, pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    span_by_wp: dict[str, list[dict]] = {}
    for sp in spans:
        wp = _text(sp.get("wp_id"))
        if wp:
            span_by_wp.setdefault(wp, []).append(sp)
    edges.extend(
        _trace_collect_depends_on_edges(req_dir, root, manifest, budget, span_by_wp, req_by_source)
    )
    _trace_append_audit_reviews(
        req_dir, root, manifest, budget, slice_id, task_key, spans, edges, req_by_source,
        telemetry=telemetry, catalog=catalog,
        pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
    )
    _trace_append_produces_edges(manifest, spans, edges)
    _trace_append_plan_stage(
        req_dir, root, manifest, budget, spans, edges,
        catalog=catalog, project_id=_text(manifest.get("project_id")),
    )
    s5_evidence = _trace_public_s5_evidence(root_task.get("s5_evidence"))
    if s5_evidence is not None:
        for span in spans:
            if isinstance(span, dict) and not isinstance(span.get("s5_evidence"), Mapping):
                span["s5_evidence"] = copy.deepcopy(s5_evidence)
    if budget.get("exhausted") or budget.get("truncated"):
        raise _trace_task_error(503, "trace_source_unavailable")
    root_task["spans"] = spans
    root_task["_pending_wps"] = [
        wp for wp, entries in span_by_wp.items()
        if any(isinstance(e, Mapping) and e.get("_pending_wp") for e in entries)
    ]
    root_task["edges"] = edges


def _trace_viewer_item(item: Mapping, project_id: str, salt: str) -> dict:
    key = _trace_opaque_key("task", str(item.get("task_key") or ""), salt)
    run = _trace_opaque_key("run", str(item.get("run_version") or ""), salt)
    return {
        "task_key": key,
        "run_version": run,
        "title": "任务",
        "status": item.get("status") or "unknown",
        "started_at_ms": item.get("started_at_ms"),
        "finished_at_ms": item.get("finished_at_ms"),
        "terminal_source": None,
    }


def _trace_project_public_dto(task: Mapping, project_id: str, is_viewer: bool, salt: str) -> dict:
    if is_viewer:
        return _trace_viewer_item(task, project_id, salt)
    dto = {
        k: task.get(k)
        for k in (
            "task_key",
            "run_version",
            "title",
            "status",
            "started_at_ms",
            "finished_at_ms",
            "terminal_source",
            "observed_started_at_ms",
            "observed_finished_at_ms",
            "observed_duration_ms",
            "time_source",
        )
    }
    dto["duration_ms"] = (
        task.get("duration_ms") if task.get("duration_ms") is not None
        else task.get("observed_duration_ms")
    )
    span_count = task.get("span_count")
    if not (isinstance(span_count, int) and not isinstance(span_count, bool) and span_count >= 0):
        spans = task.get("spans")
        span_count = len(spans) if isinstance(spans, list) else 0
    dto["span_count"] = span_count
    s5_evidence = _trace_public_s5_evidence(task.get("s5_evidence"))
    if s5_evidence is not None:
        dto["s5_evidence"] = s5_evidence
    return dto


def _semantic_cache_fingerprint(budget: dict, targets: dict) -> tuple:
    return (
        tuple(budget["fingerprint"]),
        bool(budget["truncated"]),
        bool(budget["exhausted"]),
        tuple(targets["dispatch_ids"]),
        tuple(targets["plan_ids"]),
        tuple(targets["slice_ids"]),
    )


def _semantic_child_request_dirs(requests: Path) -> dict:
    children: dict = {}
    try:
        items = list(requests.iterdir())
    except OSError:
        return children
    for candidate in items:
        try:
            reject_reparse_chain(candidate)
            if not candidate.is_dir():
                continue
            mtime_ns = candidate.stat().st_mtime_ns
        except (OSError, ValueError, RuntimeError):
            continue
        children[candidate.name] = (candidate, mtime_ns)
    return children


_GENERIC_SLICE_PREFIXES = frozenset({"ac", "prod", "slice"})


def _strip_generic_slice_prefix(parts: list) -> list:
    """Drop leading generic scope tokens when enough core tokens remain."""
    stripped = list(parts)
    while stripped and stripped[0] in _GENERIC_SLICE_PREFIXES:
        stripped.pop(0)
    return stripped if len(stripped) >= 2 else list(parts)


def _slice_id_dir_match_score(slice_id: object, dir_name: str) -> int:
    """Count leading dash-delimited core tokens shared by slice_id and dir."""
    sid_parts = [
        part for part in re.split(r"[-_\s]+", str(slice_id).strip().lower())
        if part
    ]
    name_parts = [
        part for part in re.split(r"[-_]+", str(dir_name).lower()) if part
    ]
    sid_parts = _strip_generic_slice_prefix(sid_parts)
    name_parts = _strip_generic_slice_prefix(name_parts)
    if len(sid_parts) < 2 or not name_parts:
        return 0
    best = 0
    for start in range(len(sid_parts)):
        for end in range(len(sid_parts), start + 1, -1):
            core = sid_parts[start:end]
            if len(core) < 2 or len(core) > len(name_parts):
                continue
            if name_parts[:len(core)] == core:
                best = max(best, len(core))
                break
    return best


def _semantic_request_dirs(root: Path, targets: dict, budget: dict) -> list:
    requests = root / "coordination" / "requests"
    try:
        reject_reparse_chain(requests)
        if not requests.is_dir():
            return []
    except (OSError, ValueError, RuntimeError):
        return []
    _record_fingerprint(requests, root, budget)
    children = _semantic_child_request_dirs(requests)
    preferred: list[str] = []
    for plan_id in targets["plan_ids"]:
        base = re.sub(r"-v\d+(?:\.\d+)*$", "", plan_id)
        if base:
            preferred.append(base)
    preferred.extend(targets["slice_ids"])
    # A slice_id often carries a project prefix (AC-PROD-) while the request
    # directory keeps only the hyphenated core plus a date suffix. Match the
    # longest dash-delimited core prefix so slice_id + dispatch_id alone still
    # puts the right directory first even when no plan_id is available.
    slice_matches: list[tuple[int, str]] = []
    for name in children:
        score = max(
            (_slice_id_dir_match_score(sid, name)
             for sid in targets["slice_ids"]),
            default=0)
        if score >= 2:
            slice_matches.append((score, name))
    slice_matches.sort(key=lambda item: (-item[0], item[1]))
    preferred.extend(name for _score, name in slice_matches)
    ordered: list[tuple[str, Path, int]] = []
    seen: set[str] = set()
    for name in dict.fromkeys(preferred):
        if name in seen or name not in children:
            continue
        if len(ordered) >= budget["max_dirs"]:
            budget["truncated"] = True
            break
        seen.add(name)
        path, mtime_ns = children[name]
        ordered.append((name, path, mtime_ns))
    remaining = [
        (name, path, mtime_ns)
        for name, (path, mtime_ns) in children.items() if name not in seen
    ]
    remaining.sort(key=lambda item: (-item[2], item[0]))
    for name, path, mtime_ns in remaining:
        if len(ordered) >= budget["max_dirs"]:
            budget["truncated"] = True
            break
        seen.add(name)
        ordered.append((name, path, mtime_ns))
    paths = [path for _name, path, _mtime in ordered]
    for candidate in paths:
        _record_fingerprint(candidate, root, budget)
    return paths


def _load_semantic_work_package_catalog(project_root, *, target_dispatch_ids,
                                        target_plan_ids, target_slice_ids):
    """Target-driven read-only catalog with bounded, fingerprinted cache."""
    root = Path(project_root).resolve()
    targets = {
        "dispatch_ids": sorted(
            {str(x) for x in (target_dispatch_ids or ()) if x}),
        "plan_ids": sorted({str(x) for x in (target_plan_ids or ()) if x}),
        "slice_ids": sorted({str(x) for x in (target_slice_ids or ()) if x}),
    }
    target_key = (
        tuple(targets["dispatch_ids"]),
        tuple(targets["plan_ids"]),
        tuple(targets["slice_ids"]),
    )
    cache_key = (str(root), _SEMANTIC_BUDGET_TUPLE)
    cached = _SEMANTIC_CATALOG_CACHE.get(cache_key)
    if cached is not None and cached[0] == target_key:
        fingerprint = cached[1]
        if _semantic_fingerprint_current(fingerprint[0]) == fingerprint[0]:
            return cached[2]
    budget = _semantic_budget()
    _record_fingerprint(root / "docs", root, budget)
    _record_fingerprint(root / "docs" / "roadmap.md", root, budget)
    catalog = {
        "plan_sha_index": {},
        "plan_id_shas": {},
        "approved_shas": {},
        "manifest_anchors": [],
        "dir_anchor_shas": {},
        "dispatch_titles": {},
        "slice_title_index": {},
        "wp_title_index": {},
        "pair_wp_title_index": {},
        "catalog_truncated": False,
    }
    for req_dir in _semantic_request_dirs(root, targets, budget):
        if budget["exhausted"]:
            break
        _semantic_scan_request_dir(req_dir, root, budget, catalog, targets)
    catalog["slice_approved_shas"] = _semantic_slice_approved_shas(catalog)
    catalog["catalog_truncated"] = bool(
        budget["truncated"] or budget["exhausted"])
    _semantic_cache_put(cache_key, (
        target_key, _semantic_cache_fingerprint(budget, targets), catalog))
    return catalog
