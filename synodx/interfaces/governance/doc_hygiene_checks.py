"""L6 doc hygiene content checks and audit orchestration."""
import datetime
import posixpath
import re
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote

from synodx.interfaces.governance.doc_truth_auditor import strip_markdown_code
from synodx.interfaces.governance.doc_hygiene_markdown_tables import _check_doc_size_limits, _unfenced_lines
from synodx.interfaces.governance.doc_hygiene_policy import _ATX_HEADING_RE, _DATED_SECTION_RE, _EXTERNAL_LINK_RE, _HTML_COMMENT_RE, _MD_LINK_RE, _parse_frontmatter, _path_cmp_key, _path_stays_within_root, validate_doc_governance_policy
from synodx.interfaces.governance.doc_hygiene_scanner import _collect_governed_texts, _prepare_glob_and_reachability, _referenced_paths


def _parse_atx_heading(line):
    match = _ATX_HEADING_RE.match(line)
    if match is None:
        return None
    level = len(match.group(2))
    title = (match.group(3) or "").strip(" \t")
    if title.endswith("#"):
        index = len(title)
        while index > 0 and title[index - 1] == "#":
            index -= 1
        if index == 0:
            title = ""
        elif title[index - 1] in " \t":
            title = title[:index].rstrip(" \t")
    return level, title


def _check_changelog_text(path, text, requirements, violations):
    in_release_section = False
    unreleased_count = 0
    valid_dated_count = 0
    prev_date = None
    seen_dated = False
    for line_no, line in _unfenced_lines(text):
        heading = _parse_atx_heading(line)
        if heading is None:
            continue
        level, title = heading
        if level == 1:
            in_release_section = False
        elif level == 2:
            if title == "[Unreleased]":
                unreleased_count += 1
                if unreleased_count > 1:
                    violations.append({"code": "changelog_duplicate_unreleased",
                                       "path": path, "line": line_no})
                if seen_dated:
                    violations.append({"code": "changelog_unreleased_not_first",
                                       "path": path, "line": line_no})
                in_release_section = True
            elif title.startswith("["):
                match = _DATED_SECTION_RE.match(title)
                current_date = None
                if match is not None:
                    try:
                        current_date = datetime.date.fromisoformat(match.group(1))
                    except ValueError:
                        current_date = None
                if current_date is None:
                    violations.append({"code": "changelog_invalid_date",
                                       "path": path, "line": line_no,
                                       "heading": title})
                    in_release_section = False
                else:
                    valid_dated_count += 1
                    seen_dated = True
                    in_release_section = True
                    if (requirements.get("require_reverse_chronological")
                            and prev_date is not None
                            and current_date > prev_date):
                        violations.append({
                            "code": "changelog_date_order_violation",
                            "path": path, "line": line_no,
                            "date": match.group(1),
                            "previous_date": prev_date.isoformat(),
                        })
                    prev_date = current_date
            else:
                in_release_section = False
        elif level == 3:
            allowed = requirements.get("allowed_change_types")
            if (in_release_section and allowed is not None
                    and title not in allowed):
                violations.append({"code": "changelog_invalid_change_type",
                                   "path": path, "line": line_no,
                                   "heading": title})
    if requirements.get("require_unreleased") and unreleased_count == 0:
        violations.append({"code": "changelog_missing_unreleased", "path": path})
    if requirements.get("require_dated_section") and valid_dated_count == 0:
        violations.append({"code": "changelog_missing_dated_section", "path": path})


def _check_changelogs(policy, texts, violations):
    for path, requirements in policy["changelog_requirements_by_path"].items():
        if path in texts:
            _check_changelog_text(path, texts[path], requirements, violations)


def _check_terms(policy, texts, violations):
    checks = (
        ("forbidden_terms_by_path", "unrelated_scope_term_detected", "term"),
        ("stale_phrases_by_path", "stale_status_claim_detected", "phrase"),
    )
    for key, code, field in checks:
        for path, terms in policy[key].items():
            if path not in texts:
                continue
            lines = texts[path].splitlines()
            for term in terms:
                for number, line in enumerate(lines, 1):
                    if term in line:
                        violations.append({"code": code, "path": path,
                                           "line": number, field: term})


def _check_required(policy, texts, violations):
    for path, tokens in policy["required_tokens_by_path"].items():
        if path in texts:
            for token in tokens:
                if token not in texts[path]:
                    violations.append({"code": "missing_required_doc_token",
                                       "path": path, "token": token})
    for path, requirements in policy["frontmatter_requirements"].items():
        if path not in texts:
            continue
        frontmatter = _parse_frontmatter(texts[path])
        if frontmatter is None:
            violations.append({"code": "frontmatter_drift_detected", "path": path,
                               "key": "*", "expected": "yaml_frontmatter", "actual": None})
            continue
        for key, expected in requirements.items():
            actual = frontmatter.get(key)
            if actual != expected:
                violations.append({"code": "frontmatter_drift_detected", "path": path,
                                   "key": key, "expected": expected, "actual": actual})


