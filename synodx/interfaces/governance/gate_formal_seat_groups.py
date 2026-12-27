"""Formal seat group and integration surface helpers for dispatch governance gate."""

import ast


from synodx.storage.ledgers.store_project_capability_matrix import decode_model_key, encode_model_key

from synodx.interfaces.governance.gate_audit_dispatch_check import _audit_seat_matches_seat, _check_audit_dispatch_receipt_impl, _check_process_entry_metadata, _check_wp_audit_fields, _check_wp_audit_raw, _receipt_seat_entries, _seat_attested_impl, _track_audit_reuse

from synodx.interfaces.governance.gate_material_digest import _GateHooks

from synodx.interfaces.governance.gate_plan_and_policy import _entry_items

from synodx.interfaces.governance.gate_shortage_snapshot import _flag

from synodx.interfaces.governance.gate_taint_and_bridge import _aliases, _has_host_bridge_markers, _known_family, _linked_dispatch_has_bridge_impl, _norm_seat_id, _seat_pairs


def _check_seat_duplicate_and_family(seat, known, seen, scope_label, violations,
                                     *, process=False, receipt_key=None):
    pool, model, prof, complete, consistent, cprof = _norm_seat_id(seat)
    if not (complete and consistent):
        _flag(violations, "audit_seat_identity_inconsistent", wp_id=scope_label,
              pool=pool, model=model, profile_id=prof)
    pairs = {(p, m) for p in _aliases(seat, "pool", "backend_pool_id", "runtime_id")[1]
             for m in _aliases(seat, "model", "model_id", "exact_model_id")[1] if p and m}
    decoded = decode_model_key(prof)
    if decoded:
        pairs.add(decoded)
    family, role = seat.get("family"), seat.get("role")
    for cp in sorted({encode_model_key(p, m) for p, m in pairs} | ({cprof} if cprof else set())):
        previous = seen.get(cp)
        if previous is None:
            seen[cp] = (role, family, receipt_key)
            continue
        prev_role, prev_family, prev_key = previous
        same_sup_reuse = (
            process and isinstance(role, str) and role.startswith("SUP")
            and prev_role == role and prev_family == family
            and (prev_key is None or receipt_key is None or prev_key == receipt_key))
        if not same_sup_reuse:
            _flag(violations, "duplicate_audit_seat_profile", wp_id=scope_label,
                  profile=cp, roles=[prev_role, role])
    for pair in sorted(pairs):
        families = known.get(pair)
        if families and (len(families) > 1 or any(f != family for f in families)):
            _flag(violations, "audit_seat_family_mismatch", wp_id=scope_label,
                  family=family, known=sorted(families))
        if _known_family(family):
            known.setdefault(pair, set()).add(family)

def _check_formal_host_bridge_impl(receipt, dispatch_data, scope_label, violations,
                                   *, request_dir=None, repo_root=None, hooks: _GateHooks = None):
    flagged = (_has_host_bridge_markers(receipt)
               or _has_host_bridge_markers(dispatch_data))
    if not flagged and dispatch_data is None:
        flagged = _linked_dispatch_has_bridge_impl(receipt, request_dir, repo_root, hooks=hooks)
    if flagged:
        _flag(violations, "formal_seat_host_bridge_forbidden", wp_id=scope_label)

def _validate_formal_entry_metadata(entry, seat, scope_label, ctx, *,
                                    process, require_sup, violations):
    if seat and isinstance(entry.get("role"), str) and entry["role"] != seat["role"]:
        _flag(violations, "audit_seat_role_mismatch", wp_id=scope_label,
              role=entry["role"], receipt_role=seat["role"])
    if process:
        _check_process_entry_metadata(entry, scope_label,
                                      ctx["wp_commits"].get(scope_label, set()), violations)
    if require_sup and seat:
        if seat["role"].startswith("REVIEW"):
            _flag(violations, "process_supervision_review_reused", wp_id=scope_label,
                  role=seat["role"])
        if not seat["role"].startswith("SUP"):
            _flag(violations, "process_supervision_requires_sup", wp_id=scope_label,
                  role=seat["role"])

