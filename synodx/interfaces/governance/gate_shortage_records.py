"""L6 quorum shortage attestation record verification helpers."""

from collections.abc import Mapping



from synodx.policy.allocator.capability_discovery_allocator import _decision_id as _allocator_decision_id, is_audit_candidate_eligible

from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS

from synodx.interfaces.governance.gate_shortage_snapshot import _fail_shortage, _flag, _norm_gate_tier, _normalize_snapshot_candidate, _snapshot_row_qualified, _verify_shortage_attestation_scope



def _shortage_floor_consistent(floor, policy, eff_r, eff_s, conf_r, conf_s):
    if floor is None:
        return True
    if not (isinstance(floor, list) and len(floor) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in floor)):
        return False
    floor_r, floor_s = floor
    return (policy["min_r"] <= floor_r <= conf_r
            and policy["min_s"] <= floor_s <= conf_s
            and eff_r >= floor_r and eff_s >= floor_s)


def _shortage_declared_tiers_ok(declared, allowed, container_version=None):
    if not isinstance(declared, (list, tuple)) or not declared:
        return False
    for item in declared:
        tier = (_norm_gate_tier(item, container_version=container_version)
                if isinstance(item, str) else None)
        if tier is None or tier not in allowed:
            return False
    return True


def _shortage_degraded_seat_pairs(declared, allowed, container_version=None):
    if not isinstance(declared, list):
        return None
    pairs = set()
    for item in declared:
        if not isinstance(item, dict):
            return None
        role = item.get("role")
        tier = _norm_gate_tier(item.get("tier"), item, container_version=container_version)
        if not (isinstance(role, str) and role.startswith("REVIEW")
                and tier is not None and tier in allowed):
            return None
        pairs.add((role, tier))
    return pairs


def _shortage_actual_degraded_reviews(audit_records, container_version=None):
    pairs = set()
    for record in audit_records:
        seat = record.get("seat") if isinstance(record, dict) else None
        if not isinstance(seat, dict):
            continue
        role = record.get("role") or seat.get("role") or ""
        tier = _shortage_record_tier(record, container_version=container_version)
        if isinstance(role, str) and role.startswith("REVIEW") and tier != "tier_s1":
            pairs.add((role, tier))
    return pairs


def _shortage_audit_records_ok(audit_records, allowed, container_version=None):
    rev_s1 = 0
    for record in audit_records:
        seat = record.get("seat") if isinstance(record, dict) else None
        if not isinstance(seat, dict):
            continue
        role = record.get("role") or seat.get("role") or ""
        tier = _shortage_record_tier(record, container_version=container_version)
        if isinstance(role, str) and role.startswith("SUP"):
            if tier != "tier_s1":
                return False
        elif isinstance(role, str) and role.startswith("REVIEW"):
            if tier == "tier_s1":
                rev_s1 += 1
            elif tier not in allowed:
                return False
    return rev_s1 >= 1


def _shortage_eligible_advisory_records(advisory_records) -> list[dict]:
    return [
        r for r in (advisory_records or ())
        if isinstance(r, dict)
        and r.get("valid") is True
        and type(r.get("voting_weight")) is int
        and r.get("voting_weight") == 0
        and r.get("execution_channel") != "host_native_subagent"
        and r.get("shortage_eligible", True) is True
    ]


def _shortage_record_profile(record):
    """Resolve a normalized profile_id from a formal or advisory gate record."""
    if not isinstance(record, dict):
        return None
    seat = record.get("seat")
    prof = record.get("profile_id")
    if isinstance(seat, dict):
        prof = prof or seat.get("profile_id")
    if isinstance(prof, str) and prof.strip():
        return prof.strip()
    if isinstance(seat, dict):
        pool = seat.get("pool") or seat.get("backend_pool_id")
        model = seat.get("model_id") or seat.get("exact_model_id")
        if (isinstance(pool, str) and pool.strip()
                and isinstance(model, str) and model.strip()):
            return encode_model_key(pool.strip(), model.strip())
    return None


def _shortage_record_role(record):
    if not isinstance(record, dict):
        return ""
    seat = record.get("seat")
    role = record.get("role") or (seat if isinstance(seat, str)
                                 else (seat.get("role") if isinstance(seat, dict) else None))
    return role.strip() if isinstance(role, str) else ""


def _shortage_record_tier(record, container_version=None):
    if not isinstance(record, dict):
        return "tier_s1"
    seat = record.get("seat")
    tier = (seat.get("tier") if isinstance(seat, dict) else None) or record.get("tier")
    if not isinstance(tier, str) or not tier.strip():
        return "tier_s1"
    item = seat if isinstance(seat, dict) else record
    rec_ver = record.get("tier_taxonomy_version")
    if rec_ver is None:
        rec_ver = container_version
    return _norm_gate_tier(tier, item, container_version=rec_ver)


