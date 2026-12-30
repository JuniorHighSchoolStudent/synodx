"""Manifest evaluation and slice hygiene helpers for dispatch governance gate."""

import ast
import re
from pathlib import Path

from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config

from synodx.policy.routing.pool_gate_policy import PoolGatePolicyError

from synodx.interfaces.governance.gate_audit_dispatch_check import _known_family_map

from synodx.interfaces.governance.gate_formal_seat_groups import _check_cross_group_family_distinctness, _check_group_roles, _compute_integration_surface_impl, _validate_seat_group_impl

from synodx.interfaces.governance.gate_material_digest import FORBIDDEN_EXPIRED_EXCEPTIONS, _GateHooks, _canonical_files

from synodx.interfaces.governance.gate_plan_and_policy import _check_plan_approval_receipt_impl, _check_wp_disabled_pools, _observed_pools, _prepare_wp_context_impl, _ref_key, _rel_evidence_path, _wp_disabled_pools

from synodx.interfaces.governance.gate_receipt_integrity import _scan_evidence_receipts, _validate_wp_mapping

from synodx.interfaces.governance.gate_scope_and_entry import _check_remediation, _evaluate_entry_impl

from synodx.interfaces.governance.gate_shortage_records import _verify_shortage_attestation_records

from synodx.interfaces.governance.gate_shortage_snapshot import _flag

from synodx.interfaces.governance.gate_superseded_receipts import _apply_superseded_mutual_exclusion, _collect_wp_taints, _reject_audit_commit_receipts, _validate_all_extra_receipts_impl, _validate_attestation_receipts_impl, _validate_superseded_audit_receipts_impl, _validate_superseded_failed_exec_receipts_impl

from synodx.interfaces.governance.gate_taint_and_bridge import _check_audit_seats_impl, _check_disabled_pools_impl, _check_manifest_anchors_impl, _receipt_tainted, _taint_family_values


def _shortage_scope_for_impl(att, scope_id, policy_ctx, tainted, ctx, violations, *, hooks):
    if att is None:
        return None, frozenset()
    info = hooks.verify_shortage_attestation_scope(
        att, scope_id, policy_ctx["quorum"], policy_ctx, tainted, ctx, violations)
    if (info is not None
            and info["policy"]["strategy"] == "advisory_plus_2r1s_degraded"):
        return info, frozenset(info["policy"]["allowed_tiers"])
    return info, frozenset()

def _resolve_scope_quorum(att, scope_id, policy_ctx, audit_records,
                          adv_records, scope_info, violations):
    if att is None or scope_info is None:
        return policy_ctx["quorum"]
    eligible = [
        record for record in (adv_records or ())
        if isinstance(record, dict) and record.get("shortage_eligible") is True
    ]
    return _verify_shortage_attestation_records(
        att, scope_id, policy_ctx["quorum"], audit_records, eligible,
        scope_info, violations) or policy_ctx["quorum"]

