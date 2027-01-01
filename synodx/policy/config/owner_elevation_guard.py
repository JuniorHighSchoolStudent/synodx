"""Layer 2: owner-authenticated active elevation and chain-recovery proofs.

Zero third-party dependencies, no upward imports. Authorizations are bound via
HMAC-SHA256 using a host-local owner key (never auto-created during verify) to
the canonical Git common-dir (or resolved non-Git root) so linked worktrees
share one authoritative boundary. Caller-supplied ``auth_source`` labels are
always ignored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_json
from synodx.runtime.paths import reject_reparse_chain, resolve_git_common_dir

MODE_AUTHORIZATION_SCHEMA = "owner-mode-authorization/1"
CHAIN_RECOVERY_PROOF_SCHEMA = "owner-chain-recovery-proof/1"
OWNER_KEY_SCHEMA = "synodx-owner-elevation-key/1"
OWNER_KEY_ENV = "SYNODX_OWNER_ELEVATION_KEY_PATH"
DEFAULT_MODE_AUTH_TTL_SEC = 86400 * 30
DEFAULT_CHAIN_RECOVERY_TTL_SEC = 900
_PROJECT_SCHEMA = "project-coop-config/1"


class OwnerElevationError(ValueError):
    """Fail-closed owner authorization error with stable machine code."""

    def __init__(self, code: str, message: str = "", *, status_code: int = 403) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def default_owner_key_path(home_dir: Path | None = None) -> Path:
    """Resolve host owner key path; honors ``SYNODX_OWNER_ELEVATION_KEY_PATH``."""
    if home_dir is None:
        override = os.environ.get(OWNER_KEY_ENV, "").strip()
        if override:
            return Path(override)
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".synodx" / "owner-elevation-key.json"


def resolve_mode_auth_binding_target(project_root: Path | str) -> str:
    """Return canonical posix path of Git common-dir or resolved non-Git root."""
    root = Path(project_root)
    common = resolve_git_common_dir(root)
    target = common if common is not None else root
    try:
        resolved = target.resolve(strict=False)
    except (OSError, ValueError):
        resolved = target.absolute()
    text = resolved.as_posix()
    return text.lower() if os.name == "nt" else text


def is_legacy_coordination_config_path(project_root: Path | str, config_path: Path | str) -> bool:
    """True when ``config_path`` targets legacy ``<root>/coordination/project-config.json``."""
    root = Path(project_root)
    legacy = root / "coordination" / "project-config.json"
    try:
        left = os.path.normcase(os.path.abspath(str(Path(config_path).resolve(strict=False))))
        right = os.path.normcase(os.path.abspath(str(legacy.resolve(strict=False))))
    except (OSError, ValueError):
        return False
    return left == right


def _canonical_json_bytes(payload: Mapping) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sign_payload(key_bytes: bytes, payload: Mapping) -> str:
    return hmac.new(key_bytes, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()


def _parse_key_doc(path: Path) -> bytes | None:
    try:
        reject_reparse_chain(path)
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(raw, Mapping) or raw.get("schema") != OWNER_KEY_SCHEMA:
        return None
    key_hex = raw.get("key_hex")
    if not isinstance(key_hex, str) or len(key_hex) < 64:
        return None
    try:
        data = bytes.fromhex(key_hex)
    except ValueError:
        return None
    return data if len(data) >= 32 else None


def load_owner_key(*, key_path: Path | None = None, home_dir: Path | None = None) -> bytes | None:
    """Read host owner key bytes without creating anything on disk."""
    path = Path(key_path) if key_path is not None else default_owner_key_path(home_dir)
    if not path.is_file():
        return None
    return _parse_key_doc(path)


def ensure_owner_key(*, key_path: Path | None = None, home_dir: Path | None = None) -> bytes:
    """Load or initialize the local owner signing key (called only on owner mint)."""
    path = Path(key_path) if key_path is not None else default_owner_key_path(home_dir)
    existing = load_owner_key(key_path=path)
    if existing is not None:
        return existing
    if path.exists():
        raise OwnerElevationError("owner_key_corrupt", status_code=500)
    try:
        reject_reparse_chain(path.parent)
    except (OSError, ValueError) as exc:
        raise OwnerElevationError("owner_key_path_unsafe", status_code=500) from exc
    raw_key = secrets.token_bytes(32)
    doc = {
        "schema": OWNER_KEY_SCHEMA,
        "key_id": hashlib.sha256(raw_key).hexdigest()[:16],
        "key_hex": raw_key.hex(),
        "created_at": int(time.time()),
    }
    atomic_write_json(path, doc, prefix=".owner-key-", indent=2, sort_keys=True, trailing_newline=True)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return raw_key


def _clock(now_ts: float | int | None) -> int:
    return int(time.time() if now_ts is None else now_ts)


def _strip_proof_sig(raw: Mapping) -> tuple[dict, str]:
    sig = raw.get("hmac_sha256")
    if not isinstance(sig, str) or len(sig) != 64:
        raise OwnerElevationError("owner_proof_invalid")
    body = {k: v for k, v in raw.items() if k not in ("hmac_sha256", "auth_source")}
    return body, sig.lower()


def _valid_window(body: Mapping, now: int) -> tuple[int, int]:
    issued_at = body.get("issued_at")
    expires_at = body.get("expires_at")
    if type(issued_at) is not int or type(expires_at) is not int:
        raise OwnerElevationError("owner_proof_invalid")
    if expires_at <= issued_at or now < issued_at - 60 or now >= expires_at:
        raise OwnerElevationError("owner_proof_expired")
    return issued_at, expires_at


def _require_hmac(key_bytes: bytes | None, body: Mapping, sig: str) -> None:
    if not key_bytes:
        raise OwnerElevationError("owner_key_unavailable")
    expected = _sign_payload(key_bytes, body)
    if not hmac.compare_digest(expected, sig):
        raise OwnerElevationError("owner_proof_signature_invalid")


def sign_module_authorization(root, payload: Mapping) -> dict:
    """Called only by the local owner's explicit module authorization command."""
    body = dict(schema="owner-module-authorization/1",
                binding_target=resolve_mode_auth_binding_target(root), grant=dict(payload))
    key = load_owner_key()
    if not key:
        raise OwnerElevationError("owner_key_unavailable")
    return {**body, "hmac_sha256": _sign_payload(key, body)}


