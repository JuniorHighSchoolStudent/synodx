"""L6 doc governance tree scanning, path safety and text collection."""
import os

from synodx.interfaces.governance.doc_hygiene_policy import _match_glob_parts, _path_cmp_key, _path_stays_within_root


def _referenced_paths(policy):
    paths = set()
    for key in ("forbidden_terms_by_path", "stale_phrases_by_path",
                "required_tokens_by_path", "frontmatter_requirements",
                "doc_size_limits_by_path", "changelog_requirements_by_path"):
        paths.update(policy[key])
    for assertion in policy["live_metric_assertions"]:
        paths.update(assertion["paths"])
    return paths


def _record_path_violation(
    rel, code, seen_cmp_keys, recorded_paths, violations,
):
    cmp_key = _path_cmp_key(rel)
    if cmp_key not in seen_cmp_keys:
        seen_cmp_keys.add(cmp_key)
        recorded_paths.add(rel)
        violations.append({"code": code, "path": rel})


def _record_scan_failure(prep, logical_rel_dir, exc, violations):
    cmp_key = _path_cmp_key(logical_rel_dir)
    if cmp_key not in prep["scan_failed_cmp_keys"]:
        prep["scan_failed_cmp_keys"].add(cmp_key)
        violations.append({
            "code": "doc_tree_scan_failed",
            "path": logical_rel_dir,
            "error": type(exc).__name__,
        })
    prep["checked_extra"].add(logical_rel_dir)


def _walk_governed_tree(root, base_rel, match_fn, prep, violations):
    base = root / base_rel
    if not base.exists() and not base.is_symlink():
        return []
    if not _path_stays_within_root(root, base):
        _record_path_violation(
            base_rel, "doc_path_escapes_repo_root",
            prep["escaped_cmp_keys"], prep["escaped_paths"], violations,
        )
        return []
    if not base.is_dir():
        return []
    try:
        base_real = base.resolve()
    except (OSError, RuntimeError):
        return []
    files = []
    stack = [(base, base_rel, frozenset({base_real}))]
    while stack:
        curr_dir, logical_rel_dir, ancestor_real_dirs = stack.pop()
        try:
            with os.scandir(curr_dir) as it:
                entries = sorted(it, key=lambda item: item.name)
        except OSError as exc:
            _record_scan_failure(prep, logical_rel_dir, exc, violations)
            continue
        subdirs = []
        for entry in entries:
            if entry.name.startswith("."):
                continue
            entry_path = curr_dir / entry.name
            entry_rel = f"{logical_rel_dir}/{entry.name}"
            if not _path_stays_within_root(root, entry_path):
                try:
                    is_dir = entry_path.is_dir()
                except OSError:
                    is_dir = False
                if is_dir or match_fn(entry_rel):
                    _record_path_violation(
                        entry_rel, "doc_path_escapes_repo_root",
                        prep["escaped_cmp_keys"], prep["escaped_paths"],
                        violations,
                    )
                continue
            if entry_path.is_dir():
                try:
                    real = entry_path.resolve()
                except (OSError, RuntimeError):
                    continue
                if real not in ancestor_real_dirs:
                    subdirs.append(
                        (entry_path, entry_rel, ancestor_real_dirs | {real})
                    )
            elif entry_path.is_file():
                if match_fn(entry_rel):
                    files.append(entry_rel)
            elif entry_path.is_symlink():
                if match_fn(entry_rel):
                    _record_path_violation(
                        entry_rel, "missing_governed_doc",
                        prep["dangling_cmp_keys"], prep["dangling_paths"],
                        violations,
                    )
        stack.extend(reversed(subdirs))
    return sorted(files)


def _merge_glob_size_limits(effective_by_cmp, rel, pat_items):
    rel_parts = tuple(rel.split("/"))
    merged = {}
    for parts, limits in pat_items:
        if _match_glob_parts(rel_parts, parts):
            merged.update(limits)
    if not merged:
        return
    cmp_key = _path_cmp_key(rel)
    existing = effective_by_cmp.get(cmp_key)
    if existing is not None:
        existing[1].update(merged)
        return
    effective_by_cmp[cmp_key] = (rel, merged)


def _apply_exact_size_limits(effective_by_cmp, policy):
    for exact_path, exact_limits in policy["doc_size_limits_by_path"].items():
        cmp_key = _path_cmp_key(exact_path)
        existing = effective_by_cmp.get(cmp_key)
        merged = dict(existing[1]) if existing is not None else {}
        merged.update(exact_limits)
        effective_by_cmp[cmp_key] = (exact_path, merged)