def _shortage_formal_profiles(audit_records, advisory_records):
    """Collect the selected tier_s1 profile_ids from formal audit receipts."""
    return sorted({
        prof for record in list(audit_records or ())
        + _shortage_eligible_advisory_records(advisory_records)
        if (prof := _shortage_record_profile(record)) is not None
    })


def _shortage_v2_candidate_rows(snapshot):
    """Index v2 snapshot candidate rows by unique profile_id."""
    rows = snapshot.get("candidates")
    if rows is None:
        rows = snapshot.get("entries")
    if not isinstance(rows, list):
        return None
    container_version = snapshot.get("tier_taxonomy_version")
    indexed = {}
    for row in rows:
        norm = _normalize_snapshot_candidate(row, container_version=container_version)
        if norm is None or norm["profile_id"] in indexed:
            return None
        indexed[norm["profile_id"]] = norm
    return indexed


def _shortage_v2_row_ok(row, role, tier, allowed_tiers, *, is_advisory, reqs,
                        tainted, formal_families, seat_family, ref_ts,
                        disabled_pools, tainted_rows_exist, container_version=None):
    """Verify one selected seat's candidate row against capability requirements."""
    if (row.get("available") is not True or row.get("quota_exhausted") is not False
            or row.get("handshake_passed") is not True):
        return False
    if (row.get("permission_set_id") != "readonly_zero_shell_zero_write"
            or row.get("evidence_tier") != "verified_readonly_invocation"):
        return False
    exp = row.get("expires_at")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp <= ref_ts:
        return False
    pool, family = row.get("backend_pool_id"), row.get("origin_family")
    if not (isinstance(pool, str) and pool.strip()
            and isinstance(family, str) and family.strip()):
        return False
    family = family.strip()
    if pool.strip() in disabled_pools or family.lower() in UNKNOWN_FAMILY_SENTINELS:
        return False
    row_tier = _norm_gate_tier(
        row.get("tier") or row.get("capability_tier"), row,
        container_version=container_version)
    if row_tier not in allowed_tiers or tier != row_tier:
        return False
    if seat_family is not None and seat_family != family:
        return False
    if is_advisory:
        if row_tier != "tier_s1":
            return False
        origin_ok = (family in tainted if tainted_rows_exist
                     else family in formal_families)
    else:
        origin_ok = family not in tainted
    if not origin_ok:
        return False
    req = reqs.get(role) if isinstance(reqs, Mapping) else None
    if not isinstance(req, Mapping):
        req = {"required_tool_access": "readonly_repo"}
    eligible, _ = is_audit_candidate_eligible(
        row,
        required_tool_access=req.get("required_tool_access", "readonly_repo"),
        require_sensitive_read_isolation=(
            req.get("require_sensitive_read_isolation", False) is True),
        require_readonly_fs_exclusive=(
            req.get("require_readonly_fs_exclusive", False) is True),
        audit_purpose=req.get("audit_purpose"),
    )
    return eligible


def _shortage_v2_selected_seats_ok(scope_info, audit_records, advisory_records,
                                   formal_allowed, *, container_version=None):
    """Recompute capability eligibility of every selected v2 audit/advisory seat."""
    snapshot = scope_info["snapshot"]
    if snapshot.get("schema_version") != 2:
        return True
    rows = _shortage_v2_candidate_rows(snapshot)
    if rows is None:
        return False
    snapshot_version = snapshot.get("tier_taxonomy_version")
    record_version = (container_version if container_version is not None
                      else snapshot_version)
    ref_ts = scope_info.get("ref_ts", 0)
    disabled = scope_info.get("disabled_pools") or frozenset()
    tainted = {f.strip() for f in (scope_info.get("tainted") or ())
               if isinstance(f, str) and f.strip()}
    reqs = snapshot.get("audit_role_requirements")
    formal_families = set()
    for rec in audit_records or ():
        prof = _shortage_record_profile(rec)
        if prof is None or prof not in rows:
            return False
        seat = rec.get("seat") if isinstance(rec, dict) and isinstance(rec.get("seat"), dict) else {}
        seat_family = seat.get("family") or seat.get("origin_family")
        seat_family = seat_family.strip() if isinstance(seat_family, str) and seat_family.strip() else None
        if not _shortage_v2_row_ok(
                rows[prof], _shortage_record_role(rec),
                _shortage_record_tier(rec, container_version=record_version),
                formal_allowed, is_advisory=False, reqs=reqs, tainted=tainted,
                formal_families=frozenset(), seat_family=seat_family,
                ref_ts=ref_ts, disabled_pools=disabled,
                tainted_rows_exist=False, container_version=snapshot_version):
            return False
        if seat_family is not None:
            formal_families.add(seat_family)
    for rec in _shortage_eligible_advisory_records(advisory_records):
        prof = _shortage_record_profile(rec)
        if prof is None or prof not in rows:
            return False
        role = _shortage_record_role(rec)
        adv_req = reqs.get(role) if isinstance(reqs, Mapping) else None
        adv_tainted_rows_exist = any(
            row["origin_family"] in tainted
            and _snapshot_row_qualified(row, ref_ts, set(), disabled, role_req=adv_req)
            for row in rows.values())
        if not _shortage_v2_row_ok(
                rows[prof], role,
                _shortage_record_tier(rec, container_version=record_version),
                {"tier_s1"}, is_advisory=True, reqs=reqs, tainted=tainted,
                formal_families=formal_families, seat_family=None,
                ref_ts=ref_ts, disabled_pools=disabled,
                tainted_rows_exist=adv_tainted_rows_exist,
                container_version=snapshot_version):
            return False
    return True


