"""L6 advisory seat verifier."""

import re



from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE

from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

from synodx.interfaces.governance.gate_host_bridge_verifier import _advisory_dispatch_contract_ok, _advisory_weight_ok

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref, _sha256

from synodx.policy.quorum.audit_verdict import ADVISORY_VERDICT_PREFIX, match_verdict_line



_ADVISORY_VERDICTS = frozenset({"PASS", "CLEAR", "CONCERNS"})

def _advisory_contract_ok(receipt, seat_obj, item, tier, weight, adv_only) -> bool:
    if tier != "tier_s1" or not _advisory_weight_ok(weight) or adv_only is not True:
        return False
    sources = [seat_obj]
    if isinstance(item, dict):
        sources.append(item)
    for source in sources:
        if not isinstance(source, dict):
            continue
        if "voting_weight" in source and not _advisory_weight_ok(source.get("voting_weight")):
            return False
        if "advisory_only" in source and source.get("advisory_only") is not True:
            return False
    return True


def _advisory_anchor_ok(receipt, expected_ids, ctx) -> bool:
    return (
        receipt.get("wp_id") in expected_ids
        and receipt.get("slice_id") == ctx["manifest"].get("slice_id")
        and receipt.get("code_anchor_commit") == ctx["expected_anchor"]
        and receipt.get("effective_policy_digest") == ctx["effective_digest"])


def _advisory_raw_matches(receipt, verdict, ctx, violations, scope_label) -> bool:
    before = len(violations)
    raw_sha = receipt.get("raw_receipt_sha256")
    raw_ref = receipt.get("raw_receipt_path")
    path = (_resolve_ref(ctx["request_dir"], ctx["repo_root"], raw_ref)
            if isinstance(raw_ref, str) and raw_ref.strip() else None)
    if path is None or not path.is_file():
        _flag(violations, "audit_raw_receipt_missing", wp_id=scope_label)
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        _flag(violations, "audit_raw_receipt_missing", wp_id=scope_label)
        return False
    if (not (isinstance(raw_sha, str) and re.fullmatch(r"[0-9a-f]{64}", raw_sha))
            or _sha256(raw) != raw_sha):
        _flag(violations, "audit_raw_receipt_digest_mismatch", wp_id=scope_label)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _flag(violations, "audit_verdict_invalid", wp_id=scope_label)
        return False
    if match_verdict_line(text, ADVISORY_VERDICT_PREFIX, (verdict,)) is None:
        _flag(violations, "audit_verdict_invalid", wp_id=scope_label)
    return len(violations) == before


def _advisory_profile_id(receipt, seat_obj):
    profile_id = receipt.get("profile_id") or seat_obj.get("profile_id")
    if isinstance(profile_id, str) and profile_id.strip():
        return profile_id.strip()
    pool = seat_obj.get("pool") or seat_obj.get("backend_pool_id")
    model = seat_obj.get("model_id") or seat_obj.get("exact_model_id")
    if (isinstance(pool, str) and pool.strip()
            and isinstance(model, str) and model.strip()):
        return encode_model_key(pool.strip(), model.strip())
    return None


def _advisory_tainted_families(ctx, tainted_families):
    families = set()
    for source in (tainted_families, ctx.get("tainted_families"),
                   ctx.get("author_families")):
        if isinstance(source, str):
            source = [source]
        if isinstance(source, (list, tuple, set, frozenset)):
            families.update(
                item.strip() for item in source
                if isinstance(item, str) and item.strip())
    return families


def _advisory_eligibility(channel, ctx, tainted_hit):
    if channel == "host_native_subagent":
        eligible = bool(ctx.get("allow_manual") is True and not tainted_hit)
        return "host_native_subagent", eligible
    if channel in (None, "subprocess"):
        return "subprocess", True
    return channel, False

