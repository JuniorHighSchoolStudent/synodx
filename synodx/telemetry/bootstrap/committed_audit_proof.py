"""Verify scoped review receipts against the first integration and the current checkout."""
from __future__ import annotations

import os
import hashlib
import json
from pathlib import Path

from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
from synodx.orchestration.plan_review import plan_lineage as git
from synodx.orchestration.sessions.handshake_evidence_verifier import verify_review_receipt_file
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir


def _check(value, reason):
    if not value:
        raise ValueError(reason)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _managed(root, name):
    _check(isinstance(name, (str, Path)), "invalid_receipt_path")
    runtime = resolve_project_runtime_dir(root)
    reject_reparse_chain(runtime)
    _check(runtime.is_dir(), "missing_project_runtime")
    path = Path(name)
    _check(".." not in path.parts, "invalid_receipt_path")
    path = path if path.is_absolute() else root / path
    _check(path.is_relative_to(runtime), "receipt_outside_runtime")
    reject_reparse_chain(path)
    path = path.resolve(strict=True)
    _check(path.is_relative_to(resolve_project_runtime_dir(root).resolve())
           and path.is_file() and path.stat().st_nlink == 1, "receipt_outside_runtime")
    return path


def _original_anchor(record):
    anchor = record["working_tree_anchor"]
    files = anchor["files"]
    names = git._normalize_path_list(anchor["write_set"], container_code="invalid_audit_paths")
    _check(len(names) <= 256 and sorted(names) == [row["path"] for row in files], "audit_paths_mismatch")
    body = {"head_commit":anchor["head_commit"], "files":files}
    digest = _digest(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())
    _check(anchor["working_tree_sha256"] == digest and anchor["code_anchor"] == digest[:40]
           and anchor["file_count"] == len(files), "audit_snapshot_invalid")
    return anchor


def _normalize_text(data):
    _check(b"\x00" not in data, "binary_difference")
    data.decode("utf8")
    return data.replace(b"\r\n", b"\n")


def _verify_tree(root, commit, paths, files):
    raw = git._run_git(root, ["ls-tree", "-z", "--full-tree", commit, "--", *paths])
    entries = {}
    for line in raw.split(b"\0"):
        if not line:
            continue
        meta, path = line.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        _check(kind == "blob" and mode in ("100644", "100755"), "unexpected_git_object")
        entries[path.decode("utf8")] = (mode, oid)
    for f in files:
        path = f["path"]
        if f["status"] == "deleted":
            _check(path not in entries, "deleted_path_present")
            continue
        mode, oid = entries[path]
        if os.name != "nt":
            _check(bool(f["mode"] & 0o111) == (mode == "100755"), "mode_mismatch")
        blob = git._run_git(root, ["cat-file", "blob", oid])
        current = (root / path).read_bytes()
        if blob != current:
            attrs = git._run_git(root, ["check-attr", "-z", "filter", "working-tree-encoding", "text", "--", path])
            values = attrs.split(b"\0")[2::3]
            _check(len(values) == 3 and all(v in (b"unspecified", b"unset") for v in values[:2])
                   and values[2] != b"unset", "git_transform_unverified")
            _check(_normalize_text(current) == _normalize_text(blob), "integration_blob_mismatch")


def _integration(root, anchor, head):
    git._check_repository(root)
    base = anchor["head_commit"]
    chain = git._walk_lineage(root, base, head)
    _check(chain, "integration_missing")
    first = chain[0][0]
    paths = anchor["write_set"]
    raw = git._run_git(root, ["diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev",
                              "--no-commit-id", base, first, "--", *paths])
    _check(raw, "first_commit_did_not_integrate")
    for mode, new_mode, old, new, action, path in git._parse_raw_diff(raw):
        git._validate_mode_entry(mode, new_mode, old, new, action)
        _check(path in paths, "integration_path_mismatch")
    previous = first
    for commit, _ in chain[1:]:
        touched = git._run_git(root, ["diff-tree", "-r", "--raw", "-z", "--no-renames",
                                       "--no-commit-id", "--no-abbrev", previous, commit, "--", *paths])
        _check(not touched, "intermediate_write_set_change")
        previous = commit
    _verify_tree(root, first, paths, anchor["files"])
    return first


def _verify_one(root, effective, name, head, seen):
    _check(git._resolve_commit(root, "HEAD", "head_missing") == head, "audit_head_changed")
    path = _managed(root, name)
    raw = path.read_bytes()
    record = json.loads(raw)
    anchor = _original_anchor(record)
    paths = anchor["write_set"]
    proof = verify_review_receipt_file(root, effective, str(path), paths)
    _check(proof.get("all_passed") is True and proof["receipt_sha256"] == _digest(raw)
           and record.get("working_tree_drifted") is False, "invalid_formal_receipt")
    families = {s.casefold() for s in proof["distinct_formal_families"]}
    authors = {s.casefold() for s in record["author_families"]}
    _check(authors and families and not families.intersection(authors), "review_family_conflict")
    key = (record["wp_id"],record["run_id"])
    _check(key not in seen, "duplicate_receipt")
    seen.add(key)
    current = compute_working_tree_anchor(root, paths)
    _check(current["head_commit"] == head and current["files"] == anchor["files"], "audit_workspace_drift")
    first = _integration(root, anchor, head)
    _check(git._resolve_commit(root, "HEAD", "head_missing") == head, "audit_head_changed")
    _check(_managed(root, name) == path and path.read_bytes() == raw
           and current == compute_working_tree_anchor(root, paths), "audit_changed_during_verification")
    scoped = _digest("".join(f"{row['path']}:{row['sha256']}\n" for row in anchor["files"]).encode())
    return dict(status="verified", verified=True, code_anchor_commit=anchor["head_commit"],
                integration_commit=first, current_commit=head, receipt_sha256=proof["receipt_sha256"],
                scoped_tree_sha256=scoped, wp_id=record["wp_id"])


def evaluate_audit_receipt_axis(root, effective, receipts, head):
    results, findings, seen = [], [], set()
    for index, name in enumerate(receipts):
        try:
            row = _verify_one(root, effective, name, head, seen)
        except (KeyError, OSError, UnicodeError, TypeError, ValueError, AttributeError, git._Reject) as exc:
            reason = getattr(exc, "code", None) or str(exc)
            if not reason.isascii() or not reason.replace("_","").isalnum() or len(reason) > 64:
                reason = "invalid_audit_evidence"
            row = dict(verified=False, status="unverified", reason=reason)
            findings.append(dict(axis="a5", severity="Major", code=reason, target=str(index), detail=reason))
        results.append(row)
    if git._resolve_commit(root, "HEAD", "head_missing") != head:
        raise ValueError("audit_head_changed")
    verified = sum(1 for row in results if row["verified"])
    return dict(status="pass" if verified and not findings else "unverified", proofs=results,
                proof_count=len(results), verified_count=verified), findings
