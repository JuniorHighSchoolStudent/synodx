"""Layer 4：在登记、续接或冻结轮换意图时一次性读取项目上下文。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.config.skill_binding_policy import SKILL_BINDING_MANIFEST_SCHEMA, SkillBindingPolicyError, compute_context_fingerprint, normalize_skill_binding_manifest
from synodx.storage.ledgers.store_locked_json import canonical_digest

DEFAULT_INSTRUCTION_CANDIDATES = ("AGENTS.md", "CLAUDE.md")
CONTEXT_SNAPSHOT_SCHEMA = "session-context-snapshot/1"
_PATH_ERRORS = (OSError, ValueError, TypeError, RuntimeError)


class SessionContextSnapshotError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _project_root(project_root: Path | str) -> Path:
    try:
        root = Path(project_root).resolve(strict=True)
        if root.is_dir():
            return root
    except _PATH_ERRORS as error:
        raise SessionContextSnapshotError("invalid_project_root") from error
    raise SessionContextSnapshotError("invalid_project_root")


def _project_file(root: Path, name: object, *, relative_only: bool = False) -> Path:
    path = Path(name)
    if relative_only and path.anchor:
        raise ValueError("relative_path_required")
    resolved = (root / path).resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("invalid_project_file")
    return resolved


def _instruction_hashes(root: Path, paths: object) -> list[dict]:
    try:
        if paths is None:
            files = []
            for name in DEFAULT_INSTRUCTION_CANDIDATES:
                candidate = root / name
                if not candidate.exists() and not candidate.is_symlink():
                    continue
                files.append(_project_file(root, name))
        else:
            if isinstance(paths, (str, bytes)):
                raise TypeError("expected_path_sequence")
            by_path = {}
            for name in paths:
                file = _project_file(root, name)
                by_path[file.relative_to(root).as_posix()] = file
            files = by_path.values()
        entries = [
            {"path": file.relative_to(root).as_posix(),
             "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
            for file in files
        ]
    except _PATH_ERRORS as error:
        raise SessionContextSnapshotError("instruction_source_unreadable") from error
    return sorted(entries, key=lambda entry: entry["path"])


def _read_manifest(root: Path, path: Path | str | None, manifest: Mapping | None) -> object:
    if path is not None:
        try:
            return json.loads(_project_file(root, path).read_text(encoding="utf-8-sig"))
        except _PATH_ERRORS as error:
            raise SessionContextSnapshotError("skill_manifest_unreadable") from error
    if manifest is not None:
        return manifest
    return {"schema": SKILL_BINDING_MANIFEST_SCHEMA, "bindings": []}


def _verify_local_skills(root: Path, raw: object) -> None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("bindings"), list):
        return  # 清单结构错误统一交给纯策略报告。
    for binding in raw["bindings"]:
        if not isinstance(binding, Mapping) or "content_path" not in binding:
            continue
        try:
            path = _project_file(root, binding["content_path"], relative_only=True)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except _PATH_ERRORS as error:
            raise SessionContextSnapshotError("skill_source_unreadable") from error
        if digest != binding.get("content_sha256"):
            raise SessionContextSnapshotError("skill_content_digest_mismatch")


def build_session_context_snapshot(
    project_root: Path | str, *, instruction_paths: object = None,
    skill_manifest_path: Path | str | None = None, skill_manifest: Mapping | None = None,
    role_permission_set: str = "readonly", policy_digest: str | None = None,
) -> dict:
    root = _project_root(project_root)
    instructions = _instruction_hashes(root, instruction_paths)
    instruction_sha256 = canonical_digest(instructions)
    raw = _read_manifest(root, skill_manifest_path, skill_manifest)
    _verify_local_skills(root, raw)
    try:
        skills = normalize_skill_binding_manifest(raw, role_permission_set=role_permission_set)
        fingerprint = compute_context_fingerprint(
            instruction_sha256=instruction_sha256,
            skill_bindings_digest=skills["skill_bindings_digest"], policy_digest=policy_digest)
    except SkillBindingPolicyError as error:
        raise SessionContextSnapshotError(error.code) from error
    return {
        "schema": CONTEXT_SNAPSHOT_SCHEMA,
        "instruction_paths": [entry["path"] for entry in instructions],
        "instruction_sha256": instruction_sha256,
        "skill_bindings_digest": skills["skill_bindings_digest"],
        "policy_digest": policy_digest,
        "context_fingerprint": fingerprint,
        "active_skill_ids": skills["active_skill_ids"],
        "excluded_skills": skills["excluded_skills"],
    }
