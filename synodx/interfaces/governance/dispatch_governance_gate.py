"""Read-only dispatch governance gate and slice hygiene checks."""
import json, os, re, subprocess
from pathlib import Path
from synodx.policy.routing.selection_policy_primitives import ADVISORY_ROLE_RE
from synodx.policy.quorum.gate_writeset_parser import _ALL_DENY_RE, _ALLOWED_OBJ, _BULLET_LINE_RE, _CTX_PY_RE, _DENY_RE, _EN_NEG, _EN_WRITE_ACTIVE, _EN_WRITE_PASSIVE, _NEG, _NON_PY_REF_RE, _OTHER_ONLY_RE, _PLACEHOLDER_RE, _POS_HDR_RE, _PURE_HDR_RE, _PY_REF_SCAN_RE, _PY_TOKEN_PAT, _PY_TOKEN_RE, _RESTR_HDR_RE, _SECT_DENY_RE, _STANDALONE_OTHER_DENY_RE, _STANDALONE_OUTSIDE_DENY_RE, _WRITE, _ZH_NEG, _ZH_WRITE, _apply_restr_sections, _extract_py_refs, _extract_write_set, _is_standalone_other_deny, _is_standalone_outside_deny, _is_standalone_scope_reminder, _join_raw_statements, _logical_statements, _pure_restr_exempt, _py_ref, _revoke_block, _split_sentences, _strip_emphasis, _top_py_bullets
from synodx.interfaces.governance.gate_shortage_snapshot import _ADVISORY_SHORTAGE_STRATEGIES, _ALLOWED_DEGRADED_TIERS, _fail_shortage, _flag, _norm_gate_tier, _normalize_snapshot_candidate, _recompute_snapshot_digest, _recompute_snapshot_s1_families, _resolve_ref, _sha256, _shortage_decision_id_matches as _ss_decision_id_matches, _shortage_policy_from_effective, _snapshot_row_qualified, _snapshot_tainted_families, _verify_shortage_attestation_scope as _ss_scope
from synodx.interfaces.governance.gate_shortage_records import _shortage_actual_degraded_reviews, _shortage_audit_records_ok, _shortage_declared_tiers_ok, _shortage_degraded_seat_pairs, _shortage_eligible_advisory_records, _shortage_floor_consistent, _shortage_formal_profiles, _shortage_record_profile, _shortage_record_role, _shortage_record_tier, _shortage_v2_candidate_rows, _shortage_v2_row_ok, _shortage_v2_selected_seats_ok, _verify_shortage_attestation_records, _verify_quorum_shortage_attestation as _sr_quorum_attestation
from synodx.interfaces.governance.gate_host_bridge_verifier import _advisory_dispatch_contract_ok, _advisory_weight_ok, _bridge_anchor_matches, _bridge_dispatch_output_ok, _bridge_proof_ok, _bridge_proof_pair_ok, _bridge_raw_pair_ok, _check_host_advisory_bridge_receipt as _hb_check_bridge, _host_bridge_contract_ok
from synodx.interfaces.governance.gate_advisory_verifier import _ADVISORY_VERDICTS, _advisory_anchor_ok, _advisory_contract_ok, _advisory_eligibility, _advisory_profile_id, _advisory_raw_matches, _advisory_tainted_families, _validate_advisory_seats as _av_validate_seats, _validate_one_advisory_seat as _av_validate_one
from synodx.interfaces.governance import gate_material_digest as _gmd
from synodx.interfaces.governance import gate_taint_and_bridge as _gtb
from synodx.interfaces.governance import gate_scope_and_entry as _gse
from synodx.interfaces.governance import gate_plan_and_policy as _gpp
from synodx.interfaces.governance import gate_receipt_integrity as _gri
from synodx.interfaces.governance import gate_superseded_receipts as _gsr
from synodx.interfaces.governance import gate_audit_dispatch_check as _gad
from synodx.interfaces.governance import gate_formal_seat_groups as _gfs
from synodx.interfaces.governance import gate_manifest_runner as _gmr
from synodx.interfaces.governance.gate_material_digest import DISPATCH_MANIFEST_SCHEMA, REQUIRED_AUDIT_ROLES, FORBIDDEN_EXPIRED_EXCEPTIONS, _GateHooks, _result, _PRE_DISPATCH_AUDIT_REJECT_CODES, _POST_RUN_AUDIT_VERDICT_REJECT_CODES, _FORBIDDEN_AUDIT_KEYS, _canonical_files, _load_manifest, _load_manifest_strict, _digest_ok, _check_digest, _strict_json_object, _normalize_material_rel, _material_variants, _match_material_bytes, _match_exact_bytes
from synodx.interfaces.governance.gate_taint_and_bridge import _known_family, _exec_seat_ok, _execution_first, _base_receipt_tainted, _aliases, _audit_fam, _seat_entries, _seat_pairs, _norm_seat_id, _LEGACY_RECEIPT_SCHEMA, _escalation_entry_family, _is_launched_escalation_attempt, _requires_escalation_family, _taint_family_values, _receipt_tainted, extract_author_taint_families, _exec_consistent, _is_attested_entry, _has_host_bridge_markers, _seat_pools
from synodx.interfaces.governance.gate_scope_and_entry import _normalize_gate_writeset_path, _extract_structured_write_set, _path_in_scope, _check_remediation
from synodx.interfaces.governance.gate_plan_and_policy import _path_key, _ref_key, _rel_evidence_path, _entry_items, _resolve_policy_path, _plan_policy_values, _manifest_disabled_pools, _wp_disabled_pools, _pools_from_seat_value, _pools_from_nested, _observed_pools, _check_wp_disabled_pools
from synodx.interfaces.governance.gate_receipt_integrity import _RESERVED_WP_IDS, _validate_wp_mapping, _scan_evidence_receipts, _simple_prompt_digest_ok, _audit_seat_identity_ok, _audit_reject_common_ok
from synodx.interfaces.governance.gate_superseded_receipts import _superseded_audit_receipt_class, _failed_exec_state_violation, _superseded_exec_seat_ok, _superseded_exec_families, _apply_superseded_mutual_exclusion, _reject_audit_commit_receipts, _collect_wp_taints
from synodx.interfaces.governance.gate_audit_dispatch_check import _parse_audit_seat, _check_wp_audit_fields, _check_wp_audit_raw, _audit_seat_matches_seat, _task_prompt_digest_ok, _track_audit_reuse, _check_process_entry_metadata, _receipt_seat_entries, _known_family_map
from synodx.interfaces.governance.gate_formal_seat_groups import _check_seat_duplicate_and_family, _validate_formal_entry_metadata, _check_group_roles, _check_cross_group_family_distinctness, _import_from_targets, _module_candidate_paths
from synodx.interfaces.governance.gate_manifest_runner import _resolve_scope_quorum, _commit_referenced_keys, _check_unattributed_evidence, _slice_require_plan_review, _one_line_count, _hygiene_one_file, check_slice_hygiene

