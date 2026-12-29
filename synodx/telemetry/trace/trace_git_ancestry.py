"""Extracted submodule ``trace_git_ancestry`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics.dispatch_analytics import read_dispatch_telemetry_records
from synodx.policy.trace.trace_unified_helpers import _number, _text

from synodx.telemetry.trace.trace_lane_constants import _empty_diag, _plugin_diag
from synodx.telemetry.trace.trace_dispatch_collector import _trace_load_pricing_context
from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _read_catalog_json,
    _resolve_dual_base_relpath,
)
from synodx.telemetry.trace.trace_task_primitives import (
    _trace_parse_ts_ms,
    _trace_task_error,
    _trace_turn_dir_is_project_exclusive,
)
from synodx.telemetry.trace.trace_turn_store_tasks import (
    _trace_list_turn_store_paths,
    _trace_load_turn_payload,
    _trace_turn_store_dir,
    _trace_turn_store_task,
)


def _trace_collect_turn_store_tasks(
    root: Path, project_id: str, *, global_config_path=None,
) -> list[dict]:
    tasks: list[dict] = []
    store_dir = _trace_turn_store_dir(root)
    if store_dir is None:
        return tasks
    exclusive_dir = _trace_turn_dir_is_project_exclusive(store_dir, root, project_id)
    pricing_table, public_prior, allow_prior_fallback = _trace_load_pricing_context(
        root, global_config_path=global_config_path)
    effective_prior = public_prior if allow_prior_fallback else None
    diag = _empty_diag()
    for path in _trace_list_turn_store_paths(store_dir):
        if path.name.startswith(".") or not path.name.endswith(".json"):
            continue
        payload = _trace_load_turn_payload(path, diag)
        if payload is None:
            continue
        rec_proj = _text(payload.get("project_id"))
        if rec_proj is None:
            if not exclusive_dir:
                continue
        elif rec_proj != project_id:
            continue
        turn_id = _text(payload.get("turn_id"))
        if not turn_id:
            diag["corrupt"] += 1
            continue
        tasks.append(_trace_turn_store_task(
            payload, turn_id, root, store_dir, project_id, diag,
            pricing_table=pricing_table, prior=effective_prior))
    return tasks


def _trace_parse_terminal_at_ms(value: object) -> int | None:
    parsed = _trace_parse_ts_ms(value)
    if parsed is not None:
        return parsed
    text = _text(value)
    if not text:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return None
    ms = int(dt.timestamp() * 1000)
    return ms if ms >= 0 else None


def _trace_index_telemetry(root: Path, project_id: str) -> tuple[dict[str, list[dict]], dict]:
    snapshot = read_dispatch_telemetry_records(
        root,
        project_id=project_id,
        include_watched_exec=True,
    )
    raw_records = snapshot.get("records") if isinstance(snapshot, Mapping) else []
    raw_diag = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else {}
    diag = _plugin_diag(raw_diag)
    if diag.get("unreadable", 0) > 0:
        raise _trace_task_error(503, "trace_source_unavailable")
    by_source = {"dispatch_telemetry": diag}
    deduped: dict[tuple[str, str, int], dict] = {}
    conflicts: set[tuple[str, str, int]] = set()
    for rec in raw_records if isinstance(raw_records, list) else []:
        if not isinstance(rec, Mapping) or _text(rec.get("project_id")) != project_id:
            continue
        did, attempt = _text(rec.get("dispatch_id")), rec.get("attempt_index")
        if not did or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            continue
        key = (_text(rec.get("source_kind")) or "cli_dispatch", did, attempt)
        if key in deduped and deduped[key] != rec:
            conflicts.add(key)
            continue
        deduped[key] = {**dict(rec), "source_kind": key[0], "dispatch_id": did, "attempt_index": attempt}
    for key in conflicts:
        deduped.pop(key, None)
    by_did: dict[str, list[dict]] = {}
    for rec in deduped.values():
        by_did.setdefault(rec["dispatch_id"], []).append(rec)
    for recs in by_did.values():
        recs.sort(key=lambda r: (r["source_kind"], r["attempt_index"]))
    return by_did, by_source


def _trace_has_valid_running_lease(
    res: Mapping,
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    slice_id: str,
    run_id: str,
) -> bool:
    import time

    attempt = res.get("attempt_index")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return False
    did = _text(res.get("dispatch_id"))
    if not did:
        return False
    commits = manifest.get("commits")
    if not isinstance(commits, list):
        return False
    if not any(
        isinstance(c, Mapping)
        and _manifest_commit_dispatch_id(req_dir, root, c, budget) == did
        for c in commits
    ):
        return False
    cli_recs = [
        rec for rec in telemetry.get(did, ())
        if rec.get("source_kind") == "cli_dispatch"
        and _text(rec.get("slice_id")) == slice_id
        and _text(rec.get("run_id")) == run_id
    ]
    if not cli_recs:
        return False
    latest_attempt = max(rec["attempt_index"] for rec in cli_recs)
    if latest_attempt != attempt:
        return False
    exact = [rec for rec in cli_recs if rec.get("attempt_index") == attempt]
    if len(exact) != 1:
        return False
    rec = exact[0]
    if rec.get("task_terminal") is not False:
        return False
    if (
        rec.get("exit_code") is not None
        or rec.get("ok") is False
        or bool(rec.get("timed_out"))
    ):
        return False
    expires = rec.get("lease_expires_at")
    if not _number(expires):
        return False
    return float(expires) > time.time()


def _trace_manifest_unique_run(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
) -> str | None:
    """Return the sole run_id bound to every manifest commit, else None.

    A result without any run_id is trusted only when the manifest's own
    commits each resolve to same-project/same-slice telemetry that all name
    one explicit run. Reruns, conflicts and missing bindings abstain.
    """
    commits = manifest.get("commits")
    if not isinstance(commits, list) or not commits:
        return None
    run_ids: set[str] = set()
    for commit in commits:
        if not isinstance(commit, Mapping) or budget.get("exhausted"):
            return None
        did = _manifest_commit_dispatch_id(req_dir, root, commit, budget)
        if not did:
            return None
        recs = telemetry.get(did) or []
        if not recs:
            return None
        for rec in recs:
            if not isinstance(rec, Mapping):
                return None
            if _text(rec.get("project_id")) != project_id:
                return None
            if _text(rec.get("slice_id")) != slice_id:
                return None
            rid = _text(rec.get("run_id"))
            if not rid:
                return None
            run_ids.add(rid)
    if len(run_ids) != 1:
        return None
    return next(iter(run_ids))


_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64_RE


_RESULT_MD_MERGED_FALSE_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?(?:merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?:\*\*|`)?false(?:\*\*|`)?"
    r"(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)


_RESULT_MD_SUPERSEDED_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?superseded_by(?:\*\*|`)?\s*(?::|：|\|)",
    re.IGNORECASE,
)


_RESULT_MD_MERGED_TRUE_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?(?:merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?:\*\*|`)?true(?:\*\*|`)?"
    r"(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)


_RESULT_MD_STATUS_MERGED_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?status(?:\*\*|`)?\s*(?::|：|\|)"
    r"\s*(?:\*\*|`)?merged_to_main(?:\*\*|`)?(?:\s*\||\s*$|\s*[（(])",
    re.IGNORECASE,
)


_RESULT_MD_COMMIT_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?"
    r"(?:candidate|merge_commit_sha|code_anchor_commit|最终代码锚点)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*(?P<rest>.+)$",
    re.IGNORECASE,
)


_RESULT_MD_MAIN_FF_RE = re.compile(
    r"^\s*(?:[-*]\s+|\|\s*)?(?:\*\*|`)?"
    r"(?:(?:状态|当前状态|status|merged_to_local_main|merged_to_main|merged)"
    r"(?:\*\*|`)?\s*(?::|：|\|)\s*)?本地\s*`?main`?\s*快进至\s*(?P<rest>.+)$",
    re.IGNORECASE,
)


_RESULT_MD_DIRECT_SHA_RE = re.compile(
    r"^\s*(?:提交\s*)?(?:\*\*|`)?([0-9a-fA-F]{7,40})(?:\*\*|`)?(?![0-9a-fA-F])"
)


_RESULT_MD_EXPLICIT_COMMIT_KV_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:\*\*|`)?"
    r"(?:candidate|merge_commit_sha|code_anchor_commit|最终代码锚点)"
    r"(?:\*\*|`)?\s*(?::|：|\|)"
    r"|本地\s*`?main`?\s*快进至)"
    r"\s*(?:提交\s*)?(?:\*\*|`)?([0-9a-fA-F]{7,40})(?:\*\*|`)?(?![0-9a-fA-F])",
    re.IGNORECASE,
)


_TRACE_GIT_SCAN_MAX_COUNT = 10000


_TRACE_GIT_BFS_MAX_NODES = 10000


def _trace_git_fn():
    from synodx.telemetry.gc import runtime_lifecycle_scanner as _rl_scanner

    git_fn = getattr(_rl_scanner, "_git", None)
    return git_fn if callable(git_fn) else None


def _trace_parse_parents_lines(raw: object) -> tuple[dict[str, list[str]], bool, int]:
    if not isinstance(raw, str):
        return {}, False, 0
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return {}, False, 0
    parents_map: dict[str, list[str]] = {}
    for line in lines:
        parts = line.split()
        sha = parts[0] if parts else ""
        if not _HEX40_RE.match(sha) or sha.lower() in parents_map:
            return {}, False, len(lines)
        parents = parts[1:]
        if any(not _HEX40_RE.match(parent) for parent in parents):
            return {}, False, len(lines)
        parents_map[sha.lower()] = [parent.lower() for parent in parents]
    return parents_map, True, len(lines)


def _trace_parse_rev_list_ancestors(raw: object) -> tuple[set[str], int]:
    if not isinstance(raw, str):
        return set(), 0
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines or any(not _HEX40_RE.match(line) for line in lines):
        return set(), len(lines)
    return {line.lower() for line in lines}, len(lines)


def _manifest_commit_dispatch_id(req_dir: Path, project_root: Path,
                                 commit: Mapping, budget: dict) -> str | None:
    receipt = _resolve_dual_base_relpath(
        req_dir, project_root, commit.get("receipt_path"), budget=budget)
    if receipt is None:
        return None
    data = _read_catalog_json(receipt, project_root, budget)
    if data is None:
        return None
    dispatch_id = _text(data.get("dispatch_id"))
    if dispatch_id:
        return dispatch_id
    execution = data.get("execution")
    if isinstance(execution, Mapping):
        return _text(execution.get("dispatch_id"))
    return None
