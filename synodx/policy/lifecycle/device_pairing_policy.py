"""Zero-trust mobile device pairing, role checks, and ledger persistence."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_text, sha256_text as _sha256_text

DEVICE_LEDGER_SCHEMA = "paired-device-ledger/1"
DEVICE_ROLES = ("viewer", "operator", "owner")
ROLE_RANKS = {"viewer": 1, "operator": 2, "owner": 3}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})
PROXY_HEADERS: tuple[str, ...] = (
    "X-Forwarded-For", "X-Real-IP", "X-Forwarded-Proto", "X-Forwarded-Host",
    "Forwarded", "CF-Connecting-IP",
)
_CHALLENGE_GRACE_SEC = 3600
_LABEL_LIMIT = 64
_LABEL_FALLBACK = "mobile-pwa"
_LEDGER_LOCKS_GUARD = threading.Lock()
_LEDGER_LOCKS: dict[str, threading.RLock] = {}


class DevicePairingError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 403):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def default_device_ledger_path(project_root: Path) -> Path:
    root = Path(project_root)
    git_dir = root / ".git"
    project_config = root / "coordination" / "project-config.json"
    if git_dir.is_dir() and not project_config.is_file():
        return git_dir / "synodx" / "paired-devices.json"
    if (root / "coordination").is_dir():
        return root / "coordination" / ".runtime" / "paired-devices.json"
    return root / ".synodx" / "paired-devices.json"


def is_loopback_host(host: str | None) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    return normalized in _LOOPBACK_HOSTS


def extract_request_host(raw: str) -> str:
    if raw.startswith("["):
        end = raw.find("]")
        return raw[:end + 1] if end > 0 else raw
    return raw.split(":", 1)[0] if raw.count(":") == 1 else raw


def is_direct_loopback_request(handler) -> bool:
    peer = is_loopback_host(handler.client_address[0])
    raw = (handler.headers.get("Host") or "").strip()
    host_ok = not raw or is_loopback_host(extract_request_host(raw))
    proxied = any(handler.headers.get(name) for name in PROXY_HEADERS)
    return bool(peer and host_ok and not proxied)


def enforce_network_bind_guard(
    bind_host: str, *, pairing_enabled: bool = False, secure_transport: bool = False, allow_lan_pairing: bool = False,
) -> dict:
    if is_loopback_host(bind_host):
        return {"allowed": True, "mode": "loopback", "bind_host": bind_host}
    if not bind_host or not isinstance(bind_host, str):
        raise DevicePairingError("invalid_bind_host", status_code=400)
    if pairing_enabled and (secure_transport or allow_lan_pairing):
        return {"allowed": True, "mode": "paired_remote", "bind_host": bind_host}
    raise DevicePairingError("unsafe_non_loopback_bind_rejected", status_code=403)


def _same_digest(left: object, right: object) -> bool:
    if not isinstance(left, str) or not isinstance(right, str) or len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)

def _require_role(role: str) -> None:
    if role not in ROLE_RANKS:
        raise DevicePairingError("invalid_device_role", status_code=400)

def _require_ttl(ttl_sec: int) -> None:
    valid_int = isinstance(ttl_sec, int) and not isinstance(ttl_sec, bool)
    if not valid_int or not 10 <= ttl_sec <= 600:
        raise DevicePairingError("invalid_pairing_ttl", status_code=400)

def _clean_label(device_label: object) -> str:
    text = device_label.strip()[:_LABEL_LIMIT] if isinstance(device_label, str) else ""
    return text or _LABEL_FALLBACK

def _clock(now_ts: float | None) -> float:
    return float(time.time() if now_ts is None else now_ts)

def _ledger_lock(ledger_path: Path) -> threading.RLock:
    key = os.path.normcase(str(Path(ledger_path).resolve()))
    with _LEDGER_LOCKS_GUARD:
        return _LEDGER_LOCKS.setdefault(key, threading.RLock())

def _load_ledger(ledger_path: Path) -> dict:
    path = Path(ledger_path)
    if not path.is_file():
        return {"schema": DEVICE_LEDGER_SCHEMA, "challenges": {}, "devices": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DevicePairingError("ledger_unreadable", status_code=500) from exc
    if not isinstance(payload, dict):
        raise DevicePairingError("ledger_invalid", status_code=500)
    challenges, devices = payload.get("challenges"), payload.get("devices")
    if not isinstance(challenges, dict) or not isinstance(devices, dict):
        raise DevicePairingError("ledger_invalid", status_code=500)
    return {"schema": DEVICE_LEDGER_SCHEMA, "challenges": challenges, "devices": devices}


def _write_ledger(ledger_path: Path, ledger: dict) -> None:
    payload = json.dumps(ledger, ensure_ascii=False, separators=(",", ":")) + "\n"
    atomic_write_text(Path(ledger_path), payload, prefix=".paired-devices-")


def _prune_challenges(challenges: dict, now: float) -> None:
    deadline = now - _CHALLENGE_GRACE_SEC
    stale = []
    for cid, item in challenges.items():
        expires_at = item.get("expires_at") if isinstance(item, dict) else None
        numeric = not isinstance(expires_at, bool) and isinstance(expires_at, (int, float))
        if numeric and float(expires_at) < deadline:
            stale.append(cid)
    for cid in stale:
        del challenges[cid]


def _public_device(device_id: str, record: dict, *, with_revoked_at: bool = False) -> dict:
    summary = {
        "device_id": str(record.get("device_id") or device_id),
        "device_label": record.get("device_label") or _LABEL_FALLBACK,
        "role": record.get("role"), "paired_at": record.get("paired_at"),
        "revoked": bool(record.get("revoked")),
        "has_pubkey": bool(record.get("device_pubkey")),
    }
    if with_revoked_at:
        summary["revoked_at"] = record.get("revoked_at")
    return summary


def _find_device(devices: dict, digest: str) -> tuple[str, dict] | None:
    for device_id, record in devices.items():
        if isinstance(record, dict) and _same_digest(record.get("token_sha256"), digest):
            return str(device_id), record
    return None


def _challenge_body(role: str, expires_at: float, one_time_code: str) -> dict:
    return {
        "role": role, "expires_at": expires_at, "consumed": False,
        "code_sha256": _sha256_text(one_time_code),
    }


def _challenge_result(
    challenge_id: str, one_time_code: str, role: str, endpoint_url: str, expires_at: float, ttl_sec: int,
) -> dict:
    endpoint = str(endpoint_url).strip()
    qr_payload = json.dumps(
        {"v": 1, "url": endpoint, "cid": challenge_id, "code": one_time_code, "role": role},
        separators=(",", ":"),
    )
    return {
        "challenge_id": challenge_id, "one_time_code": one_time_code, "role": role,
        "endpoint_url": endpoint, "expires_at": expires_at, "ttl_sec": ttl_sec,
        "qr_payload": qr_payload,
    }


def create_pairing_challenge(
    ledger_path: Path, *, role: str = "owner", endpoint_url: str = "http://127.0.0.1:8765",
    ttl_sec: int = 60, now_ts: float | None = None,
) -> dict:
    with _ledger_lock(ledger_path):
        _require_role(role)
        _require_ttl(ttl_sec)
        now = _clock(now_ts)
        expires_at = round(now + ttl_sec, 3)
        challenge_id = "chg-" + secrets.token_hex(6)
        one_time_code = secrets.token_urlsafe(18)
        ledger = _load_ledger(ledger_path)
        _prune_challenges(ledger["challenges"], now)
        ledger["challenges"][challenge_id] = _challenge_body(role, expires_at, one_time_code)
        _write_ledger(ledger_path, ledger)
        return _challenge_result(challenge_id, one_time_code, role, endpoint_url, expires_at, ttl_sec)


def _usable_challenge(ledger: dict, challenge_id: str, one_time_code: str, now: float) -> dict:
    challenge = ledger["challenges"].get(challenge_id)
    if not isinstance(challenge, dict):
        raise DevicePairingError("pairing_challenge_not_found", status_code=404)
    if challenge.get("consumed"):
        raise DevicePairingError("pairing_challenge_consumed", status_code=409)
    if now > float(challenge["expires_at"]):
        raise DevicePairingError("pairing_challenge_expired", status_code=410)
    digest = _sha256_text(str(one_time_code))
    if not _same_digest(digest, challenge.get("code_sha256")):
        raise DevicePairingError("pairing_code_invalid", status_code=403)
    return challenge


def _paired_device(
    challenge: dict, device_label: object, device_pubkey: str | None, now: float,
) -> tuple[dict, dict]:
    device_id = "dev-" + secrets.token_hex(6)
    device_token = secrets.token_urlsafe(32)
    label = _clean_label(device_label)
    paired_at = round(now, 3)
    role = challenge["role"]
    stored = {
        "device_id": device_id, "token_sha256": _sha256_text(device_token),
        "device_label": label, "role": role, "device_pubkey": device_pubkey,
        "paired_at": paired_at, "revoked": False, "revoked_at": None,
    }
    public = {
        "device_id": device_id, "device_token": device_token, "role": role,
        "device_label": label, "paired_at": paired_at,
    }
    return stored, public


def complete_device_pairing(
    ledger_path: Path, *, challenge_id: str, one_time_code: str,
    device_label: str = "mobile-pwa", device_pubkey: str | None = None,
    now_ts: float | None = None,
) -> dict:
    with _ledger_lock(ledger_path):
        now = _clock(now_ts)
        ledger = _load_ledger(ledger_path)
        challenge = _usable_challenge(ledger, challenge_id, one_time_code, now)
        stored, public = _paired_device(challenge, device_label, device_pubkey, now)
        challenge["consumed"] = True
        ledger["devices"][stored["device_id"]] = stored
        _write_ledger(ledger_path, ledger)
        return public


def verify_device_access(
    ledger_path: Path, supplied_token: str | None, *, required_role: str = "viewer",
) -> dict:
    _require_role(required_role)
    if not isinstance(supplied_token, str) or not supplied_token.strip():
        raise DevicePairingError("device_auth_required", status_code=401)
    digest = _sha256_text(supplied_token.strip())
    found = _find_device(_load_ledger(ledger_path)["devices"], digest)
    if found is None:
        raise DevicePairingError("device_token_invalid", status_code=401)
    device_id, record = found
    if record.get("revoked"):
        raise DevicePairingError("device_revoked", status_code=403)
    role = record.get("role")
    if role not in ROLE_RANKS or ROLE_RANKS[role] < ROLE_RANKS[required_role]:
        raise DevicePairingError("insufficient_device_role", status_code=403)
    return _public_device(device_id, record)


def list_paired_devices(ledger_path: Path) -> list[dict]:
    path = Path(ledger_path)
    if not path.is_file():
        return []
    rows = []
    for device_id, record in _load_ledger(path)["devices"].items():
        if isinstance(record, dict):
            rows.append(_public_device(str(device_id), record, with_revoked_at=True))
    return rows


def revoke_paired_device(
    ledger_path: Path, device_id: str, *, now_ts: float | None = None,
) -> dict:
    with _ledger_lock(ledger_path):
        ledger = _load_ledger(ledger_path)
        record = ledger["devices"].get(device_id)
        if not isinstance(record, dict):
            raise DevicePairingError("device_not_found", status_code=404)
        record["revoked"] = True
        record["revoked_at"] = round(_clock(now_ts), 3)
        _write_ledger(ledger_path, ledger)
        return _public_device(str(device_id), record, with_revoked_at=True)
