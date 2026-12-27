"""Write-set scope and entry validation helpers for dispatch governance gate."""

import json

import os

import re


from synodx.policy.quorum.gate_writeset_parser import _extract_write_set

from synodx.interfaces.governance.gate_material_digest import _canonical_files, _check_digest, _check_prompt_digest_impl, _digest_ok, _py_commit_files_impl

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref, _sha256

from synodx.interfaces.governance.gate_taint_and_bridge import _exec_consistent, _exec_seat_ok, _execution_first


def _normalize_gate_writeset_path(raw_path: str) -> str:
    """Normalize a write-set path and reject .git segments or control chars."""
    if not isinstance(raw_path, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_path):
        raise ValueError("invalid_writeset_path")
    from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, normalize_rel_path
    try:
        rel = normalize_rel_path(raw_path)
    except ClaimConflictError as exc:
        raise ValueError("invalid_writeset_path") from exc
    if any(part.casefold() == ".git" for part in rel.split("/")):
        raise ValueError("invalid_writeset_path")
    return rel

def _extract_structured_write_set(receipt) -> tuple[str, list[str] | None]:
    """Extract and validate declared_write_set from a receipt (tri-state)."""
    if not isinstance(receipt, dict) or "declared_write_set" not in receipt:
        return "absent", None
    raw = receipt["declared_write_set"]
    if raw is None or not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return "declared_write_set_invalid", None
    if not raw:
        return "declared_write_set_empty", None
    try:
        normalized = sorted({_normalize_gate_writeset_path(item) for item in raw})
    except ValueError:
        return "invalid_writeset_path", None
    return "ok", normalized

def _path_in_scope(rel: str, scope_set: set[str], is_structured: bool) -> bool:
    """Check whether rel is covered by scope_set (prefix-aware for structured)."""
    if not scope_set:
        return False
    if not is_structured:
        return rel in scope_set
    from synodx.storage.fencing.disjoint_writeset_claims import path_within_writeset
    return path_within_writeset(rel, scope_set)

def _check_allowed_paths_and_trellis_scope_impl(entry, receipt, ws_status, ws_list, repo_root, violations, *, hooks):
    """Validate allowed_paths and Trellis implement.jsonl against declared_write_set."""
    declared = entry.get("allowed_paths")
    allowed_norm = None
    if declared is not None:
        if not (isinstance(declared, list) and all(isinstance(p, str) for p in declared)):
            _flag(violations, "invalid_allowed_paths", commit=entry.get("commit"))
        else:
            try:
                allowed_norm = {_normalize_gate_writeset_path(p) for p in declared}
            except ValueError:
                _flag(violations, "invalid_allowed_paths", commit=entry.get("commit"))
    if allowed_norm is not None and ws_status == "ok" and ws_list:
        for decl_path in ws_list:
            if not _path_in_scope(decl_path, allowed_norm, True):
                _flag(violations, "write_set_metadata_conflict", commit=entry.get("commit"), path=decl_path)
    tp = receipt.get("trellis_package") if isinstance(receipt, dict) and isinstance(receipt.get("trellis_package"), dict) else {}
    tc = receipt.get("trellis_context") if isinstance(receipt, dict) and isinstance(receipt.get("trellis_context"), dict) else {}
    task_id = tp.get("task_id") or tc.get("task_id")
    wp_id = tp.get("wp_id") or (receipt.get("wp_id") if isinstance(receipt, dict) else None) or tc.get("wp_id")
    if task_id and wp_id:
        from synodx.telemetry.bootstrap import trellis_dispatch_context as tdc
        try:
            safe_task_id = tdc.validate_trellis_task_id(str(task_id))
        except ValueError:
            _flag(violations, "invalid_trellis_task_id", commit=entry.get("commit"))
            return allowed_norm
        raw_bytes, err = tdc._read_bounded_regular(repo_root, f".trellis/tasks/{safe_task_id}/implement.jsonl")
        if raw_bytes is not None and err is None:
            for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
                text = line.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("wp_id") == wp_id and "write_set" in obj:
                    t_status, t_list = _extract_structured_write_set({"declared_write_set": obj["write_set"]})
                    if t_status != "ok":
                        _flag(violations, t_status, commit=entry.get("commit"))
                    elif ws_status == "ok" and ws_list is not None and set(t_list) != set(ws_list):
                        _flag(violations, "write_set_metadata_conflict", commit=entry.get("commit"))
                    break
    return allowed_norm