def _check_formal_entry_evidence_impl(receipt, seat, ctx, scope_label, known, violations, *, hooks: _GateHooks = None):
    raw_ok = _check_wp_audit_raw(
        receipt, seat, ctx["request_dir"], ctx["repo_root"], violations, scope_label)
    dispatch_ok, dispatch_key, dispatch_data = _check_audit_dispatch_receipt_impl(
        receipt, seat, receipt.get("raw_receipt_sha256"), ctx["request_dir"],
        ctx["repo_root"], ctx["allow_manual"], violations, scope_label,
        anchor=ctx.get("expected_anchor"), hooks=hooks)
    if isinstance(dispatch_data, dict):
        for known_entry in _receipt_seat_entries(dispatch_data):
            families = {f for f in _aliases(known_entry, "family", "origin_family")[1]
                        if _known_family(f)}
            for pair in (_seat_pairs(known_entry) if families else ()):
                known.setdefault(pair, set()).update(families)
    _check_formal_host_bridge_impl(
        receipt, dispatch_data, scope_label, violations,
        request_dir=ctx["request_dir"], repo_root=ctx["repo_root"], hooks=hooks)
    return raw_ok, dispatch_ok, dispatch_key

def _validate_formal_seat_record_impl(entry, seat, role, scope_label, scope_key, taint, ctx,
                                      known, seen_profiles, violations, *,
                                      process=False, degraded_tiers=frozenset(),
                                      receipt_path_key=None, dispatch_key=None,
                                      raw_receipt=None, hooks: _GateHooks = None):
    if role and isinstance(raw_receipt, dict):
        _track_audit_reuse(scope_key, role, receipt_path_key, dispatch_key,
                           raw_receipt.get("raw_receipt_sha256"), ctx)
    if not seat:
        return
    if seat["family"] in taint:
        _flag(violations, "wp_tainted_audit_family", wp_id=scope_label,
              family=seat["family"])
    if seat["pool"] in ctx["disabled_pools"]:
        _flag(violations, "disabled_pool_used", pools=[seat["pool"]], wp_id=scope_label)
    _check_seat_duplicate_and_family(
        seat, known, seen_profiles, scope_label, violations,
        process=process, receipt_key=receipt_path_key)
    # P3-R1-005: a policy-validated degraded REVIEW-* seat (and only a
    # REVIEW-*, never SUP-*) may use the attested policy fallback tiers.
    seat_tiers = ("tier_s1",) + tuple(sorted(degraded_tiers)) \
        if degraded_tiers and seat["role"].startswith("REVIEW") else ("tier_s1",)
    receipt_version = (raw_receipt.get("tier_taxonomy_version")
                       if isinstance(raw_receipt, dict) else None)
    if not _seat_attested_impl(entry, seat, ctx["all_rec"], ctx["ref_ts"],
                               allowed_tiers=seat_tiers,
                               container_version=receipt_version, hooks=hooks):
        _flag(violations, "audit_seat_unverified", wp_id=scope_label,
              pool=seat["pool"], model=seat["model_id"])

