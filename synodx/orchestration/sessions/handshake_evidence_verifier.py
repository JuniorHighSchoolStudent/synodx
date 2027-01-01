"""Layer 4: On-disk regular-file evidence verifier for Trellis pins, artifacts, and audit receipts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.dispatch.working_tree_audit import canonical_working_tree_run_dir, canonical_working_tree_staging_paths
from synodx.policy.plan_review.review_scope_cascade_rules import VALID_REVIEW_SCOPES, classify_seat_row, is_passing_verdict_for_role
from synodx.policy.plan_review.routine_review_scope_policy import resolve_effective_review_scope
from synodx.policy.plan_review.working_tree_quorum_rules import (
    NEW_RECEIPT_ONLY_FIELDS, NEW_SEAT_ONLY_FIELDS, evaluate_handshake_receipt_quorum,
    validate_run_plan_binding, validate_wp_receipt_payload, working_tree_logical_audit_id,
    working_tree_wave_id, wp_doc_has_strict_run_markers,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError, validate_revision_anchor
from synodx.runtime.git_metric_diff import verify_metric_sync_evidence_live
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, normalize_rel_path, normalize_writeset
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

_REJECT_VERDICTS = frozenset({"CHANGES_REQUESTED", "BLOCK"})


def resolve_live_git_head(project_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            check=False, capture_output=True, text=True, timeout=runtime_timeout("GIT_METADATA"),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RoleHandshakePolicyError("git_head_resolution_failed") from exc
    if proc.returncode != 0:
        raise RoleHandshakePolicyError("git_head_resolution_failed")
    return validate_revision_anchor(proc.stdout.strip(), "git_head_resolution_failed")


def resolve_relay_manifest_path(project_root: Path | str, manifest_ref: Mapping | str) -> Path:
    raw = manifest_ref.get("path") if isinstance(manifest_ref, Mapping) else manifest_ref
    if not isinstance(raw, str) or not raw.strip() or ".." in raw.replace("\\", "/").split("/"):
        raise RoleHandshakePolicyError("invalid_relay_manifest_ref")
    rel = raw.strip().replace("\\", "/").removeprefix(".git/synodx/")
    return resolve_project_runtime_dir(Path(project_root)) / rel


def read_regular_project_file_bytes(root: Path, rel_posix: str, error_code: str) -> bytes:
    norm = normalize_rel_path(rel_posix)
    target = root / norm
    try:
        reject_reparse_chain(target)
        if is_reparse_point(target) or not stat.S_ISREG(os.lstat(target).st_mode):
            raise RoleHandshakePolicyError(error_code)
        return target.read_bytes()
    except (OSError, ValueError, ClaimConflictError) as exc:
        if isinstance(exc, RoleHandshakePolicyError):
            raise
        raise RoleHandshakePolicyError(error_code) from exc


def reverify_trellis_pin(project_root: Path, trellis_pin: Mapping | None) -> None:
    if not isinstance(trellis_pin, Mapping):
        return
    raw = read_regular_project_file_bytes(
        project_root, str(trellis_pin["manifest_path"]), "handshake_manifest_drift"
    )
    if (len(raw) != int(trellis_pin["manifest_bytes"])
            or hashlib.sha256(raw).hexdigest() != trellis_pin["manifest_sha256"]):
        raise RoleHandshakePolicyError("handshake_manifest_drift")
    hasher = hashlib.sha256()
    for ref in trellis_pin.get("spec_refs") or ():
        sraw = read_regular_project_file_bytes(project_root, str(ref["path"]), "handshake_manifest_drift")
        sdg = hashlib.sha256(sraw).hexdigest()
        if sdg != ref["sha256"]:
            raise RoleHandshakePolicyError("handshake_manifest_drift")
        hasher.update(f"{ref['path']}:{sdg}\n".encode("utf-8"))
    if hasher.hexdigest() != trellis_pin["spec_context_sha256"]:
        raise RoleHandshakePolicyError("handshake_manifest_drift")


def verify_domain_role_binding(record: Mapping | None) -> None:
    """Consumer-side digest check for optional domain-role bindings on handshakes/receipts."""
    if not isinstance(record, Mapping):
        return
    binding = record.get("domain_role_binding")
    if not isinstance(binding, Mapping) or not binding:
        return
    from synodx.policy.config.domain_role_pack_policy import canonical_domain_role_binding_digest
    expected = record.get("domain_role_binding_digest")
    actual = canonical_domain_role_binding_digest(binding)
    if expected is not None and expected != actual:
        raise RoleHandshakePolicyError("domain_role_binding_digest_mismatch")
    if not binding.get("assigned_domain_role_id") or not binding.get("role_pack_sha256"):
        raise RoleHandshakePolicyError("domain_role_binding_incomplete")


def verify_disk_artifacts(project_root: Path, refs: list[dict]) -> list[dict]:
    for item in refs:
        raw = read_regular_project_file_bytes(project_root, item["path"], "invalid_artifact_ref_file")
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise RoleHandshakePolicyError("artifact_ref_sha256_mismatch", item["path"])
    return refs


def _read_bounded_evidence_with_path(root: Path, rt_dir: Path, raw_path: str, code: str) -> tuple[Path, bytes]:
    cand = Path(raw_path)
    target = cand if cand.is_absolute() else (root / cand)
    try:
        reject_reparse_chain(target)
    except ValueError as exc:
        raise RoleHandshakePolicyError(code) from exc
    if is_reparse_point(target) or not target.is_file():
        raise RoleHandshakePolicyError(code)
    resolved = target.resolve()
    if not (resolved.is_relative_to(root) or resolved.is_relative_to(rt_dir)):
        raise RoleHandshakePolicyError("review_receipt_outside_project")
    return resolved, resolved.read_bytes()


def _read_bounded_evidence_file(root: Path, rt_dir: Path, raw_path: str, code: str) -> bytes:
    return _read_bounded_evidence_with_path(root, rt_dir, raw_path, code)[1]


def _read_seat_wp_bundle(root: Path, rt_dir: Path, seat: Mapping) -> tuple[Path, bytes, Mapping, bytes]:
    wp_path = seat.get("wp_audit_receipt_path")
    if seat.get("exit_code") != 0 or not isinstance(wp_path, str) or not wp_path.strip():
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    wp_res, wp_raw = _read_bounded_evidence_with_path(root, rt_dir, wp_path.strip(), "invalid_wp_audit_receipt")
    try:
        wp_doc = json.loads(wp_raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RoleHandshakePolicyError("invalid_wp_audit_receipt") from exc
    if not isinstance(wp_doc, Mapping) or not isinstance(wp_doc.get("raw_receipt_path"), str):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    raw_bytes = _read_bounded_evidence_file(root, rt_dir, wp_doc["raw_receipt_path"].strip(), "invalid_raw_audit_output")
    return wp_res, wp_raw, wp_doc, raw_bytes


def _validate_seat_bundle(
    seat: Mapping, bundle: tuple[Path, bytes, Mapping, bytes], *, code_anchor: str,
    top_wp_id: str | None, top_slice_id: str | None, top_run_id: str | None, strict_mode: bool, is_advisory: bool,
) -> dict:
    role, (wp_res, wp_raw, wp_doc, raw_bytes) = str(seat.get("role") or "").strip(), bundle
    exp_wp_sha = seat.get("wp_receipt_sha256")
    if (strict_mode or "wp_receipt_sha256" in seat) and (not isinstance(exp_wp_sha, str) or hashlib.sha256(wp_raw).hexdigest() != exp_wp_sha.strip().lower()):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    pool, model, fam = str(seat.get("pool") or "").strip(), str(seat.get("model_id") or "").strip(), str(seat.get("family") or "").strip().lower()
    if not pool or not model or not fam:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    exp_disp = seat["dispatch_id"].strip() if isinstance(seat.get("dispatch_id"), str) and seat["dispatch_id"].strip() else None
    meta, err = validate_wp_receipt_payload(
        wp_doc, raw_text=raw_bytes.decode("utf-8", errors="strict"), raw_sha=hashlib.sha256(raw_bytes).hexdigest(),
        raw_len=len(raw_bytes), role=role, code_anchor=code_anchor, expected_pool=pool, expected_model=model,
        expected_family=fam, expected_profile_id=encode_model_key(pool, model),
        expected_wp_id=top_wp_id, expected_slice_id=top_slice_id, expected_dispatch_id=exp_disp,
        expected_wave_id=(working_tree_wave_id(top_run_id) if strict_mode and top_run_id else None),
        expected_logical_audit_id=(working_tree_logical_audit_id(top_run_id, role) if strict_mode and top_run_id else None),
        exec_seat=seat, dispatch_receipt=seat, strict_mode=strict_mode,
    )
    if err is not None or meta is None:
        code = "advisory_tier_invalid" if err == "advisory_tier_invalid" else ("review_receipt_tier_invalid" if err == "wp_receipt_tier_invalid" else "review_receipt_integrity_failed")
        raise RoleHandshakePolicyError(code)
    if str(seat.get("verdict") or "").strip().upper() != meta["verdict"] or ((is_passing_verdict_for_role(role, meta["verdict"]) or is_advisory) and seat.get("ok") is not True):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    return {"role": role, "pool": pool, "model": model, "family": fam, "verdict": meta["verdict"], "tier": meta["tier"],
            "tier_taxonomy_version": meta["tier_taxonomy_version"], "advisory_only": is_advisory, "voting_weight": 0 if is_advisory else 1, "wp_resolved": wp_res}


def _verify_strict_run_plan_files(
    root: Path, rt_dir: Path, effective: Mapping, data: Mapping,
    v_formal: Sequence[dict], v_adv: Sequence[dict], *, code_anchor: str, rec_scope: str,
) -> Mapping:
    top_wp, top_sl, top_run, rp_raw_path, rp_sha = data.get("wp_id"), data.get("slice_id"), data.get("run_id"), data.get("run_plan_path"), data.get("run_plan_sha256")
    if not all(isinstance(v, str) and v.strip() for v in (top_wp, top_sl, top_run, rp_raw_path, rp_sha)):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    rp_res, rp_bytes = _read_bounded_evidence_with_path(root, rt_dir, rp_raw_path.strip(), "review_receipt_integrity_failed")
    exp_dir = canonical_working_tree_run_dir(root, top_wp.strip(), run_id=top_run.strip()).resolve()
    if hashlib.sha256(rp_bytes).hexdigest() != rp_sha.strip().lower() or rp_res != (exp_dir / "run-plan.json").resolve():
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    for row in (*v_formal, *v_adv):
        if row["wp_resolved"] != canonical_working_tree_staging_paths(root, top_wp.strip(), row["role"], run_id=top_run.strip())[1].resolve():
            raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    try:
        run_plan = json.loads(rp_bytes.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed") from exc
    err = validate_run_plan_binding(effective, data, run_plan, [r["role"] for r in (*v_formal, *v_adv)], [r["role"] for r in v_formal], code_anchor=code_anchor, rec_scope=rec_scope)
    if err is not None:
        raise RoleHandshakePolicyError(err)
    return run_plan


def _partition_receipt_seats(seats: object) -> tuple[list[Mapping], list[Mapping], bool, bool]:
    if not isinstance(seats, Sequence) or isinstance(seats, (str, bytes)):
        raise RoleHandshakePolicyError("review_receipt_quorum_incomplete")
    disp_f, disp_a, seen, any_h, any_ah = [], [], set(), False, False
    for s in seats:
        kind, c_err = classify_seat_row(s)
        if c_err is not None or (role := str(s.get("role") or "").strip()) in seen:
            raise RoleHandshakePolicyError(c_err or "review_receipt_integrity_failed")
        seen.add(role)
        if s.get("status", "dispatched") == "hold":
            any_ah, any_h = (True, any_h) if kind == "advisory" else (any_ah, True)
        else:
            (disp_a if kind == "advisory" else disp_f).append(s)
    if not disp_f:
        raise RoleHandshakePolicyError("review_receipt_quorum_incomplete")
    return disp_f, disp_a, any_h, any_ah


def _resolve_receipt_scope_with_frozen_metric_sync(
    root: Path, effective: Mapping, data: Mapping, run_plan: Mapping | None,
    norm_rec_ws: Sequence[str], *, rec_scope: str, anchor: Mapping, strict_mode: bool,
) -> dict:
    keys = ("metric_sync_exempt_paths", "metric_sync_evidence")
    has_any = any(k in data for k in keys) or (isinstance(run_plan, Mapping) and any(k in run_plan for k in keys))
    if not has_any:
        return resolve_effective_review_scope(effective, requested_scope=rec_scope, raw_write_set=norm_rec_ws, project_root=root, allow_working_tree_metric_sync=False)
    if not strict_mode or not isinstance(run_plan, Mapping):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    rp_paths, rec_paths = run_plan.get("metric_sync_exempt_paths"), data.get("metric_sync_exempt_paths")
    rp_ev, rec_ev = run_plan.get("metric_sync_evidence"), data.get("metric_sync_evidence")
    if (not isinstance(rp_paths, list) or not rp_paths or not all(isinstance(p, str) and p.strip() for p in rp_paths)
            or rp_paths != sorted(set(rp_paths)) or rec_paths != rp_paths
            or not isinstance(rp_ev, Mapping) or not isinstance(rec_ev, Mapping)
            or set(rp_ev.keys()) != set(rp_paths) or dict(rp_ev) != dict(rec_ev)
            or not verify_metric_sync_evidence_live(root, rp_ev, anchor=anchor)):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    scope_res = resolve_effective_review_scope(effective, requested_scope=rec_scope, raw_write_set=norm_rec_ws, project_root=root, allow_working_tree_metric_sync=True)
    if scope_res.get("metric_sync_exempt_paths") != rp_paths or scope_res.get("metric_sync_evidence") != dict(rp_ev):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    return scope_res


def verify_review_receipt_file(project_root: Path, effective: Mapping, receipt_path_raw: str, expected_write_set: Sequence[str]) -> dict:
    """Verify working-tree-audit-receipt/1 seat evidence chain (supporting 1R, pass & rework receipts)."""
    root, rt_dir = project_root.resolve(), resolve_project_runtime_dir(project_root.resolve()).resolve()
    raw = _read_bounded_evidence_file(root, rt_dir, receipt_path_raw, "invalid_review_receipt_path")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RoleHandshakePolicyError("invalid_review_receipt_json") from exc
    if not isinstance(data, Mapping) or data.get("schema") != "working-tree-audit-receipt/1":
        raise RoleHandshakePolicyError("unsupported_review_receipt_schema")
    rec_root = data.get("project_root")
    if not isinstance(rec_root, str) or not rec_root.strip() or Path(rec_root).resolve() != root:
        raise RoleHandshakePolicyError("review_receipt_project_mismatch")
    rec_scope = data.get("review_scope") if data.get("review_scope") is not None else "major"
    anchor = data.get("working_tree_anchor") if isinstance(data.get("working_tree_anchor"), Mapping) else {}
    wt_sha, code_anchor = str(anchor.get("working_tree_sha256") or "").strip().lower(), str(anchor.get("code_anchor") or "").strip().lower()
    if not isinstance(rec_scope, str) or rec_scope not in VALID_REVIEW_SCOPES or len(wt_sha) != 64 or code_anchor != wt_sha[:40] or data.get("family_collision") is True or data.get("working_tree_drifted") is True:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    try:
        norm_rec_ws = normalize_writeset(anchor.get("write_set"))
    except ClaimConflictError as exc:
        raise RoleHandshakePolicyError("invalid_review_receipt_writeset") from exc
    if norm_rec_ws != normalize_writeset(expected_write_set):
        raise RoleHandshakePolicyError("review_receipt_writeset_mismatch")
    disp_f, disp_a, any_hold, any_adv_hold = _partition_receipt_seats(data.get("seats"))
    f_bundles = [(s, _read_seat_wp_bundle(root, rt_dir, s)) for s in disp_f]
    a_bundles = [(s, _read_seat_wp_bundle(root, rt_dir, s)) for s in disp_a]
    top_wp = data["wp_id"].strip() if isinstance(data.get("wp_id"), str) and data["wp_id"].strip() else None
    top_sl = data["slice_id"].strip() if isinstance(data.get("slice_id"), str) and data["slice_id"].strip() else None
    top_run = data["run_id"].strip() if isinstance(data.get("run_id"), str) and data["run_id"].strip() else None
    canon_rp = (canonical_working_tree_run_dir(root, top_wp, run_id=top_run) / "run-plan.json") if (top_wp and top_run) else None
    any_rp = bool((canon_rp is not None and (canon_rp.exists() or canon_rp.is_symlink())) or any((b[0].parent / "run-plan.json").exists() or (b[0].parent / "run-plan.json").is_symlink() for _, b in (*f_bundles, *a_bundles)))
    strict_mode = bool(rec_scope in ("routine", "milestone") or any(k in data for k in NEW_RECEIPT_ONLY_FIELDS) or any(any(k in s for k in NEW_SEAT_ONLY_FIELDS) for s in data["seats"]) or any(wp_doc_has_strict_run_markers(b[2]) for _, b in (*f_bundles, *a_bundles)) or any_rp)
    v_formal = [_validate_seat_bundle(s, b, code_anchor=code_anchor, top_wp_id=top_wp, top_slice_id=top_sl, top_run_id=top_run, strict_mode=strict_mode, is_advisory=False) for s, b in f_bundles]
    v_adv = [_validate_seat_bundle(s, b, code_anchor=code_anchor, top_wp_id=top_wp, top_slice_id=top_sl, top_run_id=top_run, strict_mode=strict_mode, is_advisory=True) for s, b in a_bundles]
    run_plan = _verify_strict_run_plan_files(root, rt_dir, effective, data, v_formal, v_adv, code_anchor=code_anchor, rec_scope=rec_scope) if strict_mode else None
    scope_res = _resolve_receipt_scope_with_frozen_metric_sync(root, effective, data, run_plan, norm_rec_ws, rec_scope=rec_scope, anchor=anchor, strict_mode=strict_mode)
    quorum_passed, q_err = evaluate_handshake_receipt_quorum(effective, data, v_formal, v_adv, scope_res=scope_res, run_plan=run_plan, strict_mode=strict_mode, any_hold=any_hold, any_adv_hold=any_adv_hold)
    if q_err is not None:
        raise RoleHandshakePolicyError(q_err)
    return {
        "receipt_sha256": hashlib.sha256(raw).hexdigest(), "all_passed": quorum_passed,
        "output_snapshot_sha256": wt_sha, "distinct_formal_families": sorted({r["family"] for r in v_formal}),
        "formal_seat_tuples": [(r["pool"], r["model"], r["family"]) for r in v_formal],
        "rejecting_seat_tuples": [(r["pool"], r["model"], r["family"]) for r in v_formal if r["verdict"] in _REJECT_VERDICTS],
    }


def _verify_frozen_plan_policy_binding(
    root: Path, rt_dir: Path, effective: Mapping, plan_id: str, expected_sha256: str, plan_rec: Mapping,
) -> None:
    from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest

    frozen_path = rt_dir / "plan-reviews" / plan_id / "frozen-plan.md"
    frozen_raw = _read_bounded_evidence_file(root, rt_dir, str(frozen_path), "blocked_by_plan_review")
    if hashlib.sha256(frozen_raw).hexdigest() != expected_sha256:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "frozen_plan_sha256_mismatch")
    text = frozen_raw.decode("utf-8", errors="replace")
    digest_lines = [
        ln.split(":", 1)[1].strip().lower()
        for ln in text.splitlines()[:8]
        if ln.strip().lower().startswith("effective_policy_digest:")
    ]
    expected_digest = compute_effective_governance_policy_digest(effective).lower()
    if len(digest_lines) != 1 or digest_lines[0] != expected_digest:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "plan_policy_digest_drift")
    from synodx.policy.plan_review.routine_review_scope_policy import plan_requires_r2_cross_review

    if plan_requires_r2_cross_review(plan_rec, effective, project_root=root):
        req_seats = set(plan_rec.get("required_seats") or ())
        r2_seats = {str(s.get("seat") or "") for s in (plan_rec.get("r2_submissions") or ()) if isinstance(s, Mapping)}
        if not req_seats or not req_seats.issubset(r2_seats):
            raise RoleHandshakePolicyError("blocked_by_plan_review", "plan_r2_cross_review_required")


def verify_handshake_plan_approval_gate(
    project_root: Path,
    effective: Mapping,
    *,
    kind: str,
    base_rev: str,
    tainted_families: Sequence[str],
    requested_write_set: Sequence[str] | None = None,
    plan_approval_receipt_path: str | Path | None = None,
    plan_id: str | None = None,
    expected_plan_sha256: str | None = None,
) -> dict | None:
    """Enforce plan-approval-receipt/1, canonical ledger, policy digest, and write_set before wp_delegation."""
    from synodx.orchestration.plan_review.automated_plan_review_runner import (
        default_plan_review_ledger_path,
    )
    from synodx.orchestration.plan_review.plan_cross_review_engine import (
        check_plan_approval_gate,
    )
    from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

    required = bool(effective.get("require_plan_review")) and kind == "wp_delegation"
    has_receipt = isinstance(plan_approval_receipt_path, (str, Path)) and bool(str(plan_approval_receipt_path).strip())
    if not required and not has_receipt:
        return None
    if not has_receipt:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "missing_plan_approval_receipt")
    root = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(root).resolve()
    raw_str = str(plan_approval_receipt_path).strip()
    raw_rec = _read_bounded_evidence_file(root, rt_dir, raw_str, "blocked_by_plan_review")
    cand = Path(raw_str)
    resolved_receipt = (cand if cand.is_absolute() else (root / cand)).resolve()
    from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import is_advisory_plan_receipt_bytes, load_advisory_plan_ledger, resolve_advisory_ledger_path
    is_adv = is_advisory_plan_receipt_bytes(raw_rec)
    target_ledger = resolve_advisory_ledger_path(root, None) if is_adv else default_plan_review_ledger_path(root)
    _read_bounded_evidence_file(root, rt_dir, str(target_ledger), "blocked_by_plan_review")
    from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope

    scope_req = resolve_minimum_required_review_scope(
        effective, requested_write_set,
        requested_scope=None if requested_write_set else "major", project_root=root,
    )
    from synodx.orchestration.plan_review.module_authorization import check_handshake
    module_anchor = {} if is_adv else check_handshake(root, plan_id, raw_rec, base_rev, requested_write_set)
    grant = module_anchor.get("module_grant")
    gate = check_plan_approval_gate(
        receipt_path=resolved_receipt, ledger_path=target_ledger, require_ledger=True,
        plan_id=plan_id, expected_plan_sha256=expected_plan_sha256,
        expected_base_commit=module_anchor["base_commit"] if grant else base_rev,
        expected_tainted_families=list(tainted_families), expected_review_scope=scope_req["effective_scope"],
        expected_audit_role_min_tiers=scope_req["effective_audit_role_min_tiers"],
        expected_require_r2=(scope_req["effective_cross_review_mode"] == "always"),
        expected_min_formal_seats=scope_req.get("plan_min_formal_seats", scope_req["min_formal_seats"]),
        expected_write_set=requested_write_set, effective_config=effective, project_root=root,
    )
    if gate.get("ok") is not True:
        raise RoleHandshakePolicyError("blocked_by_plan_review", str(gate.get("reason") or "plan_review_not_approved"))
    ledger_doc = load_advisory_plan_ledger(target_ledger) if is_adv else load_plan_review_ledger(target_ledger)
    plan_rec = (ledger_doc.get("plans") or {}).get(gate["plan_id"]) or {}
    if plan_rec.get("state") != "approved" or plan_rec.get("superseded_by") is not None or plan_rec.get("approval_receipt_digest") != gate["receipt_digest"]:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "plan_ledger_state_mismatch")
    _verify_frozen_plan_policy_binding(root, rt_dir, effective, gate["plan_id"], gate["plan_sha256"], plan_rec)
    approved_ws = (plan_rec.get("anchor") or {}).get("write_set")
    if requested_write_set and not grant:
        if not isinstance(approved_ws, list) or not approved_ws:
            raise RoleHandshakePolicyError("blocked_by_plan_review", "approved_plan_missing_write_set")
        allowed_norm = {p.casefold() for p in normalize_writeset(approved_ws)}
        req_norm = {p.casefold() for p in normalize_writeset(requested_write_set)}
        if not req_norm.issubset(allowed_norm):
            raise RoleHandshakePolicyError("blocked_by_plan_review", "write_set_outside_approved_plan")
    return {
        "plan_id": gate["plan_id"],
        "plan_sha256": gate["plan_sha256"],
        "base_commit": base_rev,
        "receipt_digest": gate["receipt_digest"],
    }
