"""Owner-confirmed module permissions for one approved architecture.

The signed scope is separate from sealed votes. Model proposals never carry authority.
"""
from __future__ import annotations

from pathlib import Path
import re

from synodx.orchestration.plan_review import plan_lineage as lineage
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest, load_effective_config,
)
from synodx.policy.config.owner_elevation_guard import sign_module_authorization, verify_module_authorization
from synodx.storage.ledgers.store_locked_json import canonical_digest, locked_file
from synodx.storage.ledgers.store_plan_cross_review import (
    load_plan_review_ledger, mutate_plan_review_ledger,
)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _rules(modules):
    _require(type(modules) is list and 0 < len(modules) <= 64, "invalid_modules")
    seen = set()
    for rule in modules:
        _require(type(rule) is dict and set(rule) == {"root", "extensions", "permissions"},
                 "invalid_module_fields")
        prefix = rule["root"]
        _require(lineage._normalize_rel_path(prefix) and not prefix.startswith(".")
                 and not any(p.startswith(".") for p in prefix.split("/")), "invalid_module_root")
        folded = prefix.casefold() + "/"
        _require(not any(p.startswith(folded) or folded.startswith(p) for p in seen), "overlapping_modules")
        seen.add(folded)
        extensions = rule["extensions"]
        _require(type(extensions) is list and extensions and all(
            isinstance(e, str) and re.fullmatch(r"\.[a-z0-9_-]+", e) for e in extensions),
            "invalid_module_extensions")
        permissions = rule["permissions"]
        _require(type(permissions) is list and permissions in (["write"], ["write", "delete"]),
                 "invalid_module_permissions")
    return modules


def covers(modules, path, operation="write"):
    if not lineage._normalize_rel_path(path) or any(p.startswith(".") for p in path.split("/")):
        return False
    if Path(path).name.casefold() in ("agents.md", "claude.md"):
        return False
    return any(path.startswith(rule["root"] + "/") and Path(path).suffix in rule["extensions"]
               and operation in rule["permissions"] for rule in modules)


def _ledger(root):
    from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
    return default_plan_review_ledger_path(root)


def publication_lock(root):
    """Keep revocation and publish serial; do not lock during a model call."""
    return locked_file(_ledger(root).with_name("module-authorization"), timeout_sec=60,
                       lock_error_factory=lambda: ValueError("module_publication_busy"))


def _owner_pin(root, pid):
    from synodx.policy.config.owner_elevation_guard import default_owner_key_path, resolve_mode_auth_binding_target
    from synodx.runtime.paths import reject_reparse_chain, win_long_path
    identity = canonical_digest([resolve_mode_auth_binding_target(root), pid])
    path = default_owner_key_path().parent / "module-authorizations" / (identity + ".json")
    path = Path(win_long_path(path))
    reject_reparse_chain(path)
    return path


def has_scope(root, record):
    if "module_authorizations" in record:
        return True
    pid = record.get("plan_id")
    return bool(root and pid and _owner_pin(root, pid).exists())


def _check_pin(root, pid, grant, *, advance=None):
    from synodx.storage.ledgers.store_locked_json import atomic_write_json
    import json
    path = _owner_pin(root, pid)
    def marker(item):
        return {"version": item["version"], "digest": canonical_digest(item)} if item else None
    current = json.loads(path.read_bytes()) if path.exists() else None
    if advance is not None and current == marker(advance):
        return
    _require(current == marker(grant), "module_grant_rollback")
    if advance is not None:
        atomic_write_json(path, marker(advance))
        _require(json.loads(path.read_bytes()) == marker(advance), "module_grant_pin_failed")


def current_grant(root, record, effective):
    history = record.get("module_authorizations")
    if history is None and "module_authorizations" not in record:
        _require(not has_scope(root, record), "module_grant_rollback")
        return None
    _require(isinstance(history, list) and history, "invalid_module_history")
    grant = verify_module_authorization(root, history[-1])
    anchor = record["anchor"]
    _check_pin(root, anchor["plan_id"], grant)
    _require(grant["version"] == len(history) and grant["plan_id"] == anchor["plan_id"]
             and grant["anchor_digest"] == canonical_digest(anchor)
             and grant["receipt_digest"] == record["approval_receipt_digest"]
             and grant["project_id"] == effective["project_id"], "module_binding_mismatch")
    _require(grant["policy"] == compute_effective_governance_policy_digest(effective),
             "module_policy_changed")
    _require(grant["modules"], "module_authorization_revoked")
    _rules(grant["modules"])
    return grant