def _validate_seat_group_impl(entries_value, expected_ids, scope_label, scope_key, taint, ctx,
                              *, process=False, require_sup=False,
                              shared_seen=None, shared_known=None, degraded_tiers=frozenset(),
                              hooks: _GateHooks = None):
    violations = ctx["violations"]
    records, validated_dispatch_keys = [], set()
    seen_profiles = shared_seen if shared_seen is not None else {}
    known = shared_known if shared_known is not None else {
        pair: set(families)
        for pair, families in ctx.get("known_families", {}).items()
    }
    for entry in _entry_items(entries_value):
        item_start = len(violations)
        if not isinstance(entry, dict):
            _flag(violations, "audit_seat_entry_invalid", wp_id=scope_label)
            continue
        _ref, receipt, receipt_path_key = hooks.load_wp_audit_receipt(
            entry, ctx["request_dir"], ctx["repo_root"], scope_label, violations)
        seat = None
        if isinstance(receipt, dict):
            seat = _check_wp_audit_fields(
                receipt, expected_ids, ctx["manifest"], ctx["expected_anchor"],
                ctx["effective_digest"], violations, scope_label,
                degraded_tiers=degraded_tiers)
        _validate_formal_entry_metadata(
            entry, seat, scope_label, ctx, process=process,
            require_sup=require_sup, violations=violations)
        raw_ok, dispatch_ok, dispatch_key = False, False, None
        if seat and isinstance(receipt, dict):
            raw_ok, dispatch_ok, dispatch_key = _check_formal_entry_evidence_impl(
                receipt, seat, ctx, scope_label, known, violations, hooks=hooks)
        else:
            _check_formal_host_bridge_impl(
                receipt if isinstance(receipt, dict) else None, None,
                scope_label, violations,
                request_dir=ctx["request_dir"], repo_root=ctx["repo_root"], hooks=hooks)
        role = seat["role"] if seat else (
            entry.get("role") if isinstance(entry.get("role"), str) else None)
        _validate_formal_seat_record_impl(
            entry, seat, role, scope_label, scope_key, taint, ctx, known,
            seen_profiles, violations, process=process,
            degraded_tiers=degraded_tiers, receipt_path_key=receipt_path_key,
            dispatch_key=dispatch_key,
            raw_receipt=receipt if isinstance(receipt, dict) else None, hooks=hooks)
        valid = len(violations) == item_start and raw_ok and dispatch_ok and seat is not None
        if valid and dispatch_key:
            validated_dispatch_keys.add(dispatch_key)
        records.append({"seat": seat, "role": role,
                        "family": seat["family"] if seat else None,
                        "valid": valid, "receipt_path_key": receipt_path_key,
                        "dispatch_key": dispatch_key if valid else None})
    return records, validated_dispatch_keys

def _check_group_roles(records, quorum, scope_label, violations):
    role_family = {}
    for record in records:
        role, family = record.get("role"), record.get("family")
        if not (isinstance(role, str) and role.strip()):
            continue
        if role in role_family:
            if family and role_family[role] and family != role_family[role]:
                _flag(violations, "audit_family_not_distinct", wp_id=scope_label,
                      roles=[role], families=[role_family[role], family])
            continue
        role_family[role] = family or ""
    by_family = {}
    for role, family in role_family.items():
        if family:
            by_family.setdefault(family, []).append(role)
    for family, roles in by_family.items():
        if len(roles) > 1:
            _flag(violations, "audit_family_not_distinct", wp_id=scope_label,
                  family=family, roles=sorted(roles))
    r_min, s_min = quorum
    reviews = sum(1 for role in role_family if role.startswith("REVIEW"))
    sups = sum(1 for role in role_family if role.startswith("SUP"))
    if len(role_family) < r_min + s_min or reviews < r_min or sups < s_min:
        _flag(violations, "audit_roles_incomplete", wp_id=scope_label,
              required=[r_min, s_min], roles=sorted(role_family))

def _check_cross_group_family_distinctness(audit_records, proc_records, wp_id, violations):
    audit_sup_identities = {
        (r["seat"]["role"], r["seat"]["family"])
        for r in audit_records if r.get("seat") and r["seat"]["role"].startswith("SUP")
    }
    audit_families = {
        r["seat"]["family"] for r in audit_records
        if r.get("seat") and r["seat"].get("family")
    }
    for record in proc_records:
        seat = record.get("seat")
        if not isinstance(seat, dict):
            continue
        role, family = seat.get("role"), seat.get("family")
        if ((role, family) not in audit_sup_identities
                and family in audit_families):
            _flag(violations, "audit_family_not_distinct", wp_id=wp_id,
                  family=family, role=role)

def _wp_modified_paths_impl(entries, actual_by_commit, *, hooks: _GateHooks = None):
    paths_by_wp, ast_by_wp = {}, {}
    for entry in entries:
        wp_id = entry.get("work_package")
        if not (isinstance(wp_id, str) and wp_id.strip()):
            continue
        files = actual_by_commit.get(entry.get("commit"))
        if not isinstance(files, list):
            files = entry.get("files") if isinstance(entry.get("files"), list) else []
        for item in files:
            if not isinstance(item, dict):
                continue
            path, old_path = item.get("path"), item.get("old_path")
            for candidate in (path, old_path):
                if isinstance(candidate, str) and candidate.endswith(".py"):
                    paths_by_wp.setdefault(wp_id, set()).add(candidate.replace("\\", "/"))
            if isinstance(path, str) and path.endswith(".py") and item.get("status") != "D":
                ast_by_wp.setdefault(wp_id, set()).add(path.replace("\\", "/"))
    return paths_by_wp, ast_by_wp

