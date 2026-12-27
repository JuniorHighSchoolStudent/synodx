"""Taint reconstruction and host-bridge helpers for dispatch governance gate."""

import re

from pathlib import Path

from collections.abc import Mapping


from synodx.policy.routing.pool_gate_policy import disabled_pools_from_policy

from synodx.storage.ledgers.store_project_capability_matrix import decode_model_key, encode_model_key

from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS

from synodx.interfaces.governance.gate_material_digest import REQUIRED_AUDIT_ROLES

from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _norm_gate_tier, _resolve_ref


_known_family, _exec_seat_ok, _execution_first = lambda f: isinstance(f, str) and bool(f.strip()) and f.strip().lower() not in UNKNOWN_FAMILY_SENTINELS and f.strip().lower() not in {"custom", "unclassified", "local-cli"}, lambda s: isinstance(s, dict) and (lambda ident, fam: bool(ident[2]) and ident[3] and ident[4] and fam[2] and _known_family(fam[0]))(_norm_seat_id(s), _audit_fam(s)), lambda r: s[0] if isinstance(s := ((r.get("seats") or {}).get("execution") if isinstance(r.get("seats") or {}, dict) else None), list) and s and isinstance(s[0], dict) else {}

_base_receipt_tainted, _aliases, _audit_fam, _seat_entries, _seat_pairs = lambda receipt: {f for f in receipt.get("author_families") or [] if isinstance(f, str) and f} | {f for seats in [(receipt.get("seats") or {}).get("execution")] if isinstance(seats, list) for s in seats if isinstance(s, dict) for f in _aliases(s, "family", "origin_family")[1]} | {f for s in [((receipt.get("execution") or {}).get("executed_seat") if isinstance(receipt.get("execution"), dict) else None)] if isinstance(s, dict) for f in _aliases(s, "family", "origin_family")[1]} | {f for alloc in [receipt.get("allocation")] if isinstance(alloc, dict) for f in alloc.get("tainted_families") or [] if isinstance(f, str) and f}, lambda d, *ks: (((vals := list(dict.fromkeys(s for k in ks if isinstance((v := d.get(k)), str) and (s := v.strip())))) or [""])[0], vals, not any(k in d and d[k] is not None and (not isinstance(d[k], str) or not d[k].strip() or d[k] != d[k].strip()) for k in ks) and len(vals) <= 1), lambda seat: ((a := _aliases(seat, "family", "origin_family"))[0], a[1] + ([df.strip()] if (kf := _known_family(df := seat.get("declared_family"))) and df.strip() not in a[1] else []), a[2] and not (kf and df.strip() not in a[1])), lambda receipts: (e for receipt in receipts for r_seats, alloc in [(receipt.get("seats") or {}, receipt.get("allocation") or {})] for group in (([r_seats.get("execution"), r_seats.get("audit")] if isinstance(r_seats, dict) else []) + ([alloc.get(k) for k in ("unoccupied_audit_standbys", "exec_assignments", "audit_assignments")] if isinstance(alloc, dict) else [])) for e in (list(group.values()) if isinstance(group, dict) else group if isinstance(group, list) else []) if isinstance(e, dict)), lambda e: {(p, m) for p in _aliases(e, "pool", "backend_pool_id", "runtime_id")[1] for m in _aliases(e, "model", "model_id", "exact_model_id")[1] if p and m} | ({(nv[0], nv[1])} if (nv := _norm_seat_id(e))[0] and nv[1] else set()) | ({decode_model_key(prof.strip())} if isinstance(prof := e.get("profile_id"), str) and decode_model_key(prof.strip()) else set())