def verify_module_authorization(root, proof: Mapping) -> dict:
    if not isinstance(proof, Mapping) or set(proof) != {"schema", "binding_target", "grant", "hmac_sha256"}:
        raise OwnerElevationError("owner_proof_invalid")
    body, sig = _strip_proof_sig(proof)
    if (body["schema"] != "owner-module-authorization/1" or not isinstance(body["grant"], dict)
            or body["binding_target"] != resolve_mode_auth_binding_target(root)):
        raise OwnerElevationError("owner_proof_invalid")
    _require_hmac(load_owner_key(), body, sig)
    return body["grant"]


def issue_owner_mode_authorization(
    project_root: Path | str,
    *,
    project_id: str,
    actor_id: str = "local-owner",
    ttl_sec: int = DEFAULT_MODE_AUTH_TTL_SEC,
    now_ts: float | int | None = None,
    key_bytes: bytes | None = None,
    key_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict:
    """Mint a signed ``owner-mode-authorization/1`` proof for ``mode="active"``."""
    pid = str(project_id or "").strip()
    actor = str(actor_id or "").strip()
    if not pid or not actor:
        raise OwnerElevationError("owner_proof_invalid", status_code=400)
    if type(ttl_sec) is not int or ttl_sec <= 0:
        raise OwnerElevationError("owner_proof_invalid", status_code=400)
    now = _clock(now_ts)
    secret = key_bytes if key_bytes is not None else ensure_owner_key(key_path=key_path, home_dir=home_dir)
    body = {
        "schema": MODE_AUTHORIZATION_SCHEMA,
        "binding_target": resolve_mode_auth_binding_target(project_root),
        "project_id": pid,
        "config_schema": _PROJECT_SCHEMA,
        "mode": "active",
        "actor_id": actor,
        "issued_at": now,
        "expires_at": now + ttl_sec,
    }
    return {**body, "hmac_sha256": _sign_payload(secret, body)}


def verify_owner_active_elevation(
    project_root: Path | str,
    owner_proof: Mapping | None,
    *,
    project_id: str,
    now_ts: float | int | None = None,
    key_bytes: bytes | None = None,
    key_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict:
    """Verify signed active-elevation proof; ignores caller-supplied ``auth_source``."""
    if not isinstance(owner_proof, Mapping):
        raise OwnerElevationError("owner_authorization_required")
    body, sig = _strip_proof_sig(owner_proof)
    if body.get("schema") != MODE_AUTHORIZATION_SCHEMA:
        raise OwnerElevationError("owner_proof_invalid")
    if body.get("config_schema") != _PROJECT_SCHEMA or body.get("mode") != "active":
        raise OwnerElevationError("owner_proof_invalid")
    expected_target = resolve_mode_auth_binding_target(project_root)
    if body.get("binding_target") != expected_target:
        raise OwnerElevationError("owner_proof_binding_mismatch")
    pid = str(project_id or "").strip()
    if not pid or body.get("project_id") != pid:
        raise OwnerElevationError("owner_proof_project_mismatch")
    actor = body.get("actor_id")
    if not isinstance(actor, str) or not actor.strip():
        raise OwnerElevationError("owner_proof_invalid")
    _valid_window(body, _clock(now_ts))
    secret = key_bytes if key_bytes is not None else load_owner_key(key_path=key_path, home_dir=home_dir)
    _require_hmac(secret, body, sig)
    return {**body, "hmac_sha256": sig}


def validate_persisted_mode_authorization(
    project_root: Path | str,
    project_raw: Mapping,
    *,
    project_id: str,
    config_path: Path | str | None = None,
    now_ts: float | int | None = None,
    key_bytes: bytes | None = None,
    key_path: Path | None = None,
    home_dir: Path | None = None,
) -> tuple[bool, str | None]:
    """Return ``(ok, reason)`` for a project's persisted ``mode="active"`` claim.

    On Git repositories, legacy ``coordination/project-config.json`` can never grant
    ``active`` even if signed. Non-Git deployments explicitly passing a config file
    still require a valid host-owner-signed ``owner-mode-authorization/1`` bound to
    the resolved directory and ``project_id``.
    """
    if config_path is not None and is_legacy_coordination_config_path(project_root, config_path):
        if resolve_git_common_dir(project_root) is not None:
            return False, "legacy_config_cannot_grant_active"
    raw_auth = project_raw.get("mode_authorization") if isinstance(project_raw, Mapping) else None
    if not isinstance(raw_auth, Mapping):
        return False, "mode_authorization_missing"
    try:
        verify_owner_active_elevation(
            project_root, raw_auth, project_id=project_id,
            now_ts=now_ts, key_bytes=key_bytes, key_path=key_path, home_dir=home_dir)
    except OwnerElevationError as exc:
        return False, exc.code
    return True, None


def issue_owner_chain_recovery_proof(
    project_root: Path | str,
    *,
    chain_id: str,
    hop: int,
    operation_key: str,
    intent_id: str,
    intent_digest: str,
    actor_id: str = "local-owner",
    ttl_sec: int = DEFAULT_CHAIN_RECOVERY_TTL_SEC,
    now_ts: float | int | None = None,
    key_bytes: bytes | None = None,
    key_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict:
    """Mint a narrow scoped proof authorizing one ``reconcile_required -> advanced`` CAS."""
    for text in (chain_id, operation_key, intent_id, intent_digest, actor_id):
        if not isinstance(text, str) or not text.strip():
            raise OwnerElevationError("owner_proof_invalid", status_code=400)
    if type(hop) is not int or hop < 0 or type(ttl_sec) is not int or ttl_sec <= 0:
        raise OwnerElevationError("owner_proof_invalid", status_code=400)
    now = _clock(now_ts)
    secret = key_bytes if key_bytes is not None else ensure_owner_key(key_path=key_path, home_dir=home_dir)
    body = {
        "schema": CHAIN_RECOVERY_PROOF_SCHEMA,
        "binding_target": resolve_mode_auth_binding_target(project_root),
        "chain_id": chain_id.strip(),
        "hop": hop,
        "operation_key": operation_key.strip(),
        "intent_id": intent_id.strip(),
        "intent_digest": intent_digest.strip(),
        "actor_id": actor_id.strip(),
        "issued_at": now,
        "expires_at": now + ttl_sec,
    }
    return {**body, "hmac_sha256": _sign_payload(secret, body)}


def verify_owner_chain_recovery(
    project_root: Path | str,
    owner_proof: Mapping | None,
    *,
    chain_id: str,
    hop: int,
    operation_key: str,
    intent_id: str,
    intent_digest: str,
    now_ts: float | int | None = None,
    key_bytes: bytes | None = None,
    key_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict:
    """Verify exact chain/hop/operation/intent scope and expiry for recovery."""
    if not isinstance(owner_proof, Mapping):
        raise OwnerElevationError("owner_chain_recovery_required")
    body, sig = _strip_proof_sig(owner_proof)
    if body.get("schema") != CHAIN_RECOVERY_PROOF_SCHEMA:
        raise OwnerElevationError("owner_proof_invalid")
    if body.get("binding_target") != resolve_mode_auth_binding_target(project_root):
        raise OwnerElevationError("owner_proof_binding_mismatch")
    expected = {
        "chain_id": chain_id,
        "hop": hop,
        "operation_key": operation_key,
        "intent_id": intent_id,
        "intent_digest": intent_digest,
    }
    for key, val in expected.items():
        if body.get(key) != val:
            raise OwnerElevationError("owner_proof_scope_mismatch")
    actor = body.get("actor_id")
    if not isinstance(actor, str) or not actor.strip():
        raise OwnerElevationError("owner_proof_invalid")
    _valid_window(body, _clock(now_ts))
    secret = key_bytes if key_bytes is not None else load_owner_key(key_path=key_path, home_dir=home_dir)
    _require_hmac(secret, body, sig)
    return {**body, "hmac_sha256": sig}