def _validate_one_advisory_seat(
        item, expected_ids, scope_label, ctx, formal_receipt_keys, seen_adv, tainted,
        violations, *, verified_formal_audit_families=None, load_wp_audit_receipt_fn=None,
        has_host_bridge_markers_fn=None, check_audit_dispatch_receipt_fn=None,
        seat_attested_fn=None, check_host_bridge_receipt_fn=None):
    if any(fn is None for fn in (load_wp_audit_receipt_fn, has_host_bridge_markers_fn,
                                 check_audit_dispatch_receipt_fn, seat_attested_fn,
                                 check_host_bridge_receipt_fn)):
        raise ValueError("advisory seat callbacks are required")
    _, receipt, rkey = load_wp_audit_receipt_fn(
        item, ctx["request_dir"], ctx["repo_root"], scope_label, violations)
    if receipt is None:
        return None
    seat = item.get("seat") if isinstance(item, dict) else None
    if not isinstance(seat, str) or not ADVISORY_ROLE_RE.fullmatch(seat.strip()):
        _flag(violations, "advisory_seat_role_invalid", wp_id=scope_label, seat=seat)
        return None
    seat_obj = receipt.get("seat") if isinstance(receipt.get("seat"), dict) else {}
    tier = (receipt.get("tier") or seat_obj.get("tier")
            or (item.get("tier") if isinstance(item, dict) else None))
    weight = receipt.get("voting_weight")
    adv_only = receipt.get("advisory_only")
    if not _advisory_contract_ok(receipt, seat_obj, item, tier, weight, adv_only):
        _flag(violations, "advisory_seat_contract_invalid", wp_id=scope_label,
              seat=seat, tier=tier, voting_weight=weight, advisory_only=adv_only)
        return None
    verdict = receipt.get("verdict")
    if verdict not in _ADVISORY_VERDICTS:
        _flag(violations, "advisory_seat_contract_invalid", wp_id=scope_label,
              seat=seat, verdict=verdict)
        return None
    if not _advisory_anchor_ok(receipt, expected_ids, ctx):
        _flag(violations, "advisory_receipt_anchor_mismatch",
              wp_id=scope_label, seat=seat)
        return None
    if seat_obj.get("pool") in (ctx.get("disabled_pools") or set()):
        _flag(violations, "disabled_pool_used", wp_id=scope_label,
              pools=[seat_obj.get("pool")])
        return None
    if not _advisory_raw_matches(receipt, verdict, ctx, violations, scope_label):
        return None
    channel = receipt.get("execution_channel")
    raw_sha = receipt.get("raw_receipt_sha256")
    if channel == "host_native_subagent" or has_host_bridge_markers_fn(receipt):
        dispatch_ok, dkey, dispatch_data = check_host_bridge_receipt_fn(
            receipt, seat_obj, raw_sha, ctx["request_dir"], ctx["repo_root"],
            violations, scope_label, anchor=ctx.get("expected_anchor"))
    else:
        if not seat_attested_fn(
                item if isinstance(item, dict) else {}, seat_obj,
                ctx.get("all_rec") or [], ctx["ref_ts"],
                container_version=receipt.get("tier_taxonomy_version")):
            _flag(violations, "audit_seat_unverified", wp_id=scope_label, seat=seat)
            return None
        dispatch_ok, dkey, dispatch_data = check_audit_dispatch_receipt_fn(
            receipt, seat_obj, raw_sha, ctx["request_dir"], ctx["repo_root"],
            ctx["allow_manual"], violations, scope_label,
            anchor=ctx.get("expected_anchor"))
        if dispatch_ok and has_host_bridge_markers_fn(dispatch_data):
            _flag(violations, "advisory_host_bridge_contract_invalid",
                  wp_id=scope_label, side="dispatch")
            return None
    if not dispatch_ok:
        return None
    if not _advisory_dispatch_contract_ok(dispatch_data):
        _flag(violations, "advisory_seat_contract_invalid", wp_id=scope_label, seat=seat)
        return None
    if (rkey and rkey in formal_receipt_keys) or (dkey and dkey in formal_receipt_keys):
        _flag(violations, "advisory_receipt_reused_as_formal", wp_id=scope_label, seat=seat)
        return None
    if (rkey and rkey in seen_adv) or (dkey and dkey in seen_adv):
        _flag(violations, "duplicate_advisory_seat_receipt", wp_id=scope_label, seat=seat)
        return None
    if rkey:
        seen_adv.add(rkey)
    if dkey:
        seen_adv.add(dkey)
    disp = (item.get("disposition") if isinstance(item, dict) else None) or receipt.get("disposition")
    if verdict == "CONCERNS" and not (isinstance(disp, str) and disp.strip()):
        _flag(violations, "advisory_concerns_missing_disposition",
              wp_id=scope_label, seat=seat)
        return None
    profile_id = _advisory_profile_id(receipt, seat_obj)
    family = seat_obj.get("family") or seat_obj.get("origin_family")
    family = family.strip() if isinstance(family, str) and family.strip() else None
    tainted_hit = bool(family and family in tainted)
    record_channel, eligible = _advisory_eligibility(channel, ctx, tainted_hit)
    if record_channel != "host_native_subagent":
        allowed_same_origin = set(tainted or ()) | set(verified_formal_audit_families or ())
        if not family or family not in allowed_same_origin:
            _flag(violations, "advisory_seat_not_same_origin",
                  wp_id=scope_label, seat=seat, family=family)
            eligible = False
    record = {
        "seat": seat, "tier": tier, "voting_weight": 0, "valid": True,
        "profile_id": profile_id, "family": family,
        "execution_channel": record_channel, "shortage_eligible": eligible,
    }
    return record, dkey

def _validate_advisory_seats(
        entries_value, expected_ids, scope_label, ctx, formal_receipt_keys,
        violations, *, tainted_families=None, verified_formal_audit_families=None,
        load_wp_audit_receipt_fn=None, has_host_bridge_markers_fn=None,
        check_audit_dispatch_receipt_fn=None, seat_attested_fn=None,
        check_host_bridge_receipt_fn=None):
    if any(fn is None for fn in (load_wp_audit_receipt_fn, has_host_bridge_markers_fn,
                                 check_audit_dispatch_receipt_fn, seat_attested_fn,
                                 check_host_bridge_receipt_fn)):
        raise ValueError("advisory seat callbacks are required")
    if entries_value is None:
        return [], set()
    if not isinstance(entries_value, list):
        _flag(violations, "advisory_audit_seats_invalid", wp_id=scope_label)
        return [], set()
    records, dispatch_keys, seen_adv = [], set(), set()
    tainted = _advisory_tainted_families(ctx, tainted_families)
    for item in entries_value:
        outcome = _validate_one_advisory_seat(
            item, expected_ids, scope_label, ctx, formal_receipt_keys,
            seen_adv, tainted, violations,
            verified_formal_audit_families=verified_formal_audit_families,
            load_wp_audit_receipt_fn=load_wp_audit_receipt_fn,
            has_host_bridge_markers_fn=has_host_bridge_markers_fn,
            check_audit_dispatch_receipt_fn=check_audit_dispatch_receipt_fn,
            seat_attested_fn=seat_attested_fn,
            check_host_bridge_receipt_fn=check_host_bridge_receipt_fn)
        if outcome is None:
            continue
        record, dkey = outcome
        records.append(record)
        if dkey:
            dispatch_keys.add(dkey)
    return records, dispatch_keys
