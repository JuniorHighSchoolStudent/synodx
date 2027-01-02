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


def _formal_proof(root, effective, path, raw, record, paths, seen):
    proof = verify_review_receipt_file(root, effective, str(path), paths)
    _check(proof.get("all_passed") is True and proof["receipt_sha256"] == _digest(raw)
           and record.get("working_tree_drifted") is False, "invalid_formal_receipt")
    families = {s.casefold() for s in proof["distinct_formal_families"]}
    authors = {s.casefold() for s in record["author_families"]}
    _check(authors and families and not families.intersection(authors), "review_family_conflict")
    key = (record["wp_id"],record["run_id"])
    _check(key not in seen, "duplicate_receipt")
    seen.add(key)
    return proof


def _verify_one(root, effective, name, head, seen):
    _check(git._resolve_commit(root, "HEAD", "head_missing") == head, "audit_head_changed")
    path = _managed(root, name)
    raw = path.read_bytes()
    record = json.loads(raw)
    anchor = _original_anchor(record)
    paths = anchor["write_set"]
    proof = _formal_proof(root, effective, path, raw, record, paths, seen)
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


def _unchanged_lineage(root, start, head, paths):
    """At a merge follow a parent carrying the exact reviewed files, including second parents."""
    if start == head:
        return True
    raw = git._run_git(root, ["rev-list", "--parents", "--ancestry-path", "--topo-order",
                              "--reverse", f"{start}..{head}"])
    reachable = {start}
    for line in raw.decode("ascii").splitlines():
        commit, *parents = line.split()
        for parent in parents:
            if parent in reachable and not git._run_git(
                    root, ["diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-only",
                           "-z", parent, commit, "--", *paths]):
                reachable.add(commit)
                break
    return head in reachable


def _check_windows_modes(root, base, commit, paths):
    """A Windows checkout cannot independently attest a Git executable-bit transition."""
    if os.name != "nt" or base == commit:
        return
    def executables(revision):
        raw = git._run_git(root, ["ls-tree", "-z", "--full-tree", revision, "--", *paths])
        return {line.split(b"\t", 1)[1] for line in raw.split(b"\0") if line.startswith(b"100755 blob ")}
    _check(executables(base) == executables(commit), "unverified_git_mode_change")


def _receipt_unchanged(root, entry):
    try:
        name = entry["artifact_path"].removeprefix(".git/synodx/")
        path = _managed(root, resolve_project_runtime_dir(root) / name)
        return _digest(path.read_bytes()) == entry["artifact_digest"]
    except (ValueError, OSError):
        return False


def _task_receipt(root, effective, entry, paths, head, seen):
    prefix = ".git/synodx/"
    _check(entry["artifact_path"].startswith(prefix), "receipt_outside_runtime")
    runtime = resolve_project_runtime_dir(root)
    path = _managed(root, runtime / entry["artifact_path"][len(prefix):])
    raw = path.read_bytes()
    _check(_digest(raw) == entry["artifact_digest"], "receipt_digest_mismatch")
    record = json.loads(raw)
    source = Path(record["project_root"])
    _check(source.is_absolute() and ".." not in source.parts, "receipt_project_mismatch")
    reject_reparse_chain(source)
    _check(source == source.resolve(strict=True), "receipt_project_mismatch")
    registered = git._run_git(root, ["worktree", "list", "--porcelain", "-z"]).split(b"\0")
    _check(source in {Path(x[9:].decode("utf8")) for x in registered if x.startswith(b"worktree ")}
           and resolve_project_runtime_dir(source).resolve() == runtime.resolve(), "receipt_project_mismatch")
    meta = (record.get("review_route") or {}).get("review_metadata")
    task = meta["task_id"] if meta else record["wp_id"]
    # Old unbound receipts have an immutable work-package identity, not a shared slice identity.
    _check(task == entry.get("task_id", record["wp_id"]) and (not meta or meta["wp_id"] == record["wp_id"]),
           "receipt_task_mismatch")
    anchor = _original_anchor(record)
    audited = anchor["write_set"]
    _check(sorted(audited) == sorted(entry["audited_write_set"]) and set(paths) <= set(audited),
           "receipt_scope_mismatch")
    proof = _formal_proof(source, effective, path, raw, record, audited, seen)
    commit = entry["code_anchor_commit"]
    base = anchor["head_commit"]
    _check(commit == base or base in git._read_commit(root, commit)["parents"], "receipt_base_mismatch")
    selected = [r for r in anchor["files"] if r["path"] in paths]
    _check(all(r["status"] == "present" for r in selected), "receipt_scope_mismatch")
    scoped = _digest("".join(f"{r['path']}:{r['sha256']}\n" for r in selected).encode())
    _check(scoped == entry["scoped_tree_sha256"], "receipt_tree_mismatch")
    _check(_unchanged_lineage(root, commit, head, paths), "stale_commit_anchor_with_diff")
    current = compute_working_tree_anchor(root, paths)
    _check(current["files"] == selected, "audit_workspace_drift")
    _check_windows_modes(root, base, commit, paths)
    _verify_tree(root, commit, paths, selected)
    _check(current["head_commit"] == head and current == compute_working_tree_anchor(root, paths)
           and _managed(root, path) == path and path.read_bytes() == raw, "audit_changed_during_verification")
    return dict(status="verified", verified=True, task_id=task, capability_id=entry["capability_id"],
                code_anchor_commit=commit, current_commit=head, wp_id=record["wp_id"],
                scoped_tree_sha256=scoped, receipt_sha256=proof["receipt_sha256"])