def _check_task_scope_impl(entry, receipt, auths, signoff, request_dir, repo_root, violations, *, hooks):
    prompt = receipt.get("prompt") if isinstance((receipt or {}).get("prompt"), dict) else {}
    before = len(violations)
    if entry.get("task_file"):
        task_ref = _resolve_ref(request_dir, repo_root, entry.get("task_file"))
        if not hooks.prompt_digest_ok(task_ref, receipt, repo_root, entry.get("commit"), normalize=True):
            _flag(violations, "task_file_receipt_mismatch", commit=entry.get("commit"))
    task = _resolve_ref(request_dir, repo_root, entry.get("task_file") or prompt.get("task_file"))
    text = task.read_text(encoding="utf-8", errors="replace") if task is not None and task.is_file() else ""
    ws_status, ws_list = _extract_structured_write_set(receipt)
    scope_is_structured = ws_status == "ok"
    if ws_status in ("declared_write_set_invalid", "declared_write_set_empty", "invalid_writeset_path"):
        _flag(violations, ws_status, commit=entry.get("commit"))
        structured = None
    elif ws_status == "ok":
        structured = set(ws_list)
    else:
        structured = _extract_write_set(text)
    effective_ws_status, effective_ws_list, effective_receipt = ws_status, ws_list, receipt
    paths = [
        p for item in entry.get("files") or () if isinstance(item, dict)
        for p in (item.get("path"), item.get("old_path"))
        if isinstance(p, str) and p.endswith(".py")
    ]
    if auths:
        ap = auths[0].get("prompt") if isinstance(auths[0].get("prompt"), dict) else {}
        at = _resolve_ref(request_dir, repo_root, entry.get("authoring_task_file", ap.get("task_file")) or ap.get("task_file"))
        auth_status, auth_list = _extract_structured_write_set(auths[0])
        if auth_status in ("declared_write_set_invalid", "declared_write_set_empty", "invalid_writeset_path"):
            _flag(violations, auth_status, commit=entry.get("commit"))
            auth_set = None
        elif auth_status == "ok":
            auth_set = set(auth_list)
        else:
            auth_set = _extract_write_set(at.read_text(encoding="utf-8", errors="replace")) if at is not None and at.is_file() else None
        if ws_status == "absent" and not structured and auth_set and hooks.prompt_digest_ok(at, auths[0], repo_root, entry.get("commit"), normalize=True):
            structured = auth_set
            scope_is_structured = auth_status == "ok"
            effective_ws_status = auth_status
            effective_ws_list = auth_list
            effective_receipt = auths[0]
        if not auth_set and auth_status == "absent" and paths:
            _flag(violations, "authoring_task_write_set_unverifiable", commit=entry.get("commit"))
        disc = entry.get("proxy_commit_disclosure") if isinstance(entry.get("proxy_commit_disclosure"), dict) else {}
        rel_set = {p.replace("\\", "/") for p in paths}
        cont = {p.replace("\\", "/") for p in (disc.get("continuation_author_files") or ()) if isinstance(p, str)} if not signoff else set()
        if not (cont < rel_set):
            cont = set()
        for rel in sorted(rel_set - cont):
            if not _path_in_scope(rel, auth_set or set(), auth_status == "ok"):
                _flag(violations, "commit_file_not_in_authoring_task_scope", commit=entry.get("commit"), path=rel)
    allowed_norm = _check_allowed_paths_and_trellis_scope_impl(
        entry, effective_receipt, effective_ws_status, effective_ws_list, repo_root, violations,
        hooks=hooks)
    if ws_status == "absent" and paths and not structured:
        _flag(violations, "task_write_set_unverifiable", commit=entry.get("commit"))
    for path in paths:
        rel = path.replace("\\", "/")
        in_declared = allowed_norm is None or _path_in_scope(rel, allowed_norm, True)
        in_structured = _path_in_scope(rel, structured or set(), scope_is_structured)
        if not in_declared or not in_structured:
            _flag(violations, "commit_file_not_in_task_scope", commit=entry.get("commit"), path=path)
    return len(violations) == before

