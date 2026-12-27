"""Extracted submodule ``trace_history_dag`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_lane_constants import _SEMANTIC_BUDGET_TUPLE
from synodx.telemetry.trace.trace_git_ancestry import (
    _HEX40_RE,
    _HEX64_RE,
    _manifest_commit_dispatch_id,
)
from synodx.telemetry.trace.trace_manifest_work_packages import _trace_bind_commit_records
from synodx.telemetry.trace.trace_manifest_reviews import _trace_manifest_span_from_record


def _trace_build_manifest_spans_and_edges(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    run_id: str,
    slice_id: str,
    task_key: str,
    *,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
    catalog: object = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> tuple[list[dict], list[dict]]:
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    anchor = _text(manifest.get("plan_sha256"))
    plan_id = _text(manifest.get("plan_id"))
    bound: list[tuple[str, str, int, dict]] = []
    seen: set[tuple[str, str, int]] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            continue
        for rec in _trace_bind_commit_records(
            commit, req_dir, root, budget, telemetry, run_id, slice_id, anchor,
            conflicted_dispatch_ids=conflicted_dispatch_ids,
        ):
            kind, did, attempt = rec["source_kind"], rec["dispatch_id"], rec["attempt_index"]
            if (kind, did, attempt) in seen:
                continue
            seen.add((kind, did, attempt))
            span_item = _trace_manifest_span_from_record(
                rec, task_key, slice_id, plan_id, anchor,
                catalog=catalog, pricing_table=pricing_table, public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
            bound.append((kind, did, attempt, span_item))
    ordered = sorted(bound, key=lambda x: (x[0], x[1], x[2]))
    edges = [
        {
            "flow_id": f"sup:{p[1]}:{p[2]}->{c[2]}",
            "from_endpoint_id": p[3]["span_id"],
            "to_endpoint_id": c[3]["span_id"],
            "relation_type": "supersedes",
            "state": "satisfied",
            "evidence_version": "dispatch-governance-manifest/1",
        }
        for p, c in zip(ordered, ordered[1:])
        if p[0] == c[0] and p[1] == c[1] and c[2] - p[2] == 1
    ]
    return [item[3] for item in bound], edges


def _trace_git_parents(
    root: Path, shas: list[str], hex40: re.Pattern[str], *,
    git_cache: Mapping | None = None,
) -> dict[str, list[str]] | None:
    if not shas:
        return None
    unique_shas: list[str] = []
    seen: set[str] = set()
    total_len = 0
    for sha in shas:
        if not isinstance(sha, str) or not hex40.match(sha):
            return None
        low = sha.lower()
        if low in seen:
            return None
        seen.add(low)
        unique_shas.append(low)
        total_len += len(low) + 1
    if total_len > 24000:
        return None
    if isinstance(git_cache, Mapping):
        parents_map = git_cache.get("parents_map")
        if isinstance(parents_map, Mapping) and all(
            s in parents_map for s in unique_shas
        ):
            cached: dict[str, list[str]] = {}
            for sha_low in unique_shas:
                parents = parents_map.get(sha_low)
                if (
                    not isinstance(parents, (list, tuple))
                    or not parents
                    or any(
                        not isinstance(p, str) or not hex40.match(p)
                        for p in parents
                    )
                ):
                    return None
                cached[sha_low] = [p.lower() for p in parents]
            return cached
    from synodx.telemetry.gc import runtime_lifecycle_scanner as _rl_scanner

    git_fn = getattr(_rl_scanner, "_git", None)
    if not callable(git_fn):
        return None
    raw = git_fn(
        root, "log", "--no-walk=unsorted", "--format=%H %P", *unique_shas, "--"
    )
    if not isinstance(raw, str) or not raw.strip():
        return None
    parents_by_sha: dict[str, list[str]] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        sha_low = parts[0].lower()
        if not hex40.match(sha_low) or sha_low not in seen or sha_low in parents_by_sha:
            return None
        parents = [p.lower() for p in parts[1:]]
        if not parents or any(not hex40.match(p) for p in parents):
            return None
        parents_by_sha[sha_low] = parents
    if set(parents_by_sha.keys()) != seen:
        return None
    return parents_by_sha


def _trace_validate_history_dag(
    base_low: str,
    parents_by_sha: Mapping[str, list[str]],
    commit_did: Mapping[str, str],
) -> str | None:
    exec_set = set(parents_by_sha.keys())
    if not exec_set or base_low in exec_set:
        return None
    children: dict[str, list[str]] = {}
    for sha_low, parents in parents_by_sha.items():
        if not parents:
            return None
        for parent in parents:
            if parent != base_low and parent not in exec_set:
                return None
            children.setdefault(parent, []).append(sha_low)
    state: dict[str, int] = {}
    for start in sorted(exec_set):
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            nxt_list = children.get(node) or ()
            if idx >= len(nxt_list):
                state[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, idx + 1)
            nxt = nxt_list[idx]
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                return None
            if nxt_state == 0:
                state[nxt] = 1
                stack.append((nxt, 0))
    direct_children = children.get(base_low) or []
    if not direct_children:
        return None
    reachable: set[str] = set()
    queue = list(direct_children)
    while queue:
        cur = queue.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        for nxt in children.get(cur) or ():
            if nxt not in reachable:
                queue.append(nxt)
    if reachable != exec_set:
        return None
    is_single_chain = (
        len(direct_children) == 1
        and all(
            len(parents_by_sha[node]) == 1 and len(children.get(node) or ()) <= 1
            for node in exec_set
        )
    )
    if is_single_chain:
        return commit_did.get(direct_children[0])
    digest = hashlib.sha256(
        "|".join(sorted(commit_did.values())).encode("utf-8")
    ).hexdigest()[:12]
    return f"hist-{digest}"


def _trace_history_run(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    *,
    project_id: str | None = None,
    conflicted_dispatch_ids: set[str] | frozenset[str] | None = None,
    git_cache: Mapping | None = None,
) -> str | None:
    hex40 = _HEX40_RE
    hex64 = _HEX64_RE
    base_sha = _text(manifest.get("base_commit"))
    raw_plan_sha = manifest.get("plan_sha256")
    plan_sha = _text(raw_plan_sha)
    if raw_plan_sha is not None and (not plan_sha or not hex64.match(plan_sha)):
        return None
    slice_id = _text(manifest.get("slice_id"))
    if not base_sha or not hex40.match(base_sha) or not slice_id:
        return None
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    if not commits:
        return None
    conflicted = conflicted_dispatch_ids or ()
    commit_did: dict[str, str] = {}
    validated_shas: list[str] = []
    for item in commits:
        if not isinstance(item, Mapping) or budget.get("exhausted"):
            return None
        sha = _text(item.get("commit"))
        if not sha or not hex40.match(sha) or sha.lower() in commit_did:
            return None
        did = _manifest_commit_dispatch_id(req_dir, root, item, budget)
        if not did:
            return None
        wp_id = _text(item.get("wp_id")) or _text(item.get("work_package"))
        proj_recs = [
            r for r in telemetry.get(did, ())
            if isinstance(r, Mapping)
            and (project_id is None or _text(r.get("project_id")) == project_id)
        ]
        if not proj_recs:
            return None
        if any(_text(r.get("slice_id")) not in (None, slice_id) for r in proj_recs):
            return None
        matched = []
        for r in proj_recs:
            r_wp = _text(r.get("wp_id"))
            if wp_id and r_wp and r_wp != wp_id:
                continue
            r_did = _text(r.get("dispatch_id")) or did
            if r_did != did:
                continue
            matched.append(r)
        if not matched:
            return None
        for r in matched:
            if did in conflicted and _text(r.get("slice_id")) is None:
                return None
            r_anchor = _text(r.get("plan_anchor_digest"))
            if plan_sha is None:
                if r_anchor is not None:
                    return None
            elif r_anchor != plan_sha:
                return None
        sha_low = sha.lower()
        commit_did[sha_low] = did
        validated_shas.append(sha_low)
    if git_cache is None:
        parents_by_sha = _trace_git_parents(root, validated_shas, hex40)
    else:
        parents_by_sha = _trace_git_parents(
            root, validated_shas, hex40, git_cache=git_cache,
        )
    if parents_by_sha is None:
        return None
    return _trace_validate_history_dag(base_sha.lower(), parents_by_sha, commit_did)


def _semantic_budget() -> dict:
    return {
        "max_dirs": _SEMANTIC_BUDGET_TUPLE[0],
        "max_files_per_dir": _SEMANTIC_BUDGET_TUPLE[1],
        "max_plan_bytes": _SEMANTIC_BUDGET_TUPLE[2],
        "max_task_head_bytes": _SEMANTIC_BUDGET_TUPLE[3],
        "max_total_bytes": _SEMANTIC_BUDGET_TUPLE[4],
        "bytes_read": 0,
        "files_per_dir": {},
        "truncated": False,
        "exhausted": False,
        "fingerprint": [],
    }