def evaluate_task_manifest(root, effective, manifest, head):
    """Resolve explicit task receipts independently. Never discover or transfer votes by path."""
    from synodx.policy.lifecycle.lookback_contract_policy import validate_completeness_manifest
    normalized, errors = validate_completeness_manifest(manifest)
    scopes = {c["capability_id"]: c["scoped_paths"] for c in normalized["capabilities"]}
    proofs = {p["capability_id"]: p for p in normalized["dogfood_proofs"]}
    owned = [p for paths in scopes.values() for p in paths]
    results, findings, seen = [], [], set()
    inspected = {}
    if errors or not scopes or sorted(owned) != sorted(normalized["scoped_paths"]):
        findings.append(dict(axis="a5", severity="Major", code="drift", target="manifest",
                             detail="invalid_task_scope_coverage"))
    else:
        for cap, paths in scopes.items():
            try:
                git._check_repository(root)
                row = _task_receipt(root, effective, proofs[cap], paths, head, seen)
                inspected[cap] = row["scoped_tree_sha256"]
            except (KeyError, OSError, UnicodeError, TypeError, ValueError, AttributeError, git._Reject) as exc:
                reason = str(exc)
                if not reason.isascii() or not reason.replace("_", "").isalnum() or len(reason) > 64:
                    reason = "invalid_audit_evidence"
                status = "drift" if reason in ("stale_commit_anchor_with_diff", "audit_workspace_drift",
                                               "receipt_digest_mismatch", "receipt_task_mismatch") else "unverified"
                row = dict(verified=False, status=status, reason=reason, capability_id=cap)
                findings.append(dict(axis="a5", severity="Major", code=status, target=cap, detail=reason))
            results.append(row)
    tree = None
    if not findings:
        rows = compute_working_tree_anchor(root, owned)["files"]
        lines = {r["path"]: f"{r['path']}:{r['sha256']}\n" for r in rows}
        for cap, paths in scopes.items():
            if (not _receipt_unchanged(root, proofs[cap])
                    or _digest("".join(lines[p] for p in sorted(paths)).encode()) != inspected[cap]):
                findings.append(dict(axis="a5", severity="Major", code="drift", target=cap,
                                     detail="audit_changed_during_verification"))
                for row in results:
                    if row["capability_id"] == cap:
                        row.update(verified=False, status="drift", reason="audit_changed_during_verification")
        tree = _digest("".join(lines.values()).encode())
    _check(git._resolve_commit(root, "HEAD", "head_missing") == head, "audit_head_changed")
    status = "drift" if any(f["code"] == "drift" for f in findings) else "unverified" if findings else "pass"
    return dict(status=status, scoped_tree_sha256=tree, proofs=results, proof_count=len(results),
                verified_count=sum(r["verified"] for r in results)), findings
