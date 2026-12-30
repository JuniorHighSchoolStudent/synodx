"""Layer 6 helper: optional soft-plugin metadata rows for the Dashboard plugins view."""

from __future__ import annotations

from pathlib import Path

from synodx.policy.config.domain_role_pack_policy import DOMAIN_ROLE_PACK_PLUGIN_ID
from synodx.telemetry.bootstrap.domain_role_pack_plugin import (
    load_domain_role_pack,
    resolve_domain_role_plugin_state,
)


def build_domain_role_plugin_row(root, effective: dict, *, in_flight_attempts: int = 0) -> dict:
    """Return Dashboard metadata row for ``domain_roles.pack`` (safe in disabled/error states)."""
    state = resolve_domain_role_plugin_state(
        effective, in_flight_attempts=in_flight_attempts)
    row = {
        "plugin_id": DOMAIN_ROLE_PACK_PLUGIN_ID,
        "state": state,
        "active": False,
        "spec_count": 0,
        "task_count": 0,
        "role_count": 0,
        "pack_id": None,
        "role_pack_sha256": None,
        "overlay_path": None,
        "truncated": False,
        "skipped_unsafe": 0,
    }
    if state != "enabled":
        return row
    try:
        loaded = load_domain_role_pack(
            Path(root), effective, in_flight_attempts=in_flight_attempts)
        pack = loaded.get("pack") if isinstance(loaded.get("pack"), dict) else None
        row["active"] = bool(loaded.get("active"))
        if pack is not None:
            row["role_count"] = len(pack.get("roles") or ())
            row["pack_id"] = pack.get("pack_id")
            row["role_pack_sha256"] = pack.get("role_pack_sha256")
            row["overlay_path"] = pack.get("overlay_path")
            row["spec_count"] = len((pack.get("resources") or {}).get("specs") or ())
    except Exception as exc:
        row["error_code"] = getattr(exc, "code", "role_pack_load_failed")
    return row
