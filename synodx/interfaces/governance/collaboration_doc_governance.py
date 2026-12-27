"""Extracted submodule ``__facade__`` from ``collaboration_doc_governance.py``."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from synodx.policy.config import layered_config_manager
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.policy.config.layered_config_manager import (
    _canonical_digest as _config_canonical_digest,
    load_effective_config,
)

from synodx.interfaces.governance.collaboration_doc_helpers import (
    ALLOWED_COVERAGES,
    ALLOWED_MATURITY_STAGES,
    DocGovernanceError,
    _CONFIG_VIEW_UNSET,
    _sequence,
    _text,
    _validate_root_arg,
    normalize_identity_set,
    validate_roadmap_items,
    canonical_doc_key,
    validate_file_ref,
    validate_roadmap_prefix_migration,
    evaluate_doc_update_gate,
    stage_governed_doc_successor,
)

from synodx.interfaces.governance import (
    collaboration_doc_helpers as _collaboration_doc_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def get_effective_audit_quorum(project_root, *, global_config_path=None, project_config_path=None):
    """Load the full layered effective config view for a project root.

    ``global_config_path`` may be supplied to explicitly isolate the global
    layer; ``project_config_path`` must stay at the root's default project
    layer. The returned view passes the same authoritative source checks as
    external explicit views, so an isolated global layer can never lower
    the real root's authoritative quorum floor.
    """
    root = _validate_root_arg(project_root)
    view = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path)
    _validate_config_view(view, root=root)
    _enforce_authoritative_quorum_floor(view, root)
    _quorum_counts(view)
    return view


def _defaults_config_view():
    """Synthetic default view for historical no-root pure functions.

    Uses the module attribute so callers can transparently record the real
    default generator (no import-time alias to bypass).
    """
    effective = layered_config_manager._defaults(Path("project"))
    return {"schema": "effective-layered-config/1", "project_root": "project",
            "effective": effective, "provenance": {key: "default" for key in effective},
            "effective_digest": _config_canonical_digest(effective)}


def _validate_config_view(view, *, root=None, verify_live=False):
    if not isinstance(view, Mapping):
        raise DocGovernanceError("invalid_config_view")
    effective = view.get("effective")
    provenance = view.get("provenance")
    project_root = view.get("project_root")
    if not isinstance(effective, Mapping) or not effective:
        raise DocGovernanceError("invalid_config_view")
    if not isinstance(provenance, Mapping):
        raise DocGovernanceError("invalid_config_view")
    if not isinstance(project_root, str) or not project_root.strip():
        raise DocGovernanceError("invalid_config_view")
    digest = view.get("effective_digest")
    if not isinstance(digest, str) or not digest or digest != _config_canonical_digest(effective):
        raise DocGovernanceError("invalid_config_view")
    if root is not None:
        bound = _validate_root_arg(root)
        if Path(project_root).resolve() != bound:
            raise DocGovernanceError("invalid_config_view")
    if verify_live:
        _verify_live_config_view(view, effective, digest)
    return view


def _verify_live_config_view(view, effective, digest):
    """Re-derive the effective view from its declared root and paths.

    Proves the ``effective`` and canonical digest came from a real layered read
    bound to an existing project root: a forged ``project_root`` or a lowered
    seat count re-hashed from self-reported data can no longer pass. The view's
    own ``global_path`` is honored so temporarily isolated global layers remain
    verifiable without reading the real user config.
    """
    project_root = view.get("project_root")
    try:
        root_path = Path(project_root).resolve()
    except (TypeError, ValueError, OSError):
        raise DocGovernanceError("invalid_config_view") from None
    if not root_path.is_dir():
        raise DocGovernanceError("invalid_config_view")
    project_path = view.get("project_path")
    if project_path:
        try:
            project_resolved = Path(project_path).resolve()
        except (TypeError, ValueError, OSError):
            raise DocGovernanceError("invalid_config_view") from None
        if not project_resolved.is_relative_to(root_path):
            raise DocGovernanceError("invalid_config_view")
    global_path = view.get("global_path")
    try:
        reloaded = load_effective_config(
            root_path,
            global_config_path=Path(global_path) if global_path else None,
            project_config_path=Path(project_path) if project_path else None)
    except (layered_config_manager.LayeredConfigError, OSError, ValueError, TypeError):
        raise DocGovernanceError("invalid_config_view") from None
    if reloaded.get("effective") != effective:
        raise DocGovernanceError("invalid_config_view")
    if reloaded.get("effective_digest") != digest:
        raise DocGovernanceError("invalid_config_view")


def _enforce_authoritative_quorum_floor(view, root):
    """Reject a caller view that deviates from the real root's authoritative config.

    ``apply_doc_amendment`` owns a trusted ``root``. The supplied view must
    declare a non-empty ``project_path`` equal to the root's default project
    layer: a missing/empty ``project_path`` or a non-default ``project_path``
    (e.g. an unrelated in-root json whose seat counts merely match) is
    rejected, and
    the view's canonical ``effective_digest`` must equal a fresh layered read
    from the real root bound to that default project layer. A temporarily
    isolated ``global_path`` is still honored for that read, but only an
    identical effective result passes. Seat counts must additionally be at
    least as strict as the fully default authoritative config (default global
    and project paths), so an isolated global layer can never lower the bar.
    """
    try:
        authoritative = load_effective_config(root)
        default_project = layered_config_manager.default_project_config_path(root)
    except (layered_config_manager.LayeredConfigError, OSError, ValueError, TypeError):
        raise DocGovernanceError("invalid_config_view") from None
    project_path = view.get("project_path")
    if not isinstance(project_path, str) or not project_path.strip():
        raise DocGovernanceError("invalid_config_view")
    try:
        project_resolved = Path(project_path).resolve()
    except (TypeError, ValueError, OSError):
        raise DocGovernanceError("invalid_config_view") from None
    if project_resolved != default_project.resolve():
        raise DocGovernanceError("invalid_config_view")
    global_path = view.get("global_path")
    try:
        bound = load_effective_config(
            root, global_config_path=Path(global_path) if global_path else None,
            project_config_path=default_project)
    except (layered_config_manager.LayeredConfigError, OSError, ValueError, TypeError):
        raise DocGovernanceError("invalid_config_view") from None
    if view.get("effective_digest") != bound.get("effective_digest"):
        raise DocGovernanceError("invalid_config_view")
    auth_reviewers, auth_supervisors = _quorum_counts(authoritative)
    view_reviewers, view_supervisors = _quorum_counts(view)
    if view_reviewers < auth_reviewers or view_supervisors < auth_supervisors:
        raise DocGovernanceError("invalid_config_view")


def _coerce_config_view(config_view, *, root=None):
    """Coerce the private sentinel to a live or default view and validate it.

    The synthetic no-root default view is reserved for historical internal
    pure calls (sentinel without root) and must never travel as an external
    view. Every explicit external view must prove a real ``project_root``
    via ``_validate_root_arg`` and pass the authoritative source checks even
    when the caller did not pass ``root``.
    """
    bound = _validate_root_arg(root) if root is not None else None
    if config_view is _CONFIG_VIEW_UNSET:
        view = load_effective_config(bound) if bound is not None else _defaults_config_view()
        return _validate_config_view(view, root=bound)
    view = _validate_config_view(config_view, root=bound, verify_live=True)
    source_root = bound if bound is not None else _validate_root_arg(view.get("project_root"))
    _enforce_authoritative_quorum_floor(view, source_root)
    return view


def _quorum_counts(view):
    """Resolve reviewer/supervisor seat counts from a validated config view."""
    _roles, block = resolve_audit_seats(view, explicit_roles=None)
    min_reviewers = block.get("reviewers")
    min_supervisors = block.get("supervisors")
    if (type(min_reviewers) is not int or min_reviewers < 1
            or type(min_supervisors) is not int or min_supervisors < 1):
        raise DocGovernanceError("invalid_config_view")
    return min_reviewers, min_supervisors


def _quorum(proof, min_reviewers, min_supervisors):
    keys = ("author_families", "reviewer_families", "supervisor_families", "backend_pools")
    groups = [normalize_identity_set(proof.get(key)) for key in keys]
    if any(not group for group in groups):
        return False
    authors, reviewers, supervisors, pools = groups
    zeros = all(type(proof.get(k)) is int and proof[k] == 0 for k in ("coordinator_code_bytes", "coordinator_votes"))
    return bool(zeros and len(reviewers) >= min_reviewers and len(supervisors) >= min_supervisors and len(pools) >= 2
                and authors.isdisjoint(reviewers) and authors.isdisjoint(supervisors) and reviewers.isdisjoint(supervisors))


def _validate_capability(cap):
    if not isinstance(cap, Mapping) or not all(_text(cap.get(k)) for k in ("capability_id", "arch_layer", "roadmap_item_id", "work_ref")):
        raise DocGovernanceError("invalid_capabilities")
    for key in ("component_modules", "design_refs"):
        value = cap.get(key)
        if not isinstance(value, (tuple, list)) or not value or any(not _text(x) for x in value):
            raise DocGovernanceError("invalid_capabilities")
    if any(not x.endswith(".py") for x in cap["component_modules"]):
        raise DocGovernanceError("invalid_capabilities")
    if cap.get("coverage") not in ALLOWED_COVERAGES or cap.get("maturity_stage") not in ALLOWED_MATURITY_STAGES:
        raise DocGovernanceError("invalid_capabilities")
    if any(type(cap.get(k)) is not bool for k in ("merged_to_main", "released")) or not isinstance(cap.get("collaboration_proof"), Mapping):
        raise DocGovernanceError("invalid_capabilities")
    if "claims_full_slice_accepted" in cap and type(cap["claims_full_slice_accepted"]) is not bool:
        raise DocGovernanceError("invalid_capabilities")
    proof = cap["collaboration_proof"]
    keys = ("author_families", "reviewer_families", "supervisor_families", "backend_pools")
    if any(key in proof and normalize_identity_set(proof[key]) is None for key in keys):
        raise DocGovernanceError("invalid_capabilities")


def audit_design_arch_roadmap_alignment(capabilities: Sequence[Mapping], *, roadmap_items: Sequence[Mapping], config_view=_CONFIG_VIEW_UNSET) -> dict:
    roadmap = validate_roadmap_items(roadmap_items)
    if not _sequence(capabilities) or not capabilities:
        raise DocGovernanceError("invalid_capabilities")
    view = _coerce_config_view(config_view)
    min_reviewers, min_supervisors = _quorum_counts(view)
    known = {item["roadmap_item_id"] for item in roadmap}
    seen, violations = set(), []
    for cap in capabilities:
        _validate_capability(cap)
        cid = cap["capability_id"]
        if cid in seen:
            raise DocGovernanceError("invalid_capabilities")
        seen.add(cid)
        stage = cap["maturity_stage"]
        checks = ((cap["roadmap_item_id"] not in known, "unmapped_roadmap_item"),
                  (cap["merged_to_main"] != (stage in ("merged_to_main", "released")), "premature_main_merge_claim"),
                  ((cap["released"] != (stage == "released")) or (cap["released"] and not cap["merged_to_main"]), "premature_release_claim"),
                  (cap["coverage"] == "bounded_component" and cap.get("claims_full_slice_accepted") is True, "bounded_component_overclaim"),
                  (ALLOWED_MATURITY_STAGES.index(stage) >= 2 and not _quorum(cap["collaboration_proof"], min_reviewers, min_supervisors), "quorum_or_independence_unproven"))
        violations.extend({"capability_id": cid, "code": code} for failed, code in checks if failed)
    return {"aligned": not violations, "capability_count": len(capabilities), "roadmap_item_count": len(roadmap), "violations": violations}


install_facade_bridge(__name__, (_collaboration_doc_helpers,))
