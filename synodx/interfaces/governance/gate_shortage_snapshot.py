"""L6 shortage attestation snapshot verification helpers."""

import hashlib

from collections.abc import Mapping

from pathlib import Path



from synodx.runtime.evidence.capability_evidence_tiers import ALLOWED_DEGRADED_AUDIT_TIERS, normalize_capability_tier, resolve_item_taxonomy_version

from synodx.policy.config.config_schema_and_merge import shortage_advisory_allowed

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE, _snapshot_digest as _allocator_snapshot_digest, is_audit_candidate_eligible

from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS



_flag = lambda violations, code, **extra: violations.append({"code": code, **extra})

_sha256 = lambda data: hashlib.sha256(data).hexdigest()

_resolve_ref = lambda request_dir, repo_root, value: next((o for o in ([Path(value)] if Path(value).is_absolute() else [request_dir / value, repo_root / value]) if o.exists()), None) if isinstance(value, str) and value else None

_ALLOWED_DEGRADED_TIERS = ALLOWED_DEGRADED_AUDIT_TIERS

_ADVISORY_SHORTAGE_STRATEGIES = frozenset({"advisory_plus_1r1s", "advisory_plus_2r1s_degraded"})

def _norm_gate_tier(raw, item=None, *, container_version=None, default_version=1):
    if not isinstance(raw, str):
        return None
    try:
        ver = resolve_item_taxonomy_version(
            item if isinstance(item, Mapping) else None,
            container_version, default=default_version)
    except ValueError:
        return None
    return normalize_capability_tier(raw.strip(), taxonomy_version=ver)

def _fail_shortage(violations, scope_id):
    _flag(violations, "quorum_shortage_forged_or_unverifiable", wp_id=scope_id)
    return None

