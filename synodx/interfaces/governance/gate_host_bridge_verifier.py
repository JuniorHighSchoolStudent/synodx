"""L6 host-native advisory bridge receipt verifier."""

import os

import re



from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref, _sha256



def _advisory_weight_ok(value) -> bool:
    return type(value) is int and value == 0

def _advisory_dispatch_contract_ok(dispatch_data) -> bool:
    if not isinstance(dispatch_data, dict):
        return True
    seats = []
    execution = dispatch_data.get("execution")
    if isinstance(execution, dict) and isinstance(execution.get("executed_seat"), dict):
        seats.append(execution["executed_seat"])
    grouped = dispatch_data.get("seats")
    if isinstance(grouped, dict) and isinstance(grouped.get("advisory"), list):
        seats.extend(seat for seat in grouped["advisory"] if isinstance(seat, dict))
    for seat in seats:
        if "voting_weight" in seat and not _advisory_weight_ok(seat.get("voting_weight")):
            return False
        if "advisory_only" in seat and seat.get("advisory_only") is not True:
            return False
    return True

def _bridge_proof_ok(obj, request_dir, repo_root, expected_sha) -> bool:
    if not (isinstance(expected_sha, str) and re.fullmatch(r"[0-9a-f]{64}", expected_sha)):
        return False
    ref = obj.get("host_attestation_proof_path")
    if not (isinstance(ref, str) and ref.strip()):
        return False
    path = _resolve_ref(request_dir, repo_root, ref)
    if path is None or not path.is_file():
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    return bool(raw) and _sha256(raw) == expected_sha


def _bridge_dispatch_output_ok(data, raw_sha, request_dir, repo_root) -> bool:
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    out_bytes, out_sha = output.get("bytes"), output.get("sha256")
    if type(out_bytes) is not int or out_bytes <= 0:
        return False
    if not (isinstance(out_sha, str) and re.fullmatch(r"[0-9a-f]{64}", out_sha)):
        return False
    if out_sha != raw_sha:
        return False
    out_path = _resolve_ref(request_dir, repo_root, output.get("file"))
    if out_path is None or not out_path.is_file():
        return False
    try:
        raw = out_path.read_bytes()
    except OSError:
        return False
    return len(raw) == out_bytes and _sha256(raw) == out_sha


def _host_bridge_contract_ok(receipt, data, scope_label, violations) -> bool:
    before = len(violations)
    for side, obj in (("wp", receipt), ("dispatch", data)):
        if not (isinstance(obj, dict)
                and obj.get("execution_channel") == "host_native_subagent"
                and obj.get("status") == "host_attested_advisory"
                and obj.get("declared_readonly") is True):
            _flag(violations, "advisory_host_bridge_contract_invalid",
                  wp_id=scope_label, side=side)
        if not (isinstance(obj, dict)
                and obj.get("attestation_mode") == "host_observational"):
            _flag(violations, "host_advisory_attestation_mode_invalid",
                  wp_id=scope_label, side=side,
                  attestation_mode=(obj.get("attestation_mode")
                                    if isinstance(obj, dict) else None))
    wp_ref = receipt.get("host_attestation_ref")
    disp_ref = data.get("host_attestation_ref")
    if not (isinstance(wp_ref, str) and wp_ref.strip()
            and isinstance(disp_ref, str) and disp_ref.strip()
            and wp_ref.strip() == disp_ref.strip()):
        _flag(violations, "advisory_host_bridge_attestation_mismatch",
              wp_id=scope_label, reason="host_attestation_ref")
    return len(violations) == before


def _bridge_anchor_matches(receipt, data, scope_label, violations) -> bool:
    before = len(violations)
    for key in ("wp_id", "slice_id", "effective_policy_digest"):
        if receipt.get(key) != data.get(key):
            _flag(violations, "advisory_receipt_anchor_mismatch",
                  wp_id=scope_label, field=key)
    return len(violations) == before