def _evaluate_wp_audit_scope_impl(wp_id, cfg, wp_taints, ctx, policy_ctx,
                                  violations, request_dir, repo_root, *, hooks):
    wp_seen_profiles = {}
    wp_known_fams = {pair: set(families)
                     for pair, families in ctx.get("known_families", {}).items()}
    att = cfg.get("quorum_shortage_attestation")
    taint = wp_taints.get(wp_id, set())
    scope_info, degraded_tiers = _shortage_scope_for_impl(
        att, wp_id, policy_ctx, taint, ctx, violations, hooks=hooks)
    seats_value = cfg.get("audit_seats") if "audit_seats" in cfg else cfg.get("wp_audit_seats")
    if seats_value is None:
        _flag(violations, "wp_audit_seats_missing", wp_id=wp_id)
        seats_value = []
    audit_records, audit_keys = _validate_seat_group_impl(
        seats_value, {wp_id}, wp_id, wp_id, taint, ctx,
        shared_seen=wp_seen_profiles, shared_known=wp_known_fams,
        degraded_tiers=degraded_tiers, hooks=hooks)
    proc_value = cfg.get("process_supervision")
    if not isinstance(proc_value, list) or len(proc_value) == 0:
        _flag(violations, "process_supervision_missing", wp_id=wp_id)
        if proc_value is not None and not isinstance(proc_value, (list, dict)):
            _flag(violations, "process_supervision_invalid", wp_id=wp_id)
        elif isinstance(proc_value, dict):
            _flag(violations, "process_supervision_invalid", wp_id=wp_id)
        proc_records, proc_keys = [], set()
    else:
        if any(not isinstance(item, dict) for item in proc_value):
            _flag(violations, "process_supervision_invalid", wp_id=wp_id)
        proc_records, proc_keys = _validate_seat_group_impl(
            proc_value, {wp_id}, wp_id, wp_id, taint, ctx, process=True,
            require_sup=True, shared_seen=wp_seen_profiles,
            shared_known=wp_known_fams, hooks=hooks)
        if not any(r.get("valid") and r.get("seat")
                   and r["seat"]["role"].startswith("SUP") for r in proc_records):
            _flag(violations, "process_supervision_unverified", wp_id=wp_id)
    keys = set(audit_keys) | set(proc_keys)
    formal_keys = set(keys)
    for item in (seats_value if isinstance(seats_value, list) else []):
        if isinstance(item, dict) and isinstance(item.get("receipt_path"), str):
            formal_keys.add(_ref_key(request_dir, repo_root, item["receipt_path"]))
    verified_formal = {
        rec["family"].strip()
        for rec in [*audit_records, *proc_records]
        if isinstance(rec, dict) and rec.get("valid") is True
        and isinstance(rec.get("family"), str) and rec["family"].strip()
    }
    adv_records, adv_keys = hooks.validate_advisory_seats(
        cfg.get("advisory_audit_seats"), {wp_id}, wp_id, ctx, formal_keys,
        violations, tainted_families=taint,
        verified_formal_audit_families=verified_formal)
    keys |= set(adv_keys)
    wp_quorum = _resolve_scope_quorum(
        att, wp_id, policy_ctx, audit_records, adv_records, scope_info, violations)
    _check_group_roles(audit_records, wp_quorum, wp_id, violations)
    _check_cross_group_family_distinctness(audit_records, proc_records, wp_id, violations)
    seats = [r["seat"] for r in audit_records if r.get("seat")]
    seats.extend(r["seat"] for r in proc_records if r.get("seat"))
    return keys, seats

def _evaluate_integration_audit_scope_impl(manifest, surface, wp_taints, ctx,
                                           policy_ctx, violations, request_dir, repo_root, *, hooks):
    seats_value = manifest.get("integration_audit_seats")
    if seats_value is None or (isinstance(seats_value, (list, dict))
                               and len(seats_value) == 0):
        _flag(violations, "integration_audit_seats_missing")
        return set(), []
    int_taint = set()
    for wp_id in surface:
        int_taint |= wp_taints.get(wp_id, set())
    att = manifest.get("quorum_shortage_attestation")
    scope_info, degraded_tiers = _shortage_scope_for_impl(
        att, "__integration__", policy_ctx, int_taint, ctx, violations, hooks=hooks)
    int_records, int_keys = _validate_seat_group_impl(
        seats_value, {"__integration__", "integration"}, "__integration__",
        "__integration__", int_taint, ctx, degraded_tiers=degraded_tiers, hooks=hooks)
    keys = set(int_keys)
    int_formal = set(int_keys)
    for item in (seats_value if isinstance(seats_value, list) else []):
        if isinstance(item, dict) and isinstance(item.get("receipt_path"), str):
            int_formal.add(_ref_key(request_dir, repo_root, item["receipt_path"]))
    verified_formal = {
        rec["family"].strip()
        for rec in int_records
        if isinstance(rec, dict) and rec.get("valid") is True
        and isinstance(rec.get("family"), str) and rec["family"].strip()
    }
    adv_records, adv_keys = hooks.validate_advisory_seats(
        manifest.get("advisory_audit_seats"), {"__integration__", "integration"},
        "__integration__", ctx, int_formal, violations,
        tainted_families=int_taint,
        verified_formal_audit_families=verified_formal)
    keys |= set(adv_keys)
    int_quorum = _resolve_scope_quorum(
        att, "__integration__", policy_ctx, int_records, adv_records,
        scope_info, violations)
    _check_group_roles(int_records, int_quorum, "__integration__", violations)
    seats = [r["seat"] for r in int_records if r.get("seat")]
    return keys, seats

