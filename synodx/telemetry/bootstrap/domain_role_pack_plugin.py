"""Layer 5: pluggable ``domain_roles.pack`` loader with overlay & draining lifecycle."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.config.domain_role_pack_policy import (
    DOMAIN_ROLE_PACK_PLUGIN_ID,
    DomainRolePackError,
    validate_and_merge_role_pack,
)
from synodx.runtime.paths import reject_reparse_chain

MAX_ROLE_PACK_BYTES = 131_072
_OVERLAY_CANDIDATES = (".trellis/roles/pack.json", ".synodx/role-pack.json")


def resolve_domain_role_plugin_state(
    effective_config: Mapping | None, *, in_flight_attempts: int = 0
) -> str:
    """Resolve lifecycle state: ``enabled`` | ``draining`` | ``disabled``."""
    enabled: list[str] = []
    if isinstance(effective_config, Mapping):
        raw = effective_config.get("enabled_plugins")
        if isinstance(raw, (list, tuple, set, frozenset)):
            enabled = [item for item in raw if isinstance(item, str)]
    if DOMAIN_ROLE_PACK_PLUGIN_ID in enabled:
        return "enabled"
    try:
        attempts = int(in_flight_attempts)
    except (TypeError, ValueError):
        attempts = 0
    return "draining" if attempts > 0 else "disabled"


def default_role_packs_root(home_dir: Path | None = None) -> Path:
    """Return global role-pack storage root ``~/.synodx/role-packs``."""
    override = os.environ.get("SYNODX_ROLE_PACKS_DIR", "").strip()
    if home_dir is None and override:
        return Path(override)
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".synodx" / "role-packs"


def _read_safe_json(path: Path) -> dict:
    try:
        reject_reparse_chain(path)
    except (OSError, ValueError) as exc:
        raise DomainRolePackError("role_pack_unsafe_path") from exc
    if not path.is_file():
        raise DomainRolePackError("role_pack_not_found")
    raw = path.read_bytes()
    if len(raw) > MAX_ROLE_PACK_BYTES:
        raise DomainRolePackError("role_pack_too_large")
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainRolePackError("role_pack_json_invalid") from exc
    if not isinstance(doc, dict):
        raise DomainRolePackError("role_pack_json_invalid")
    return doc


def _resolve_overlay_pack(project_root: Path) -> tuple[dict | None, str | None]:
    for rel in _OVERLAY_CANDIDATES:
        candidate = project_root / rel
        if candidate.exists() or candidate.is_symlink():
            return _read_safe_json(candidate), rel
    return None, None


def _load_pack_resources(pack_dir: Path) -> dict[str, list[str]]:
    specs, skills = [], []
    spec_dir = pack_dir / "specs"
    if spec_dir.is_dir():
        for item in sorted(spec_dir.glob("*.md")):
            try:
                reject_reparse_chain(item)
                specs.append(f"specs/{item.name}")
            except (OSError, ValueError):
                continue
    skill_dir = pack_dir / "skills"
    if skill_dir.is_dir():
        for item in sorted(skill_dir.glob("*/SKILL.md")):
            try:
                reject_reparse_chain(item)
                skills.append(f"skills/{item.parent.name}/SKILL.md")
            except (OSError, ValueError):
                continue
    return {"specs": specs, "skills": skills}


def load_domain_role_pack(
    project_root: Path | str,
    effective_config: Mapping | None,
    *,
    home_dir: Path | None = None,
    in_flight_attempts: int = 0,
    brand_tokens: Sequence[str] = (),
) -> dict:
    """Resolve global role pack plus optional project overlay into an immutable DTO."""
    state = resolve_domain_role_plugin_state(
        effective_config, in_flight_attempts=in_flight_attempts)
    if state != "enabled":
        return {
            "plugin_id": DOMAIN_ROLE_PACK_PLUGIN_ID,
            "state": state,
            "active": False,
            "pack": None,
            "diagnostics": [],
        }
    plugin_cfgs = (effective_config or {}).get("plugin_configs") or {}
    cfg = plugin_cfgs.get(DOMAIN_ROLE_PACK_PLUGIN_ID) if isinstance(plugin_cfgs, Mapping) else None
    if not isinstance(cfg, Mapping):
        return {
            "plugin_id": DOMAIN_ROLE_PACK_PLUGIN_ID,
            "state": "enabled",
            "active": False,
            "pack": None,
            "diagnostics": [{"code": "role_pack_config_missing"}],
        }
    pack_id = str(cfg.get("pack_id") or "").strip()
    overlay_enabled = cfg.get("overlay_enabled", True) is not False
    if not pack_id:
        raise DomainRolePackError("role_pack_id_required")
    root = Path(project_root)
    pack_dir = default_role_packs_root(home_dir) / pack_id
    base_doc = _read_safe_json(pack_dir / "pack.json")
    overlay_doc, overlay_rel = (_resolve_overlay_pack(root) if overlay_enabled else (None, None))
    merged = validate_and_merge_role_pack(
        base_doc, overlay_pack=overlay_doc, brand_tokens=brand_tokens)
    resources = _load_pack_resources(pack_dir)
    merged["overlay_path"] = overlay_rel
    merged["resources"] = resources
    return {
        "plugin_id": DOMAIN_ROLE_PACK_PLUGIN_ID,
        "state": "enabled",
        "active": True,
        "pack": merged,
        "diagnostics": [],
    }


def resolve_role_assignments_for_seats(
    project_root: Path | str,
    effective_config: Mapping | None,
    seats: Sequence[str],
    *,
    changed_paths: Sequence[str] = (),
    task_trait: str | None = None,
    home_dir: Path | None = None,
) -> dict[str, dict]:
    """Resolve orthogonal seat-to-domain-role cards when ``domain_roles.pack`` is active."""
    from synodx.policy.config.domain_role_pack_policy import assign_orthogonal_domain_roles
    loaded = load_domain_role_pack(project_root, effective_config, home_dir=home_dir)
    if not loaded.get("active") or not isinstance(loaded.get("pack"), Mapping):
        return {}
    return assign_orthogonal_domain_roles(
        loaded["pack"], seats, changed_paths=changed_paths, task_trait=task_trait)


def resolve_single_domain_role_binding(
    project_root: Path | str,
    effective_config: Mapping | None,
    *,
    role_id: str | None = None,
    slot_kind: str | None = None,
    interaction_mode: str | None = None,
    home_dir: Path | None = None,
) -> dict | None:
    """Resolve one immutable role binding (validating slot_kind & interaction_mode compatibility)."""
    from synodx.policy.config.domain_role_pack_policy import canonical_domain_role_binding_digest
    loaded = load_domain_role_pack(project_root, effective_config, home_dir=home_dir)
    pack = loaded.get("pack") if loaded.get("active") else None
    if not isinstance(pack, Mapping):
        return None
    roles = [r for r in pack.get("roles") or () if isinstance(r, Mapping)]
    match = None
    if role_id:
        match = next((r for r in roles if r.get("role_id") == role_id), None)
        if match is None:
            raise DomainRolePackError("domain_role_not_found")
    elif slot_kind:
        match = next((r for r in roles if r.get("slot_kind") == slot_kind), None)
    if match is None:
        return None
    if slot_kind and match.get("slot_kind") != slot_kind:
        raise DomainRolePackError("domain_role_slot_kind_mismatch")
    if interaction_mode and interaction_mode not in (match.get("interaction_modes") or ()):
        raise DomainRolePackError("domain_role_interaction_mode_incompatible")
    binding = {
        "assigned_domain_role_id": str(match["role_id"]),
        "role_pack_id": str(pack["pack_id"]),
        "role_pack_sha256": str(pack["role_pack_sha256"]),
        "slot_kind": str(match["slot_kind"]),
        "permission_ceiling": str(match["permission_ceiling"]),
        "min_tier": match.get("min_tier"),
        "mandate_axes": list(match.get("mandate_axes") or ()),
        "out_of_scope": list(match.get("out_of_scope") or ()),
        "spec_refs": list(match.get("spec_refs") or ()),
        "skill_refs": list(match.get("skill_refs") or ()),
    }
    binding["domain_role_binding_digest"] = canonical_domain_role_binding_digest(binding)
    return binding
