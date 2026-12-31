"""Plan approval and policy context helpers for dispatch governance gate."""

import os
import re
from pathlib import Path

from synodx.policy.config.layered_config_manager import LayeredConfigError, compute_effective_governance_policy_digest, load_effective_config
from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate
from synodx.policy.routing.pool_gate_policy import PoolGatePolicyError, disabled_pools_from_policy
from synodx.interfaces.governance.gate_material_digest import _GateHooks
from synodx.interfaces.governance.gate_shortage_snapshot import _flag, _resolve_ref, _sha256
from synodx.interfaces.governance.gate_taint_and_bridge import _seat_entries, _seat_pools


def _check_plan_approval_receipt_impl(manifest, request_dir, repo_root, resolved_base, tainted,
                                      violations, *, require_plan_review=False, effective=None, hooks):
    if "plan_approval_receipt_path" not in manifest:
        if require_plan_review:
            _flag(violations, "blocked_by_plan_review", reason="missing_plan_approval_receipt")
        return
    plan_sha = manifest.get("plan_sha256")
    if not isinstance(plan_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha):
        _flag(violations, "blocked_by_plan_review", reason="missing_plan_sha256")
        return
    ledger_declared = manifest.get("plan_ledger_path")
    if not isinstance(ledger_declared, str) or not ledger_declared.strip():
        _flag(violations, "blocked_by_plan_review",
              reason="plan_ledger_missing_or_unverifiable")
        return
    resolved_ledger = _resolve_ref(request_dir, repo_root, ledger_declared)
    if resolved_ledger is None:
        _flag(violations, "blocked_by_plan_review",
              reason="plan_ledger_missing_or_unverifiable")
        return
    resolved = _resolve_ref(request_dir, repo_root, manifest.get("plan_approval_receipt_path"))
    expected_base = resolved_base if re.fullmatch(r"[0-9a-f]{40}", resolved_base or "") else None
    from synodx.interfaces.cli.dispatch_working_tree_scope import (
        resolve_expected_plan_review_policy,
        resolve_manifest_write_set,
    )
    declared_ws, scope_ws = resolve_manifest_write_set(manifest, violations, flag_fn=_flag)
    always_mode = isinstance(effective, dict) and effective.get("plan_cross_review_mode") == "always"
    if declared_ws is not None or require_plan_review or always_mode:
        expected_scope, expected_tiers, expected_require_r2, expected_min_seats = resolve_expected_plan_review_policy(
            effective, scope_ws, project_root=repo_root,
        )
    else:
        expected_scope, expected_tiers, expected_require_r2, expected_min_seats = (
            None, {"REVIEW": "tier_s1", "SUP": "tier_s1"}, None, None,
        )
    gate_result = check_plan_approval_gate(
        receipt_path=resolved, ledger_path=resolved_ledger, require_ledger=True,
        expected_plan_sha256=plan_sha, expected_base_commit=expected_base,
        expected_tainted_families=tainted, expected_review_scope=expected_scope,
        expected_audit_role_min_tiers=expected_tiers, expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_seats,
        expected_write_set=scope_ws, effective_config=effective, project_root=repo_root,
        allow_legacy_unbound_plan=(declared_ws is None),
    )
    if not gate_result.get("ok"):
        _flag(violations, "blocked_by_plan_review", reason=gate_result.get("reason"))

def _path_key(path):
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, ValueError):
        return os.path.normcase(os.path.normpath(str(path)))

def _ref_key(request_dir, repo_root, value):
    path = _resolve_ref(request_dir, repo_root, value)
    return _path_key(path) if path is not None else None

def _rel_evidence_path(path, request_dir):
    try:
        return Path(path).resolve().relative_to(Path(request_dir).resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)