def module_anchor(root, record, effective):
    anchor = record.get("anchor") or {}
    if not has_scope(root, record):
        return anchor
    return dict(anchor, module_grant=current_grant(root, record, effective))


def authorize_package(root, record, effective, paths):
    try:
        module_lineage(root, current_grant(root, record, effective), paths)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return str(exc) if isinstance(exc, ValueError) else "module_binding_unverifiable"
    return None


def _head(root):
    try:
        lineage._check_repository(root)
        return lineage._resolve_commit(root, "HEAD", "head_unresolved")
    except lineage._Reject as exc:
        raise ValueError(exc.code) from None


def _approve_parent(root, effective, pid, digest):
    from synodx.orchestration.plan_review.plan_review_gate_checker import check_plan_approval_gate
    from synodx.orchestration.sessions.handshake_evidence_verifier import _verify_frozen_plan_policy_binding
    from synodx.runtime.paths import resolve_project_runtime_dir
    ledger = _ledger(root)
    check = check_plan_approval_gate(
        project_root=root, effective_config=effective, ledger_path=ledger, require_ledger=True,
        plan_id=pid, expected_plan_sha256=digest, expected_review_scope="major", expected_require_r2=True,
    )
    _require(check.get("ok") is True, check.get("reason") or "parent_not_approved")
    record = load_plan_review_ledger(ledger)["plans"][pid]
    _require(record.get("review_scope") == "major", "module_scope_requires_architecture")
    _verify_frozen_plan_policy_binding(root, resolve_project_runtime_dir(root), effective, pid, digest, record)
    return record


def authorize_modules(root, pid, spec):
    """Local owner CAS. The audit receipt and its frozen inputs remain byte-for-byte unchanged."""
    root = Path(root).resolve()
    _require((root / ".git").is_dir(), "module_owner_primary_checkout_required")
    fields = {"plan_sha256", "expected_head", "previous_grant", "modules", "revision_scope", "usage_scope"}
    _require(isinstance(spec, dict) and set(spec) == fields, "invalid_module_authorization")
    _require(spec["revision_scope"] in ("exact_head", "linear"), "invalid_revision_scope")
    _require(spec["usage_scope"] in ("single_integration", "multiple_integrations"), "invalid_usage_scope")
    _require(isinstance(pid, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid), "invalid_plan_id")
    _require(isinstance(spec["plan_sha256"], str) and re.fullmatch("[a-f0-9]{64}", spec["plan_sha256"]),
             "invalid_parent_digest")
    cfg = load_effective_config(root)["effective"]
    _require(cfg.get("mode") == "active", "project_observe_only")
    _require(_head(root) == spec["expected_head"], "module_head_changed")
    parent = _approve_parent(root, cfg, pid, spec["plan_sha256"])
    if spec["modules"]:
        try:
            lineage._walk_lineage(root, parent["anchor"]["base_commit"], spec["expected_head"])
        except lineage._Reject as exc:
            raise ValueError(exc.code) from None
    if spec["modules"] != []:
        for rule in _rules(spec["modules"]):
            try:
                lineage._check_fs_path(root, rule["root"] + "/scope-check")
            except lineage._Reject as exc:
                raise ValueError(exc.code) from None
    else:
        _require(parent.get("module_authorizations"), "no_module_grant_to_revoke")
    payload = dict(plan_id=pid, project_id=cfg["project_id"], anchor_digest=canonical_digest(parent["anchor"]),
                   receipt_digest=parent["approval_receipt_digest"], policy=compute_effective_governance_policy_digest(cfg),
                   **spec)

    def install(ledger):
        record = ledger["plans"][pid]
        _require(record.get("state") == "approved" and not record.get("superseded_by")
                 and record["approval_receipt_digest"] == payload["receipt_digest"]
                 and canonical_digest(record["anchor"]) == payload["anchor_digest"], "module_parent_changed")
        history = record.setdefault("module_authorizations", [])
        prior = verify_module_authorization(root, history[-1]) if history else None
        if prior and prior == dict(payload, version=len(history)):
            _check_pin(root, pid, None, advance=prior)
            return prior
        _require(spec["previous_grant"] == (canonical_digest(prior) if prior else None), "module_grant_changed")
        _require(_head(root) == spec["expected_head"], "module_head_changed")
        grant = dict(payload, version=len(history) + 1)
        history.append(sign_module_authorization(root, grant))
        # Fail closed between stores. Only the same owner request can finish an interrupted grant.
        _check_pin(root, pid, prior, advance=grant)
        return grant

    with publication_lock(root):
        _, grant = mutate_plan_review_ledger(_ledger(root), install)
    return dict(ok=True, plan_id=pid, version=grant["version"], grant_digest=canonical_digest(grant),
                head=grant["expected_head"], modules=grant["modules"], revoked=not grant["modules"],
                revision_scope=grant["revision_scope"], usage_scope=grant["usage_scope"])


