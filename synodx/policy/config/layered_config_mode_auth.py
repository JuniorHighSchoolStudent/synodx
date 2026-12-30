"""Layer 2: layered-config helpers binding owner-authenticated ``mode_authorization``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.policy.config.owner_elevation_guard import (
    OwnerElevationError,
    validate_persisted_mode_authorization,
    verify_owner_active_elevation,
)
from synodx.runtime.paths import resolve_git_common_dir


def resolve_authoritative_project_config_path(project_root: Path | str) -> Path:
    """Return authoritative project config path (Git repos ALWAYS use common-dir)."""
    root = Path(project_root)
    common = resolve_git_common_dir(root)
    if common is not None:
        return common / "synodx" / "project-config.json"
    synodx_cfg = root / ".synodx" / "project-config.json"
    if synodx_cfg.is_file():
        return synodx_cfg
    coord_cfg = root / "coordination" / "project-config.json"
    return coord_cfg if coord_cfg.is_file() else synodx_cfg


def apply_mode_authorization_guard(
    project_root: Path | str,
    project_raw: Mapping,
    effective: dict,
    provenance: dict,
    *,
    config_path: Path | str | None = None,
    owner_key_path: Path | None = None,
) -> tuple[dict, dict, str | None]:
    """Fail-closed downgrade to ``observe`` when persisted ``active`` lacks valid proof."""
    if effective.get("mode") != "active":
        return effective, provenance, None
    ok, reason = validate_persisted_mode_authorization(
        project_root, project_raw, project_id=str(effective.get("project_id") or ""),
        config_path=config_path, key_path=owner_key_path)
    if ok:
        return effective, provenance, None
    eff_out = dict(effective)
    prov_out = dict(provenance)
    eff_out["mode"] = "observe"
    prov_out["mode"] = "downgraded_unverified_active"
    return eff_out, prov_out, reason


def is_custom_project_config_path(project_root: Path | str, config_path: Path | str | None) -> bool:
    """True only when ``config_path`` differs from the repo's default authoritative config."""
    if config_path is None:
        return False
    import os
    default_p = resolve_authoritative_project_config_path(project_root)
    try:
        left = os.path.normcase(os.path.abspath(str(Path(config_path).resolve(strict=False))))
        right = os.path.normcase(os.path.abspath(str(default_p.resolve(strict=False))))
    except (OSError, ValueError):
        return True
    return left != right


def merge_legacy_non_mode_layer(
    project_root: Path | str,
    project_raw: Mapping,
    *,
    explicit_project_config: bool,
    authoritative_exists: bool,
    reader,
    schema: str,
    target_path: Path | str | None = None,
) -> tuple[dict, str | None]:
    """Read legacy ``coordination/project-config.json`` without ever granting ``active``."""
    is_explicit = (
        is_custom_project_config_path(project_root, target_path)
        if target_path is not None else explicit_project_config
    )
    if is_explicit or authoritative_exists:
        return dict(project_raw), None
    root = Path(project_root)
    if resolve_git_common_dir(root) is None:
        return dict(project_raw), None
    legacy_path = root / "coordination" / "project-config.json"
    if not legacy_path.is_file():
        return dict(project_raw), None
    legacy_raw, _sha = reader(legacy_path, schema)
    sanitized = {k: v for k, v in legacy_raw.items() if k != "mode_authorization"}
    downgraded = sanitized.get("mode") == "active"
    if downgraded:
        sanitized["mode"] = "observe"
    return sanitized, ("legacy_config_cannot_grant_active" if downgraded else None)


def read_base_layer_for_patch(
    project_root: Path | str,
    target_path: Path,
    *,
    target_scope: str,
    explicit_project_config: bool,
    reader,
    legacy_reader=None,
    schema: str,
) -> dict:
    """Read patch base layer; first Git project write inherits legacy non-mode fields."""
    raw = reader(target_path, schema)
    if target_scope != "project":
        return raw
    base, _warn = merge_legacy_non_mode_layer(
        project_root, raw, explicit_project_config=explicit_project_config,
        authoritative_exists=target_path.is_file(), target_path=target_path,
        reader=legacy_reader or (lambda p, s: (reader(p, s), None)), schema=schema)
    return base


def enforce_patch_mode_auth(
    project_root: Path | str,
    patch: Mapping,
    updated: dict,
    *,
    target_scope: str,
    project_id: str,
    owner_proof: Mapping | None,
    owner_key_path: Path | None,
    error_factory,
) -> None:
    """Block direct ``mode_authorization`` edits; verify proof on ``active``, revoke on downgrade."""
    if "mode_authorization" in patch:
        raise error_factory("mode_authorization_immutable")
    if target_scope != "project" or "mode" not in patch:
        return
    requested = patch.get("mode")
    if requested == "active":
        try:
            verified = verify_owner_active_elevation(
                project_root, owner_proof, project_id=project_id, key_path=owner_key_path)
        except OwnerElevationError as exc:
            raise error_factory(exc.code) from None
        updated["mode_authorization"] = verified
        return
    if requested in ("observe", None):
        updated.pop("mode_authorization", None)
