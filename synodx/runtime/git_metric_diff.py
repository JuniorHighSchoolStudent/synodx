"""Layer 1: HEAD-trusted declared live-metric counter-sync verifier for working-tree scope."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.paths import is_reparse_point, reject_reparse_chain

DOC_GOVERNANCE_POLICY_SCHEMA = "doc-governance-policy/1"
DEFAULT_DOC_POLICY_REL = ".synodx/doc-governance-policy.json"
LIVE_METRIC_SUPPORTED = frozenset({"python_module_count", "cli_subcommand_count"})
_ALLOWED_METRIC_SUFFIXES = frozenset({".md", ".svg", ".html"})
_METRIC_ASSERTION_KEYS = frozenset({"metric", "paths", "pattern", "require_match"})
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _clean_policy_rel_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("invalid_doc_governance_policy")
    raw = value.strip().replace("\\", "/")
    path = Path(raw)
    if (raw.startswith("/") or path.is_absolute()
            or ".." in raw.split("/") or ".." in path.parts
            or re.match(r"^[A-Za-z]:", raw)):
        raise ValueError("invalid_doc_governance_policy")
    norm = posixpath.normpath(raw)
    if norm in ("", ".", "..") or norm.startswith("../"):
        raise ValueError("invalid_doc_governance_policy")
    return norm


def validate_live_metric_assertion_item(item: object) -> dict:
    """Validate one live_metric_assertions entry under the strict doc-governance contract."""
    if not isinstance(item, Mapping) or set(item) - _METRIC_ASSERTION_KEYS:
        raise ValueError("invalid_doc_governance_policy")
    metric, paths, pattern = item.get("metric"), item.get("paths"), item.get("pattern")
    if not isinstance(metric, str) or metric not in LIVE_METRIC_SUPPORTED:
        raise ValueError("invalid_doc_governance_policy")
    if (not isinstance(paths, Sequence) or isinstance(paths, (str, bytes))
            or not paths or not isinstance(pattern, str) or not pattern.strip()):
        raise ValueError("invalid_doc_governance_policy")
    required = item.get("require_match", True)
    if type(required) is not bool:
        raise ValueError("invalid_doc_governance_policy")
    try:
        compiled = re.compile(pattern)
    except re.error as err:
        raise ValueError("invalid_doc_governance_policy") from err
    if compiled.groups != 1:
        raise ValueError("invalid_doc_governance_policy")
    return {
        "metric": metric,
        "paths": [_clean_policy_rel_path(p) for p in paths],
        "pattern": pattern,
        "require_match": required,
    }


def _parse_policy_assertions_bytes(raw: bytes) -> dict[str, list[dict]] | None:
    if b"\x00" in raw:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, Mapping) or doc.get("schema") != DOC_GOVERNANCE_POLICY_SCHEMA:
        return None
    raw_items = doc.get("live_metric_assertions")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)) or not raw_items:
        return None
    by_path: dict[str, list[dict]] = {}
    try:
        for entry in raw_items:
            norm = validate_live_metric_assertion_item(entry)
            for rel in norm["paths"]:
                by_path.setdefault(rel, []).append({
                    "metric": norm["metric"],
                    "pattern": norm["pattern"],
                    "require_match": norm["require_match"],
                })
    except ValueError:
        return None
    return by_path


def _git_run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), "--literal-pathspecs", *args],
        capture_output=True, check=False,
    )


def _resolve_head_sha(root: Path) -> str | None:
    proc = _git_run(root, "rev-parse", "--verify", "HEAD^{commit}")
    sha = proc.stdout.decode("utf-8", errors="replace").strip().lower()
    return sha if proc.returncode == 0 and _FULL_SHA_RE.fullmatch(sha) else None


def _git_ls_tree_entry(root: Path, commit: str, rel: str) -> tuple[str, str] | None:
    proc = _git_run(root, "ls-tree", "-z", commit, "--", rel)
    if proc.returncode != 0:
        return None
    rows = [r for r in proc.stdout.split(b"\x00") if r]
    if len(rows) != 1 or b"\t" not in rows[0]:
        return None
    meta, path_b = rows[0].split(b"\t", 1)
    if path_b.decode("utf-8", errors="replace") != rel:
        return None
    parts = meta.decode("ascii", errors="replace").split()
    if len(parts) != 3 or parts[1] != "blob" or not _FULL_SHA_RE.fullmatch(parts[2]):
        return None
    return parts[0], parts[2]


def _git_stage0_index_entry(root: Path, rel: str) -> tuple[str, str, str] | None:
    proc = _git_run(root, "ls-files", "--stage", "-z", "--", rel)
    if proc.returncode != 0:
        return None
    rows = [r for r in proc.stdout.split(b"\x00") if r]
    if len(rows) != 1 or b"\t" not in rows[0]:
        return None
    meta, path_b = rows[0].split(b"\t", 1)
    if path_b.decode("utf-8", errors="replace") != rel:
        return None
    parts = meta.decode("ascii", errors="replace").split()
    if len(parts) != 3 or parts[2] != "0" or not _FULL_SHA_RE.fullmatch(parts[1]):
        return None
    return parts[0], parts[1], parts[2]


def _git_cat_blob(root: Path, oid: str) -> bytes | None:
    proc = _git_run(root, "cat-file", "blob", oid)
    return proc.stdout if proc.returncode == 0 else None


def _read_confined_regular_file(root: Path, rel: str) -> bytes | None:
    target = root / rel
    try:
        reject_reparse_chain(target)
        resolved = target.resolve(strict=True)
    except (OSError, ValueError):
        return None
    if resolved == root or root not in resolved.parents or is_reparse_point(target) or not target.is_file():
        return None
    if os.name != "nt":
        try:
            if (os.lstat(target).st_mode & 0o111) != 0:
                return None
        except OSError:
            return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def parse_trusted_live_metric_assertions(root: Path, head_commit: str) -> dict[str, list[dict]]:
    """Load HEAD+index+WT-trusted live_metric_assertions; reject untracked, mode-drifted, or invalid policy."""
    head_entry = _git_ls_tree_entry(root, head_commit, DEFAULT_DOC_POLICY_REL)
    idx_entry = _git_stage0_index_entry(root, DEFAULT_DOC_POLICY_REL)
    if head_entry is None or head_entry[0] != "100644":
        return {}
    if idx_entry is None or idx_entry[0] != "100644" or idx_entry[2] != "0":
        return {}
    head_bytes = _git_cat_blob(root, head_entry[1])
    idx_bytes = _git_cat_blob(root, idx_entry[1])
    live_bytes = _read_confined_regular_file(root, DEFAULT_DOC_POLICY_REL)
    if head_bytes is None or idx_bytes is None or live_bytes is None:
        return {}
    head_map = _parse_policy_assertions_bytes(head_bytes)
    idx_map = _parse_policy_assertions_bytes(idx_bytes)
    live_map = _parse_policy_assertions_bytes(live_bytes)
    if not head_map or idx_map != head_map or live_map != head_map:
        return {}
    return head_map


def _mask_capture_spans(text: str, assertions: Sequence[Mapping]) -> tuple[str, list[tuple[str, str]]] | None:
    spans: list[tuple[int, int, str, str]] = []
    for item in assertions:
        compiled = re.compile(str(item["pattern"]))
        matches = list(compiled.finditer(text))
        if item.get("require_match", True) is True and not matches:
            return None
        for match in matches:
            s, e = match.span(1)
            val = match.group(1)
            if s < 0 or e <= s or not isinstance(val, str) or not val.isdigit():
                return None
            spans.append((s, e, str(item["metric"]), val))
    if not spans:
        return None
    spans.sort(key=lambda row: (row[0], row[1]))
    for idx in range(1, len(spans)):
        if spans[idx][0] < spans[idx - 1][1]:
            return None
    out: list[str] = []
    vals: list[tuple[str, str]] = []
    cursor = 0
    for idx, (s, e, metric, val) in enumerate(spans):
        out.append(text[cursor:s])
        out.append(f"\x00METRIC:{idx}\x00")
        vals.append((metric, val))
        cursor = e
    out.append(text[cursor:])
    return "".join(out), vals


def is_pure_declared_metric_sync(
    old_text: str, new_text: str, assertions: Sequence[Mapping],
) -> tuple[bool, list[dict]]:
    """Return True iff every diff byte lies inside declared capture-group-1 integer spans."""
    if old_text == new_text or "\x00" in old_text or "\x00" in new_text or not assertions:
        return False, []
    masked_old = _mask_capture_spans(old_text, assertions)
    masked_new = _mask_capture_spans(new_text, assertions)
    if masked_old is None or masked_new is None:
        return False, []
    old_tpl, old_vals = masked_old
    new_tpl, new_vals = masked_new
    if old_tpl != new_tpl or len(old_vals) != len(new_vals):
        return False, []
    changed = [
        {"metric": om, "old": ov, "new": nv}
        for (om, ov), (nm, nv) in zip(old_vals, new_vals)
        if om == nm and ov != nv
    ]
    if not changed or any(om != nm for (om, _), (nm, _) in zip(old_vals, new_vals)):
        return False, []
    return True, changed


def _is_core_gate_path(rel: str, core_gate_paths_cf: frozenset[str] | set[str]) -> bool:
    p_cf = rel.casefold()
    return p_cf in core_gate_paths_cf or any(
        cg.startswith(p_cf + "/") or p_cf.startswith(cg + "/") for cg in core_gate_paths_cf
    )


def _evaluate_one_live_path(
    root: Path, head_commit: str, rel: str, assertions: Sequence[Mapping],
) -> dict | None:
    head_entry = _git_ls_tree_entry(root, head_commit, rel)
    idx_entry = _git_stage0_index_entry(root, rel)
    if head_entry is None or idx_entry is None:
        return None
    head_mode, head_oid = head_entry
    idx_mode, idx_oid, idx_stage = idx_entry
    if head_mode != "100644" or idx_mode != "100644" or idx_stage != "0":
        return None
    head_bytes = _git_cat_blob(root, head_oid)
    idx_bytes = _git_cat_blob(root, idx_oid)
    wt_bytes = _read_confined_regular_file(root, rel)
    if head_bytes is None or idx_bytes is None or wt_bytes is None:
        return None
    if b"\x00" in head_bytes or b"\x00" in idx_bytes or b"\x00" in wt_bytes:
        return None
    wt_vs_idx, idx_vs_head = (wt_bytes != idx_bytes), (idx_bytes != head_bytes)
    if wt_vs_idx == idx_vs_head:
        return None
    staging_state = "unstaged_only" if wt_vs_idx else "staged_only"
    try:
        old_text = head_bytes.decode("utf-8")
        new_text = wt_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    ok, metrics = is_pure_declared_metric_sync(old_text, new_text, assertions)
    if not ok:
        return None
    return {
        "head_commit": head_commit,
        "head_mode": head_mode,
        "head_sha256": hashlib.sha256(head_bytes).hexdigest(),
        "index_blob_oid": idx_oid,
        "index_mode": idx_mode,
        "index_stage": idx_stage,
        "working_tree_sha256": hashlib.sha256(wt_bytes).hexdigest(),
        "staging_state": staging_state,
        "metrics": metrics,
    }


def detect_pure_metric_sync_evidence(
    project_root: str | Path,
    norm_paths: Sequence[str],
    core_gate_paths_cf: frozenset[str] | set[str],
) -> dict[str, dict]:
    """Verify which uncommitted paths are pure HEAD-trusted declared live-metric syncs."""
    root = Path(project_root).resolve()
    head_commit = _resolve_head_sha(root)
    if head_commit is None:
        return {}
    trusted = parse_trusted_live_metric_assertions(root, head_commit)
    if not trusted:
        return {}
    evidence: dict[str, dict] = {}
    for rel in norm_paths:
        if (Path(rel).suffix.lower() not in _ALLOWED_METRIC_SUFFIXES
                or _is_core_gate_path(rel, core_gate_paths_cf)
                or rel not in trusted):
            continue
        row = _evaluate_one_live_path(root, head_commit, rel, trusted[rel])
        if row is not None:
            evidence[rel] = row
    return evidence


def verify_metric_sync_evidence_live(
    project_root: str | Path,
    evidence: Mapping[str, Mapping],
    *,
    anchor: Mapping | None = None,
) -> bool:
    """Re-read live HEAD, working tree, stage-0 index, and policy; fail closed on any drift."""
    if not isinstance(evidence, Mapping) or not evidence:
        return False
    root = Path(project_root).resolve()
    live_head = _resolve_head_sha(root)
    if live_head is None:
        return False
    trusted = parse_trusted_live_metric_assertions(root, live_head)
    if not trusted:
        return False
    anchor_files = (
        {str(f.get("path")): f for f in (anchor.get("files") or ()) if isinstance(f, Mapping)}
        if isinstance(anchor, Mapping) else None
    )
    if isinstance(anchor, Mapping) and anchor.get("head_commit") != live_head:
        return False
    for rel, expected in evidence.items():
        if not isinstance(rel, str) or not isinstance(expected, Mapping) or rel not in trusted:
            return False
        if expected.get("head_commit") != live_head:
            return False
        live_row = _evaluate_one_live_path(root, live_head, rel, trusted[rel])
        if live_row is None or live_row != dict(expected):
            return False
        if anchor_files is not None:
            a_row = anchor_files.get(rel)
            if (not isinstance(a_row, Mapping) or a_row.get("status") != "present"
                    or a_row.get("sha256") != live_row["working_tree_sha256"]):
                return False
    return True