def _norm_seat_id(seat):
    pool, _, pool_ok = _aliases(seat, "pool", "backend_pool_id", "runtime_id")
    model, _, model_ok = _aliases(seat, "model", "model_id", "exact_model_id")
    raw_prof = seat.get("profile_id")
    prof = raw_prof.strip() if isinstance(raw_prof, str) else ""
    ok = pool_ok and model_ok and (raw_prof is None or (isinstance(raw_prof, str) and bool(prof) and raw_prof == prof))
    dec = decode_model_key(prof) if prof else None
    if model:
        complete, consistent = bool(pool), ok and ((not prof) or dec == (pool, model) or prof == f"{pool}:{model}")
        cprof = encode_model_key(pool, model) if complete else ""
    elif dec is not None and ":" not in dec[1]:
        complete, consistent, model, cprof = bool(pool), ok and ((not pool) or dec[0] == pool), dec[1], encode_model_key(dec[0], dec[1])
    else:
        complete, consistent, cprof = False, ok and not bool(prof), ""
    return pool or (dec[0] if dec else ""), model, prof, complete, consistent, cprof

_LEGACY_RECEIPT_SCHEMA = "dispatch-receipt/1"

def _escalation_entry_family(entry):
    for key in ("origin_family", "family"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None

def _is_launched_escalation_attempt(entry):
    status = entry.get("status")
    if not isinstance(status, str):
        return False
    normalized = status.strip().lower()
    if normalized in ("hold", "not_started"):
        return False
    return normalized in ("ok", "failed")

def _requires_escalation_family(receipt):
    schema = receipt.get("schema")
    if isinstance(schema, str) and schema.strip() and schema != _LEGACY_RECEIPT_SCHEMA:
        return True
    if receipt.get("launched_identity") is not None:
        return True
    trace = receipt.get("escalation_trace")
    if not isinstance(trace, list):
        return False
    for entry in trace:
        if isinstance(entry, dict) and entry.get("launched_identity") is not None:
            return True
    return False

def _taint_family_values(raw):
    """Collect non-sentinel family names from a scalar or iterable field."""
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, (list, tuple, set, frozenset)):
        return set()
    return {
        item.strip() for item in items
        if isinstance(item, str) and item.strip()
        and item.strip().lower() not in UNKNOWN_FAMILY_SENTINELS
    }

def _receipt_tainted(receipt, violations=None):
    """Reconstruct the full taint family set for one receipt."""
    tainted = _taint_family_values(set(_base_receipt_tainted(receipt)))
    for key in ("effective_tainted_families", "author_families",
                "cumulative_exec_families"):
        tainted |= _taint_family_values(receipt.get(key))
    seats = receipt.get("seats")
    if isinstance(seats, Mapping):
        for seat in seats.get("execution") or ():
            if isinstance(seat, Mapping):
                tainted |= _taint_family_values(seat.get("family"))
                tainted |= _taint_family_values(seat.get("origin_family"))
    trace = receipt.get("escalation_trace")
    if not isinstance(trace, list):
        return tainted
    require_family = _requires_escalation_family(receipt)
    for entry in trace:
        if not isinstance(entry, dict):
            continue
        family = _escalation_entry_family(entry)
        if family is not None:
            if family.lower() not in UNKNOWN_FAMILY_SENTINELS:
                tainted.add(family)
            continue
        if require_family and violations is not None and _is_launched_escalation_attempt(entry):
            _flag(violations, "escalation_attempt_family_missing",
                  attempt_index=entry.get("attempt_index"), role=entry.get("role"))
    return tainted

def extract_author_taint_families(payload: Mapping) -> set[str]:
    """Extract author/execution taint families from a receipt or wave payload."""
    if not isinstance(payload, Mapping):
        return set()
    return _receipt_tainted(dict(payload))

