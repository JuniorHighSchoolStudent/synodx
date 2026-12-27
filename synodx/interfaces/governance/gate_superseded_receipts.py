"""Superseded receipt validation helpers for dispatch governance gate."""

import os

import re


from synodx.interfaces.governance.gate_material_digest import _FORBIDDEN_AUDIT_KEYS, _POST_RUN_AUDIT_VERDICT_REJECT_CODES, _PRE_DISPATCH_AUDIT_REJECT_CODES

from synodx.interfaces.governance.gate_plan_and_policy import _path_key

from synodx.interfaces.governance.gate_receipt_integrity import _audit_reject_common_ok, _audit_seat_identity_ok, _validate_dispatch_receipt_integrity_impl, _validate_receipt_prompt_and_output_impl

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref

from synodx.interfaces.governance.gate_taint_and_bridge import _exec_consistent, _exec_seat_ok, _execution_first, _known_family, _receipt_tainted, _taint_family_values


def _superseded_audit_receipt_class(data):
    if (data.get("dispatch_kind") == "audit" and data.get("mode") == "ask"
            and data.get("status") == "dispatched"):
        execution = data.get("execution")
        if (isinstance(execution, dict)
                and _audit_seat_identity_ok(execution.get("executed_seat"))):
            return "seat"
        return None
    if data.get("status") == "invalid_dispatch_request":
        code = data.get("code")
        if isinstance(code, str) and (code in _PRE_DISPATCH_AUDIT_REJECT_CODES
                                      or code in _POST_RUN_AUDIT_VERDICT_REJECT_CODES):
            return "reject" if _audit_reject_common_ok(data) else None
    return None

def _validate_superseded_audit_receipts_impl(manifest, request_dir, repo_root, violations, *, hooks):
    if "superseded_audit_receipt_paths" not in manifest:
        return set(), set(), {}
    raw = manifest.get("superseded_audit_receipt_paths")
    if (not isinstance(raw, list) or not raw
            or any(not isinstance(p, str) or not p.strip() for p in raw)):
        _flag(violations, "invalid_superseded_audit_receipt_paths")
        return set(), set(), {}
    declared, valid, shas = set(), set(), {}
    for ref in raw:
        path = hooks.resolve_confined_ref(request_dir, repo_root, ref)
        if path is None or not path.is_file():
            _flag(violations, "superseded_audit_receipt_missing", path=ref)
            continue
        key = _path_key(path)
        if key in declared:
            _flag(violations, "superseded_audit_receipt_duplicate", path=ref)
            valid.discard(key)
            shas.pop(key, None)
            continue
        declared.add(key)
        data = hooks.load_json(path)
        if not isinstance(data, dict) or data.get("schema") != "dispatch-receipt/1":
            _flag(violations, "superseded_audit_receipt_invalid", path=ref)
            continue
        if any(k in data for k in _FORBIDDEN_AUDIT_KEYS):
            _flag(violations, "superseded_audit_receipt_non_audit_forbidden", path=ref)
            continue
        kind = _superseded_audit_receipt_class(data)
        if kind is None:
            _flag(violations, "superseded_audit_receipt_non_audit_forbidden", path=ref)
            continue
        if kind == "reject":
            valid.add(key)
            continue
        ok, out_sha = _validate_receipt_prompt_and_output_impl(
            data, request_dir, repo_root, violations,
            invalid_code="superseded_audit_receipt_non_audit_forbidden",
            require_prompt=False, require_output=False, allow_empty_output=True,
            context={"path": ref}, hooks=hooks)
        if not ok:
            continue
        valid.add(key)
        if out_sha:
            shas[key] = out_sha
    return declared, valid, shas

def _failed_exec_state_violation(data):
    if data.get("status") != "dispatched":
        return "superseded_exec_receipt_malformed"
    execution = data.get("execution")
    if not isinstance(execution, dict):
        return "superseded_exec_receipt_malformed"
    exit_code = execution.get("exit_code")
    semantic = execution.get("semantic_state")
    if type(exit_code) is not int or not isinstance(semantic, str) or not semantic.strip():
        return "superseded_exec_receipt_malformed"
    if exit_code == 0 and semantic == "ok":
        return "superseded_exec_receipt_actually_succeeded"
    if (semantic == "failed" and exit_code != 0) or semantic == "semantic_error":
        return None
    return "superseded_exec_receipt_unproven_failure"

def _superseded_exec_seat_ok(data, execution):
    first = _execution_first(data)
    if not first and isinstance(execution.get("executed_seat"), dict):
        first = execution["executed_seat"]
    return _exec_seat_ok(first) and _exec_consistent(data)

