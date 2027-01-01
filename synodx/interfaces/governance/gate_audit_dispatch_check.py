"""Audit dispatch receipt and seat helpers for dispatch governance gate."""

import os
import re

from synodx.interfaces.governance.gate_material_digest import _GateHooks

from synodx.interfaces.governance.gate_plan_and_policy import _path_key

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _norm_gate_tier, _resolve_ref, _sha256

from synodx.interfaces.governance.gate_taint_and_bridge import _aliases, _is_attested_entry, _known_family, _norm_seat_id, _seat_entries, _seat_pairs

from synodx.policy.quorum.audit_verdict import VERDICT_PREFIX, match_verdict_line


def _parse_audit_seat(seat, scope_label, violations, degraded_tiers=frozenset(),
                      container_version=None):
    if not isinstance(seat, dict):
        _flag(violations, "audit_seat_entry_invalid", wp_id=scope_label, reason="seat_not_object")
        return None
    values = {}
    for key in ("role", "pool", "model_id", "family", "tier"):
        value = seat.get(key)
        if not (isinstance(value, str) and value.strip() and value == value.strip()):
            _flag(violations, "audit_seat_identity_incomplete", wp_id=scope_label, field=key)
            return None
        values[key] = value
    if "profile_id" in seat:
        profile = seat.get("profile_id")
        if not (isinstance(profile, str) and profile.strip() and profile == profile.strip()):
            _flag(violations, "audit_seat_identity_incomplete", wp_id=scope_label, field="profile_id")
            return None
        values["profile_id"] = profile
    values["tier"] = _norm_gate_tier(
        values["tier"], seat, container_version=container_version)
    if values["tier"] is not None:
        values["tier_taxonomy_version"] = 2
    role = values["role"]
    if not (role == "REVIEW" or role.startswith("REVIEW-")
            or role == "SUP" or role.startswith("SUP-")):
        _flag(violations, "invalid_audit_seat_role", wp_id=scope_label, role=role)
        return None
    degraded_ok = (isinstance(role, str) and role.startswith("REVIEW")
                   and values["tier"] in frozenset(degraded_tiers or ()))
    if values["tier"] != "tier_s1" and not degraded_ok:
        _flag(violations, "audit_tier_invalid", wp_id=scope_label, tier=values["tier"])
    if not _known_family(values["family"]):
        _flag(violations, "audit_family_unknown", wp_id=scope_label, family=values["family"])
    return values

def _check_wp_audit_fields(receipt, expected_ids, manifest, expected_anchor,
                           effective_digest, violations, scope_label, degraded_tiers=frozenset()):
    if not isinstance(receipt, dict):
        return None
    receipt_wp = receipt.get("wp_id")
    if not (isinstance(receipt_wp, str) and receipt_wp.strip() and receipt_wp in expected_ids):
        _flag(violations, "audit_receipt_wp_mismatch", wp_id=scope_label,
              receipt_wp_id=receipt_wp)
    slice_val, expected_slice = receipt.get("slice_id"), manifest.get("slice_id")
    expected_ok = isinstance(expected_slice, str) and bool(expected_slice.strip())
    if not (isinstance(slice_val, str) and slice_val.strip()):
        _flag(violations, "audit_receipt_slice_mismatch", wp_id=scope_label)
    elif not expected_ok or slice_val != expected_slice:
        _flag(violations, "audit_receipt_slice_mismatch", wp_id=scope_label)
    if receipt.get("code_anchor_commit") != expected_anchor:
        _flag(violations, "audit_receipt_anchor_mismatch", wp_id=scope_label)
    if effective_digest is None or receipt.get("effective_policy_digest") != effective_digest:
        _flag(violations, "audit_receipt_policy_digest_mismatch", wp_id=scope_label)
    seat = _parse_audit_seat(receipt.get("seat"), scope_label, violations,
                             degraded_tiers=degraded_tiers,
                             container_version=receipt.get("tier_taxonomy_version"))
    blockers = receipt.get("open_blockers")
    if type(blockers) is not int or blockers != 0:
        _flag(violations, "audit_receipt_open_blockers", wp_id=scope_label)
    raw_sha = receipt.get("raw_receipt_sha256")
    if not (isinstance(raw_sha, str) and re.fullmatch(r"[0-9a-f]{64}", raw_sha)):
        _flag(violations, "audit_receipt_raw_digest_invalid", wp_id=scope_label)
    raw_ref = receipt.get("raw_receipt_path")
    if not (isinstance(raw_ref, str) and raw_ref.strip()):
        _flag(violations, "audit_receipt_raw_missing", wp_id=scope_label)
    if seat is not None:
        expected_verdict = "PASS" if seat["role"].startswith("REVIEW") else "SUPPORT"
        if receipt.get("verdict") != expected_verdict:
            _flag(violations, "audit_receipt_verdict_invalid", wp_id=scope_label,
                  verdict=receipt.get("verdict"))
    return seat