def _exec_consistent(receipt):
    seats = receipt.get("seats")
    if seats is not None and not isinstance(seats, dict):
        return False
    seats_exec = (seats or {}).get("execution")
    if seats_exec is not None and not isinstance(seats_exec, list):
        return False
    alloc = receipt.get("allocation")
    if isinstance(alloc, dict) and "exec_assignments" in alloc and alloc["exec_assignments"] is not None and not isinstance(alloc["exec_assignments"], dict):
        return False
    execution = receipt.get("execution")
    ran = execution.get("ran_seat_role") if isinstance(execution, dict) else None
    if ran is not None and (not isinstance(ran, str) or not ran.strip() or ran != ran.strip()):
        return False
    ran_s = ran or ""
    ea = alloc.get("exec_assignments") if isinstance(alloc, dict) else None
    if isinstance(ea, dict) and ea and ran_s and ran_s not in ea:
        return False
    if ran_s and seats_exec and any(isinstance(s, dict) and s.get("role") is not None for s in seats_exec):
        if not any(isinstance(s, dict) and s.get("role") == ran_s for s in seats_exec):
            return False
    for s in seats_exec or ():
        if not isinstance(s, dict):
            return False
        pool, model, _, _, cons, cprof = _norm_seat_id(s)
        fam, _, fam_ok = _audit_fam(s)
        sr = s.get("role")
        if not (cons and fam_ok) or (sr is not None and (not isinstance(sr, str) or not sr.strip() or sr != sr.strip())):
            return False
        if len(seats_exec) == 1 and sr and ran_s and sr != ran_s:
            return False
        if isinstance(ea, dict) and ea:
            assigned = ea.get(sr) if sr else None
            if not isinstance(assigned, dict):
                return False
            (ap, am, _, acomp, acons, acprof), (af, _, af_ok) = _norm_seat_id(assigned), _audit_fam(assigned)
            if not (acomp and acons and af_ok and (ap, am, acprof) == (pool, model, cprof) and af == fam):
                return False
    return True

def _is_attested_entry(e, ref_ts, *, allowed_tiers=("tier_s1",), container_version=None):
    ev = e.get("evidence") if isinstance(e.get("evidence"), dict) else {}
    exp = e.get("expires_at") if e.get("expires_at") is not None else ev.get("expires_at")
    tier_ok = any(
        _norm_gate_tier(e.get(key), e, container_version=container_version) in allowed_tiers
        for key in ("tier", "capability_tier"))
    return (_norm_seat_id(e)[4] and tier_ok
            and (e.get("evidence_tier") or ev.get("evidence_tier")) in ("verified_readonly_invocation", "verified_isolated_write")
            and e.get("available", True) is not False and e.get("quota_exhausted") is not True
            and (e.get("handshake_passed") is True or ev.get("handshake_passed") is True)
            and isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > ref_ts)

def _has_host_bridge_markers(obj):
    if not isinstance(obj, dict):
        return False
    ref = obj.get("host_attestation_ref")
    has_ref = bool(ref.strip()) if isinstance(ref, str) else bool(ref)
    return (obj.get("execution_channel") == "host_native_subagent"
            or obj.get("status") == "host_attested_advisory"
            or has_ref)

def _linked_dispatch_has_bridge_impl(receipt, request_dir, repo_root, *, hooks):
    if not isinstance(receipt, dict) or request_dir is None or repo_root is None:
        return False
    ref = receipt.get("audit_dispatch_receipt_path")
    if not (isinstance(ref, str) and ref.strip()):
        return False
    path = _resolve_ref(request_dir, repo_root, ref.strip())
    return _has_host_bridge_markers(hooks.load_json(path) if path is not None else None)

def _check_formal_host_bridge_objects_impl(receipts, seats, violations, *,
                                           request_dir=None, repo_root=None, hooks):
    flagged = any(_has_host_bridge_markers(obj) for obj in list(receipts or ()))
    if not flagged:
        flagged = any(_linked_dispatch_has_bridge_impl(obj, request_dir, repo_root, hooks=hooks)
                      for obj in list(receipts or ()))
    if not flagged:
        flagged = any(isinstance(seat, dict) and _has_host_bridge_markers(seat)
                      for seat in (seats or ()))
    if not flagged and request_dir is not None and repo_root is not None:
        for seat in seats or ():
            if not isinstance(seat, dict):
                continue
            if _linked_dispatch_has_bridge_impl(seat, request_dir, repo_root, hooks=hooks):
                flagged = True
                break
            for key in ("audit_receipt_path", "wp_audit_receipt_path", "receipt_path"):
                ref = seat.get(key)
                if not (isinstance(ref, str) and ref.strip()):
                    continue
                path = _resolve_ref(request_dir, repo_root, ref.strip())
                data = hooks.load_json(path) if path is not None else None
                if _has_host_bridge_markers(data) or _linked_dispatch_has_bridge_impl(
                        data, request_dir, repo_root, hooks=hooks):
                    flagged = True
                    break
            if flagged:
                break
    if flagged:
        _flag(violations, "formal_seat_host_bridge_forbidden")
    return flagged