def _superseded_exec_families(data, violations):
    families = {f.strip() for f in _receipt_tainted(data, violations)
                if isinstance(f, str) and f.strip()}
    for field in ("cumulative_exec_families", "effective_tainted_families"):
        values = data.get(field)
        if isinstance(values, list):
            for value in values:
                if isinstance(value, str) and value.strip() and _known_family(value.strip()):
                    families.add(value.strip())
    return families

def _validate_superseded_failed_exec_receipts_impl(wp_map, request_dir, repo_root, violations, *, hooks):
    taint_by_wp, declared, valid, pairs = {}, set(), set(), []
    for wp_id, cfg in wp_map.items():
        if not isinstance(cfg, dict) or "superseded_failed_exec_receipt_paths" not in cfg:
            continue
        raw = cfg.get("superseded_failed_exec_receipt_paths")
        if (not isinstance(raw, list) or not raw
                or any(not isinstance(p, str) or not p.strip() for p in raw)):
            _flag(violations, "invalid_superseded_failed_exec_receipt_paths", wp_id=wp_id)
            continue
        wp_taint = taint_by_wp.setdefault(wp_id, set())
        for ref in raw:
            path = hooks.resolve_confined_ref(request_dir, repo_root, ref)
            if path is None or not path.is_file():
                _flag(violations, "superseded_exec_receipt_missing", wp_id=wp_id, path=ref)
                continue
            key = _path_key(path)
            duplicate = key in declared
            if duplicate:
                _flag(violations, "superseded_exec_receipt_duplicate", wp_id=wp_id, path=ref)
                valid.discard(key)
            declared.add(key)
            data = hooks.load_json(path)
            if not isinstance(data, dict) or data.get("schema") != "dispatch-receipt/1":
                _flag(violations, "superseded_exec_receipt_invalid", wp_id=wp_id,
                      path=ref, reason="schema")
                continue
            if data.get("dispatch_kind") == "audit":
                _flag(violations, "superseded_exec_receipt_audit_forbidden", wp_id=wp_id, path=ref)
                continue
            code = _failed_exec_state_violation(data)
            if code:
                _flag(violations, code, wp_id=wp_id, path=ref)
                continue
            execution = data.get("execution")
            ok, _ = _validate_receipt_prompt_and_output_impl(
                data, request_dir, repo_root, violations,
                invalid_code="superseded_exec_receipt_invalid",
                require_prompt=True, require_output=True, allow_empty_output=False,
                context={"wp_id": wp_id, "path": ref}, hooks=hooks)
            if not ok:
                continue
            if not _superseded_exec_seat_ok(data, execution):
                _flag(violations, "superseded_exec_receipt_invalid", wp_id=wp_id,
                      path=ref, reason="integrity")
                continue
            before_item = len(violations)
            wp_taint |= _superseded_exec_families(data, violations)
            if not duplicate:
                pairs.append((key, data))
            if duplicate or len(violations) != before_item:
                continue
            valid.add(key)
    return taint_by_wp, declared, valid, pairs

def _apply_superseded_mutual_exclusion(audit_valid, audit_shas, exec_valid,
                                       audit_declared, exec_declared,
                                       active_base, seen_raw_shas, violations):
    for key in sorted(audit_declared | audit_valid):
        if key in active_base or key in exec_declared:
            _flag(violations, "superseded_audit_receipt_reused_as_active", receipt_key=key)
            audit_valid.discard(key)
        elif key in audit_shas and audit_shas[key] in seen_raw_shas:
            _flag(violations, "superseded_audit_receipt_reused_as_active", receipt_key=key)
            audit_valid.discard(key)
    for key in sorted(exec_declared | exec_valid):
        if key in active_base or key in audit_declared:
            _flag(violations, "superseded_exec_receipt_reused", receipt_key=key)
            exec_valid.discard(key)

def _validate_extra_receipts_impl(wp_id, cfg, request_dir, repo_root, violations, *, hooks):
    raw_paths = cfg.get("extra_receipt_paths")
    if raw_paths is None:
        return set(), set(), []
    if not isinstance(raw_paths, list) or any(
            not isinstance(p, str) or not p.strip() for p in raw_paths):
        _flag(violations, "invalid_extra_receipt_paths", wp_id=wp_id)
        return set(), set(), []
    taint, keys, receipts = set(), set(), []
    for ref in raw_paths:
        path = _resolve_ref(request_dir, repo_root, ref)
        keys.add(_path_key(path) if path is not None else os.path.normcase(os.path.normpath(ref)))
        if path is None or not path.is_file():
            _flag(violations, "extra_receipt_missing", wp_id=wp_id, path=ref)
            continue
        data = hooks.load_json(path)
        if not isinstance(data, dict) or data.get("schema") != "dispatch-receipt/1":
            _flag(violations, "extra_receipt_invalid", wp_id=wp_id, path=ref, reason="schema")
            continue
        if data.get("dispatch_kind") == "audit":
            _flag(violations, "extra_receipt_audit_forbidden", wp_id=wp_id, path=ref)
            continue
        receipts.append(data)
        _validate_dispatch_receipt_integrity_impl(data, request_dir, repo_root,
                                                  violations, "extra_receipt", hooks=hooks)
        taint |= {f.strip() for f in _receipt_tainted(data, violations)
                  if isinstance(f, str) and f.strip()}
    return taint, keys, receipts

