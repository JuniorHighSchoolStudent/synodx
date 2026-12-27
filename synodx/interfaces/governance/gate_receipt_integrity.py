"""Dispatch receipt integrity helpers for dispatch governance gate."""

import json

import os

import re


from synodx.policy.routing.selection_policy_primitives import ADVISORY_ROLE_RE

from synodx.interfaces.governance.gate_material_digest import _GateHooks

from synodx.interfaces.governance.gate_plan_and_policy import _path_key, _rel_evidence_path

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref, _sha256

from synodx.interfaces.governance.gate_taint_and_bridge import _exec_consistent, _exec_seat_ok, _execution_first


_RESERVED_WP_IDS = frozenset({"__integration__", "integration"})

def _validate_wp_mapping(manifest, py_commits, violations):
    wp_map = manifest.get("work_packages")
    if not isinstance(wp_map, dict):
        _flag(violations, "work_packages_missing_or_invalid")
        wp_map = {}
    else:
        for wp_id, cfg in wp_map.items():
            valid_id = isinstance(wp_id, str) and bool(wp_id.strip())
            if not valid_id or not isinstance(cfg, dict):
                _flag(violations, "work_package_invalid", wp_id=wp_id if isinstance(wp_id, str) else None)
            if valid_id and wp_id.strip().lower() in _RESERVED_WP_IDS:
                _flag(violations, "reserved_work_package_id", wp_id=wp_id)
    entries = [entry for entry in manifest.get("commits") or [] if isinstance(entry, dict)]
    seen_commits, referenced = {}, set()
    for entry in entries:
        commit = entry.get("commit")
        if not (isinstance(commit, str) and commit.strip()):
            _flag(violations, "invalid_commit_entry")
        elif commit in seen_commits:
            _flag(violations, "duplicate_manifest_commit", commit=commit)
        else:
            seen_commits[commit] = entry
        wp = entry.get("work_package")
        if not (isinstance(wp, str) and wp.strip()):
            _flag(violations, "missing_work_package", commit=commit)
        else:
            if wp.strip().lower() in _RESERVED_WP_IDS:
                _flag(violations, "reserved_work_package_id", commit=commit, wp_id=wp)
            referenced.add(wp)
            if wp not in wp_map:
                _flag(violations, "unknown_work_package", commit=commit, wp_id=wp)
    for wp_id in sorted(set(wp_map) - referenced):
        _flag(violations, "orphan_work_package", wp_id=wp_id)
    return wp_map, entries

def _scan_evidence_receipts(request_dir, violations):
    root = request_dir / "evidence"
    found = {}
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() != ".json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            _flag(violations, "evidence_json_invalid",
                  path=_rel_evidence_path(path, request_dir))
            continue
        if isinstance(data, dict) and data.get("schema") == "dispatch-receipt/1":
            found[_path_key(path)] = (path, data)
    return found