def _shortage_policy_from_effective(effective):
    if not isinstance(effective, dict):
        return None
    strategy = effective.get("audit_quorum_shortage_strategy")
    if strategy not in _ADVISORY_SHORTAGE_STRATEGIES:
        return None
    if not shortage_advisory_allowed(effective):
        return None
    count = effective.get("advisory_seat_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return None
    min_r = effective.get("quorum_shortage_min_reviewers", 1)
    min_s = effective.get("quorum_shortage_min_supervisors", 1)
    if (isinstance(min_r, bool) or not isinstance(min_r, int) or min_r < 1
            or isinstance(min_s, bool) or not isinstance(min_s, int) or min_s < 1):
        return None
    raw = effective.get("degraded_audit_fallback_tiers")
    if raw is None:
        raw = ["tier_s2"]
        eff_ver = 2
    else:
        if not isinstance(raw, (list, tuple)) or not raw:
            return None
        try:
            eff_ver = resolve_item_taxonomy_version(effective, default=1)
        except ValueError:
            return None
    allowed = set()
    for tier in raw:
        norm = (normalize_capability_tier(tier, taxonomy_version=eff_ver)
                if isinstance(tier, str) else None)
        if norm is None or norm not in _ALLOWED_DEGRADED_TIERS:
            return None
        allowed.add(norm)
    return {"strategy": strategy, "min_r": min_r, "min_s": min_s,
            "allowed_tiers": allowed, "container_version": eff_ver}

def _snapshot_tainted_families(snapshot):
    raw = snapshot.get("tainted_families")
    if raw is None:
        raw = snapshot.get("tainted")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        return None
    out = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            return None
        out.add(item)
    return sorted(out)

def _normalize_snapshot_candidate(row, *, container_version=None):
    if not isinstance(row, dict):
        return None
    pool = row.get("backend_pool_id") or row.get("account_group_id") or row.get("runtime_id")
    model = row.get("model_id") or row.get("exact_model_id")
    family = row.get("origin_family") or row.get("family")
    raw_tier = row.get("tier") or row.get("capability_tier")
    tier = _norm_gate_tier(raw_tier, row, container_version=container_version)
    if not all(isinstance(v, str) and v.strip() for v in (pool, model, family)) or tier is None:
        return None
    profile = row.get("profile_id")
    if not (isinstance(profile, str) and profile.strip()):
        profile = encode_model_key(pool.strip(), model.strip())
    result = dict(row)
    result.update(profile_id=profile.strip(), backend_pool_id=pool.strip(),
                  model_id=model.strip(), origin_family=family.strip(),
                  tier=tier, capability_tier=tier, tier_taxonomy_version=2)
    return result

def _recompute_snapshot_digest(snapshot, tainted):
    rows_value = snapshot.get("candidates")
    if rows_value is None:
        rows_value = snapshot.get("entries")
    if not isinstance(rows_value, list) or not rows_value:
        return None
    normalized = []
    for row in rows_value:
        item = _normalize_snapshot_candidate(
            row, container_version=snapshot.get("tier_taxonomy_version"))
        if item is None:
            return None
        normalized.append(item)
    kwargs = {}
    if snapshot.get("schema_version") == 2 or "audit_role_requirements" in snapshot:
        reqs = snapshot.get("audit_role_requirements")
        if reqs is not None and not isinstance(reqs, dict):
            return None
        kwargs["audit_role_requirements"] = reqs or {}
    try:
        return _allocator_snapshot_digest(normalized, list(tainted or ()), **kwargs)
    except (KeyError, TypeError, ValueError):
        return None

def _shortage_decision_id_matches(att, snapshot, ctx, scope_id, violations, *,
                                  load_json_fn=None, resolve_confined_ref_fn=None):
    if load_json_fn is None or resolve_confined_ref_fn is None:
        raise ValueError("load_json_fn and resolve_confined_ref_fn are required")
    att_id = att.get("allocation_decision_id")
    if not (isinstance(att_id, str) and att_id.strip()):
        _flag(violations, "quorum_shortage_forged_or_unverifiable", wp_id=scope_id)
        return False
    seen_ids = []
    snap_id = snapshot.get("allocation_decision_id")
    if snap_id is not None:
        if snap_id != att_id:
            _flag(violations, "quorum_shortage_forged_or_unverifiable", wp_id=scope_id)
            return False
        seen_ids.append(snap_id)
    rec_ref = att.get("allocation_receipt_ref")
    if isinstance(rec_ref, str) and rec_ref.strip():
        rec_path = resolve_confined_ref_fn(ctx["request_dir"], ctx["repo_root"], rec_ref)
        receipt = load_json_fn(rec_path) if rec_path is not None else None
        if not isinstance(receipt, dict) or receipt.get("allocation_decision_id") != att_id:
            _flag(violations, "quorum_shortage_forged_or_unverifiable", wp_id=scope_id)
            return False
        seen_ids.append(att_id)
    if not seen_ids:
        _flag(violations, "quorum_shortage_forged_or_unverifiable", wp_id=scope_id)
        return False
    return True

def _snapshot_row_qualified(row, ref_ts, excluded, disabled_pools, *, role_req=None):
    if not isinstance(row, dict):
        return False
    tier = row.get("tier") or row.get("capability_tier")
    if tier != "tier_s1":
        return False
    if row.get("available") is not True or row.get("quota_exhausted") is not False:
        return False
    if row.get("handshake_passed") is not True:
        return False
    if row.get("permission_set_id") != "readonly_zero_shell_zero_write":
        return False
    if row.get("evidence_tier") != "verified_readonly_invocation":
        return False
    exp = row.get("expires_at")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp <= ref_ts:
        return False
    pool = row.get("backend_pool_id") or row.get("account_group_id") or row.get("runtime_id")
    family = row.get("origin_family") or row.get("family")
    if not (isinstance(pool, str) and pool.strip()
            and isinstance(family, str) and family.strip()):
        return False
    if pool.strip() in disabled_pools:
        return False
    if family.strip().lower() in UNKNOWN_FAMILY_SENTINELS:
        return False
    if family.strip() in excluded:
        return False
    if isinstance(role_req, Mapping):
        eligible, _ = is_audit_candidate_eligible(
            row,
            required_tool_access=role_req.get("required_tool_access", "any"),
            require_sensitive_read_isolation=(
                role_req.get("require_sensitive_read_isolation", False) is True),
            require_readonly_fs_exclusive=(
                role_req.get("require_readonly_fs_exclusive", False) is True),
            audit_purpose=role_req.get("audit_purpose"),
        )
        return eligible
    return True

def _recompute_snapshot_s1_families(snapshot, tainted_families, ref_ts,
                                    disabled_pools=frozenset()):
    if not isinstance(snapshot, dict):
        return None
    exp = snapshot.get("expires_at")
    if exp is not None and (isinstance(exp, bool)
                            or not isinstance(exp, (int, float)) or exp <= ref_ts):
        return None
    rows_value = snapshot.get("candidates")
    if rows_value is None:
        rows_value = snapshot.get("entries")
    if not isinstance(rows_value, list):
        return None
    formal_reqs = [None]
    if snapshot.get("schema_version") == 2:
        reqs = snapshot.get("audit_role_requirements")
        if not isinstance(reqs, dict):
            return None
        parsed = [
            req for role, req in reqs.items()
            if isinstance(role, str) and not ADVISORY_ROLE_RE.fullmatch(role)
            and isinstance(req, Mapping)
        ]
        if parsed:
            formal_reqs = parsed
    # P3-R1-004: only the authoritative taint set passed by the caller may
    # exclude families. A snapshot's self-reported tainted_families must never
    # be unioned in here (it could shrink the qualified set from 3 to 2).
    excluded = {f.strip() for f in (tainted_families or ())
                if isinstance(f, str) and f.strip()}
    fams = set()
    for row in rows_value:
        if any(_snapshot_row_qualified(row, ref_ts, excluded, disabled_pools, role_req=req)
               for req in formal_reqs):
            fam = (row.get("origin_family") or row.get("family")).strip()
            fams.add(fam)
    return fams

def _verify_shortage_attestation_scope(att, scope_id, configured_quorum, policy_ctx,
                                       tainted, ctx, violations, *,
                                       load_json_fn=None, resolve_confined_ref_fn=None):
    if load_json_fn is None or resolve_confined_ref_fn is None:
        raise ValueError("load_json_fn and resolve_confined_ref_fn are required")
    if not isinstance(att, dict):
        return _fail_shortage(violations, scope_id)
    if (att.get("wp_id") != scope_id
            or att.get("effective_policy_digest") != ctx["effective_digest"]):
        return _fail_shortage(violations, scope_id)
    effective = policy_ctx.get("effective") if isinstance(policy_ctx, dict) else None
    policy = _shortage_policy_from_effective(effective if isinstance(effective, dict) else {})
    if policy is None or policy["strategy"] != att.get("strategy"):
        return _fail_shortage(violations, scope_id)
    snap_ref = att.get("capability_snapshot_ref") or att.get("allocation_receipt_ref")
    snap_path = (resolve_confined_ref_fn(ctx["request_dir"], ctx["repo_root"], snap_ref)
                 if isinstance(snap_ref, str) else None)
    snapshot = load_json_fn(snap_path) if snap_path is not None else None
    if not isinstance(snapshot, dict):
        return _fail_shortage(violations, scope_id)
    snap_taint = _snapshot_tainted_families(snapshot)
    if snap_taint is None:
        return _fail_shortage(violations, scope_id)
    # P3-R1-004: the snapshot's self-reported tainted_families must match the
    # authoritative taint set exactly. Extra families would let three qualified
    # tier_s1 families masquerade as two and pass a forged 1+1 attestation.
    authoritative_taint = sorted({f.strip() for f in (tainted or ())
                                  if isinstance(f, str) and f.strip()})
    if snap_taint != authoritative_taint:
        return _fail_shortage(violations, scope_id)
    recomputed = _recompute_snapshot_digest(snapshot, authoritative_taint)
    if (not isinstance(recomputed, str)
            or snapshot.get("capability_snapshot_digest") != recomputed
            or att.get("capability_snapshot_digest") != recomputed):
        return _fail_shortage(violations, scope_id)
    if (att.get("audit_role_requirements") is not None
            and snapshot.get("audit_role_requirements") is not None
            and att.get("audit_role_requirements") != snapshot.get("audit_role_requirements")):
        return _fail_shortage(violations, scope_id)
    if not _shortage_decision_id_matches(
        att, snapshot, ctx, scope_id, violations,
        load_json_fn=load_json_fn,
        resolve_confined_ref_fn=resolve_confined_ref_fn):
        return None
    disabled = ctx.get("disabled_pools") or frozenset()
    avail = _recompute_snapshot_s1_families(snapshot, authoritative_taint,
                                            ctx["ref_ts"], disabled)
    conf_r, conf_s = configured_quorum
    strategy = policy["strategy"]
    if avail is None or len(avail) >= conf_r + conf_s:
        return _fail_shortage(violations, scope_id)
    if strategy == "advisory_plus_1r1s":
        if len(avail) < policy["min_r"] + policy["min_s"]:
            return _fail_shortage(violations, scope_id)
    elif len(avail) < conf_s + 1:
        return _fail_shortage(violations, scope_id)
    return {"policy": policy, "avail_fams": avail, "snapshot": snapshot,
            "snapshot_digest": recomputed, "strategy": strategy,
            "ref_ts": ctx["ref_ts"], "disabled_pools": disabled,
            "tainted": authoritative_taint}
