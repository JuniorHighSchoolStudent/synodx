"""Shared isolated owner-elevation helper for tests (never touches ~/.synodx/)."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

from synodx.policy.config.layered_config_mode_auth import (
    resolve_authoritative_project_config_path,
)
from synodx.policy.config.owner_elevation_guard import (
    OWNER_KEY_ENV,
    ensure_owner_key,
    issue_owner_mode_authorization,
)


@contextmanager
def isolated_owner_key(tmp_dir: Path):
    """Temporarily point ``SYNODX_OWNER_ELEVATION_KEY_PATH`` at a test-only key."""
    key_path = Path(tmp_dir) / "test-owner-elevation-key.json"
    ensure_owner_key(key_path=key_path)
    prev = os.environ.get(OWNER_KEY_ENV)
    os.environ[OWNER_KEY_ENV] = str(key_path)
    try:
        yield key_path
    finally:
        if prev is None:
            os.environ.pop(OWNER_KEY_ENV, None)
        else:
            os.environ[OWNER_KEY_ENV] = prev


def test_mode_auth(project_root: Path, project_id: str, *, key_path: Path | None = None) -> dict:
    """Mint a valid test ``owner-mode-authorization/1`` bound to ``project_root``."""
    return issue_owner_mode_authorization(
        project_root,
        project_id=project_id,
        actor_id="test-owner",
        key_path=key_path,
    )


def bind_testcase_owner_key(testcase, tmp_dir: Path) -> Path:
    """Pin ``SYNODX_OWNER_ELEVATION_KEY_PATH`` for a ``unittest.TestCase`` lifetime."""
    key_path = Path(tmp_dir) / "test-owner-elevation-key.json"
    ensure_owner_key(key_path=key_path)
    prev = os.environ.get(OWNER_KEY_ENV)
    os.environ[OWNER_KEY_ENV] = str(key_path)

    def _restore() -> None:
        if prev is None:
            os.environ.pop(OWNER_KEY_ENV, None)
        else:
            os.environ[OWNER_KEY_ENV] = prev

    testcase.addCleanup(_restore)
    return key_path


def write_active_test_config(
    project_root: Path,
    body: dict | None = None,
    *,
    config_path: Path | None = None,
    project_id: str | None = None,
    key_path: Path | None = None,
) -> Path:
    """Write an owner-authenticated ``mode='active'`` project config for tests."""
    root = Path(project_root)
    target = Path(config_path) if config_path is not None else resolve_authoritative_project_config_path(root)
    payload = dict(body or {})
    payload.setdefault("schema", "project-coop-config/1")
    pid = str(project_id or payload.get("project_id") or root.resolve().name or "project")
    payload.setdefault("project_id", pid)
    payload["mode"] = "active"
    if key_path is None:
        env_key = os.environ.get(OWNER_KEY_ENV)
        if not env_key:
            raise RuntimeError(
                "SYNODX_OWNER_ELEVATION_KEY_PATH is not set; call isolated_owner_key or bind_testcase_owner_key first"
            )
        key_path = Path(env_key)
    payload["mode_authorization"] = test_mode_auth(root, pid, key_path=key_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


_MOD_KEYS: dict[str, tuple[object, str | None]] = {}


def set_module_owner_key(module_name: str) -> Path:
    """Install a temp isolated owner key for a test module (pair with ``clear_module_owner_key``)."""
    import tempfile

    td = tempfile.TemporaryDirectory(prefix="synodx-mod-owner-")
    key_path = Path(td.name) / "test-owner-elevation-key.json"
    ensure_owner_key(key_path=key_path)
    prev = os.environ.get(OWNER_KEY_ENV)
    os.environ[OWNER_KEY_ENV] = str(key_path)
    _MOD_KEYS[module_name] = (td, prev)
    return key_path


def clear_module_owner_key(module_name: str) -> None:
    """Restore ``SYNODX_OWNER_ELEVATION_KEY_PATH`` and remove the module temp key."""
    entry = _MOD_KEYS.pop(module_name, None)
    if entry is None:
        return
    td, prev = entry
    if prev is None:
        os.environ.pop(OWNER_KEY_ENV, None)
    else:
        os.environ[OWNER_KEY_ENV] = prev
    td.cleanup()