def _simple_prompt_digest_ok(task_path, prompt):
    if task_path is None or not task_path.is_file() or not isinstance(prompt, dict):
        return False
    sha = prompt.get("sha256")
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
        return False
    try:
        raw = task_path.read_bytes()
    except OSError:
        return False
    variants = (raw, raw.replace(b"\r\n", b"\n"),
                raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    for item in variants:
        if _sha256(item) != sha:
            continue
        if "bytes" in prompt:
            if type(prompt.get("bytes")) is int and len(item) == prompt["bytes"]:
                return True
        else:
            return True
    return False

def _validate_dispatch_receipt_integrity_impl(receipt, request_dir, repo_root,
                                              violations, code_prefix, *, hooks: _GateHooks):
    before = len(violations)
    if not isinstance(receipt, dict) or receipt.get("schema") != "dispatch-receipt/1":
        _flag(violations, code_prefix + "_invalid", reason="schema")
        return False
    if receipt.get("dispatch_kind") == "audit":
        _flag(violations, code_prefix + "_audit_forbidden")
        return False
    if receipt.get("status") != "dispatched":
        _flag(violations, code_prefix + "_invalid", reason="status")
    execution = receipt.get("execution") if isinstance(receipt.get("execution"), dict) else {}
    output = receipt.get("output") if isinstance(receipt.get("output"), dict) else {}
    if execution.get("exit_code") != 0 or execution.get("semantic_state") != "ok":
        _flag(violations, code_prefix + "_invalid", reason="execution")
    out_bytes, out_sha = output.get("bytes"), output.get("sha256")
    if type(out_bytes) is not int or out_bytes <= 0:
        _flag(violations, code_prefix + "_invalid", reason="output_bytes")
    if not (isinstance(out_sha, str) and re.fullmatch(r"[0-9a-f]{64}", out_sha)):
        _flag(violations, code_prefix + "_invalid", reason="output_sha256")
    out_path = _resolve_ref(request_dir, repo_root, output.get("file"))
    if out_path is None or not out_path.is_file():
        _flag(violations, code_prefix + "_invalid", reason="output_missing")
    else:
        try:
            raw = out_path.read_bytes()
        except OSError:
            raw = None
        if raw is None or len(raw) != out_bytes or _sha256(raw) != out_sha:
            _flag(violations, code_prefix + "_invalid", reason="output_digest")
    prompt = receipt.get("prompt") if isinstance(receipt.get("prompt"), dict) else {}
    task_path = _resolve_ref(request_dir, repo_root, prompt.get("task_file"))
    if task_path is None or not task_path.is_file():
        _flag(violations, code_prefix + "_invalid", reason="task_missing")
    elif isinstance(receipt.get("materials"), list) and receipt.get("materials"):
        if not hooks.prompt_digest_ok(task_path, receipt, repo_root, None, normalize=True):
            _flag(violations, code_prefix + "_invalid", reason="prompt_digest")
    elif not _simple_prompt_digest_ok(task_path, prompt):
        _flag(violations, code_prefix + "_invalid", reason="prompt_digest")
    first = _execution_first(receipt)
    if not first and isinstance(execution.get("executed_seat"), dict):
        first = execution["executed_seat"]
    if not _exec_seat_ok(first):
        _flag(violations, code_prefix + "_invalid", reason="execution_seat")
    if not _exec_consistent(receipt):
        _flag(violations, code_prefix + "_invalid", reason="execution_inconsistent")
    return len(violations) == before

def _audit_seat_identity_ok(seat):
    if not isinstance(seat, dict):
        return False
    role = seat.get("role")
    role_ok = isinstance(role, str) and (
        role == "REVIEW" or role.startswith("REVIEW-")
        or role == "SUP" or role.startswith("SUP-")
        or bool(ADVISORY_ROLE_RE.match(role)))
    return role_ok and all(
        isinstance(seat.get(k), str) and bool(seat.get(k).strip())
        for k in ("pool", "model_id", "family", "tier"))

def _validate_receipt_prompt_and_output_impl(data, request_dir, repo_root, violations, *,
                                             invalid_code, require_prompt, require_output,
                                             allow_empty_output, context=None, hooks: _GateHooks):
    extra = context or {}

    def _fail(reason):
        _flag(violations, invalid_code, reason=reason, **extra)
        return False, None

    prompt = data.get("prompt")
    output = data.get("output")
    if not isinstance(prompt, dict):
        if require_prompt or "prompt" in data:
            return _fail("prompt_missing")
        prompt = None
    if not isinstance(output, dict):
        if require_output or "output" in data:
            return _fail("output_missing")
        output = None
    if prompt is not None:
        task_path = hooks.resolve_confined_ref(request_dir, repo_root, prompt.get("task_file"))
        if task_path is None or not task_path.is_file():
            return _fail("prompt_missing")
        if isinstance(data.get("materials"), list) and data.get("materials"):
            digest_ok = hooks.prompt_digest_ok(task_path, data, repo_root, None, normalize=True)
        else:
            digest_ok = _simple_prompt_digest_ok(task_path, prompt)
        if not digest_ok:
            return _fail("prompt_digest")
    out_sha = None
    if output is not None and not output:
        if not allow_empty_output:
            return _fail("output_missing")
    elif output is not None:
        out_bytes, out_sha = output.get("bytes"), output.get("sha256")
        if type(out_bytes) is not int or out_bytes < 0:
            return _fail("output_bytes")
        if not (isinstance(out_sha, str) and re.fullmatch(r"[0-9a-f]{64}", out_sha)):
            return _fail("output_sha256")
        out_path = hooks.resolve_confined_ref(request_dir, repo_root, output.get("file"))
        if out_path is None or not out_path.is_file():
            return _fail("output_missing")
        try:
            raw = out_path.read_bytes()
        except OSError:
            return _fail("output_missing")
        if len(raw) != out_bytes or _sha256(raw) != out_sha:
            return _fail("output_digest")
    return True, out_sha

def _audit_reject_common_ok(data):
    if data.get("status") != "invalid_dispatch_request":
        return False
    if data.get("dispatch_kind") not in (None, "audit"):
        return False
    if data.get("mode") not in (None, "ask"):
        return False
    if "execution" in data or "output" in data:
        return False
    if "scheduling_decision" in data:
        sd = data.get("scheduling_decision")
        if not (isinstance(sd, dict) and sd.get("why") == "invalid_dispatch_request"):
            return False
    return True