def _validate_all_extra_receipts_impl(wp_map, request_dir, repo_root, violations, *, hooks):
    by_wp, all_keys, all_receipts = {}, set(), []
    for wp_id, cfg in wp_map.items():
        if not isinstance(cfg, dict):
            continue
        taint, keys, receipts = _validate_extra_receipts_impl(
            wp_id, cfg, request_dir, repo_root, violations, hooks=hooks)
        by_wp[wp_id] = taint
        all_keys |= keys
        all_receipts.extend(receipts)
    return by_wp, all_keys, all_receipts

def _validate_attestation_receipts_impl(entries, wp_map, request_dir, repo_root, violations, *, hooks):
    by_wp, keys, receipts = {}, set(), []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ref = entry.get("attestation_receipt_path")
        if not (isinstance(ref, str) and ref.strip()):
            continue
        path = _resolve_ref(request_dir, repo_root, ref)
        key = _path_key(path) if path is not None else os.path.normcase(os.path.normpath(ref))
        if path is None or not path.is_file():
            _flag(violations, "attestation_receipt_missing", commit=entry.get("commit"), path=ref)
            continue
        data = hooks.load_json(path)
        if not isinstance(data, dict):
            _flag(violations, "attestation_receipt_invalid", reason="schema", path=ref)
            continue
        if not _validate_dispatch_receipt_integrity_impl(
                data, request_dir, repo_root, violations, "attestation_receipt", hooks=hooks):
            continue
        wp_id = entry.get("work_package")
        if not (isinstance(wp_id, str) and wp_id in wp_map):
            _flag(violations, "attestation_receipt_orphan", commit=entry.get("commit"), wp_id=wp_id)
            continue
        keys.add(key)
        receipts.append(data)
        taint = {f.strip() for f in _receipt_tainted(data, violations)
                 if isinstance(f, str) and f.strip()}
        by_wp.setdefault(wp_id, set()).update(taint)
    return by_wp, keys, receipts

def _reject_audit_commit_receipts(entries, commit_map, violations):
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        commit = entry.get("commit")
        receipt, auths = commit_map.get(commit, (None, []))
        candidates = [("receipt_path", receipt)] + [("authoring_receipt_path", a) for a in auths]
        for field, data in candidates:
            if isinstance(data, dict) and data.get("dispatch_kind") == "audit":
                _flag(violations, "commit_receipt_audit_forbidden",
                      commit=commit, field=field)

def _collect_wp_taints(entries, wp_map, commit_map, extra_by_wp, manifest, violations, att_by_wp=None):
    att_by_wp = att_by_wp if isinstance(att_by_wp, dict) else {}
    wp_taints = {wp_id: set(extra_by_wp.get(wp_id, set())) | set(att_by_wp.get(wp_id, set()))
                 for wp_id in wp_map}
    wp_commits = {wp_id: set() for wp_id in wp_map}
    for wp_id, cfg in wp_map.items():
        if not isinstance(cfg, dict):
            continue
        for key in ("author_families", "author_family"):
            wp_taints[wp_id] |= _taint_family_values(cfg.get(key))
    for entry in entries:
        wp_id = entry.get("work_package")
        if wp_id not in wp_taints:
            continue
        commit = entry.get("commit")
        if isinstance(commit, str) and commit.strip():
            wp_commits[wp_id].add(commit)
        receipt, auths = commit_map.get(commit, (None, []))
        if isinstance(receipt, dict):
            wp_taints[wp_id] |= _receipt_tainted(receipt, violations)
        for auth in auths:
            if isinstance(auth, dict):
                wp_taints[wp_id] |= _receipt_tainted(auth, violations)
        for key in ("author_families", "author_family"):
            wp_taints[wp_id] |= _taint_family_values(entry.get(key))
    slice_taint = set().union(*wp_taints.values()) if wp_taints else set()
    slice_taint |= _taint_family_values(manifest.get("author_families"))
    if "cumulative_tainted_families" in manifest:
        ctf = manifest.get("cumulative_tainted_families")
        valid = (
            isinstance(ctf, list)
            and all(isinstance(x, str) and x.strip() and x == x.strip() for x in ctf)
            and len(set(ctf)) == len(ctf)
            and set(ctf) == slice_taint
        )
        if not valid:
            _flag(violations, "tainted_families_mismatch")
    return wp_taints, wp_commits, slice_taint
