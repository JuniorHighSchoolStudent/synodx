"""Material digest and manifest verification helpers for dispatch governance gate."""

import json

import os

import re

from collections.abc import Callable

from dataclasses import dataclass

from pathlib import Path


from synodx.orchestration.dispatch.dispatch_prompt import _MATERIAL_HEADER

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _sha256


@dataclass(frozen=True)
class _GateHooks:
    load_json: Callable[..., object]
    run_git: Callable[..., object]
    resolve_confined_ref: Callable[..., object]
    load_wp_audit_receipt: Callable[..., object]
    prompt_digest_ok: Callable[..., object]
    validate_advisory_seats: Callable[..., object]
    verify_shortage_attestation_scope: Callable[..., object]


DISPATCH_MANIFEST_SCHEMA, REQUIRED_AUDIT_ROLES, FORBIDDEN_EXPIRED_EXCEPTIONS, _result = "dispatch-governance-manifest/1", ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2"), frozenset({"NAMED_EXCEPTION_2_R1_R4_WATCHED_EXEC"}), lambda ok, base, head, checked, tainted, violations, resolved_head: {"ok": ok, "base_commit": base, "head_commit": head, "resolved_head_commit": resolved_head, "checked_commits": checked, "reconstructed_tainted_families": sorted(tainted), "violations": violations}

_PRE_DISPATCH_AUDIT_REJECT_CODES = frozenset({
    "invalid_audit_seat_role", "audit_seat_pool_required", "audit_seat_model_required",
    "audit_raw_output_required", "audit_wp_receipt_required", "wp_id_required",
    "slice_id_required", "invalid_code_anchor", "audit_seat_pool_disabled",
    "audit_seat_pool_role_disallowed", "audit_seat_deselected",
    "audit_seat_role_binding_mismatch", "audit_seat_model_not_found",
    "audit_seat_tier_not_s1", "audit_seat_family_unknown",
    "audit_readonly_evidence_missing", "audit_readonly_evidence_config_changed",
    "audit_executor_not_readonly",
})

_POST_RUN_AUDIT_VERDICT_REJECT_CODES = frozenset({
    "audit_verdict_invalid", "audit_verdict_missing",
})

_FORBIDDEN_AUDIT_KEYS = frozenset({
    "seats", "allocation", "escalation_trace", "author_families",
    "cumulative_exec_families", "effective_tainted_families", "exec_roles",
})

def _py_commit_files_impl(repo_root, commit, *, hooks):
    if (raw := hooks.run_git(repo_root, ["diff-tree", "-z", "-m", "--first-parent", "--no-commit-id", "--name-status", "-r", "-M", commit])) is None:
        return None
    tokens, files, i = raw.decode("utf-8", "surrogateescape").split("\x00"), [], 0
    while i < len(tokens) - 1:
        status, count = tokens[i][:1], 2 if tokens[i][:1] in ("R", "C") else 1
        if not tokens[i] or i + count >= len(tokens) or not all(tokens[i + 1:i + count + 1]):
            return None
        old_path, path, i = (tokens[i + 1], tokens[i + 2], i + 3) if count == 2 else (None, tokens[i + 1], i + 2)
        if not (path.endswith(".py") or (old_path and old_path.endswith(".py"))):
            continue
        blob = None if status == "D" else hooks.run_git(repo_root, ["cat-file", "blob", f"{commit}:{path}"])
        files.append({"status": status, "path": path, "blob_sha256": "deleted" if status == "D" else _sha256(blob) if blob is not None else "missing", **({"old_path": old_path} if status == "R" else {})})
    return files if i == len(tokens) - 1 and tokens[-1] == "" else None