def _check_metrics(policy, texts, metrics, violations):
    for assertion in policy["live_metric_assertions"]:
        metric = assertion["metric"]
        for path in assertion["paths"]:
            if path not in texts:
                continue
            text = texts[path]
            matches = list(re.finditer(assertion["pattern"], text))
            if not matches and assertion["require_match"]:
                violations.append({"code": "missing_live_metric_claim", "path": path,
                                   "metric": metric})
            for match in matches:
                try:
                    claimed = int(match.group(1))
                except (TypeError, ValueError):
                    claimed = match.group(1)
                actual = metrics[metric]
                if claimed != actual:
                    violations.append({"code": "live_metric_drift_detected", "path": path,
                                       "line": text.count("\n", 0, match.start()) + 1,
                                       "metric": metric, "claimed": claimed, "actual": actual})


def _extract_doc_link_targets(root, current_rel, md_text):
    stripped = strip_markdown_code(md_text)
    cleaned = _HTML_COMMENT_RE.sub("", stripped)
    current_dir = posixpath.dirname(current_rel)
    targets = []
    for match in _MD_LINK_RE.finditer(cleaned):
        raw = match.group(1).strip()
        if not raw:
            continue
        if raw.startswith("<"):
            head, sep, _ = raw[1:].partition(">")
            if not sep:
                continue
            target = head.strip()
            if not target:
                continue
        else:
            target = raw.split(None, 1)[0]
        if target.startswith("#") or _EXTERNAL_LINK_RE.match(target):
            continue
        raw_path = unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
        if (not raw_path or "\x00" in raw_path or raw_path.startswith("/")
                or re.match(r"^[A-Za-z]:", raw_path)):
            continue
        joined = posixpath.join(current_dir, raw_path.replace("\\", "/"))
        target_logical = posixpath.normpath(joined)
        if (target_logical in ("", ".", "..")
                or target_logical.startswith("../")):
            continue
        if _path_stays_within_root(root, root / target_logical):
            targets.append(target_logical)
    return targets


def _check_design_index_reachability(root, policy, prep, texts, violations):
    cfg = policy["design_index_reachability"]
    managed_docs = prep["managed_docs"]
    if cfg is None or prep["reachability_short_circuit"] or not managed_docs:
        return
    root_rel = cfg["root_index"]
    managed_dir = cfg["managed_dir"]
    max_depth = cfg["max_depth"]
    for rel in sorted(managed_docs):
        depth = len(Path(rel).relative_to(managed_dir).parts)
        if depth > max_depth:
            violations.append({
                "code": "design_doc_max_depth_exceeded",
                "path": rel, "actual": depth, "limit": max_depth,
            })
    texts_by_key = {_path_cmp_key(key): val for key, val in texts.items()}
    root_key = _path_cmp_key(root_rel)
    if root_key not in texts_by_key:
        return
    nodes = {_path_cmp_key(rel): rel for rel in managed_docs}
    nodes[root_key] = root_rel
    visited = {root_key}
    queue = deque([root_key])
    while queue:
        curr_key = queue.popleft()
        curr_text = texts_by_key.get(curr_key)
        if curr_text is None:
            continue
        for target_rel in _extract_doc_link_targets(
            root, nodes[curr_key], curr_text
        ):
            target_key = _path_cmp_key(target_rel)
            if target_key in nodes and target_key not in visited:
                visited.add(target_key)
                queue.append(target_key)
    for rel in sorted(managed_docs):
        if _path_cmp_key(rel) not in visited:
            violations.append({
                "code": "orphan_design_doc_detected",
                "path": rel, "root_index": root_rel,
            })


def _count_managed_python_modules(package: Path) -> int:
    if not package.is_dir():
        return 0
    skip = {"dashboard_static", "__pycache__"}
    return sum(
        1
        for path in package.rglob("*.py")
        if not any(part.startswith(".") or part in skip
                   for part in path.relative_to(package).parts[:-1])
    )


def audit_doc_hygiene_and_freshness(
    root: Path, policy: Mapping, *, known_cli_subcommands: Sequence[str] = (),
) -> dict:
    norm = validate_doc_governance_policy(policy)
    root = Path(root)
    package = root / norm["package_dir"]
    metrics = {
        "python_module_count": _count_managed_python_modules(package),
        "cli_subcommand_count": len(tuple(known_cli_subcommands)),
    }
    paths = _referenced_paths(norm)
    texts, violations = {}, []
    prep = _prepare_glob_and_reachability(root, norm, violations)
    paths.update(prep["extra_paths"])
    _collect_governed_texts(root, norm, paths, texts, violations, prep=prep)
    _check_terms(norm, texts, violations)
    _check_required(norm, texts, violations)
    _check_metrics(norm, texts, metrics, violations)
    _check_doc_size_limits(
        norm, texts, violations, size_limits=prep["effective_size_limits"]
    )
    _check_changelogs(norm, texts, violations)
    _check_design_index_reachability(root, norm, prep, texts, violations)
    checked = set(paths) | prep["checked_extra"]
    return {"ok": not violations, "checked_paths": sorted(checked),
            "live_metrics": metrics, "violations": violations}