def _check_wp_audit_raw(receipt, seat, request_dir, repo_root, violations, scope_label):
    before = len(violations)
    raw_sha = receipt.get("raw_receipt_sha256")
    raw_ref = receipt.get("raw_receipt_path")
    path = _resolve_ref(request_dir, repo_root, raw_ref) if isinstance(raw_ref, str) else None
    if path is None or not path.is_file():
        _flag(violations, "audit_raw_receipt_missing", wp_id=scope_label)
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        _flag(violations, "audit_raw_receipt_missing", wp_id=scope_label)
        return False
    if not (isinstance(raw_sha, str) and re.fullmatch(r"[0-9a-f]{64}", raw_sha)) or _sha256(raw) != raw_sha:
        _flag(violations, "audit_raw_receipt_digest_mismatch", wp_id=scope_label)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _flag(violations, "audit_verdict_invalid", wp_id=scope_label)
        return len(violations) == before
    expected = "PASS" if seat["role"].startswith("REVIEW") else "SUPPORT"
    if match_verdict_line(text, VERDICT_PREFIX, (expected,)) is None:
        _flag(violations, "audit_verdict_invalid", wp_id=scope_label)
    return len(violations) == before

def _audit_seat_matches_seat(executed, seat, *, container_version=None):
    if not isinstance(executed, dict):
        return False
    for key in ("role", "pool", "model_id", "family"):
        if executed.get(key) != seat.get(key):
            return False
    executed_tier = _norm_gate_tier(
        executed.get("tier"), executed, container_version=container_version)
    seat_tier = _norm_gate_tier(seat.get("tier"), seat)
    if executed_tier is None or seat_tier is None or executed_tier != seat_tier:
        return False
    profile = executed.get("profile_id")
    if not (isinstance(profile, str) and profile.strip() and profile == profile.strip()):
        return False
    if "profile_id" in seat and seat.get("profile_id") != profile:
        return False
    ident = _norm_seat_id(executed)
    return bool(ident[3] and ident[4] and _known_family(seat.get("family")))

def _task_prompt_digest_ok(task_path, prompt):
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

def _audit_dispatch_prompt_ok_impl(data, request_dir, repo_root, anchor, *, hooks: _GateHooks) -> bool:
    prompt = data.get("prompt") if isinstance(data.get("prompt"), dict) else {}
    task_path = _resolve_ref(request_dir, repo_root, prompt.get("task_file"))
    if data.get("materials"):
        return hooks.prompt_digest_ok(
            task_path, data, repo_root, anchor, normalize=True)
    return _task_prompt_digest_ok(task_path, prompt)

def _check_audit_dispatch_receipt_impl(receipt, seat, raw_sha, request_dir, repo_root,
                                       allow_manual, violations, scope_label, anchor=None,
                                       *, hooks: _GateHooks = None):
    ref = receipt.get("audit_dispatch_receipt_path")
    if not (isinstance(ref, str) and ref.strip()):
        if allow_manual:
            return True, None, None
        _flag(violations, "audit_dispatch_receipt_missing", wp_id=scope_label)
        return False, None, None
    path = _resolve_ref(request_dir, repo_root, ref)
    key = _path_key(path) if path is not None else os.path.normcase(os.path.normpath(ref))
    if path is None or not path.is_file():
        _flag(violations, "audit_dispatch_receipt_missing", wp_id=scope_label, path=ref)
        return False, key, None
    before = len(violations)
    data = hooks.load_json(path)
    if not isinstance(data, dict) or data.get("schema") != "dispatch-receipt/1":
        _flag(violations, "audit_dispatch_receipt_invalid", wp_id=scope_label, path=ref)
        return False, key, data if isinstance(data, dict) else None
    if data.get("dispatch_kind") != "audit":
        _flag(violations, "audit_dispatch_receipt_invalid", wp_id=scope_label, reason="dispatch_kind")
    if data.get("mode") != "ask":
        _flag(violations, "audit_dispatch_receipt_invalid", wp_id=scope_label, reason="mode")
    if data.get("status") != "dispatched":
        _flag(violations, "audit_dispatch_receipt_invalid", wp_id=scope_label, reason="status")
    execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    if execution.get("exit_code") != 0 or execution.get("semantic_state") != "ok":
        _flag(violations, "audit_dispatch_receipt_invalid", wp_id=scope_label, reason="execution")
    executed = execution.get("executed_seat")
    if not _audit_seat_matches_seat(
            executed, seat, container_version=data.get("tier_taxonomy_version")):
        _flag(violations, "audit_dispatch_seat_mismatch", wp_id=scope_label)
    out_bytes, out_sha = output.get("bytes"), output.get("sha256")
    if type(out_bytes) is not int or out_bytes <= 0:
        _flag(violations, "audit_dispatch_output_mismatch", wp_id=scope_label, reason="bytes")
    if not (isinstance(out_sha, str) and re.fullmatch(r"[0-9a-f]{64}", out_sha)):
        _flag(violations, "audit_dispatch_output_mismatch", wp_id=scope_label, reason="sha256")
    if out_sha != raw_sha:
        _flag(violations, "audit_dispatch_output_mismatch", wp_id=scope_label, reason="raw_sha256")
    out_path = _resolve_ref(request_dir, repo_root, output.get("file"))
    if out_path is None or not out_path.is_file():
        _flag(violations, "audit_dispatch_output_mismatch", wp_id=scope_label, reason="file")
    else:
        try:
            raw = out_path.read_bytes()
        except OSError:
            raw = None
        if raw is None or len(raw) != out_bytes or _sha256(raw) != out_sha:
            _flag(violations, "audit_dispatch_output_mismatch", wp_id=scope_label, reason="digest")
    if not _audit_dispatch_prompt_ok_impl(data, request_dir, repo_root, anchor, hooks=hooks):
        _flag(violations, "audit_dispatch_prompt_mismatch", wp_id=scope_label)
    return len(violations) == before, key, data

