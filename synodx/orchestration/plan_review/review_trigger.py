"""Route approved work by metadata before any new review, probe or seat selection."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re

from synodx.orchestration.plan_review.plan_lineage import INHERITANCE_CRITERION, verify_plan_lineage
from synodx.orchestration.plan_review.module_authorization import has_scope, module_anchor, module_lineage
from synodx.orchestration.plan_review.plan_review_gate_checker import check_plan_approval_gate
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

HIGH_RISK_TRAITS = frozenset({
    "architecture", "architectural", "cross_cutting", "security", "core_architecture",
    "high_risk_contract", "governance", "core_gate", "protocol",
})
WORK_KINDS = ("architecture_change", "implementation", "milestone", "final_lookback")
FIELDS = ("kind", "task_id", "stage_id", "wp_id", "parent_plan_id", "parent_plan_sha256",
          "base_commit", "risk_flags")
LEVEL = {"routine": "L1", "milestone": "L2", "major": "L3"}


def _hold(code, **detail):
    return {"ok": False, "approved": False, "state": "hold", "code": code,
            "new_plan_review": False, **detail}


def missing_review_metadata():
    return _hold("review_metadata_required", supported_kinds=list(WORK_KINDS))


def _invalid_metadata(meta):
    if not isinstance(meta, Mapping) or set(meta) - set(FIELDS):
        return "invalid_review_metadata"
    if meta.get("kind") not in WORK_KINDS:
        return "invalid_work_kind"
    flags = meta.get("risk_flags", [])
    if not isinstance(flags, list) or any(not isinstance(x, str) or not x.strip() for x in flags):
        return "invalid_risk_flags"
    for k, v in meta.items():
        if k != "risk_flags" and (not isinstance(v, str) or not v.strip() or v != v.strip()):
            return "invalid_review_metadata"
    if meta["kind"] == "architecture_change":
        return None
    missing = [k for k in FIELDS[:-1] if k not in meta]
    if missing:
        return "missing_" + missing[0]
    if not re.fullmatch("[a-f0-9]{40}", meta["base_commit"]):
        return "invalid_base_commit"
    if not re.fullmatch("[a-f0-9]{64}", meta["parent_plan_sha256"]):
        return "invalid_parent_plan_sha256"
    return None


def inherits_children(anchor):
    return bool(anchor.get("module_grant")) or INHERITANCE_CRITERION in (anchor.get("acceptance_criteria") or ())


def plan_owner_task_id_from_record(rec, pid: str) -> str:
    if isinstance(rec, Mapping):
        tid = rec.get("task_id")
        if isinstance(tid, str) and tid.strip():
            return tid.strip()
        anchor = rec.get("anchor")
        if isinstance(anchor, Mapping):
            atid = anchor.get("task_id")
            if isinstance(atid, str) and atid.strip():
                return atid.strip()
    return pid


def plan_owner_task_id(root, pid: str) -> str:
    """Resolve the authoritative task_id owning ``pid`` (defaults to ``pid`` when unstamped)."""
    from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
    ledger = default_plan_review_ledger_path(root)
    if not ledger.is_file():
        return pid
    rec = load_plan_review_ledger(ledger)["plans"].get(pid)
    return plan_owner_task_id_from_record(rec, pid)


def parent_anchor(root, pid):
    """Read the original immutable baseline. Gate checks still run on each use."""
    from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
    ledger = default_plan_review_ledger_path(root)
    if not ledger.is_file():
        return {}
    rec = load_plan_review_ledger(ledger)["plans"].get(pid) or {}
    if has_scope(root, rec):
        return module_anchor(root, rec, load_effective_config(root)["effective"])
    return rec.get("anchor") or {}


def _parent_gate(root, effective, meta, paths):
    from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
    ledger = default_plan_review_ledger_path(root)
    pid = meta["parent_plan_id"]
    if not ledger.is_file():
        return _hold("plan_ledger_missing_or_unverifiable")
    rec = load_plan_review_ledger(ledger)["plans"].get(pid)
    if not rec:
        return _hold("parent_plan_missing")
    anchor = module_anchor(root, rec, effective)
    if anchor.get("plan_sha256") != meta["parent_plan_sha256"] or anchor.get("base_commit") != meta["base_commit"]:
        return _hold("parent_anchor_mismatch")
    if inherits_children(anchor) and meta["task_id"] != plan_owner_task_id_from_record(rec, pid):
        return _hold("parent_task_mismatch", field="task_id")
    if rec.get("state") in ("r1_blind", "r2_cross"):
        from synodx.orchestration.plan_review.plan_review_recovery import review_is_running
        if review_is_running(root, pid):
            return _hold("parent_review_running", phase=rec["state"])
        phase = rec["state"]
        key = "r1_submissions" if phase == "r1_blind" else "r2_submissions"
        done = {x["seat"] for x in rec.get(key, [])}
        return _hold("resume_missing_only", phase=phase,
                     missing_seats=[r for r in rec["required_seats"] if r not in done])
    if rec.get("state") != "approved" or rec.get("superseded_by"):
        return _hold("parent_plan_not_approved", parent_state=rec.get("state"))
    gate = check_plan_approval_gate(
        project_root=root, effective_config=effective, ledger_path=ledger, require_ledger=True,
        plan_id=pid, expected_plan_sha256=meta["parent_plan_sha256"],
        expected_base_commit=meta["base_commit"], expected_review_scope="major",
        expected_require_r2=True, expected_write_set=paths,
    )
    if not gate.get("ok"):
        return gate
    if anchor.get("module_grant"):
        try:
            lineage = module_lineage(root, anchor["module_grant"], paths)
        except ValueError as exc:
            return _hold(str(exc))
    else:
        lineage = verify_plan_lineage(root, anchor, paths, read_only=meta["kind"] in ("milestone", "final_lookback"))
    if not lineage.get("ok"):
        return _hold(lineage["code"])
    return dict(gate, lineage=lineage)


def route_work(root, effective, metadata, paths, *, core_gate_files=None, requested_scope=None,
               task_trait=None, wp_id=None, parent_id=None, anchor_digest=None):
    """Return a routing decision only. A decision never signs an approval or authorizes a write."""
    if reason := _invalid_metadata(metadata):
        return _hold(reason)
    kind = metadata["kind"]
    if kind == "architecture_change":
        return _hold("architecture_review_required")
    for value, field in ((wp_id, "wp_id"), (parent_id, "parent_plan_id"),
                         (anchor_digest, "parent_plan_sha256")):
        if value is not None and value != metadata[field]:
            return _hold("metadata_binding_mismatch", field=field)
    if metadata.get("risk_flags") or str(task_trait or "").strip().lower() in HIGH_RISK_TRAITS:
        return _hold("architecture_review_required", reason="risk_boundary")
    if not isinstance(paths, (list, tuple)) or not paths:
        return _hold("write_set_required")
    desired = "milestone" if kind == "milestone" else None
    if requested_scope == "major" and kind != "final_lookback":
        return _hold("explicit_major_scope_conflict")
    from synodx.policy.plan_review.plan_shortage import COST_GUARDED_TIER_POLICIES
    r_pol = effective.get("routine_package_review_policy") or {}
    l1_guarded = r_pol.get("prevent_routine_s1_spillover") is True or r_pol.get("l1_tier_policy") in COST_GUARDED_TIER_POLICIES
    if requested_scope == "milestone" and not (kind == "implementation" and l1_guarded):
        desired = "milestone"
    if requested_scope not in (None, "routine", "milestone", "major"):
        return _hold("invalid_review_scope")
    scope = resolve_minimum_required_review_scope(
        effective, paths, requested_scope=desired, project_root=root, core_gate_files=core_gate_files)
    if scope["effective_scope"] == "major" and scope.get("escalation_reason") not in (
            "touches_protected_path", "touches_core_gate_file", "write_set_exceeds_milestone_limit"):
        return _hold("scope_requires_resolution", reason=scope.get("escalation_reason"))
    try:
        gate = _parent_gate(root, effective, metadata, paths)
    except (OSError, ValueError, RuntimeError):
        return _hold("parent_plan_unverifiable")
    if not gate.get("ok"):
        if gate.get("state") == "hold":
            return gate
        return _hold("parent_plan_rejected", reason=gate.get("reason") or gate.get("code"))
    level = "major" if kind == "final_lookback" else scope["effective_scope"]
    action = {"implementation": "dispatch", "milestone": "review_milestone",
              "final_lookback": "final_lookback"}[kind]
    if level == "major":
        scope = resolve_minimum_required_review_scope(
            effective, paths, requested_scope="major", project_root=root, core_gate_files=core_gate_files)
    binding = dict(metadata, write_set=sorted(scope.get("normalized_write_set") or paths),
                   project_id=effective.get("project_id"), review_scope=level,
                   lineage=gate["lineage"], receipt_digest=gate["receipt_digest"])
    return {"ok": True, "approved": False, "new_plan_review": False, "state": "routed",
            "code": "parent_approval_reused", "action": action, "review_scope": level,
            "review_level": LEVEL[level], "deterministic_gate": "L0", "review_metadata": dict(metadata),
            "lineage": gate["lineage"], "execution_head": gate["lineage"]["execution_head"],
            "review_depth": scope.get("review_depth", "deep"),
            "formal_seat_floor": scope.get("code_min_formal_seats", scope.get("min_formal_seats")),
            "role_min_tiers": scope.get("effective_audit_role_min_tiers"),
            "parent_receipt_digest": gate.get("receipt_digest"), "routing_digest": canonical_digest(binding)}


def route_plan_request(root, metadata, paths, *, core_gate_files, global_config_path, project_config_path):
    if reason := _invalid_metadata(metadata):
        return _hold(reason)
    if metadata["kind"] == "architecture_change":
        return None
    cfg = load_effective_config(Path(root), global_config_path=global_config_path,
                                project_config_path=project_config_path)["effective"]
    return route_work(root, cfg, metadata, paths, core_gate_files=core_gate_files)
