"""Layer 2：版本化 Skill 清单、权限上限与会话指纹的纯策略。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping

SKILL_BINDING_MANIFEST_SCHEMA = "skill-binding-manifest/1"
SKILL_SOURCE_KINDS = frozenset(("project_declared", "knowledge_entry", "runtime_imported_readonly"))
SKILL_EXTERNAL_STATES = frozenset(("verified_enabled", "verified_disabled", "unknown"))
PERMISSION_RANK = {"readonly": 0, "workspace_write": 1, "network_write": 2, "full_write": 3}


class SkillBindingPolicyError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _canonical_digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_sha256_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def normalize_permission_set(value: object) -> str:
    name = value.strip().lower() if isinstance(value, str) else ""
    if name not in PERMISSION_RANK:
        raise SkillBindingPolicyError("unknown_permission_set")
    return name


def _normalize_binding(item: object, role: str) -> dict:
    if not isinstance(item, Mapping):
        raise SkillBindingPolicyError("invalid_skill_binding")
    skill_id = item.get("skill_id")
    if not isinstance(skill_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", skill_id):
        raise SkillBindingPolicyError("invalid_skill_id")
    version = item.get("version")
    if (not isinstance(version, str) or not 1 <= len(version.strip()) <= 64
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in version)):
        raise SkillBindingPolicyError("invalid_skill_version")
    source = item.get("source_kind")
    if not isinstance(source, str) or source not in SKILL_SOURCE_KINDS:
        raise SkillBindingPolicyError("invalid_skill_source_kind")
    enabled = item.get("enabled")
    if type(enabled) is not bool:
        raise SkillBindingPolicyError("invalid_skill_enabled")
    digest = item.get("content_sha256")
    if not is_sha256_digest(digest):
        raise SkillBindingPolicyError("invalid_skill_content_sha256")
    scope = normalize_permission_set(item.get("effective_scope"))
    if (PERMISSION_RANK[scope] > PERMISSION_RANK[role]
            or (source == "runtime_imported_readonly" and scope != "readonly")):
        raise SkillBindingPolicyError("skill_scope_exceeds_role_permission")
    state = item.get("external_state")
    if not isinstance(state, str) or state not in SKILL_EXTERNAL_STATES:
        raise SkillBindingPolicyError("invalid_skill_external_state")
    return {
        "skill_id": skill_id, "version": version.strip(), "source_kind": source,
        "enabled": enabled, "content_sha256": digest, "effective_scope": scope,
        "external_state": state,
    }


def _exclusion_reason(binding: dict) -> str | None:
    if not binding["enabled"]:
        return "skill_disabled"
    if binding["external_state"] == "verified_disabled":
        return "skill_externally_disabled"
    if binding["external_state"] != "verified_enabled":
        return "skill_external_state_unverified"
    return None


def normalize_skill_binding_manifest(raw: object, *, role_permission_set: str = "readonly") -> dict:
    role = normalize_permission_set(role_permission_set)
    if not isinstance(raw, Mapping) or raw.get("schema") != SKILL_BINDING_MANIFEST_SCHEMA:
        raise SkillBindingPolicyError("invalid_skill_manifest_schema")
    if not isinstance(raw.get("bindings"), list):
        raise SkillBindingPolicyError("invalid_skill_bindings")
    by_id = {}
    for item in raw["bindings"]:
        binding = _normalize_binding(item, role)
        skill_id = binding["skill_id"]
        if skill_id in by_id:
            raise SkillBindingPolicyError("duplicate_skill_id")
        by_id[skill_id] = binding
    bindings = [by_id[key] for key in sorted(by_id)]
    active, excluded = [], []
    for binding in bindings:
        reason = _exclusion_reason(binding)
        if reason is None:
            active.append(binding["skill_id"])
        else:
            excluded.append({"skill_id": binding["skill_id"], "reason": reason})
    manifest = {"schema": SKILL_BINDING_MANIFEST_SCHEMA, "bindings": bindings}
    return {**manifest, "active_skill_ids": active, "excluded_skills": excluded,
            "skill_bindings_digest": _canonical_digest(manifest)}


def compute_context_fingerprint(*, instruction_sha256: str, skill_bindings_digest: str,
                                policy_digest: str | None = None) -> str:
    if (not is_sha256_digest(instruction_sha256) or not is_sha256_digest(skill_bindings_digest)
            or (policy_digest is not None and not is_sha256_digest(policy_digest))):
        raise SkillBindingPolicyError("invalid_digest_field")
    return _canonical_digest({
        "instruction_sha256": instruction_sha256,
        "skill_bindings_digest": skill_bindings_digest,
        "policy_digest": policy_digest,
    })