def check_paths(root, grant, paths, *, deletes=()):
    """Check requested concrete file names and the actual operation, never a directory claim."""
    root = Path(root).resolve()
    try:
        names = lineage._normalize_path_list(paths, container_code="invalid_module_write_set")
        _require(set(deletes).issubset(names), "module_delete_outside_package")
        for rel in names:
            _require(not any((parent / ".git").exists() for parent in (root / rel).parents
                             if parent != root and parent.is_relative_to(root)), "nested_repository_forbidden")
            _require(covers(grant["modules"], rel), "module_scope_exceeded")
            _require(rel not in deletes or covers(grant["modules"], rel, "delete"), "module_delete_forbidden")
            lineage._check_fs_path(root, rel)
            if (root / rel).exists():
                _require((root / rel).stat().st_nlink == 1, "module_hardlink_forbidden")
        return names
    except lineage._Reject as exc:
        raise ValueError(exc.code) from None


def module_lineage(root, grant, paths=None):
    """Only the current concrete package is authorized. History never adds a path to its scope."""
    root = Path(root).resolve()
    base = grant["expected_head"]
    head = _head(root)
    _require(head == base or grant["revision_scope"] == "linear", "module_head_changed")
    try:
        chain = lineage._walk_lineage(root, base, head)
        if paths is not None:
            names = check_paths(root, grant, paths)
            lineage._check_tree(root, head, names)
        return dict(ok=True, base_commit=base, execution_head=head, commit_count=len(chain),
                    tree_sha256=lineage._tree_digest([(base, lineage._read_commit(root, base)["tree"]), *chain]),
                    module_grant_digest=canonical_digest(grant))
    except lineage._Reject as exc:
        raise ValueError(exc.code) from None