def _import_from_targets(rel_path, node):
    if node.level == 0:
        base = node.module or ""
    else:
        package_parts = rel_path.split("/")[:-1]
        if not package_parts or node.level > len(package_parts):
            return []
        keep = len(package_parts) - (node.level - 1)
        parts = list(package_parts[:keep])
        if isinstance(node.module, str) and node.module:
            parts.extend(node.module.split("."))
        base = ".".join(parts)
    if not base:
        return []
    candidates = [base]
    for alias in node.names:
        name = alias.name
        if isinstance(name, str) and name and name != "*":
            candidates.append(f"{base}.{name}")
    return candidates

def _module_candidate_paths(module):
    slash = module.replace(".", "/")
    return (slash + ".py", slash + "/__init__.py")

def _wp_import_edges_impl(repo_root, resolved_head, wp_id, ast_by_wp, owners, violations, *, hooks: _GateHooks):
    edges = set()
    for rel in sorted(ast_by_wp.get(wp_id, set())):
        blob = hooks.run_git(repo_root, ["cat-file", "blob", f"{resolved_head}:{rel}"])
        if blob is None:
            continue
        try:
            tree = ast.parse(blob.decode("utf-8"), filename=rel)
        except (UnicodeDecodeError, SyntaxError, ValueError):
            _flag(violations, "wp_import_parse_failed", wp_id=wp_id, path=rel)
            continue
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names if isinstance(alias.name, str)]
            elif isinstance(node, ast.ImportFrom):
                modules = _import_from_targets(rel, node)
            for module in modules:
                if not module:
                    continue
                for candidate in _module_candidate_paths(module):
                    for other in owners.get(candidate, set()):
                        if other != wp_id:
                            edges.add((wp_id, other))
    return edges

def _compute_integration_surface_impl(repo_root, resolved_head, manifest, wp_map, entries,
                                      py_commits, violations, *, hooks: _GateHooks):
    actual_by_commit = {commit: files for commit, files in py_commits}
    paths_by_wp, ast_by_wp = _wp_modified_paths_impl(entries, actual_by_commit, hooks=hooks)
    owners = {}
    for wp_id, paths in paths_by_wp.items():
        for path in paths:
            owners.setdefault(path, set()).add(wp_id)
    surface = set()
    for owners_set in owners.values():
        if len(owners_set) > 1:
            surface |= owners_set
    for wp_id in sorted(paths_by_wp):
        for left, right in _wp_import_edges_impl(repo_root, resolved_head, wp_id,
                                                 ast_by_wp, owners, violations, hooks=hooks):
            surface.add(left)
            surface.add(right)
    for wp_id, cfg in wp_map.items():
        if not isinstance(cfg, dict):
            continue
        contracts = cfg.get("consumes_contracts")
        if not isinstance(contracts, list):
            _flag(violations, "consumes_contracts_invalid" if "consumes_contracts" in cfg
                  else "consumes_contracts_missing", wp_id=wp_id)
            contracts = []
        for item in contracts:
            if not isinstance(item, dict):
                _flag(violations, "invalid_contract_declaration", wp_id=wp_id)
                continue
            producer = item.get("producer_wp")
            contract_id = item.get("contract_id")
            version = item.get("contract_version")
            valid_text = (isinstance(producer, str) and producer.strip()
                          and isinstance(contract_id, str) and contract_id.strip()
                          and ((isinstance(version, str) and version.strip())
                               or (type(version) in (int, float))))
            if not valid_text:
                _flag(violations, "invalid_contract_declaration", wp_id=wp_id)
                continue
            if producer == wp_id:
                _flag(violations, "self_contract_dependency", wp_id=wp_id,
                      contract_id=contract_id)
                continue
            if producer not in wp_map:
                _flag(violations, "unknown_contract_producer", wp_id=wp_id,
                      producer_wp=producer)
                continue
            surface.add(wp_id)
            surface.add(producer)
        if cfg.get("is_integration") is True:
            surface.add(wp_id)
    if manifest.get("is_integration") is True:
        surface |= set(wp_map)
    return surface