def _check_audit_seats_impl(manifest, receipts, tainted, violations, *, ref_ts=0, policy=None,
                            request_dir=None, repo_root=None, hooks):
    seats = ((receipts[-1].get("seats") or {}).get("audit") or []) if (seats := manifest.get("final_audit_seats")) is None and receipts else seats
    seats = [seat for seat in (list(seats.values()) if isinstance(seats, dict) else seats) if isinstance(seat, dict)] if isinstance(seats, (dict, list)) else []
    roles = [v.strip() for seat in seats if isinstance(v := seat.get("role"), str) and v.strip()]
    fam_info = [_audit_fam(seat) for seat in seats]
    families, all_fams = [fam for fam, _, _ in fam_info], [f for _, vals, _ in fam_info for f in vals]
    declares_quorum = isinstance(policy, dict) and ("quorum_min_reviewers" in policy or "quorum_min_supervisors" in policy)
    r_min = policy.get("quorum_min_reviewers") if isinstance(policy, dict) else None
    s_min = policy.get("quorum_min_supervisors") if isinstance(policy, dict) else None
    quorum = declares_quorum and type(r_min) is int and type(s_min) is int and r_min >= 2 and s_min >= 1
    if declares_quorum and not quorum:
        _flag(violations, "invalid_quorum_policy", quorum_min_reviewers=r_min, quorum_min_supervisors=s_min)
    if quorum:
        rev_n = len({r for r in roles if r.upper().startswith("REVIEW")})
        sup_n = len({r for r in roles if r.upper().startswith("SUP")})
        (len(roles) != len(seats) or len(set(roles)) != len(seats) or len(seats) < r_min + s_min or rev_n < r_min or sup_n < s_min) and _flag(violations, "audit_roles_incomplete")
    elif not declares_quorum:
        (missing := [role for role in REQUIRED_AUDIT_ROLES if role not in set(roles)]) and _flag(violations, "audit_roles_incomplete", missing=missing)
    any(not vals or any(not _known_family(f) for f in vals) for _, vals, _ in fam_info) and _flag(violations, "audit_family_unknown", families=all_fams)
    distinct_bad = len(set(all_fams)) != len(seats) or any(len(set(vals)) != 1 for _, vals, _ in fam_info) or (not declares_quorum and len(seats) != len(REQUIRED_AUDIT_ROLES))
    distinct_bad and _flag(violations, "audit_family_not_distinct", families=all_fams)
    identities, tier_bad = [_norm_seat_id(seat) for seat in seats], any(seat.get("tier") != "tier_s1" for seat in seats)
    (any(not ident[3] for ident in identities) and _flag(violations, "audit_seat_identity_incomplete", families=families), tier_bad and _flag(violations, "audit_tier_invalid"), (overlap := sorted({f for f in all_fams if f in tainted})) and _flag(violations, "tainted_audit_family", families=overlap))
    known = {}
    for e in _seat_entries(receipts):
        fs = {f for f in _aliases(e, "family", "origin_family")[1] if _known_family(f)} | ({df.strip()} if _known_family(df := e.get("declared_family")) else set())
        for pair in _seat_pairs(e) if fs else ():
            known.setdefault(pair, set()).update(fs)
    attested = {pair for e in _seat_entries(receipts) if _is_attested_entry(e, ref_ts) for pair in _seat_pairs(e)}
    gate_att = bool(attested) or any(isinstance(r.get("allocation"), dict) or (isinstance(r.get("seats"), dict) and (r.get("seats") or {}).get("audit")) for r in receipts)
    seen = {}
    for seat, (pool, model, prof, _, consistent, cprof), (fam, fam_vals, fam_ok) in zip(seats, identities, fam_info):
        (consistent and fam_ok) or _flag(violations, "audit_seat_identity_inconsistent", pool=pool, model=model, profile_id=prof)
        (gate_att and not (pool and model and (pool, model) in attested)) and _flag(violations, "audit_seat_unverified", pool=pool, model=model, profile_id=prof)
        pairs = {(p, m) for p in _aliases(seat, "pool", "backend_pool_id", "runtime_id")[1] for m in _aliases(seat, "model", "model_id", "exact_model_id")[1] if p and m}
        (d := decode_model_key(prof)) and pairs.add(d)
        for cp in sorted({encode_model_key(p, m) for p, m in pairs} | ({cprof} if cprof else set())):
            (cp in seen and _flag(violations, "duplicate_audit_seat_profile", profile=cp, roles=[seen[cp], seat.get("role")]), seen.setdefault(cp, seat.get("role")))
        for pair in sorted(pairs):
            if (fams := known.get(pair)) and (len(fams) > 1 or any(f not in fams for f in (fam_vals or [fam]))):
                _flag(violations, "audit_seat_family_mismatch", family=fam, known=sorted(fams))
    _check_formal_host_bridge_objects_impl(
        receipts, seats, violations, request_dir=request_dir, repo_root=repo_root,
        hooks=hooks)
    return seats