def _prepare_glob_and_reachability(root, policy, violations):
    prep = {
        "effective_size_limits": {},
        "strict_paths": (set(policy["doc_size_limits_by_path"])
                         | set(policy["changelog_requirements_by_path"])),
        "extra_paths": set(),
        "checked_extra": set(),
        "escaped_cmp_keys": set(),
        "escaped_paths": set(),
        "dangling_cmp_keys": set(),
        "dangling_paths": set(),
        "scan_failed_cmp_keys": set(),
        "managed_docs": set(),
        "reachability_short_circuit": False,
    }
    by_first = {}
    for pattern, limits in sorted(policy["doc_size_limits_by_glob"].items()):
        first = pattern.split("/", 1)[0]
        by_first.setdefault(first, []).append(
            (tuple(pattern.split("/")), limits)
        )
    effective_by_cmp = {}
    for first in sorted(by_first):
        pat_items = by_first[first]
        matched = _walk_governed_tree(
            root, first,
            lambda rel, items=pat_items: any(
                _match_glob_parts(tuple(rel.split("/")), parts)
                for parts, _ in items
            ),
            prep, violations,
        )
        for rel in matched:
            _merge_glob_size_limits(effective_by_cmp, rel, pat_items)
    _apply_exact_size_limits(effective_by_cmp, policy)
    effective = {
        display_rel: limits
        for display_rel, limits in effective_by_cmp.values()
    }
    prep["effective_size_limits"] = effective
    prep["strict_paths"].update(effective)
    prep["extra_paths"].update(effective)
    prep["checked_extra"].update(effective)
    cfg = policy["design_index_reachability"]
    if cfg is not None:
        prep["strict_paths"].add(cfg["root_index"])
        managed_dir = cfg["managed_dir"]
        managed = root / managed_dir
        if not managed.exists() and not managed.is_symlink():
            prep["reachability_short_circuit"] = True
        elif not _path_stays_within_root(root, managed):
            _record_path_violation(
                managed_dir, "doc_path_escapes_repo_root",
                prep["escaped_cmp_keys"], prep["escaped_paths"], violations,
            )
            prep["reachability_short_circuit"] = True
        elif not managed.is_dir():
            violations.append(
                {"code": "invalid_design_managed_dir", "path": managed_dir}
            )
            prep["reachability_short_circuit"] = True
        else:
            managed_docs = set(_walk_governed_tree(
                root, managed_dir, lambda rel: rel.endswith(".md"),
                prep, violations,
            ))
            prep["managed_docs"] = managed_docs
            if managed_docs:
                prep["extra_paths"].update(managed_docs)
                prep["extra_paths"].add(cfg["root_index"])
                prep["checked_extra"].update(managed_docs)
                prep["checked_extra"].add(cfg["root_index"])
    prep["checked_extra"].update(prep["escaped_paths"] | prep["dangling_paths"])
    return prep


def _collect_governed_texts(root, policy, paths, texts, violations, prep=None):
    if prep is None:
        strict_paths = (set(policy["doc_size_limits_by_path"])
                        | set(policy["changelog_requirements_by_path"]))
        escaped_cmp_keys, dangling_cmp_keys = set(), set()
    else:
        strict_paths = prep["strict_paths"]
        escaped_cmp_keys = prep["escaped_cmp_keys"]
        dangling_cmp_keys = prep["dangling_cmp_keys"]
    strict_cmp_keys = {_path_cmp_key(path) for path in strict_paths}
    missing_cmp_keys = set(dangling_cmp_keys)
    for rel in sorted(paths):
        cmp_key = _path_cmp_key(rel)
        if (cmp_key in escaped_cmp_keys or cmp_key in missing_cmp_keys
                or any(cmp_key.startswith(f"{ep}/")
                       for ep in escaped_cmp_keys)):
            continue
        path = root / rel
        if cmp_key in strict_cmp_keys and (path.exists() or path.is_symlink()):
            if not _path_stays_within_root(root, path):
                violations.append({"code": "doc_path_escapes_repo_root",
                                   "path": rel})
                escaped_cmp_keys.add(cmp_key)
                continue
        if path.is_file():
            texts[rel] = path.read_text(encoding="utf-8-sig")
        else:
            missing_cmp_keys.add(cmp_key)
            violations.append({"code": "missing_governed_doc", "path": rel})