def _verify_shortage_attestation_records(att, scope_id, configured_quorum,
                                         audit_records, advisory_records,
                                         scope_info, violations):
    policy, strategy = scope_info["policy"], scope_info["policy"]["strategy"]
    avail = scope_info["avail_fams"]
    conf_r, conf_s = configured_quorum
    if not _shortage_eligible_advisory_records(advisory_records):
        _flag(violations, "quorum_shortage_advisory_missing", wp_id=scope_id)
        return None
    eff_q = att.get("effective_quorum")
    if not (isinstance(eff_q, list) and len(eff_q) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in eff_q)):
        return _fail_shortage(violations, scope_id)
    # P3-R1-004: independently recompute the deterministic decision id from the
    # authoritative snapshot digest, policy strategy, effective quorum and the
    # profile_ids of the actually validated formal audit/advisory receipts. Any
    # fabricated allocation_decision_id is rejected here.
    formal_profiles = _shortage_formal_profiles(audit_records, advisory_records)
    if not formal_profiles:
        return _fail_shortage(violations, scope_id)
    expected_id = _allocator_decision_id(
        scope_info["snapshot_digest"], strategy, eff_q, formal_profiles)
    if (att.get("allocation_decision_id") != expected_id
            or scope_info["snapshot"].get("allocation_decision_id") != expected_id):
        return _fail_shortage(violations, scope_id)
    formal_allowed = ({"tier_s1"} | set(policy["allowed_tiers"])
                      if strategy == "advisory_plus_2r1s_degraded" else {"tier_s1"})
    att_version = att.get("tier_taxonomy_version")
    if att_version is None:
        att_version = policy.get("container_version")
    if not _shortage_v2_selected_seats_ok(
            scope_info, audit_records, advisory_records, formal_allowed,
            container_version=att_version):
        return _fail_shortage(violations, scope_id)
    eff_r, eff_s = eff_q
    if (not (policy["min_r"] <= eff_r <= conf_r)
            or not (policy["min_s"] <= eff_s <= conf_s)
            or eff_r < 1 or eff_s < 1):
        return _fail_shortage(violations, scope_id)
    if not _shortage_floor_consistent(
            att.get("shortage_floor_quorum"), policy, eff_r, eff_s,
            conf_r, conf_s):
        return _fail_shortage(violations, scope_id)
    if strategy == "advisory_plus_1r1s":
        if eff_r + eff_s != len(avail):
            return _fail_shortage(violations, scope_id)
        return (eff_r, eff_s)
    if eff_q != [conf_r, conf_s] or len(avail) < conf_s + 1:
        return _fail_shortage(violations, scope_id)
    allowed = set(policy["allowed_tiers"])
    declared = att.get("degraded_fallback_tiers")
    if declared is not None and not _shortage_declared_tiers_ok(
            declared, allowed, container_version=att_version):
        return _fail_shortage(violations, scope_id)
    if not _shortage_audit_records_ok(
            audit_records, allowed, container_version=att_version):
        return _fail_shortage(violations, scope_id)
    declared_seats = att.get("degraded_seats")
    if declared_seats is not None:
        pairs = _shortage_degraded_seat_pairs(
            declared_seats, allowed, container_version=att_version)
        if pairs is None or not _shortage_actual_degraded_reviews(
                audit_records, container_version=att_version).issubset(pairs):
            return _fail_shortage(violations, scope_id)
    return (conf_r, conf_s)

def _verify_quorum_shortage_attestation(
        att, scope_id, configured_quorum, audit_records, advisory_records,
        policy_ctx, tainted, ctx, violations, *, load_json_fn=None,
        resolve_confined_ref_fn=None):
    if load_json_fn is None or resolve_confined_ref_fn is None:
        raise ValueError("load_json_fn and resolve_confined_ref_fn are required")
    if att is None:
        return None
    scope_info = _verify_shortage_attestation_scope(
        att, scope_id, configured_quorum, policy_ctx, tainted, ctx, violations,
        load_json_fn=load_json_fn,
        resolve_confined_ref_fn=resolve_confined_ref_fn)
    if scope_info is None:
        return None
    return _verify_shortage_attestation_records(
        att, scope_id, configured_quorum, audit_records, advisory_records,
        scope_info, violations)