def _check_receipt_impl(entry, request_dir, repo_root, manifest_profile, violations, req_source=False, strict=False, *, hooks=None):
    receipt = hooks.load_json(path) if (present := (path := _resolve_ref(request_dir, repo_root, entry.get("receipt_path"))) is not None and path.is_file()) else None
    if not isinstance(receipt, dict):
        return _flag(violations, "receipt_invalid" if present else "receipt_missing") or None
    (receipt.get("schema") != "dispatch-receipt/1" or receipt.get("status") != "dispatched") and _flag(violations, "receipt_not_dispatched")
    execution, output = (receipt.get(k) if isinstance(receipt.get(k), dict) else {} for k in ("execution", "output"))
    ((execution.get("exit_code") != 0 or execution.get("semantic_state") != "ok") and _flag(violations, "execution_not_ok"), (not isinstance(output.get("bytes"), int) or output.get("bytes", 0) <= 0) and _flag(violations, "empty_execution_output", commit=entry.get("commit")))
    out_path, prompt = _resolve_ref(request_dir, repo_root, entry.get("output_path") or output.get("file")), receipt.get("prompt") if isinstance(receipt.get("prompt"), dict) else {}
    _check_digest(out_path, output, violations, "output_missing", "output_digest_mismatch")
    task_path = _resolve_ref(request_dir, repo_root, entry.get("task_file") or prompt.get("task_file"))
    _check_prompt_digest_impl(task_path, receipt, repo_root, entry.get("commit"), violations, "task_file_missing", "task_digest_mismatch", normalize=True, hooks=hooks)
    rec_prof, profile = (first := _execution_first(receipt)).get("profile_id"), entry.get("exec_profile", manifest_profile)
    (strict and not _exec_seat_ok(first) and _flag(violations, "execution_seat_missing", commit=entry.get("commit")), strict and not (isinstance(wp := entry.get("work_package"), str) and bool(wp.strip())) and _flag(violations, "missing_work_package", commit=entry.get("commit")))
    (profile is not None and (not isinstance(profile, str) or not profile.strip() or (not (strict and not _exec_seat_ok(first)) and rec_prof != profile.strip()))) and _flag(violations, "exec_profile_mismatch", commit=entry.get("commit"))
    (not (isinstance(profile, str) and bool(profile.strip())) if strict else profile is None and ("exec_profile" in entry or (isinstance(rec_prof, str) and bool(rec_prof.strip()) and bool(entry.get("work_package"))))) and _flag(violations, "exec_profile_missing", commit=entry.get("commit"))
    (bool(first) and not _exec_consistent(receipt)) and _flag(violations, "execution_seat_identity_inconsistent", commit=entry.get("commit"))
    req_source and "source_commit" not in entry and _flag(violations, "missing_source_commit", commit=entry.get("commit"))
    if "source_commit" in entry:
        if not (isinstance(sc := entry.get("source_commit"), str) and bool(re.fullmatch(r"[0-9a-f]{40}", sc)) and sc != "0" * 40):
            _flag(violations, "invalid_source_commit", commit=entry.get("commit"))
        else:
            sc.lower() not in (out_path.read_text(encoding="utf-8", errors="replace") if out_path is not None and out_path.is_file() else "").lower() and _flag(violations, "source_commit_not_in_output", commit=entry.get("commit"))
            src_files = _py_commit_files_impl(repo_root, sc, hooks=hooks) if hooks.run_git(repo_root, ["cat-file", "-e", f"{sc}^{{commit}}"]) is not None else None
            (src_files is None or _canonical_files(src_files) != _canonical_files(entry.get("files"))) and _flag(violations, "source_commit_not_found" if src_files is None else "source_commit_files_mismatch", commit=entry.get("commit"))
    return receipt