def _run_work_package_seat_checks_impl(repo_root, request_dir, resolved_head, manifest, wp_map,
                                       entries, py_commits, wp_taints, wp_commits, policy_ctx,
                                       all_rec, ref_ts, violations, *, hooks):
    anchor = manifest.get("code_anchor_commit")
    if not (isinstance(anchor, str) and re.fullmatch(r"[0-9a-f]{40}", anchor)):
        anchor = resolved_head
    ctx = {
        "request_dir": request_dir, "repo_root": repo_root, "manifest": manifest,
        "effective_digest": policy_ctx["effective_digest"], "expected_anchor": anchor,
        "allow_manual": policy_ctx["allow_manual"],
        "disabled_pools": policy_ctx["disabled_pools"], "all_rec": all_rec,
        "known_families": _known_family_map(all_rec),
        "ref_ts": ref_ts, "violations": violations, "seen_audit_receipts": {},
        "wp_commits": wp_commits,
    }
    validated_dispatch_keys, audit_seat_dicts = set(), []
    for wp_id, cfg in wp_map.items():
        if not isinstance(cfg, dict):
            continue
        keys, seats = _evaluate_wp_audit_scope_impl(
            wp_id, cfg, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root, hooks=hooks)
        validated_dispatch_keys |= keys
        audit_seat_dicts.extend(seats)
    surface = _compute_integration_surface_impl(
        repo_root, resolved_head, manifest, wp_map, entries, py_commits, violations, hooks=hooks)
    if surface:
        keys, seats = _evaluate_integration_audit_scope_impl(
            manifest, surface, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root, hooks=hooks)
        validated_dispatch_keys |= keys
        audit_seat_dicts.extend(seats)
    return validated_dispatch_keys, audit_seat_dicts, surface, ctx["seen_audit_receipts"]

def _commit_referenced_keys(entries, request_dir, repo_root):
    keys = set()
    for entry in entries:
        for field in ("receipt_path", "authoring_receipt_path"):
            value = entry.get(field)
            if isinstance(value, str) and value.strip():
                key = _ref_key(request_dir, repo_root, value)
                if key:
                    keys.add(key)
    return keys

def _check_unattributed_evidence(scanned, commit_refs, extra_keys, validated_dispatch_keys,
                                 request_dir, violations):
    excluded = set(validated_dispatch_keys) - set(commit_refs) - set(extra_keys)
    for key, (path, _data) in sorted(scanned.items()):
        if key in commit_refs or key in extra_keys or key in excluded:
            continue
        _flag(violations, "unattributed_dispatch_receipt",
              path=_rel_evidence_path(path, request_dir))

def _evaluate_work_package_manifest_impl(repo_root, request_dir, py_commits, manifest, policy_path,
                                         violations, resolved_base, resolved_head, head_ts,
                                         now_ts, global_config_path, receipts,
                                         authoring_receipts, author_ok, commit_map, *, hooks: _GateHooks):
    policy_ctx = _prepare_wp_context_impl(
        repo_root, request_dir, manifest, policy_path, violations,
        resolved_base, resolved_head, global_config_path, hooks=hooks)
    slice_id = manifest.get("slice_id")
    if not (isinstance(slice_id, str) and slice_id.strip()):
        _flag(violations, "missing_slice_id")
    wp_map, entries = _validate_wp_mapping(manifest, py_commits, violations)
    _reject_audit_commit_receipts(entries, commit_map, violations)
    scanned = _scan_evidence_receipts(request_dir, violations)
    extra_by_wp, extra_keys, extra_receipts = _validate_all_extra_receipts_impl(
        wp_map, request_dir, repo_root, violations, hooks=hooks)
    att_by_wp, att_keys, att_receipts = _validate_attestation_receipts_impl(
        entries, wp_map, request_dir, repo_root, violations, hooks=hooks)
    exec_taints, exec_declared, exec_valid, exec_pairs = (
        _validate_superseded_failed_exec_receipts_impl(
            wp_map, request_dir, repo_root, violations, hooks=hooks))
    for wp_id, families in exec_taints.items():
        extra_by_wp.setdefault(wp_id, set()).update(families)
    wp_taints, wp_commits, slice_taint = _collect_wp_taints(
        entries, wp_map, commit_map, extra_by_wp, manifest, violations, att_by_wp=att_by_wp)
    all_rec = (list(receipts) + list(authoring_receipts)
               + list(extra_receipts) + list(att_receipts))
    failed_exec_receipts = [data for _key, data in exec_pairs]
    pool_recs = all_rec + failed_exec_receipts
    try:
        policy_ctx["disabled_pools"] = _wp_disabled_pools(
            manifest, policy_ctx.get("effective"), _observed_pools(manifest, pool_recs, ()))
    except (PoolGatePolicyError, ValueError, TypeError, KeyError):
        _flag(violations, "effective_policy_invalid")
    max_rec = max((v for r in all_rec if isinstance(r, dict)
                   and type(v := r.get("recorded_at")) in (int, float)), default=0)
    ref_ts = int(now_ts) if now_ts is not None else int(max(head_ts, max_rec, 0))
    validated_dispatch_keys, audit_seat_dicts, _surface, seen_audit = (
        _run_work_package_seat_checks_impl(
            repo_root, request_dir, resolved_head, manifest, wp_map, entries, py_commits,
            wp_taints, wp_commits, policy_ctx, all_rec, ref_ts, violations, hooks=hooks))
    audit_declared, audit_valid, audit_shas = _validate_superseded_audit_receipts_impl(
        manifest, request_dir, repo_root, violations, hooks=hooks)
    commit_refs = _commit_referenced_keys(entries, request_dir, repo_root)
    active_base = commit_refs | extra_keys | att_keys | validated_dispatch_keys
    seen_raw = {value for kind, value in seen_audit if kind == "raw_receipt_sha256"}
    _apply_superseded_mutual_exclusion(
        audit_valid, audit_shas, exec_valid, audit_declared, exec_declared,
        active_base, seen_raw, violations)
    _check_unattributed_evidence(
        scanned, commit_refs, extra_keys,
        validated_dispatch_keys | att_keys | audit_valid | exec_valid,
        request_dir, violations)
    _check_wp_disabled_pools(policy_ctx, manifest, pool_recs, audit_seat_dicts, violations)
    _check_remediation(py_commits, author_ok, violations)
    return slice_taint