def _load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None

def _run_git(repo_root, args):
    try:
        proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, check=False)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None

def _gate_hooks() -> _GateHooks:
    return _GateHooks(
        load_json=_load_json,
        run_git=_run_git,
        resolve_confined_ref=_resolve_confined_ref,
        load_wp_audit_receipt=_load_wp_audit_receipt,
        prompt_digest_ok=_prompt_digest_ok,
        validate_advisory_seats=_validate_advisory_seats,
        verify_shortage_attestation_scope=_verify_shortage_attestation_scope,
    )

def _resolve_confined_ref(request_dir, repo_root, ref):
    if not (isinstance(ref, str) and ref.strip()):
        return None
    raw = Path(ref)
    candidates = [raw] if raw.is_absolute() else [Path(request_dir) / raw, Path(repo_root) / raw]
    try:
        roots = (Path(request_dir).resolve(), Path(repo_root).resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            continue
        if any(resolved != root and root in resolved.parents for root in roots):
            return resolved
    return None

def _load_wp_audit_receipt(entry, request_dir, repo_root, wp_id, violations):
    ref = None
    for key in ("audit_receipt_path", "wp_audit_receipt_path", "receipt_path"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            ref = value.strip()
            break
    if ref is None:
        _flag(violations, "audit_receipt_missing", wp_id=wp_id)
        return None, None, None
    path = _resolve_ref(request_dir, repo_root, ref)
    key = _path_key(path) if path is not None else os.path.normcase(os.path.normpath(ref))
    if path is None or not path.is_file():
        _flag(violations, "audit_receipt_missing", wp_id=wp_id, path=ref)
        return ref, None, key
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data, duplicates = _strict_json_object(raw)
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        data, duplicates = None, []
    if duplicates:
        _flag(violations, "duplicate_audit_receipt_key", wp_id=wp_id, path=ref)
    if not isinstance(data, dict) or data.get("schema") != "wp-audit-receipt/1" or duplicates:
        _flag(violations, "audit_receipt_invalid", wp_id=wp_id, path=ref)
        return ref, data if isinstance(data, dict) else None, key
    return ref, data, key

def _prompt_digest_ok(task_path, receipt, repo_root, commit, *, normalize=True):
    return _gmd._prompt_digest_ok_impl(task_path, receipt, repo_root, commit, normalize=normalize, hooks=_gate_hooks())


def _py_commit_files(repo_root, commit):
    return _gmd._py_commit_files_impl(repo_root, commit, hooks=_gate_hooks())

def _resolve_material_git_rel(repo_root, path) -> str | None:
    return _gmd._resolve_material_git_rel_impl(repo_root, path, hooks=_gate_hooks())

def _resolve_packaged_blob(repo_root, commit, item, path, sha256, size):
    return _gmd._resolve_packaged_blob_impl(repo_root, commit, item, path, sha256, size, hooks=_gate_hooks())

def _resolve_anchored_diff(repo_root, commit, item, sha256, size):
    return _gmd._resolve_anchored_diff_impl(repo_root, commit, item, sha256, size, hooks=_gate_hooks())

def _resolve_material_bytes(repo_root, commit, item):
    return _gmd._resolve_material_bytes_impl(repo_root, commit, item, hooks=_gate_hooks())

def _check_prompt_digest(task_path, receipt, repo_root, commit, violations, missing_code, mismatch_code, *, normalize=True):
    return _gmd._check_prompt_digest_impl(task_path, receipt, repo_root, commit, violations, missing_code, mismatch_code, normalize=normalize, hooks=_gate_hooks())

def _linked_dispatch_has_bridge(receipt, request_dir, repo_root):
    return _gtb._linked_dispatch_has_bridge_impl(receipt, request_dir, repo_root, hooks=_gate_hooks())

def _check_formal_host_bridge_objects(receipts, seats, violations, *, request_dir=None, repo_root=None):
    return _gtb._check_formal_host_bridge_objects_impl(receipts, seats, violations, request_dir=request_dir, repo_root=repo_root, hooks=_gate_hooks())

def _check_audit_seats(manifest, receipts, tainted, violations, *, ref_ts=0, policy=None, request_dir=None, repo_root=None):
    return _gtb._check_audit_seats_impl(manifest, receipts, tainted, violations, ref_ts=ref_ts, policy=policy, request_dir=request_dir, repo_root=repo_root, hooks=_gate_hooks())

def _check_disabled_pools(policy_path, manifest, receipts, evidence, audit, violations):
    return _gtb._check_disabled_pools_impl(policy_path, manifest, receipts, evidence, audit, violations, hooks=_gate_hooks())

def _check_manifest_anchors(repo_root, manifest, py_commits, violations, resolved_base, resolved_head):
    return _gtb._check_manifest_anchors_impl(repo_root, manifest, py_commits, violations, resolved_base, resolved_head, hooks=_gate_hooks())

def _check_allowed_paths_and_trellis_scope(entry, receipt, ws_status, ws_list, repo_root, violations):
    return _gse._check_allowed_paths_and_trellis_scope_impl(entry, receipt, ws_status, ws_list, repo_root, violations, hooks=_gate_hooks())

def _check_task_scope(entry, receipt, auths, signoff, request_dir, repo_root, violations):
    return _gse._check_task_scope_impl(entry, receipt, auths, signoff, request_dir, repo_root, violations, hooks=_gate_hooks())

def _check_receipt(entry, request_dir, repo_root, manifest_profile, violations, req_source=False, strict=False):
    return _gse._check_receipt_impl(entry, request_dir, repo_root, manifest_profile, violations, req_source=req_source, strict=strict, hooks=_gate_hooks())

def _authoring(entry, request_dir, repo_root, manifest_profile, violations, strict=False):
    return _gse._authoring_impl(entry, request_dir, repo_root, manifest_profile, violations, strict=strict, hooks=_gate_hooks())

def _evaluate_entry(entry, request_dir, repo_root, profile, seen, violations, req_source=False, strict=False):
    return _gse._evaluate_entry_impl(entry, request_dir, repo_root, profile, seen, violations, req_source=req_source, strict=strict, hooks=_gate_hooks())

def _check_plan_approval_receipt(manifest, request_dir, repo_root, resolved_base, tainted, violations, *, require_plan_review=False):
    return _gpp._check_plan_approval_receipt_impl(manifest, request_dir, repo_root, resolved_base, tainted, violations, require_plan_review=require_plan_review, hooks=_gate_hooks())

def _load_wp_policy(repo_root, manifest, policy_path, global_config_path, violations):
    return _gpp._load_wp_policy_impl(repo_root, manifest, policy_path, global_config_path, violations, hooks=_gate_hooks())

def _check_policy_tracked(repo_root, policy_path, resolved_base, resolved_head, violations, *, view=None):
    return _gpp._check_policy_tracked_impl(repo_root, policy_path, resolved_base, resolved_head, violations, view=view, hooks=_gate_hooks())

def _check_plan_file_and_policy(repo_root, request_dir, manifest, effective_digest, violations):
    return _gpp._check_plan_file_and_policy_impl(repo_root, request_dir, manifest, effective_digest, violations, hooks=_gate_hooks())

def _check_wp_plan_approval(request_dir, repo_root, manifest, resolved_base, violations):
    return _gpp._check_wp_plan_approval_impl(request_dir, repo_root, manifest, resolved_base, violations, hooks=_gate_hooks())

def _prepare_wp_context(repo_root, request_dir, manifest, policy_path, violations, resolved_base, resolved_head, global_config_path):
    return _gpp._prepare_wp_context_impl(repo_root, request_dir, manifest, policy_path, violations, resolved_base, resolved_head, global_config_path, hooks=_gate_hooks())

def _validate_dispatch_receipt_integrity(receipt, request_dir, repo_root, violations, code_prefix):
    return _gri._validate_dispatch_receipt_integrity_impl(receipt, request_dir, repo_root, violations, code_prefix, hooks=_gate_hooks())

def _validate_receipt_prompt_and_output(data, request_dir, repo_root, violations, *, invalid_code, require_prompt, require_output, allow_empty_output, context=None):
    return _gri._validate_receipt_prompt_and_output_impl(data, request_dir, repo_root, violations, invalid_code=invalid_code, require_prompt=require_prompt, require_output=require_output, allow_empty_output=allow_empty_output, context=context, hooks=_gate_hooks())

def _validate_superseded_audit_receipts(manifest, request_dir, repo_root, violations):
    return _gsr._validate_superseded_audit_receipts_impl(manifest, request_dir, repo_root, violations, hooks=_gate_hooks())

def _validate_superseded_failed_exec_receipts(wp_map, request_dir, repo_root, violations):
    return _gsr._validate_superseded_failed_exec_receipts_impl(wp_map, request_dir, repo_root, violations, hooks=_gate_hooks())

def _validate_extra_receipts(wp_id, cfg, request_dir, repo_root, violations):
    return _gsr._validate_extra_receipts_impl(wp_id, cfg, request_dir, repo_root, violations, hooks=_gate_hooks())

def _validate_all_extra_receipts(wp_map, request_dir, repo_root, violations):
    return _gsr._validate_all_extra_receipts_impl(wp_map, request_dir, repo_root, violations, hooks=_gate_hooks())

def _validate_attestation_receipts(entries, wp_map, request_dir, repo_root, violations):
    return _gsr._validate_attestation_receipts_impl(entries, wp_map, request_dir, repo_root, violations, hooks=_gate_hooks())

def _audit_dispatch_prompt_ok(data, request_dir, repo_root, anchor) -> bool:
    return _gad._audit_dispatch_prompt_ok_impl(data, request_dir, repo_root, anchor, hooks=_gate_hooks())

def _check_audit_dispatch_receipt(receipt, seat, raw_sha, request_dir, repo_root, allow_manual, violations, scope_label, anchor=None):
    return _gad._check_audit_dispatch_receipt_impl(receipt, seat, raw_sha, request_dir, repo_root, allow_manual, violations, scope_label, anchor=anchor, hooks=_gate_hooks())

def _seat_attested(entry, seat, all_rec, ref_ts, *, allowed_tiers=("tier_s1",), container_version=None):
    return _gad._seat_attested_impl(entry, seat, all_rec, ref_ts, allowed_tiers=allowed_tiers, container_version=container_version, hooks=_gate_hooks())

def _check_formal_host_bridge(receipt, dispatch_data, scope_label, violations, *, request_dir=None, repo_root=None):
    return _gfs._check_formal_host_bridge_impl(receipt, dispatch_data, scope_label, violations, request_dir=request_dir, repo_root=repo_root, hooks=_gate_hooks())

def _check_formal_entry_evidence(receipt, seat, ctx, scope_label, known, violations):
    return _gfs._check_formal_entry_evidence_impl(receipt, seat, ctx, scope_label, known, violations, hooks=_gate_hooks())

def _validate_formal_seat_record(entry, seat, role, scope_label, scope_key, taint, ctx, known, seen_profiles, violations, *, process=False, degraded_tiers=frozenset(), receipt_path_key=None, dispatch_key=None, raw_receipt=None):
    return _gfs._validate_formal_seat_record_impl(entry, seat, role, scope_label, scope_key, taint, ctx, known, seen_profiles, violations, process=process, degraded_tiers=degraded_tiers, receipt_path_key=receipt_path_key, dispatch_key=dispatch_key, raw_receipt=raw_receipt, hooks=_gate_hooks())

def _validate_seat_group(entries_value, expected_ids, scope_label, scope_key, taint, ctx, *, process=False, require_sup=False, shared_seen=None, shared_known=None, degraded_tiers=frozenset()):
    return _gfs._validate_seat_group_impl(entries_value, expected_ids, scope_label, scope_key, taint, ctx, process=process, require_sup=require_sup, shared_seen=shared_seen, shared_known=shared_known, degraded_tiers=degraded_tiers, hooks=_gate_hooks())

def _wp_modified_paths(entries, actual_by_commit):
    return _gfs._wp_modified_paths_impl(entries, actual_by_commit, hooks=_gate_hooks())

def _wp_import_edges(repo_root, resolved_head, wp_id, ast_by_wp, owners, violations):
    return _gfs._wp_import_edges_impl(repo_root, resolved_head, wp_id, ast_by_wp, owners, violations, hooks=_gate_hooks())

def _compute_integration_surface(repo_root, resolved_head, manifest, wp_map, entries, py_commits, violations):
    return _gfs._compute_integration_surface_impl(repo_root, resolved_head, manifest, wp_map, entries, py_commits, violations, hooks=_gate_hooks())

def _shortage_scope_for(att, scope_id, policy_ctx, tainted, ctx, violations):
    return _gmr._shortage_scope_for_impl(att, scope_id, policy_ctx, tainted, ctx, violations, hooks=_gate_hooks())

def _evaluate_wp_audit_scope(wp_id, cfg, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root):
    return _gmr._evaluate_wp_audit_scope_impl(wp_id, cfg, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root, hooks=_gate_hooks())

def _evaluate_integration_audit_scope(manifest, surface, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root):
    return _gmr._evaluate_integration_audit_scope_impl(manifest, surface, wp_taints, ctx, policy_ctx, violations, request_dir, repo_root, hooks=_gate_hooks())

def _run_work_package_seat_checks(repo_root, request_dir, resolved_head, manifest, wp_map, entries, py_commits, wp_taints, wp_commits, policy_ctx, all_rec, ref_ts, violations):
    return _gmr._run_work_package_seat_checks_impl(repo_root, request_dir, resolved_head, manifest, wp_map, entries, py_commits, wp_taints, wp_commits, policy_ctx, all_rec, ref_ts, violations, hooks=_gate_hooks())

def _evaluate_work_package_manifest(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, head_ts, now_ts, global_config_path, receipts, authoring_receipts, author_ok, commit_map):
    return _gmr._evaluate_work_package_manifest_impl(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, head_ts, now_ts, global_config_path, receipts, authoring_receipts, author_ok, commit_map, hooks=_gate_hooks())

def _evaluate_manifest(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, *, head_ts=0, now_ts=None, global_config_path=None):
    return _gmr._evaluate_manifest_impl(repo_root, request_dir, py_commits, manifest, policy_path, violations, resolved_base, resolved_head, head_ts=head_ts, now_ts=now_ts, global_config_path=global_config_path, hooks=_gate_hooks())

def _shortage_decision_id_matches(att, snapshot, ctx, scope_id, violations):
    return _ss_decision_id_matches(
        att, snapshot, ctx, scope_id, violations,
        load_json_fn=_load_json,
        resolve_confined_ref_fn=_resolve_confined_ref)

def _verify_shortage_attestation_scope(att, scope_id, configured_quorum, policy_ctx,
                                       tainted, ctx, violations):
    return _ss_scope(
        att, scope_id, configured_quorum, policy_ctx, tainted, ctx, violations,
        load_json_fn=_load_json,
        resolve_confined_ref_fn=_resolve_confined_ref)

def _verify_quorum_shortage_attestation(att, scope_id, configured_quorum, audit_records,
                                        advisory_records, policy_ctx, tainted, ctx, violations):
    return _sr_quorum_attestation(
        att, scope_id, configured_quorum, audit_records, advisory_records,
        policy_ctx, tainted, ctx, violations,
        load_json_fn=_load_json,
        resolve_confined_ref_fn=_resolve_confined_ref)

def _check_host_advisory_bridge_receipt(receipt, seat, raw_sha, request_dir,
                                        repo_root, violations, scope_label,
                                        anchor=None):
    return _hb_check_bridge(
        receipt, seat, raw_sha, request_dir, repo_root, violations,
        scope_label, anchor=anchor,
        load_json_fn=_load_json,
        path_key_fn=_path_key,
        audit_dispatch_prompt_ok_fn=_audit_dispatch_prompt_ok,
        audit_seat_matches_seat_fn=_audit_seat_matches_seat)

def _validate_one_advisory_seat(item, expected_ids, scope_label, ctx,
                                formal_receipt_keys, seen_adv, tainted,
                                violations, *,
                                verified_formal_audit_families=None):
    return _av_validate_one(
        item, expected_ids, scope_label, ctx, formal_receipt_keys, seen_adv,
        tainted, violations,
        verified_formal_audit_families=verified_formal_audit_families,
        load_wp_audit_receipt_fn=_load_wp_audit_receipt,
        has_host_bridge_markers_fn=_has_host_bridge_markers,
        check_audit_dispatch_receipt_fn=_check_audit_dispatch_receipt,
        seat_attested_fn=_seat_attested,
        check_host_bridge_receipt_fn=_check_host_advisory_bridge_receipt)

def _validate_advisory_seats(entries_value, expected_ids, scope_label, ctx,
                             formal_receipt_keys, violations, *,
                             tainted_families=None,
                             verified_formal_audit_families=None):
    return _av_validate_seats(
        entries_value, expected_ids, scope_label, ctx, formal_receipt_keys,
        violations, tainted_families=tainted_families,
        verified_formal_audit_families=verified_formal_audit_families,
        load_wp_audit_receipt_fn=_load_wp_audit_receipt,
        has_host_bridge_markers_fn=_has_host_bridge_markers,
        check_audit_dispatch_receipt_fn=_check_audit_dispatch_receipt,
        seat_attested_fn=_seat_attested,
        check_host_bridge_receipt_fn=_check_host_advisory_bridge_receipt)

def verify_dispatch_governance(repo_root, *, base_commit, head_commit="HEAD", request_dir, policy_path=None, now_ts=None, global_config_path=None) -> dict:
    repo_root, request_dir = Path(repo_root), Path(request_dir)
    resolved_head, resolved_base = (raw_ref.decode("utf-8", "replace").strip() if (raw_ref := _run_git(repo_root, ["rev-parse", ref])) is not None else "" for ref in (head_commit, base_commit))
    if not re.fullmatch(r"[0-9a-f]{40}", resolved_head):
        return _result(False, base_commit, head_commit, 0, set(), [{"code": "git_revision_range_failed"}], resolved_head or str(head_commit))
    if (log := _run_git(repo_root, ["rev-list", "--reverse", f"{base_commit}..{resolved_head}"])) is None:
        return _result(False, base_commit, head_commit, 0, set(), [{"code": "git_revision_range_failed"}], resolved_head)
    head_raw = _run_git(repo_root, ["show", "-s", "--format=%ct", resolved_head])
    try:
        head_ts = int(head_raw.decode("utf-8", "replace").strip()) if head_raw is not None else 0
    except ValueError:
        head_ts = 0
    py_commits, violations, tainted = [], [], set()
    for c in (c.strip() for c in log.decode("utf-8", "surrogateescape").splitlines() if c.strip()):
        files = _py_commit_files(repo_root, c)
        files is None and _flag(violations, "git_commit_read_failed", commit=c)
        [_flag(violations, "git_blob_read_failed", commit=c, path=item.get("path")) for item in (item for item in files or [] if item.get("blob_sha256") == "missing")]
        files and py_commits.append((c, files))
    if not py_commits:
        if (request_dir / "dispatch-manifest.json").is_file() and (manifest := _load_manifest(request_dir, violations)) is not None:
            (_check_manifest_anchors(repo_root, manifest, py_commits, violations, resolved_base, resolved_head), bool(manifest.get("commits")) and not any(v.get("code") == "manifest_base_commit_mismatch" for v in violations) and _flag(violations, "manifest_base_commit_mismatch"))
        return _result(not violations, base_commit, head_commit, 0, set(), violations, resolved_head)
    if (manifest := _load_manifest(request_dir, violations)) is not None:
        tainted = _evaluate_manifest(repo_root, request_dir, py_commits, manifest, (c if (c := Path(policy_path) if policy_path is not None else None) is None or c.is_absolute() or c.exists() else repo_root / c), violations, resolved_base, resolved_head, head_ts=head_ts, now_ts=now_ts, global_config_path=global_config_path)
    return _result(not violations, base_commit, head_commit, len(py_commits), tainted, violations, resolved_head)