def _authoring_impl(entry, request_dir, repo_root, manifest_profile, violations, strict=False, *, hooks=None):
    receipt = hooks.load_json(path) if (path := _resolve_ref(request_dir, repo_root, entry.get("authoring_receipt_path"))) is not None and path.is_file() else None
    if not isinstance(receipt, dict) or receipt.get("schema") != "dispatch-receipt/1":
        return (_flag(violations, "authoring_receipt_missing_or_invalid", commit=entry.get("commit")) or (False, None))
    execution, output = (receipt.get(k) if isinstance(receipt.get(k), dict) else {} for k in ("execution", "output"))
    ((out_path := _resolve_ref(request_dir, repo_root, entry.get("authoring_output_path") or output.get("file"))), (status_ok := receipt.get("status") == "dispatched"), status_ok or _flag(violations, "authoring_receipt_not_dispatched", commit=entry.get("commit")))
    at = _resolve_ref(request_dir, repo_root, entry.get("authoring_task_file", (ap := receipt.get("prompt") if isinstance(receipt.get("prompt"), dict) else {}).get("task_file")) or ap.get("task_file"))
    task_ok = _check_prompt_digest_impl(at, receipt, repo_root, entry.get("commit"), violations, "authoring_task_file_missing", "authoring_task_digest_mismatch", normalize=True, hooks=hooks)
    rec_prof, a_prof = (first := _execution_first(receipt)).get("profile_id"), entry.get("authoring_exec_profile", entry.get("exec_profile", manifest_profile))
    strict and not _exec_seat_ok(first) and _flag(violations, "authoring_execution_seat_missing", commit=entry.get("commit"))
    (bool(first) and not _exec_consistent(receipt)) and _flag(violations, "authoring_execution_seat_identity_inconsistent", commit=entry.get("commit"))
    missing = not (isinstance(a_prof, str) and bool(a_prof.strip())) if strict else a_prof is None and isinstance(rec_prof, str) and bool(rec_prof.strip())
    prof_ok = a_prof is None or (isinstance(a_prof, str) and bool(a_prof.strip()) and (rec_prof == a_prof.strip() or (strict and not _exec_seat_ok(first))))
    (prof_ok or missing or _flag(violations, "authoring_exec_profile_mismatch", commit=entry.get("commit")), missing and _flag(violations, "authoring_exec_profile_missing", commit=entry.get("commit")))
    ok = execution.get("exit_code") == 0 and execution.get("semantic_state") == "ok" and isinstance(output.get("bytes"), int) and output.get("bytes", 0) > 0 and _digest_ok(out_path, output) and status_ok and task_ok and prof_ok and not missing and (not strict or _exec_seat_ok(first)) and _exec_consistent(receipt)
    return ok, receipt

def _evaluate_entry_impl(entry, request_dir, repo_root, profile, seen, violations, req_source=False, strict=False, *, hooks=None):
    before = len(violations)
    direct_ok = (receipt := _check_receipt_impl(entry, request_dir, repo_root, profile, violations, req_source, strict, hooks=hooks)) is not None and len(violations) == before
    auth_ref, prompt = entry.get("authoring_receipt_path"), (raw if isinstance(raw := (receipt or {}).get("prompt"), dict) else {})
    signoff = bool(entry.get("attestation_receipt_path")) or "signoff" in str(entry.get("receipt_path") or "").lower() or "signoff" in str(prompt.get("task_file") or "").lower()
    signoff_bad = signoff and not (auth_ref and auth_ref != entry.get("receipt_path") and "signoff" not in str(auth_ref).lower())
    ok, auth = _authoring_impl(entry, request_dir, repo_root, profile, violations, strict, hooks=hooks) if auth_ref and auth_ref != entry.get("receipt_path") else (True, None)
    (signoff_bad and _flag(violations, "signoff_without_authoring_receipt", commit=entry.get("commit")), (direct_ok := direct_ok and ok and not signoff_bad), (auths := [auth] if auth is not None else []))
    for ref in (ref for ref in [entry.get("receipt_path"), auth_ref if auth_ref and auth_ref != entry.get("receipt_path") else None] if ref):
        r = _resolve_ref(request_dir, repo_root, ref)
        path_key, digest_key = (pk := os.path.normcase(str(r.resolve())) if r is not None else os.path.normcase(os.path.normpath(str(ref)))), ("sha256:" + _sha256(r.read_bytes()) if r is not None and r.is_file() else pk)
        ((dup := path_key in seen or digest_key in seen) and _flag(violations, "duplicate_execution_receipt", commit=entry.get("commit")), direct_ok := direct_ok and not dup)
        seen.update((path_key, digest_key))
    return receipt, auths, _check_task_scope_impl(entry, receipt, auths, signoff, request_dir, repo_root, violations, hooks=hooks) and direct_ok

def _check_remediation(py_commits, author_ok, violations):
    latest = {}
    for commit, files in py_commits:
        [latest.pop(item.get("old_path"), None) if item.get("status") == "R" else latest.update({item["path"]: (commit, author_ok.get(commit, False))}) for item in files if item.get("status") == "R" or str(item.get("path") or "").endswith(".py")]
    for path, (commit, ok) in sorted(latest.items()):
        ok or _flag(violations, "unremediated_authoring_timeout", commit=commit, path=path)