def _entry_items(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if any(k in value for k in ("role", "audit_receipt_path", "wp_audit_receipt_path",
                                    "receipt_path", "covered_commits", "stage")):
            return [value]
        items = []
        for key, item in value.items():
            if isinstance(item, dict):
                merged = dict(item)
                if "role" not in merged and isinstance(key, str) and key.strip():
                    merged["role"] = key.strip()
                items.append(merged)
            elif isinstance(item, str):
                items.append({"role": str(key), "audit_receipt_path": item})
        return items
    return []

def _resolve_policy_path(repo_root, policy_path):
    if policy_path is None:
        return None
    path = Path(policy_path)
    if path.is_absolute() or path.exists():
        return path
    return Path(repo_root) / path

def _load_wp_policy_impl(repo_root, manifest, policy_path, global_config_path, violations, *, hooks):
    resolved = _resolve_policy_path(repo_root, policy_path)
    if policy_path is not None:
        try:
            policy_file_ok = resolved is not None and Path(resolved).is_file()
        except OSError:
            policy_file_ok = False
        if not policy_file_ok:
            _flag(violations, "effective_policy_invalid")
            _flag(violations, "governance_policy_unverifiable")
            return None, None, False, (2, 1)
    global_path = None if global_config_path is None else Path(global_config_path)
    try:
        view = load_effective_config(
            Path(repo_root), project_config_path=resolved,
            global_config_path=global_path)
    except (LayeredConfigError, OSError, ValueError, TypeError):
        _flag(violations, "effective_policy_invalid")
        _flag(violations, "governance_policy_unverifiable")
        return None, None, False, (2, 1)
    if policy_path is not None and not (
            isinstance(view, dict) and view.get("project_exists") is True):
        _flag(violations, "effective_policy_invalid")
        _flag(violations, "governance_policy_unverifiable")
        return None, None, False, (2, 1)
    try:
        digest = compute_effective_governance_policy_digest(view["effective"])
    except (LayeredConfigError, OSError, ValueError, TypeError):
        _flag(violations, "effective_policy_invalid")
        _flag(violations, "governance_policy_unverifiable")
        return view, None, False, (2, 1)
    if manifest.get("effective_policy_digest") != digest:
        _flag(violations, "effective_policy_drift")
    allowed = view["effective"].get("allowed_audit_granularities", ["slice"])
    if not isinstance(allowed, (list, tuple)) or "work_package" not in allowed:
        _flag(violations, "audit_granularity_not_authorized")
    r_min = view["effective"].get("quorum_min_reviewers")
    s_min = view["effective"].get("quorum_min_supervisors")
    if type(r_min) is not int or type(s_min) is not int or r_min < 2 or s_min < 1:
        _flag(violations, "invalid_quorum_policy",
              quorum_min_reviewers=r_min, quorum_min_supervisors=s_min)
        quorum = (2, 1)
    else:
        quorum = (r_min, s_min)
    allow_manual = view["effective"].get("allow_manual_audit_receipts") is True
    return view, digest, allow_manual, quorum

def _check_policy_tracked_impl(repo_root, policy_path, resolved_base, resolved_head, violations, *, view=None, hooks):
    root_resolved = Path(repo_root).resolve()
    candidates = []
    if isinstance(view, dict) and view.get("project_exists") is True:
        project_path = view.get("project_path")
        if isinstance(project_path, str) and project_path:
            candidates.append(Path(project_path))
    resolved = _resolve_policy_path(repo_root, policy_path)
    if resolved is not None:
        candidates.append(resolved)
    if policy_path is None:
        candidates.append(root_resolved / "coordination" / "project-config.json")
        candidates.append(root_resolved / ".synodx" / "project-config.json")
    seen: set[str] = set()
    for candidate in candidates:
        try:
            rel = candidate.resolve().relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            continue
        if rel in seen:
            continue
        seen.add(rel)
        if hooks.run_git(repo_root, ["ls-files", "--error-unmatch", "--", rel]) is None:
            continue
        diff = hooks.run_git(
            repo_root, ["diff", "--name-only", f"{resolved_base}..{resolved_head}", "--", rel])
        if diff is None or diff.strip():
            _flag(violations, "policy_modified_in_slice", path=rel)

def _plan_policy_values(text):
    values = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("- ") or line.startswith("* "):
            line = line[2:].strip()
        line = line.replace("**", "").replace("`", "").strip()
        match = re.match(r"^effective_policy_digest\s*:\s*(.*?)\s*$", line)
        if match:
            values.append(match.group(1))
    return values

def _check_plan_file_and_policy_impl(repo_root, request_dir, manifest, effective_digest, violations, *, hooks):
    plan_ref = manifest.get("plan_file_path")
    if not (isinstance(plan_ref, str) and plan_ref.strip()):
        _flag(violations, "plan_file_missing")
        return
    plan_path = _resolve_ref(request_dir, repo_root, plan_ref)
    if plan_path is None or not plan_path.is_file():
        _flag(violations, "plan_file_missing", path=plan_ref)
        return
    try:
        raw = plan_path.read_bytes()
    except OSError:
        _flag(violations, "plan_file_missing", path=plan_ref)
        return
    plan_sha = manifest.get("plan_sha256")
    if not (isinstance(plan_sha, str) and re.fullmatch(r"[0-9a-f]{64}", plan_sha)):
        _flag(violations, "blocked_by_plan_review", reason="missing_plan_sha256")
    else:
        actual = _sha256(raw)
        if actual != plan_sha:
            _flag(violations, "plan_file_digest_mismatch", expected=plan_sha, actual=actual)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _flag(violations, "plan_policy_digest_missing")
        return
    values = _plan_policy_values(text)
    if not values:
        _flag(violations, "plan_policy_digest_missing")
    elif len(values) > 1:
        _flag(violations, "plan_policy_digest_duplicate", count=len(values))
    elif effective_digest is not None and values[0] != effective_digest:
        _flag(violations, "plan_policy_digest_mismatch")

def _check_wp_plan_approval_impl(request_dir, repo_root, manifest, resolved_base, violations, *, effective=None, hooks):
    receipt_ref = manifest.get("plan_approval_receipt_path")
    if not (isinstance(receipt_ref, str) and receipt_ref.strip()):
        _flag(violations, "blocked_by_plan_review", reason="missing_plan_approval_receipt")
        return
    ledger_ref = manifest.get("plan_ledger_path")
    if not (isinstance(ledger_ref, str) and ledger_ref.strip()):
        _flag(violations, "blocked_by_plan_review", reason="plan_ledger_missing_or_unverifiable")
        return
    plan_sha = manifest.get("plan_sha256")
    if not (isinstance(plan_sha, str) and re.fullmatch(r"[0-9a-f]{64}", plan_sha)):
        _flag(violations, "blocked_by_plan_review", reason="missing_plan_sha256")
        return
    resolved_receipt = _resolve_ref(request_dir, repo_root, receipt_ref)
    resolved_ledger = _resolve_ref(request_dir, repo_root, ledger_ref)
    if resolved_ledger is None:
        _flag(violations, "blocked_by_plan_review", reason="plan_ledger_missing_or_unverifiable")
        return
    expected_base = resolved_base if re.fullmatch(r"[0-9a-f]{40}", resolved_base or "") else None
    from synodx.interfaces.cli.dispatch_working_tree_scope import (
        resolve_expected_plan_review_policy,
        resolve_manifest_write_set,
    )
    declared_ws, scope_ws = resolve_manifest_write_set(manifest, violations, flag_fn=_flag)
    expected_scope, expected_tiers, expected_require_r2, expected_min_seats = resolve_expected_plan_review_policy(
        effective, scope_ws, project_root=repo_root,
    )
    result = check_plan_approval_gate(
        receipt_path=resolved_receipt, ledger_path=resolved_ledger, require_ledger=True,
        expected_plan_sha256=plan_sha, expected_base_commit=expected_base,
        expected_review_scope=expected_scope, expected_audit_role_min_tiers=expected_tiers,
        expected_require_r2=expected_require_r2, expected_min_formal_seats=expected_min_seats,
        expected_write_set=scope_ws, effective_config=effective, project_root=repo_root,
        allow_legacy_unbound_plan=(declared_ws is None),
    )
    if not result.get("ok"):
        _flag(violations, "blocked_by_plan_review", reason=result.get("reason"))

def _manifest_disabled_pools(manifest):
    disabled = set()
    declared = manifest.get("disabled_pools")
    if isinstance(declared, dict):
        for pool, cfg in declared.items():
            if isinstance(pool, str) and pool.strip() and (
                    cfg is False or (isinstance(cfg, dict) and cfg.get("enabled") is False)):
                disabled.add(pool.strip())
    elif isinstance(declared, (list, tuple, set)):
        disabled |= {p.strip() for p in declared if isinstance(p, str) and p.strip()}
    return disabled

def _wp_disabled_pools(manifest, effective, known_pools=()):
    disabled = _manifest_disabled_pools(manifest)
    if isinstance(effective, dict):
        disabled |= set(disabled_pools_from_policy(
            effective, tuple(sorted({p for p in known_pools if isinstance(p, str) and p.strip()}))))
    return disabled

def _pools_from_seat_value(value):
    pools = set()
    for item in _entry_items(value):
        if isinstance(item, dict):
            pools.update(_seat_pools(item))
    return pools

def _pools_from_nested(obj):
    pools = set()
    if isinstance(obj, dict):
        pools.update(_seat_pools(obj))
        for value in obj.values():
            pools.update(_pools_from_nested(value))
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            pools.update(_pools_from_nested(value))
    return pools

def _observed_pools(manifest, receipts, audit_seats):
    pools = set()
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        for seat in _seat_entries([receipt]):
            pools.update(_seat_pools(seat))
        execution = receipt.get("execution")
        if isinstance(execution, dict) and isinstance(execution.get("executed_seat"), dict):
            pools.update(_seat_pools(execution["executed_seat"]))
        trace = receipt.get("escalation_trace")
        if isinstance(trace, (list, tuple)):
            pools.update(_pools_from_nested(trace))
    for seat in audit_seats or ():
        if isinstance(seat, dict):
            pools.update(_seat_pools(seat))
    wp_map = manifest.get("work_packages")
    if isinstance(wp_map, dict):
        for cfg in wp_map.values():
            if isinstance(cfg, dict):
                for key in ("audit_seats", "wp_audit_seats", "process_supervision",
                            "advisory_audit_seats"):
                    pools.update(_pools_from_seat_value(cfg.get(key)))
    pools.update(_pools_from_seat_value(manifest.get("integration_audit_seats")))
    pools.update(_pools_from_seat_value(manifest.get("advisory_audit_seats")))
    return {p for p in pools if p and p != "unknown"}

def _check_wp_disabled_pools(policy_ctx, manifest, receipts, audit_seats, violations):
    observed = _observed_pools(manifest, receipts, audit_seats)
    try:
        disabled = _wp_disabled_pools(manifest, policy_ctx.get("effective"), observed)
    except (PoolGatePolicyError, ValueError, TypeError, KeyError):
        _flag(violations, "effective_policy_invalid")
        disabled = _manifest_disabled_pools(manifest)
    hits = sorted(observed & disabled)
    if hits:
        _flag(violations, "disabled_pool_used", pools=hits)

def _prepare_wp_context_impl(repo_root, request_dir, manifest, policy_path, violations,
                             resolved_base, resolved_head, global_config_path, *, hooks):
    view, digest, allow_manual, quorum = _load_wp_policy_impl(
        repo_root, manifest, policy_path, global_config_path, violations, hooks=hooks)
    _check_policy_tracked_impl(repo_root, policy_path, resolved_base, resolved_head, violations, view=view, hooks=hooks)
    _check_plan_file_and_policy_impl(repo_root, request_dir, manifest, digest, violations, hooks=hooks)
    effective = view["effective"] if isinstance(view, dict) and isinstance(view.get("effective"), dict) else None
    _check_wp_plan_approval_impl(request_dir, repo_root, manifest, resolved_base, violations, effective=effective, hooks=hooks)
    try:
        disabled = _wp_disabled_pools(manifest, effective, _observed_pools(manifest, (), ()))
    except (PoolGatePolicyError, ValueError, TypeError, KeyError):
        _flag(violations, "effective_policy_invalid")
        disabled = _manifest_disabled_pools(manifest)
    return {
        "effective_digest": digest, "allow_manual": allow_manual, "quorum": quorum,
        "effective": effective, "disabled_pools": disabled,
    }