def _slice_plan_review_policy(repo_root, policy_path, global_config_path, violations):
    project_path = Path(policy_path) if policy_path is not None else None
    if project_path is not None:
        try:
            policy_file_ok = project_path.is_file()
        except OSError:
            policy_file_ok = False
        if not policy_file_ok:
            _flag(violations, "governance_policy_unverifiable")
            return False, None
    try:
        view = load_effective_config(
            Path(repo_root), global_config_path=global_config_path,
            project_config_path=project_path)
    except (LayeredConfigError, OSError, ValueError, TypeError):
        if policy_path is not None:
            _flag(violations, "governance_policy_unverifiable")
        return False, None
    if policy_path is not None and not (
            isinstance(view, dict) and view.get("project_exists") is True):
        _flag(violations, "governance_policy_unverifiable")
        return False, None
    effective = view.get("effective") if isinstance(view, dict) else None
    eff_dict = effective if isinstance(effective, dict) else None
    return bool(eff_dict and eff_dict.get("require_plan_review") is True), eff_dict


def _slice_require_plan_review(repo_root, policy_path, global_config_path, violations):
    return _slice_plan_review_policy(repo_root, policy_path, global_config_path, violations)[0]

def _evaluate_manifest_impl(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, *, head_ts=0, now_ts=None, global_config_path=None, hooks: _GateHooks):
    isinstance(ex := manifest.get("named_exceptions") or [], (list, tuple, set)) and (hit := set(ex) & FORBIDDEN_EXPIRED_EXCEPTIONS) and _flag(violations, "expired_exception_reused", exceptions=sorted(hit))
    entries, rf = manifest.get("commits") or [], manifest.get("source_commit_required_from")
    (_check_manifest_anchors_impl(repo_root, manifest, py_commits, violations, resolved_base, resolved_head, hooks=hooks), ("source_commit_required_from" in manifest or (str(manifest.get("slice_id") or "").startswith("AC-FRONTEND-LAYOUT-AND-MIRA-TAKEOVER") and len(entries) > 59)) and not (type(rf) is int and 0 <= rf <= 59) and _flag(violations, "invalid_source_commit_boundary"))
    by_commit = {e["commit"]: e for e in entries if isinstance(e, dict) and isinstance(e.get("commit"), str)}
    for commit, actual in py_commits:
        (code := "undispatched_py_commit" if (entry := by_commit.get(commit)) is None else "commit_files_mismatch" if _canonical_files((entry or {}).get("files")) != _canonical_files(actual) else None) and _flag(violations, code, commit=commit)
    profile, receipts, authoring_receipts, author_ok, seen, commit_map = manifest.get("exec_profile"), [], [], {}, set(), {}
    strict = any(k in manifest for k in ("slice_id", "base_commit", "code_anchor_commit", "source_commit_required_from"))
    for idx, entry in enumerate(e for e in entries if isinstance(e, dict)):
        req_sc = bool(re.match(r"^WP-U(?:2[2-9]|[3-9]\d)\b", str(entry.get("work_package") or ""))) or (type(rf) is int and idx >= rf)
        receipt, auths, ok = _evaluate_entry_impl(entry, request_dir, repo_root, profile, seen, violations, req_sc, strict, hooks=hooks)
        receipts, authoring_receipts, author_ok[entry.get("commit")] = receipts + ([receipt] if receipt is not None else []), authoring_receipts + auths, ok
        if isinstance(entry.get("commit"), str):
            commit_map[entry.get("commit")] = (receipt, auths)
    granularity = manifest.get("audit_granularity")
    if granularity not in (None, "slice", "work_package"):
        _flag(violations, "invalid_audit_granularity", value=granularity if isinstance(granularity, str) else None)
    if granularity == "work_package":
        return _evaluate_work_package_manifest_impl(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, head_ts, now_ts, global_config_path, receipts, authoring_receipts, author_ok, commit_map, hooks=hooks)
    evidence = [item for item in (hooks.load_json(p) for p in (sorted((request_dir / "evidence").glob("dispatch-*-receipt.json")) if (request_dir / "evidence").is_dir() else [])) if isinstance(item, dict)]
    all_rec = receipts + authoring_receipts + evidence
    max_rec = max((v for r in all_rec if type(v := r.get("recorded_at")) in (int, float)), default=0)
    ref_ts = int(now_ts) if now_ts is not None else int(max(head_ts, max_rec, 0))
    policy = hooks.load_json(Path(policy_path)) if policy_path is not None else None
    tainted = set().union(*(_receipt_tainted(r, violations) for r in all_rec)) | _taint_family_values(manifest.get("author_families"))
    if "cumulative_tainted_families" in manifest:
        ctf = manifest.get("cumulative_tainted_families")
        (isinstance(ctf, list) and all(isinstance(x, str) and x.strip() and x == x.strip() for x in ctf) and len(set(ctf)) == len(ctf) and set(ctf) == tainted) or _flag(violations, "tainted_families_mismatch")
    audit = _check_audit_seats_impl(manifest, all_rec, tainted, violations, ref_ts=ref_ts, policy=policy,
                                    request_dir=request_dir, repo_root=repo_root, hooks=hooks)
    (_check_disabled_pools_impl(policy_path, manifest, receipts + authoring_receipts, evidence, audit, violations, hooks=hooks), _check_remediation(py_commits, author_ok, violations))
    require_plan_review, effective = _slice_plan_review_policy(
        repo_root, policy_path, global_config_path, violations)
    _check_plan_approval_receipt_impl(manifest, request_dir, repo_root, resolved_base, tainted,
                                      violations, require_plan_review=require_plan_review,
                                      effective=effective, hooks=hooks)
    return tainted