def _seat_attested_impl(entry, seat, all_rec, ref_ts, *, allowed_tiers=("tier_s1",),
                        container_version=None, hooks: _GateHooks = None):
    merged = dict(seat)
    if isinstance(entry, dict):
        for key in ("pool", "backend_pool_id", "runtime_id", "model", "model_id",
                    "exact_model_id", "profile_id", "family", "origin_family",
                    "declared_family", "tier", "capability_tier", "evidence_tier",
                    "evidence", "expires_at", "available", "quota_exhausted",
                    "handshake_passed", "tier_taxonomy_version"):
            if key in entry:
                merged[key] = entry[key]
    ident = _norm_seat_id(merged)
    if not (ident[3] and ident[4]):
        return False
    if (ident[0], ident[1]) != (seat["pool"], seat["model_id"]):
        return False
    if _is_attested_entry(merged, ref_ts, allowed_tiers=allowed_tiers,
                          container_version=container_version):
        return True
    target = (seat["pool"], seat["model_id"])
    for item in _seat_entries(all_rec):
        if (_is_attested_entry(item, ref_ts, allowed_tiers=allowed_tiers,
                               container_version=container_version)
                and target in _seat_pairs(item)):
            return True
    return False

def _track_audit_reuse(scope_id, role, receipt_path_key, dispatch_key, raw_sha, ctx):
    seen, violations = ctx["seen_audit_receipts"], ctx["violations"]
    current = (scope_id, role)
    candidates = (
        ("raw_receipt_sha256", raw_sha if isinstance(raw_sha, str) and raw_sha.strip() else None),
        ("audit_receipt_path", receipt_path_key),
        ("audit_dispatch_receipt_path", dispatch_key),
    )
    for kind, value in candidates:
        if not value:
            continue
        key = (kind, value)
        previous = seen.get(key)
        if previous is not None and previous != current:
            _flag(violations, "duplicate_audit_receipt_reused", wp_id=scope_id,
                  role=role, field=kind, previous_wp_id=previous[0],
                  previous_role=previous[1])
        else:
            seen[key] = current

def _check_process_entry_metadata(entry, wp_id, wp_commits, violations):
    before = len(violations)
    stage = entry.get("stage")
    if not (isinstance(stage, str) and stage.strip()):
        _flag(violations, "process_supervision_stage_missing", wp_id=wp_id)
    covered = entry.get("covered_commits")
    if not isinstance(covered, list) or not covered or any(
            not isinstance(c, str) or not c.strip() for c in covered):
        _flag(violations, "process_supervision_coverage_missing", wp_id=wp_id)
    else:
        missing = sorted(set(wp_commits) - set(covered))
        if missing:
            _flag(violations, "process_supervision_coverage_missing", wp_id=wp_id, missing=missing)
    return len(violations) == before

def _receipt_seat_entries(receipt):
    if not isinstance(receipt, dict):
        return
    yield from _seat_entries([receipt])
    execution = receipt.get("execution")
    if isinstance(execution, dict) and isinstance(execution.get("executed_seat"), dict):
        yield execution["executed_seat"]

def _known_family_map(receipts):
    known = {}
    for receipt in receipts:
        for entry in _receipt_seat_entries(receipt):
            families = {f for f in _aliases(entry, "family", "origin_family")[1]
                        if _known_family(f)} | (
                {declared.strip()} if _known_family(declared := entry.get("declared_family")) else set())
            for pair in (_seat_pairs(entry) if families else ()):
                known.setdefault(pair, set()).update(families)
    return known
