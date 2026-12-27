"""Extracted submodule ``trace_result_verification`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _decode_utf8_head_strict,
    _read_catalog_json,
    _safe_read_catalog_bytes,
)
from synodx.telemetry.trace.trace_git_ancestry import (
    _HEX40_RE,
    _RESULT_MD_COMMIT_FIELD_RE,
    _RESULT_MD_DIRECT_SHA_RE,
    _RESULT_MD_EXPLICIT_COMMIT_KV_RE,
    _RESULT_MD_MAIN_FF_RE,
    _RESULT_MD_MERGED_FALSE_RE,
    _RESULT_MD_MERGED_TRUE_RE,
    _RESULT_MD_STATUS_MERGED_RE,
    _RESULT_MD_SUPERSEDED_RE,
    _TRACE_GIT_BFS_MAX_NODES,
    _TRACE_GIT_SCAN_MAX_COUNT,
    _trace_git_fn,
    _trace_parse_parents_lines,
    _trace_parse_rev_list_ancestors,
)


def _trace_build_scan_git_cache(root: Path) -> dict:
    cache: dict = {
        "parents_map": {},
        "parents_ok": False,
        "parents_truncated": True,
        "main_sha": None,
        "main_resolved": False,
        "main_ancestors": set(),
        "main_truncated": True,
    }
    git_fn = _trace_git_fn()
    if git_fn is None:
        return cache
    try:
        raw_parents = git_fn(
            root, "rev-list", "--parents",
            f"--max-count={_TRACE_GIT_SCAN_MAX_COUNT}", "--all",
        )
        parents_map, parents_ok, parents_count = _trace_parse_parents_lines(raw_parents)
        cache["parents_map"] = parents_map
        cache["parents_ok"] = parents_ok
        cache["parents_truncated"] = (
            (not parents_ok) or parents_count >= _TRACE_GIT_SCAN_MAX_COUNT
        )
        raw_main = git_fn(
            root, "rev-parse", "--verify", "refs/heads/main^{commit}",
        )
        main_text = _text(raw_main)
        if not main_text or not _HEX40_RE.match(main_text):
            return cache
        main_sha = main_text.lower()
        cache["main_sha"] = main_sha
        cache["main_resolved"] = True
        raw_ancestors = git_fn(
            root, "rev-list", f"--max-count={_TRACE_GIT_SCAN_MAX_COUNT}", main_sha,
        )
        ancestors, ancestors_count = _trace_parse_rev_list_ancestors(raw_ancestors)
        cache["main_ancestors"] = ancestors
        cache["main_truncated"] = (
            (not ancestors) or ancestors_count >= _TRACE_GIT_SCAN_MAX_COUNT
        )
    except Exception:
        cache.update({
            "parents_map": {},
            "parents_ok": False,
            "parents_truncated": True,
            "main_sha": None,
            "main_resolved": False,
            "main_ancestors": set(),
            "main_truncated": True,
        })
    return cache


def _trace_resolve_md_sha(
    root: Path, raw_sha: str, git_fn, git_cache: Mapping | None
) -> str | None:
    if isinstance(git_cache, Mapping):
        parents_map = git_cache.get("parents_map")
        if (
            isinstance(parents_map, Mapping)
            and _HEX40_RE.match(raw_sha)
            and raw_sha.lower() in parents_map
        ):
            return raw_sha.lower()
    rev = git_fn(root, "rev-parse", "--verify", f"{raw_sha}^{{commit}}")
    parsed = _text(rev)
    if not parsed or not _HEX40_RE.match(parsed):
        return None
    return parsed.lower()


def _trace_bfs_contains_all(
    bound_sha: str,
    commit_shas: list[str],
    parents_map: Mapping[str, list[str]],
) -> bool:
    targets = set(commit_shas)
    reachable = {bound_sha}
    queue = deque([bound_sha])
    while queue and len(reachable) < _TRACE_GIT_BFS_MAX_NODES:
        current = queue.popleft()
        for parent in parents_map.get(current) or ():
            if parent in reachable:
                continue
            if len(reachable) >= _TRACE_GIT_BFS_MAX_NODES:
                break
            reachable.add(parent)
            if parent in parents_map:
                queue.append(parent)
    return targets <= reachable


def _trace_result_commits_contained(
    root: Path,
    manifest_shas: list[str],
    bound_sha: str,
    git_fn,
    git_cache: Mapping | None,
) -> bool:
    parents_map = None
    if isinstance(git_cache, Mapping):
        raw_map = git_cache.get("parents_map")
        if isinstance(raw_map, Mapping):
            parents_map = raw_map
    if parents_map is not None and bound_sha in parents_map:
        if _trace_bfs_contains_all(bound_sha, manifest_shas, parents_map):
            return True
    for commit_sha in manifest_shas:
        if git_fn(root, "merge-base", "--is-ancestor", commit_sha, bound_sha) is None:
            return False
    return True


def _trace_result_bound_on_main(
    root: Path, bound_sha: str, git_fn, git_cache: Mapping | None
) -> bool:
    if git_cache is None:
        return git_fn(
            root, "merge-base", "--is-ancestor", bound_sha, "refs/heads/main"
        ) is not None
    if not isinstance(git_cache, Mapping) or not git_cache.get("main_resolved"):
        return False
    ancestors = git_cache.get("main_ancestors")
    if isinstance(ancestors, (set, frozenset)) and bound_sha in ancestors:
        return True
    if not git_cache.get("main_truncated"):
        return False
    main_sha = git_cache.get("main_sha")
    if not isinstance(main_sha, str) or not _HEX40_RE.match(main_sha):
        return False
    return git_fn(
        root, "merge-base", "--is-ancestor", bound_sha, main_sha
    ) is not None


def _trace_result_md_git_verified(
    root: Path,
    manifest_shas: list[str],
    raw_shas: list[str],
    git_cache: Mapping | None = None,
) -> bool:
    git_fn = _trace_git_fn()
    if git_fn is None:
        return False
    resolved_shas: set[str] = set()
    for raw_sha in raw_shas:
        resolved = _trace_resolve_md_sha(root, raw_sha, git_fn, git_cache)
        if resolved is None:
            return False
        resolved_shas.add(resolved)
    if len(resolved_shas) != 1:
        return False
    bound_sha = next(iter(resolved_shas))
    if not _trace_result_commits_contained(
        root, manifest_shas, bound_sha, git_fn, git_cache,
    ):
        return False
    return _trace_result_bound_on_main(root, bound_sha, git_fn, git_cache)


def _trace_result_md_parse(text: str) -> tuple[bool, list[str]]:
    merged_declared = False
    commit_shas: list[str] = []
    for line in text.splitlines():
        if _RESULT_MD_MERGED_FALSE_RE.match(line) or _RESULT_MD_SUPERSEDED_RE.match(line):
            return False, []
        merged_match = _RESULT_MD_MERGED_TRUE_RE.match(line) or _RESULT_MD_STATUS_MERGED_RE.match(line)
        if merged_match is not None:
            merged_declared = True
        match = _RESULT_MD_COMMIT_FIELD_RE.match(line) or _RESULT_MD_MAIN_FF_RE.match(line)
        if match is not None:
            rest = match.group("rest")
            sha_match = _RESULT_MD_DIRECT_SHA_RE.match(rest)
            tail = rest
            if sha_match is not None:
                commit_shas.append(sha_match.group(1))
                tail = rest[sha_match.end():]
            for kv_match in _RESULT_MD_EXPLICIT_COMMIT_KV_RE.finditer(tail):
                commit_shas.append(kv_match.group(1))
        elif merged_match is not None:
            for kv_match in _RESULT_MD_EXPLICIT_COMMIT_KV_RE.finditer(line[merged_match.end():]):
                commit_shas.append(kv_match.group(1))
    return merged_declared, commit_shas


def _read_result_md_cached(req_dir: Path, root: Path,
                           budget: dict) -> bytes | None:
    md_path = req_dir / "result.md"
    cache = budget.get("trace_json_cache")
    cache_key = ("_result_md", md_path)
    if isinstance(cache, dict) and cache_key in cache:
        return cache[cache_key]
    try:
        present = md_path.exists() or md_path.is_symlink()
    except OSError:
        present = True
    raw: bytes | None = None
    if present:
        got = _safe_read_catalog_bytes(md_path, root, budget, max_bytes=65536)
        if got is not None and not got[1]:
            raw = got[0]
    if isinstance(cache, dict):
        cache[cache_key] = raw
    return raw


def _trace_preread_manifest_result(req_dir: Path, root: Path,
                                   budget: dict) -> None:
    res_path = req_dir / "result.json"
    try:
        res_present = res_path.exists() or res_path.is_symlink()
    except OSError:
        res_present = True
    if res_present:
        _read_catalog_json(res_path, root, budget)
    else:
        _read_result_md_cached(req_dir, root, budget)


def _trace_result_md_outcome(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    *,
    git_cache: Mapping | None = None,
) -> tuple[str, int | None, str | None]:
    raw = _read_result_md_cached(req_dir, root, budget)
    if raw is None:
        return "unknown", None, None
    try:
        text = _decode_utf8_head_strict(raw, truncated=False)
    except UnicodeDecodeError:
        return "unknown", None, None
    merged_declared, raw_shas = _trace_result_md_parse(text)
    if not merged_declared or not raw_shas:
        return "unknown", None, None
    commits = manifest.get("commits")
    if not isinstance(commits, list) or not commits:
        return "unknown", None, None
    manifest_shas: list[str] = []
    for item in commits:
        sha = _text(item.get("commit")) if isinstance(item, Mapping) else None
        if not sha or not _HEX40_RE.match(sha):
            return "unknown", None, None
        manifest_shas.append(sha.lower())
    if not _trace_result_md_git_verified(root, manifest_shas, raw_shas, git_cache):
        return "unknown", None, None
    return "succeeded", None, "result_md_declared"