_one_line_count = lambda tree: sum(int(f == "body" and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)) and s[0].lineno == n.lineno) + sum(b.lineno == a.lineno for a, b in zip(s, s[1:])) for n, f, s in ((n, f, getattr(n, f)) for n in ast.walk(tree) for f in ("body", "orelse", "finalbody") if isinstance(getattr(n, f, None), list) and getattr(n, f)))

def _hygiene_one_file(root, rel, limit, max_fn_lines, violations):
    if not (path := root / rel).is_file():
        return _flag(violations, "missing_file", path=rel) or {"lines": 0, "max_function_lines": 0, "cr": 0, "one_line": 0}
    lines, cr_count, max_fn, one_line = len((text := (raw := path.read_bytes()).decode("utf-8-sig", "replace")).splitlines()), raw.count(b"\r"), 0, 0
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        tree = _flag(violations, "syntax_error", path=rel) or None
    ((lines > limit) and _flag(violations, "file_too_long", path=rel, lines=lines, limit=limit), cr_count and _flag(violations, "cr_present", path=rel, count=cr_count))
    (("\ufffd" in text or "?" * 4 in text) and _flag(violations, "encoding_corruption_suspected", path=rel), (one_line := _one_line_count(tree) if tree is not None else 0) and _flag(violations, "one_line_statement", path=rel, count=one_line))
    for node in (n for n in (ast.walk(tree) if tree is not None else ()) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        max_fn = max(max_fn, span := node.end_lineno - node.lineno + 1)
        span > max_fn_lines and _flag(violations, "function_too_long", path=rel, function=node.name, lines=span, limit=max_fn_lines)
    return {"lines": lines, "max_function_lines": max_fn, "cr": cr_count, "one_line": one_line}

def check_slice_hygiene(repo_root, rel_paths, *, max_file_lines=300, max_fn_lines=40, max_test_lines=260, allow_file_limits=None) -> dict:
    root, limits, metrics, violations = Path(repo_root), allow_file_limits if isinstance(allow_file_limits, dict) else {}, {}, []
    for rel in rel_paths:
        metrics[rel := str(rel).replace("\\", "/")] = _hygiene_one_file(root, rel, limits.get(rel) if isinstance(limits.get(rel), int) else (max_test_lines if rel.startswith("tests/") or Path(rel).name.startswith("test_") else max_file_lines), max_fn_lines, violations)
    return {"ok": not violations, "metrics": metrics, "violations": violations}