def _bridge_proof_pair_ok(receipt, data, request_dir, repo_root,
                          scope_label, violations) -> bool:
    before = len(violations)
    wp_sha = receipt.get("host_attestation_proof_sha256")
    disp_sha = data.get("host_attestation_proof_sha256")
    if wp_sha != disp_sha:
        _flag(violations, "advisory_host_bridge_proof_mismatch",
              wp_id=scope_label, reason="sha256_disagreement")
    if not _bridge_proof_ok(receipt, request_dir, repo_root, wp_sha):
        _flag(violations, "advisory_host_bridge_proof_mismatch",
              wp_id=scope_label, side="wp")
    if not _bridge_proof_ok(data, request_dir, repo_root, disp_sha):
        _flag(violations, "advisory_host_bridge_proof_mismatch",
              wp_id=scope_label, side="dispatch")
    return len(violations) == before


def _bridge_raw_pair_ok(receipt, data, raw_sha, request_dir, repo_root,
                        scope_label, violations) -> bool:
    before = len(violations)
    if not (isinstance(raw_sha, str) and re.fullmatch(r"[0-9a-f]{64}", raw_sha)):
        _flag(violations, "audit_dispatch_output_mismatch",
              wp_id=scope_label, reason="raw_sha256")
        return False
    if not _bridge_dispatch_output_ok(data, raw_sha, request_dir, repo_root):
        _flag(violations, "audit_dispatch_output_mismatch",
              wp_id=scope_label, reason="output")
    return len(violations) == before

def _check_host_advisory_bridge_receipt(
        receipt, seat, raw_sha, request_dir, repo_root, violations,
        scope_label, anchor=None, *, load_json_fn=None, path_key_fn=None,
        audit_dispatch_prompt_ok_fn=None, audit_seat_matches_seat_fn=None):
    if any(fn is None for fn in (load_json_fn, path_key_fn,
                                 audit_dispatch_prompt_ok_fn,
                                 audit_seat_matches_seat_fn)):
        raise ValueError("host advisory bridge callbacks are required")
    ref = receipt.get("audit_dispatch_receipt_path")
    if not (isinstance(ref, str) and ref.strip()):
        _flag(violations, "audit_dispatch_receipt_missing", wp_id=scope_label)
        return False, None, None
    path = _resolve_ref(request_dir, repo_root, ref)
    key = path_key_fn(path) if path is not None else os.path.normcase(os.path.normpath(ref))
    if path is None or not path.is_file():
        _flag(violations, "audit_dispatch_receipt_missing",
              wp_id=scope_label, path=ref)
        return False, key, None
    before = len(violations)
    data = load_json_fn(path)
    if not isinstance(data, dict) or data.get("schema") != "dispatch-receipt/1":
        _flag(violations, "audit_dispatch_receipt_invalid",
              wp_id=scope_label, path=ref)
        return False, key, data if isinstance(data, dict) else None
    if data.get("dispatch_kind") != "audit" or data.get("mode") != "ask":
        _flag(violations, "audit_dispatch_receipt_invalid",
              wp_id=scope_label, reason="dispatch_kind_or_mode")
    if not _host_bridge_contract_ok(receipt, data, scope_label, violations):
        return False, key, data
    if not _bridge_anchor_matches(receipt, data, scope_label, violations):
        return False, key, data
    if not _bridge_proof_pair_ok(
            receipt, data, request_dir, repo_root, scope_label, violations):
        return False, key, data
    if not _bridge_raw_pair_ok(
            receipt, data, raw_sha, request_dir, repo_root, scope_label, violations):
        return False, key, data
    if not audit_dispatch_prompt_ok_fn(data, request_dir, repo_root, anchor):
        _flag(violations, "audit_dispatch_prompt_mismatch", wp_id=scope_label)
    execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}
    if not audit_seat_matches_seat_fn(execution.get("executed_seat"), seat):
        _flag(violations, "audit_dispatch_seat_mismatch", wp_id=scope_label)
    if not _advisory_dispatch_contract_ok(data):
        _flag(violations, "advisory_seat_contract_invalid", wp_id=scope_label)
    return len(violations) == before, key, data