_seat_pools = lambda seat: [s for k in ("pool", "backend_pool_id", "runtime_id") if isinstance(seat.get(k), str) and (s := seat[k].strip())] + ((lambda p: [d[0]] if (d := decode_model_key(p)) is not None else [p.split(":", 1)[0].strip()] if ":" in p else [])(rp.strip()) if isinstance(rp := seat.get("profile_id"), str) else [])

def _check_disabled_pools_impl(policy_path, manifest, receipts, evidence, audit, violations, *, hooks):
    policy, declared = (hooks.load_json(Path(policy_path)) if policy_path is not None else None), manifest.get("disabled_pools")
    disabled = {p.strip() for p in (({p for p, cfg in declared.items() if cfg is False or (isinstance(cfg, dict) and cfg.get("enabled") is False)} if isinstance(declared, dict) else {p for p in declared if isinstance(p, str)} if isinstance(declared, (list, tuple, set)) else set()) | (set(disabled_pools_from_policy(policy)) if policy is not None else set())) if isinstance(p, str) and p.strip()}
    groups = [(receipt.get("seats") or {}).get("execution") or [] for receipt in list(receipts) + list(evidence)] if disabled else []
    hits = {p for group in groups if isinstance(group, list) for seat in group if isinstance(seat, dict) for p in _seat_pools(seat) if p in disabled} | {p for seat in audit for p in _seat_pools(seat) if p in disabled}
    hits and _flag(violations, "disabled_pool_used", pools=sorted(hits))

def _check_manifest_anchors_impl(repo_root, manifest, py_commits, violations, resolved_base, resolved_head, *, hooks):
    return (("base_commit" in manifest or "slice_id" in manifest) and not (isinstance(mb := manifest.get("base_commit"), str) and mb == resolved_base and mb != "0" * 40) and _flag(violations, "manifest_base_commit_mismatch"), ("code_anchor_commit" in manifest or "slice_id" in manifest) and not (isinstance(ca := manifest.get("code_anchor_commit"), str) and bool(re.fullmatch(r"[0-9a-f]{40}", ca)) and ca != "0" * 40 and (not py_commits or ca == py_commits[-1][0]) and hooks.run_git(repo_root, ["diff", "--name-only", f"{ca}..{resolved_head}", "--", "*.py"]) == b"") and _flag(violations, "manifest_code_anchor_mismatch"))