def _strict_json_object(text):
    duplicates = []
    def hook(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                duplicates.append(str(key))
            obj[key] = value
        return obj
    return json.loads(text, object_pairs_hook=hook), duplicates

def _load_manifest_strict(request_dir, violations):
    path = request_dir / "dispatch-manifest.json"
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data, duplicates = _strict_json_object(raw)
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        data, duplicates = None, []
    if duplicates:
        _flag(violations, "duplicate_manifest_key", keys=sorted(set(duplicates)))
    valid = (
        isinstance(data, dict)
        and data.get("schema") == DISPATCH_MANIFEST_SCHEMA
        and isinstance(data.get("commits"), list)
        and not duplicates
    )
    if not valid:
        _flag(violations, "manifest_missing_or_invalid", path=str(path))
    return data if valid else None

_canonical_files, _load_manifest, _digest_ok, _check_digest = lambda files: sorted(([(str(e.get("status")), str(e.get("path")), None if e.get("old_path") is None else str(e.get("old_path")), str(e.get("blob_sha256"))) for e in files] if isinstance(files, list) and all(isinstance(e, dict) for e in files) else []), key=lambda item: tuple("" if v is None else v for v in item)), _load_manifest_strict, lambda path, expected, normalize=False: (data := path.read_bytes() if path is not None and path.is_file() else None) is not None and any(_sha256(item) == expected.get("sha256") and len(item) == expected.get("bytes") for item in ((data, data.replace(b"\r\n", b"\n"), data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")) if normalize else (data,))), lambda path, expected, violations, missing_code, mismatch_code, normalize=False: ((code := missing_code if not (path is not None and path.is_file()) else mismatch_code if not _digest_ok(path, expected, normalize) else None) is None or _flag(violations, code) is not None)

def _normalize_material_rel(path):
    if "\x00" in path:
        return None
    rel = path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/"):
        return None
    if len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha():
        return None
    if ".." in rel.split("/"):
        return None
    return rel

def _material_variants(raw):
    lf = raw.replace(b"\r\n", b"\n")
    return (raw, lf, lf.replace(b"\n", b"\r\n"))

def _match_material_bytes(raw, sha256, size):
    for variant in _material_variants(raw):
        if len(variant) == size and _sha256(variant) == sha256:
            return variant
    return None

def _match_exact_bytes(raw, sha256, size):
    """Git closed-set materials must match the exact bytes emitted by Git."""
    if raw is None or len(raw) != size or _sha256(raw) != sha256:
        return None
    return raw

def _resolve_material_git_rel_impl(repo_root, path, *, hooks) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    slash = path.replace("\\", "/")
    if slash.startswith("//") or ".." in slash.split("/"):
        return None
    rel_norm = _normalize_material_rel(path)
    if rel_norm is not None:
        return rel_norm
    try:
        raw = Path(path)
        if not raw.is_absolute():
            return None
        abs_parts = Path(os.path.abspath(path)).parts
        roots = (Path(os.path.abspath(str(repo_root))), Path(repo_root).resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    abs_norm = [os.path.normcase(p) for p in abs_parts]
    for root_cand in roots:
        root_parts = root_cand.parts
        if len(abs_parts) <= len(root_parts):
            continue
        if abs_norm[:len(root_parts)] == [os.path.normcase(p) for p in root_parts]:
            rel = "/".join(abs_parts[len(root_parts):])
            normalized = _normalize_material_rel(rel)
            if normalized is not None:
                return normalized
    return None

def _resolve_packaged_blob_impl(repo_root, commit, item, path, sha256, size, *, hooks):
    anchor = item.get("code_anchor")
    if not (isinstance(anchor, str) and re.fullmatch(r"[0-9a-f]{40}", anchor)):
        return None
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) and anchor != commit:
        return None
    git_rel = _normalize_material_rel(path)
    if git_rel is None:
        return None
    blob = hooks.run_git(repo_root, ["cat-file", "blob", f"{anchor}:{git_rel}"])
    return _match_exact_bytes(blob, sha256, size)

def _resolve_anchored_diff_impl(repo_root, commit, item, sha256, size, *, hooks):
    anchor = item.get("code_anchor")
    base_commit = item.get("base_commit")
    write_set = item.get("write_set")
    if not (isinstance(anchor, str) and re.fullmatch(r"[0-9a-f]{40}", anchor)):
        return None
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) and anchor != commit:
        return None
    if not (isinstance(base_commit, str) and re.fullmatch(r"[0-9a-f]{40}", base_commit)):
        return None
    if not isinstance(write_set, list):
        return None
    norm_ws = []
    for raw_path in write_set:
        norm = _normalize_material_rel(raw_path) if isinstance(raw_path, str) else None
        if norm is None:
            return None
        norm_ws.append(norm)
    ws_args = ["--", *norm_ws] if norm_ws else []
    if base_commit == "4b825dc642cb6eb9a060e54bf8d69288f04904eb":
        parents_raw = hooks.run_git(repo_root, ["rev-list", "--parents", "-n", "1", anchor])
        if parents_raw is None or len(parents_raw.decode("utf-8", "replace").split()) != 1:
            return None
        args = [
            "--literal-pathspecs", "-c", "core.quotepath=false",
            "diff-tree", "-p", "--root", "--no-commit-id", "--no-ext-diff",
            "--no-textconv", "--no-color", anchor, *ws_args,
        ]
    else:
        args = [
            "--literal-pathspecs", "-c", "core.quotepath=false",
            "diff", "--no-ext-diff", "--no-textconv", "--no-color",
            base_commit, anchor, *ws_args,
        ]
    diff_raw = hooks.run_git(repo_root, args)
    return _match_exact_bytes(diff_raw, sha256, size)

def _resolve_material_bytes_impl(repo_root, commit, item, *, hooks):
    if not isinstance(item, dict):
        return None
    path = item.get("path")
    sha256 = item.get("sha256")
    size = item.get("bytes")
    if not (isinstance(path, str) and path):
        return None
    if not (isinstance(sha256, str) and re.fullmatch(r"[0-9a-f]{64}", sha256)):
        return None
    if not (isinstance(size, int) and not isinstance(size, bool) and size >= 0):
        return None
    kind = item.get("kind")
    if kind == "repo_blob":
        return _resolve_packaged_blob_impl(repo_root, commit, item, path, sha256, size, hooks=hooks)
    if kind == "anchored_diff":
        return _resolve_anchored_diff_impl(repo_root, commit, item, sha256, size, hooks=hooks)
    if kind is not None:
        return None
    git_rel = _resolve_material_git_rel_impl(repo_root, path, hooks=hooks)
    if git_rel is None:
        return None
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
        for rev in (f"{commit}^:{git_rel}", f"{commit}:{git_rel}"):
            blob = hooks.run_git(repo_root, ["cat-file", "blob", rev])
            if blob is not None:
                matched = _match_material_bytes(blob, sha256, size)
                if matched is not None:
                    return matched
    root = Path(repo_root)
    try:
        root_resolved = root.resolve()
        disk_path = (root / git_rel).resolve()
        if disk_path == root_resolved or root_resolved not in disk_path.parents:
            return None
        if Path(path).is_absolute():
            orig_resolved = Path(path).resolve()
            if orig_resolved == root_resolved or root_resolved not in orig_resolved.parents:
                return None
        disk = disk_path.read_bytes()
    except (OSError, ValueError, RuntimeError):
        return None
    matched = _match_material_bytes(disk, sha256, size)
    if matched is not None:
        return matched
    return None

def _prompt_digest_ok_impl(task_path, receipt, repo_root, commit, *, normalize=True, hooks):
    source = receipt if isinstance(receipt, dict) else {}
    prompt = source.get("prompt") if isinstance(source.get("prompt"), dict) else {}
    materials = source.get("materials")
    if materials is None or materials == []:
        return _digest_ok(task_path, prompt, normalize=normalize)
    if not isinstance(materials, list):
        return False
    if task_path is None or not task_path.is_file():
        return False
    blocks = []
    for item in materials:
        raw = _resolve_material_bytes_impl(repo_root, commit, item, hooks=hooks)
        if raw is None:
            return False
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False
        blocks.append(_MATERIAL_HEADER.format(path=item["path"], digest=item["sha256"]))
        blocks.append(text)
    try:
        task_bytes = task_path.read_bytes()
    except (OSError, ValueError):
        return False
    candidates = (
        (task_bytes, task_bytes.replace(b"\r\n", b"\n"),
         task_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        if normalize else (task_bytes,)
    )
    for candidate in candidates:
        try:
            task_text = candidate.decode("utf-8")
        except UnicodeDecodeError:
            continue
        composed = ("\n".join([task_text.rstrip("\n"), *blocks]) + "\n").encode("utf-8")
        if _sha256(composed) == prompt.get("sha256") and len(composed) == prompt.get("bytes"):
            return True
    return False

def _check_prompt_digest_impl(task_path, receipt, repo_root, commit, violations, missing_code, mismatch_code, *, normalize=True, hooks):
    if task_path is None or not task_path.is_file():
        _flag(violations, missing_code)
        return False
    if not hooks.prompt_digest_ok(task_path, receipt, repo_root, commit, normalize=normalize):
        _flag(violations, mismatch_code)
        return False
    return True
