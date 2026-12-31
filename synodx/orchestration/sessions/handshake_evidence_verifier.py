"""Layer 4: On-disk regular-file evidence verifier for Trellis pins, artifacts, and audit receipts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.quorum.role_handshake_policy import (
    RoleHandshakePolicyError,
    validate_revision_anchor,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_rel_path,
    normalize_writeset,
)

_PASS_VERDICTS = frozenset({"PASS", "SUPPORT"})
_REJECT_VERDICTS = frozenset({"CHANGES_REQUESTED", "BLOCK"})
_VALID_SEAT_VERDICTS = _PASS_VERDICTS | _REJECT_VERDICTS


def resolve_live_git_head(project_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            check=False, capture_output=True, text=True, timeout=5,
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


def _read_bounded_evidence_file(root: Path, rt_dir: Path, raw_path: str, code: str) -> bytes:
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
    return resolved.read_bytes()


def _verify_formal_seat_evidence(
    root: Path, rt_dir: Path, seat: Mapping, code_anchor: str,
) -> tuple[str, str, str, str, str]:
    role = str(seat.get("role") or "").strip()
    verdict = str(seat.get("verdict") or "").strip().upper()
    wp_path = seat.get("wp_audit_receipt_path")
    if (seat.get("exit_code") != 0 or verdict not in _VALID_SEAT_VERDICTS
            or not isinstance(wp_path, str) or not wp_path.strip()):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    if verdict in _PASS_VERDICTS and seat.get("ok") is not True:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    wp_raw = _read_bounded_evidence_file(root, rt_dir, wp_path.strip(), "invalid_wp_audit_receipt")
    try:
        wp_doc = json.loads(wp_raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RoleHandshakePolicyError("invalid_wp_audit_receipt") from exc
    wp_seat = wp_doc.get("seat") if isinstance(wp_doc, Mapping) else None
    raw_rel, raw_sha = (wp_doc or {}).get("raw_receipt_path"), (wp_doc or {}).get("raw_receipt_sha256")
    if (not isinstance(wp_seat, Mapping) or wp_doc.get("schema") != "wp-audit-receipt/1"
            or wp_doc.get("code_anchor_commit") != code_anchor
            or str(wp_doc.get("verdict") or "").strip().upper() != verdict
            or wp_seat.get("role") != role or wp_seat.get("pool") != seat.get("pool")
            or wp_seat.get("model_id") != seat.get("model_id")
            or wp_seat.get("family") != seat.get("family")
            or not isinstance(raw_rel, str) or not isinstance(raw_sha, str)):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    raw_bytes = _read_bounded_evidence_file(root, rt_dir, raw_rel.strip(), "invalid_raw_audit_output")
    if hashlib.sha256(raw_bytes).hexdigest() != raw_sha.strip().lower():
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    fam = str(wp_seat.get("family") or "").strip().lower()
    pool, model = str(wp_seat.get("pool") or "").strip(), str(wp_seat.get("model_id") or "").strip()
    if not fam or fam == "unknown" or not pool or not model:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    return role, pool, model, fam, verdict


def verify_review_receipt_file(
    project_root: Path, effective: Mapping, receipt_path_raw: str,
    expected_write_set: Sequence[str],
) -> dict:
    """Verify working-tree-audit-receipt/1 seat evidence chain (supporting pass & rework receipts)."""
    root = project_root.resolve()
    rt_dir = resolve_project_runtime_dir(root).resolve()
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
    anchor = data.get("working_tree_anchor") if isinstance(data.get("working_tree_anchor"), Mapping) else {}
    wt_sha = str(anchor.get("working_tree_sha256") or "").strip().lower()
    code_anchor = str(anchor.get("code_anchor") or "").strip().lower()
    if len(wt_sha) != 64 or code_anchor != wt_sha[:40]:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    try:
        norm_rec_ws = normalize_writeset(anchor.get("write_set"))
    except ClaimConflictError as exc:
        raise RoleHandshakePolicyError("invalid_review_receipt_writeset") from exc
    if norm_rec_ws != normalize_writeset(expected_write_set):
        raise RoleHandshakePolicyError("review_receipt_writeset_mismatch")
    if data.get("family_collision") is True or data.get("working_tree_drifted") is True:
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    seats = data.get("seats")
    if not isinstance(seats, Sequence) or isinstance(seats, (str, bytes)):
        raise RoleHandshakePolicyError("review_receipt_quorum_incomplete")
    dispatched_formal = [
        s for s in seats
        if isinstance(s, Mapping) and s.get("advisory_only") is not True
        and int(s.get("voting_weight", 1) or 0) > 0
        and not ADVISORY_ROLE_RE.fullmatch(str(s.get("role") or ""))
        and s.get("status", "dispatched") != "hold"
    ]
    if not dispatched_formal:
        raise RoleHandshakePolicyError("review_receipt_quorum_incomplete")
    verified = [_verify_formal_seat_evidence(root, rt_dir, s, code_anchor) for s in dispatched_formal]
    roles, fams = [t[0] for t in verified], [t[3] for t in verified]
    if len(set(roles)) != len(roles) or len(set(fams)) != len(fams):
        raise RoleHandshakePolicyError("review_receipt_integrity_failed")
    strategy = str(effective.get("audit_quorum_shortage_strategy") or "hold").strip()
    min_rev = int(effective.get("quorum_min_reviewers", 2) if strategy == "hold" else effective.get("quorum_shortage_min_reviewers", 1))
    min_sup = int(effective.get("quorum_min_supervisors", 1) if strategy == "hold" else effective.get("quorum_shortage_min_supervisors", 1))
    rev_pass = sum(1 for t in verified if t[0].upper().startswith("REVIEW") and t[4] in _PASS_VERDICTS)
    sup_pass = sum(1 for t in verified if t[0].upper().startswith("SUP") and t[4] in _PASS_VERDICTS)
    any_hold = any(
        isinstance(s, Mapping) and s.get("advisory_only") is not True
        and not ADVISORY_ROLE_RE.fullmatch(str(s.get("role") or ""))
        and s.get("status") == "hold"
        for s in seats
    )
    all_formal_pass = all(t[4] in _PASS_VERDICTS for t in verified) and not any_hold
    quorum_passed = bool(data.get("all_passed") is True and all_formal_pass and rev_pass >= min_rev and sup_pass >= min_sup)
    if data.get("all_passed") is True and not quorum_passed:
        raise RoleHandshakePolicyError("review_receipt_quorum_incomplete")
    return {
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "all_passed": quorum_passed,
        "output_snapshot_sha256": wt_sha,
        "distinct_formal_families": sorted(set(fams)),
        "formal_seat_tuples": [(t[1], t[2], t[3]) for t in verified],
        "rejecting_seat_tuples": [(t[1], t[2], t[3]) for t in verified if t[4] in _REJECT_VERDICTS],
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
    _read_bounded_evidence_file(root, rt_dir, raw_str, "blocked_by_plan_review")
    cand = Path(raw_str)
    resolved_receipt = (cand if cand.is_absolute() else (root / cand)).resolve()
    target_ledger = default_plan_review_ledger_path(root)
    _read_bounded_evidence_file(root, rt_dir, str(target_ledger), "blocked_by_plan_review")
    from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope

    scope_req = resolve_minimum_required_review_scope(
        effective,
        requested_write_set,
        requested_scope=None if requested_write_set else "major",
        project_root=root,
    )
    gate = check_plan_approval_gate(
        receipt_path=resolved_receipt,
        ledger_path=target_ledger,
        require_ledger=True,
        plan_id=plan_id,
        expected_plan_sha256=expected_plan_sha256,
        expected_base_commit=base_rev,
        expected_tainted_families=list(tainted_families),
        expected_review_scope=scope_req["effective_scope"],
        expected_audit_role_min_tiers=scope_req["effective_audit_role_min_tiers"],
        expected_require_r2=(scope_req["effective_cross_review_mode"] == "always"),
        expected_min_formal_seats=scope_req["min_formal_seats"],
        expected_write_set=requested_write_set,
        effective_config=effective,
        project_root=root,
    )
    if gate.get("ok") is not True:
        raise RoleHandshakePolicyError(
            "blocked_by_plan_review", str(gate.get("reason") or "plan_review_not_approved")
        )
    ledger_doc = load_plan_review_ledger(target_ledger)
    plan_rec = (ledger_doc.get("plans") or {}).get(gate["plan_id"]) or {}
    if plan_rec.get("state") != "approved" or plan_rec.get("approval_receipt_digest") != gate["receipt_digest"]:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "plan_ledger_state_mismatch")
    _verify_frozen_plan_policy_binding(root, rt_dir, effective, gate["plan_id"], gate["plan_sha256"], plan_rec)
    approved_ws = (plan_rec.get("anchor") or {}).get("write_set")
    if requested_write_set:
        if not isinstance(approved_ws, list) or not approved_ws:
            raise RoleHandshakePolicyError("blocked_by_plan_review", "approved_plan_missing_write_set")
        allowed_norm = {p.casefold() for p in normalize_writeset(approved_ws)}
        req_norm = {p.casefold() for p in normalize_writeset(requested_write_set)}
        if not req_norm.issubset(allowed_norm):
            raise RoleHandshakePolicyError("blocked_by_plan_review", "write_set_outside_approved_plan")
    return {
        "plan_id": gate["plan_id"],
        "plan_sha256": gate["plan_sha256"],
        "base_commit": gate["base_commit"],
        "receipt_digest": gate["receipt_digest"],
    }
