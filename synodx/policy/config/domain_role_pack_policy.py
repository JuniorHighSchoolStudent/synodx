"""Layer 2: pure ``domain-role-pack/1`` validation, guardrails, and orthogonal assignment.

Stdlib only, zero filesystem/network IO, zero Layer >= 3 imports, and ZERO
hardcoded model/vendor brand lists (callers inject ``brand_tokens`` from host
discovery or config when checking brand coupling).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence

from synodx.policy.config.skill_binding_policy import PERMISSION_RANK

DOMAIN_ROLE_PACK_SCHEMA = "domain-role-pack/1"
DOMAIN_ROLE_PACK_PLUGIN_ID = "domain_roles.pack"

_FORBIDDEN_BRAND_KEYS = frozenset({
    "model", "models", "model_id", "model_name", "pool", "pools",
    "pool_id", "backend_pool_id", "provider", "vendor", "family",
    "origin_family", "profile_id", "endpoint", "api_key", "base_url",
})
_READONLY_SLOT_KINDS = frozenset({"planner", "reviewer", "supervisor", "advisor"})
_VALID_SLOT_KINDS = _READONLY_SLOT_KINDS | frozenset({"implementer", "repair", "verifier"})
_AUDIT_TIER_RANK = {"tier_s3": 1, "tier_s2": 2, "tier_s1": 3}
_EXEC_TIER_RANK = {"tier_e3": 1, "tier_e2": 2, "tier_e1": 3}
_PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ROLE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,79}$")
_VALID_MODES = frozenset({"discuss", "plan", "code", "review", "ui_verify"})


class DomainRolePackError(ValueError):
    """Fail-closed domain role pack validation error with machine code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _scan_brand_coupling(obj: object, brand_tokens: frozenset[str], path: str = "$") -> None:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            k = str(key).strip().lower()
            if k in _FORBIDDEN_BRAND_KEYS:
                raise DomainRolePackError("role_pack_brand_coupling_forbidden", f"{path}.{k}")
            _scan_brand_coupling(value, brand_tokens, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_brand_coupling(item, brand_tokens, f"{path}[{idx}]")
    elif isinstance(obj, str) and brand_tokens:
        lowered = obj.lower()
        for tok in brand_tokens:
            if tok and re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", lowered):
                raise DomainRolePackError("role_pack_brand_coupling_forbidden", f"{path}:{tok}")


def _clean_str_tuple(raw: object, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise DomainRolePackError(f"role_pack_{field_name}_invalid")
    return [x.strip() for x in raw]


def _tier_rank(tier: str) -> tuple[str, int] | None:
    if tier in _AUDIT_TIER_RANK:
        return "audit", _AUDIT_TIER_RANK[tier]
    if tier in _EXEC_TIER_RANK:
        return "exec", _EXEC_TIER_RANK[tier]
    return None


def _normalize_role(raw: object, *, brand_tokens: frozenset[str], base_role: Mapping | None = None) -> dict:
    if not isinstance(raw, Mapping):
        raise DomainRolePackError("role_pack_role_invalid")
    _scan_brand_coupling(raw, brand_tokens)
    role_id = str(raw.get("role_id") or "").strip()
    if not _ROLE_ID_RE.fullmatch(role_id):
        raise DomainRolePackError("role_pack_role_id_invalid")
    slot_kind = str(raw.get("slot_kind") or (base_role or {}).get("slot_kind") or "").strip()
    if slot_kind not in _VALID_SLOT_KINDS:
        raise DomainRolePackError("role_pack_slot_kind_invalid")
    perm = str(raw.get("permission_ceiling") or (base_role or {}).get("permission_ceiling") or "readonly").strip()
    if perm not in PERMISSION_RANK:
        raise DomainRolePackError("role_pack_permission_invalid")
    if slot_kind in _READONLY_SLOT_KINDS and PERMISSION_RANK[perm] > PERMISSION_RANK["readonly"]:
        raise DomainRolePackError("role_pack_readonly_ceiling_violated")
    if base_role is not None:
        base_perm = str(base_role.get("permission_ceiling") or "readonly")
        if PERMISSION_RANK[perm] > PERMISSION_RANK[base_perm]:
            raise DomainRolePackError("role_pack_overlay_permission_widening_forbidden")
    if "min_tier" in raw and raw["min_tier"] is None and base_role is not None and base_role.get("min_tier") is not None:
        raise DomainRolePackError("role_pack_overlay_tier_weakening_forbidden")
    min_tier = raw.get("min_tier", (base_role or {}).get("min_tier"))
    if min_tier is not None:
        if not isinstance(min_tier, str) or _tier_rank(min_tier) is None:
            raise DomainRolePackError("role_pack_min_tier_invalid")
        if base_role is not None and base_role.get("min_tier") is not None:
            base_rk = _tier_rank(str(base_role["min_tier"]))
            new_rk = _tier_rank(min_tier)
            if base_rk is None or new_rk is None or base_rk[0] != new_rk[0] or new_rk[1] < base_rk[1]:
                raise DomainRolePackError("role_pack_overlay_tier_weakening_forbidden")
    modes = _clean_str_tuple(raw.get("interaction_modes", (base_role or {}).get("interaction_modes")), "modes")
    if any(m not in _VALID_MODES for m in modes):
        raise DomainRolePackError("role_pack_interaction_mode_invalid")
    if not modes:
        modes = ["review"] if slot_kind in _READONLY_SLOT_KINDS else ["code"]
    return {
        "role_id": role_id,
        "title": str(raw.get("title") or (base_role or {}).get("title") or role_id).strip(),
        "slot_kind": slot_kind,
        "permission_ceiling": perm,
        "min_tier": min_tier,
        "interaction_modes": modes,
        "mandate_axes": _clean_str_tuple(raw.get("mandate_axes", (base_role or {}).get("mandate_axes")), "mandate_axes"),
        "out_of_scope": _clean_str_tuple(raw.get("out_of_scope", (base_role or {}).get("out_of_scope")), "out_of_scope"),
        "spec_refs": _clean_str_tuple(raw.get("spec_refs", (base_role or {}).get("spec_refs")), "spec_refs"),
        "skill_refs": _clean_str_tuple(raw.get("skill_refs", (base_role or {}).get("skill_refs")), "skill_refs"),
        "path_globs": _clean_str_tuple(raw.get("path_globs", (base_role or {}).get("path_globs")), "path_globs"),
        "task_traits": _clean_str_tuple(raw.get("task_traits", (base_role or {}).get("task_traits")), "task_traits"),
    }


def validate_and_merge_role_pack(
    base_pack: Mapping,
    *,
    overlay_pack: Mapping | None = None,
    brand_tokens: Sequence[str] = (),
) -> dict:
    """Validate base + optional overlay role pack with strict monotonic guardrails."""
    tokens = frozenset(t.strip().lower() for t in brand_tokens if isinstance(t, str) and len(t.strip()) >= 3)
    if not isinstance(base_pack, Mapping) or base_pack.get("schema") != DOMAIN_ROLE_PACK_SCHEMA:
        raise DomainRolePackError("role_pack_schema_invalid")
    _scan_brand_coupling(base_pack, tokens)
    pack_id = str(base_pack.get("pack_id") or "").strip()
    if not _PACK_ID_RE.fullmatch(pack_id):
        raise DomainRolePackError("role_pack_id_invalid")
    raw_roles = base_pack.get("roles")
    if not isinstance(raw_roles, list) or not raw_roles:
        raise DomainRolePackError("role_pack_roles_required")
    roles_by_id: dict[str, dict] = {}
    for item in raw_roles:
        role = _normalize_role(item, brand_tokens=tokens)
        if role["role_id"] in roles_by_id:
            raise DomainRolePackError("role_pack_duplicate_role_id")
        roles_by_id[role["role_id"]] = role
    overlay_applied = False
    if overlay_pack is not None:
        if not isinstance(overlay_pack, Mapping) or overlay_pack.get("schema") != DOMAIN_ROLE_PACK_SCHEMA:
            raise DomainRolePackError("role_pack_overlay_schema_invalid")
        _scan_brand_coupling(overlay_pack, tokens)
        if overlay_pack.get("pack_id") not in (None, pack_id):
            raise DomainRolePackError("role_pack_overlay_id_mismatch")
        for item in overlay_pack.get("roles") or ():
            rid = str(item.get("role_id") or "").strip() if isinstance(item, Mapping) else ""
            roles_by_id[rid] = _normalize_role(
                item, brand_tokens=tokens, base_role=roles_by_id.get(rid))
        overlay_applied = True
    canonical_roles = [roles_by_id[k] for k in sorted(roles_by_id)]
    body = {
        "schema": DOMAIN_ROLE_PACK_SCHEMA,
        "pack_id": pack_id,
        "version": str(base_pack.get("version") or "1.0.0"),
        "display_name": str(base_pack.get("display_name") or pack_id),
        "overlay_applied": overlay_applied,
        "roles": canonical_roles,
    }
    raw_json = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body["role_pack_sha256"] = hashlib.sha256(raw_json).hexdigest()
    return body


def _role_score(role: Mapping, seat: str, changed_paths: Sequence[str], task_trait: str | None) -> int:
    score = 0
    upper = seat.upper()
    kind = role.get("slot_kind")
    if upper.startswith("SUP") and kind == "supervisor":
        score += 10
    elif upper.startswith("ADVISORY") and kind == "advisor":
        score += 10
    elif upper.startswith("REVIEW") and kind == "reviewer":
        score += 10
    if task_trait and task_trait in (role.get("task_traits") or ()):
        score += 5
    globs = role.get("path_globs") or ()
    for path in changed_paths:
        if any(g.rstrip("*") in path for g in globs if g):
            score += 3
    return score


def assign_orthogonal_domain_roles(
    pack: Mapping | None,
    seats: Sequence[str],
    *,
    changed_paths: Sequence[str] = (),
    task_trait: str | None = None,
) -> dict[str, dict]:
    """Assign distinct domain role cards per seat (REVIEW/SUP/ADVISORY)."""
    if not isinstance(pack, Mapping) or not pack.get("roles"):
        return {}
    roles = [r for r in pack["roles"] if isinstance(r, Mapping)]
    used: set[str] = set()
    assigned: dict[str, dict] = {}
    pack_sha = str(pack.get("role_pack_sha256") or "")
    for seat in seats:
        ranked = sorted(
            roles,
            key=lambda r: (
                0 if r["role_id"] not in used else 1,
                -_role_score(r, seat, changed_paths, task_trait),
                str(r["role_id"]),
            ),
        )
        chosen = ranked[0]
        used.add(str(chosen["role_id"]))
        assigned[seat] = {
            "assigned_domain_role_id": str(chosen["role_id"]),
            "role_pack_id": str(pack.get("pack_id") or ""),
            "role_pack_sha256": pack_sha,
            "slot_kind": chosen["slot_kind"],
            "permission_ceiling": chosen["permission_ceiling"],
            "min_tier": chosen.get("min_tier"),
            "mandate_axes": list(chosen.get("mandate_axes") or ()),
            "out_of_scope": list(chosen.get("out_of_scope") or ()),
            "spec_refs": list(chosen.get("spec_refs") or ()),
            "skill_refs": list(chosen.get("skill_refs") or ()),
        }
    return assigned


def canonical_domain_role_binding_digest(binding: Mapping | None) -> str:
    """Compute canonical SHA-256 over immutable domain-role binding metadata."""
    if not isinstance(binding, Mapping) or not binding:
        return ""
    fields = {
        "assigned_domain_role_id": binding.get("assigned_domain_role_id"),
        "role_pack_id": binding.get("role_pack_id"),
        "role_pack_sha256": binding.get("role_pack_sha256"),
        "slot_kind": binding.get("slot_kind"),
        "permission_ceiling": binding.get("permission_ceiling"),
        "min_tier": binding.get("min_tier"),
    }
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