def inventory(root, modules):
    """Build a fresh advisory inventory. Uncreated files need not be in it."""
    roots = [item["root"] for item in modules]
    raw = lineage._run_git(Path(root), ["ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *roots])
    return sorted({path for path in raw.decode("utf8").split("\0") if covers(modules, path)})

def verify_active(root, effective, meta, grant, head):
    from synodx.orchestration.plan_review.review_trigger import _parent_gate
    result = _parent_gate(root, effective, meta, None)
    _require(result.get("ok"), result.get("code") or result.get("reason") or "module_parent_unavailable")
    bound = result["lineage"]
    _require(bound["execution_head"] == head and bound["module_grant_digest"] == canonical_digest(grant),
             "module_grant_changed")


def progress_directory(base, grant):
    directory = base / "rolling"
    return directory / ("scope-" + str(grant["version"])) if grant else directory


def require_predecessor_closed(directory):
    import json
    from synodx.runtime.paths import reject_reparse_chain
    for path in [directory.parent / "progress.json", *directory.parent.glob("scope-*/progress.json")]:
        if path.parent == directory or not path.exists():
            continue
        reject_reparse_chain(path)
        state = json.loads(path.read_bytes())
        _require(state.get("status") == "accepted" or (
            state.get("status") == "hold" and state.get("code") in (
                "feature_external_blockers", "module_scope_exceeded", "feature_no_admissible_work")
            and all(row.get("accepted") is True for row in state["rounds"])), "module_prior_run_incomplete")


def check_handshake(root, pid, raw, base_rev, paths):
    import json
    from synodx.orchestration.plan_review.review_trigger import parent_anchor
    from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
    try:
        anchor = parent_anchor(root, pid or json.loads(raw.decode("utf-8-sig")).get("plan_id"))
        grant = anchor.get("module_grant")
        if grant:
            _require(paths and module_lineage(root, grant, paths)["execution_head"] == base_rev,
                     "module_execution_head_mismatch")
            _require(grant["usage_scope"] != "single_integration", "module_single_requires_scheduler")
        return anchor if grant else {}
    except (ValueError, TypeError, AttributeError, KeyError, OSError) as exc:
        raise RoleHandshakePolicyError("blocked_by_plan_review", "module_handshake_unverifiable") from exc


def dirty_paths(root):
    changed = set()
    for command in (["diff", "--name-only", "--no-renames", "-z", "HEAD"],
                    ["ls-files", "-o", "--exclude-standard", "-z"]):
        raw = lineage._run_git(Path(root), command)
        changed.update(p for p in raw.decode("utf8").split("\0") if p)
    return changed


def available(root, grant):
    return sorted(set(inventory(root, grant["modules"])) - dirty_paths(root))


def eligible(request, path):
    if not isinstance(path, str):
        return False
    if "modules" not in request:
        return path in request["eligible_paths"]
    return (covers(request["modules"], path)
            and all(path.casefold() != rel.casefold() for rel in request["reserved_paths"]))


def clean_repair(root, anchor, paths, legacy_filter):
    grant = anchor.get("module_grant")
    if not grant:
        return set(paths).issubset(legacy_filter(root, anchor))
    check_paths(root, grant, paths)
    excluded = {name.casefold() for name in dirty_paths(root)}
    return all(p.casefold() not in excluded for p in paths)


def verify_accepted(barrier, packages):
    """Receipts remain valid for identical bytes at a later checked linear HEAD."""
    for wp in packages:
        proof = barrier._load(wp, "accepted")
        _require(proof["package"] == wp and proof["anchor"]["files"] == barrier._anchor(wp)["files"],
                 "feature_dependency_drift")


def reconcile_reviewed_repair(barrier, wp, revision, code):
    """Accept a separately integrated fix only on a new, stronger, bound audit. No model or write retry."""
    from synodx.orchestration.sessions.handshake_evidence_verifier import verify_review_receipt_file
    from synodx.runtime.paths import resolve_project_runtime_dir
    import hashlib
    import json

    if code not in {"feature_changes_requested", "feature_review_unproven"}:
        return False
    path = barrier._path(wp, f"resolution-{revision}")
    if not path.is_file() or not path.resolve().is_relative_to(resolve_project_runtime_dir(barrier.root).resolve()):
        return False
    raw = path.read_bytes()
    approval = json.loads(raw)
    candidate = barrier._load(wp, "candidate")
    snapshot = barrier._anchor(wp)
    metadata = dict(barrier._metadata(wp, revision), kind="milestone")
    if (candidate["revision"] != revision or candidate["anchor"]["head_commit"] != barrier.head
            or snapshot["head_commit"] != barrier.head or approval.get("working_tree_anchor") != snapshot
            or approval.get("wp_id") != wp["wp_id"] or approval.get("slice_id") != metadata["stage_id"]
            or approval.get("status") != "passed" or approval.get("formal_quorum_satisfied") is not True
            or approval.get("working_tree_drifted") is not False
            or approval.get("review_scope") not in ("milestone", "major")
            or (approval.get("review_route") or {}).get("review_metadata") != metadata):
        return False
    if code == "feature_changes_requested" and snapshot == candidate["anchor"]:
        return False
    effective = load_effective_config(barrier.root)["effective"]
    proof = verify_review_receipt_file(barrier.root, effective, str(path), wp["declared_write_set"])
    if (proof["all_passed"] is not True or proof["receipt_sha256"] != hashlib.sha256(raw).hexdigest()
            or not set(candidate["authors"]).issubset(approval["author_families"])
            or set(candidate["authors"]).intersection(proof["distinct_formal_families"])):
        return False
    if not barrier.check or barrier.check(wp):
        return False
    if path.read_bytes() != raw or barrier._anchor(wp) != snapshot:
        return False
    barrier._save(wp, "accepted", dict(anchor=snapshot, package=wp, revision=revision,
                                        resolution_digest=proof["receipt_sha256"], prior_code=code))
    return True
