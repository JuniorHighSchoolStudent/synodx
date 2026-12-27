"""Tests for zero-trust device pairing and the non-loopback bind guard."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.device_pairing_policy import (
    DEVICE_LEDGER_SCHEMA,
    DEVICE_ROLES,
    ROLE_RANKS,
    DevicePairingError,
    complete_device_pairing,
    create_pairing_challenge,
    default_device_ledger_path,
    enforce_network_bind_guard,
    is_loopback_host,
    list_paired_devices,
    revoke_paired_device,
    verify_device_access,
)

_PUBLIC_KEYS = {"device_id", "device_label", "role", "paired_at", "revoked", "has_pubkey"}


def _expect(case, code, status, func, *args, **kwargs):
    with case.assertRaises(DevicePairingError) as caught:
        func(*args, **kwargs)
    case.assertEqual(
        (caught.exception.code, caught.exception.status_code, str(caught.exception)),
        (code, status, code),
    )


def _issue(path, **kwargs):
    fields = {"role": "owner", "ttl_sec": 60, "now_ts": 1_700_000_000.0}
    fields.update(kwargs)
    return create_pairing_challenge(path, **fields)


def _finish(path, challenge, **kwargs):
    fields = {
        "challenge_id": challenge["challenge_id"],
        "one_time_code": challenge["one_time_code"],
        "now_ts": challenge["expires_at"],
    }
    fields.update(kwargs)
    return complete_device_pairing(path, **fields)


def _race_complete(barrier, path, challenge):
    barrier.wait()
    try:
        return complete_device_pairing(
            path, challenge_id=challenge["challenge_id"], one_time_code=challenge["one_time_code"],
            now_ts=challenge["expires_at"],
        )
    except DevicePairingError as exc:
        return exc


class DevicePairingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="device-pair-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.ledger = self.root / "ledger" / "paired-devices.json"

    def _read(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def test_error_defaults_and_role_order(self):
        self.assertEqual(DEVICE_ROLES, ("viewer", "operator", "owner"))
        self.assertEqual(ROLE_RANKS, {"viewer": 1, "operator": 2, "owner": 3})
        self.assertLess(ROLE_RANKS["viewer"], ROLE_RANKS["operator"])
        self.assertLess(ROLE_RANKS["operator"], ROLE_RANKS["owner"])
        bare = DevicePairingError("device_revoked")
        self.assertEqual((bare.code, bare.status_code, str(bare)), ("device_revoked", 403, "device_revoked"))
        custom = DevicePairingError("device_auth_required", "sign in", status_code=401)
        self.assertEqual((custom.status_code, str(custom)), (401, "sign in"))
        self.assertIsInstance(bare, ValueError)

    def test_observe_git_ledger_path_and_fallbacks(self):
        observe = self.root / "observe"
        (observe / ".git").mkdir(parents=True)
        (observe / "coordination").mkdir()
        git_ledger = observe / ".git" / "synodx" / "paired-devices.json"
        self.assertEqual(default_device_ledger_path(observe), git_ledger)
        configured = self.root / "configured"
        (configured / ".git").mkdir(parents=True)
        (configured / "coordination").mkdir()
        (configured / "coordination" / "project-config.json").write_text("{}", encoding="utf-8")
        runtime_ledger = configured / "coordination" / ".runtime" / "paired-devices.json"
        self.assertEqual(default_device_ledger_path(configured), runtime_ledger)
        coord = self.root / "coord"
        (coord / "coordination").mkdir(parents=True)
        coord_ledger = coord / "coordination" / ".runtime" / "paired-devices.json"
        self.assertEqual(default_device_ledger_path(coord), coord_ledger)
        bare = self.root / "bare"
        bare.mkdir()
        self.assertEqual(default_device_ledger_path(bare), bare / ".synodx" / "paired-devices.json")
        linked = self.root / "linked"
        linked.mkdir()
        (linked / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        self.assertEqual(default_device_ledger_path(linked), linked / ".synodx" / "paired-devices.json")

    def test_network_bind_guard(self):
        hosts = ("127.0.0.1", " localhost ", "::1", "[::1]", " [::FFFF:127.0.0.1] ")
        for host in hosts:
            self.assertTrue(is_loopback_host(host))
            allowed = enforce_network_bind_guard(host, pairing_enabled=True, secure_transport=False)
            self.assertEqual(allowed, {"allowed": True, "mode": "loopback", "bind_host": host})
        self.assertFalse(is_loopback_host(None))
        self.assertFalse(is_loopback_host("10.0.0.8"))
        self.assertFalse(is_loopback_host("[::1"))
        remote = enforce_network_bind_guard("10.0.0.8", pairing_enabled=True, secure_transport=True)
        self.assertEqual(remote, {"allowed": True, "mode": "paired_remote", "bind_host": "10.0.0.8"})
        _expect(self, "unsafe_non_loopback_bind_rejected", 403, enforce_network_bind_guard, "10.0.0.8")
        _expect(self, "unsafe_non_loopback_bind_rejected", 403, enforce_network_bind_guard, "0.0.0.0", pairing_enabled=True)
        _expect(self, "unsafe_non_loopback_bind_rejected", 403, enforce_network_bind_guard, "0.0.0.0", secure_transport=True)
        _expect(self, "invalid_bind_host", 400, enforce_network_bind_guard, "")
        _expect(self, "invalid_bind_host", 400, enforce_network_bind_guard, None)

    def test_challenge_validation_qr_and_defaults(self):
        _expect(self, "invalid_device_role", 400, create_pairing_challenge, self.ledger, role="guest")
        _expect(self, "invalid_pairing_ttl", 400, create_pairing_challenge, self.ledger, ttl_sec=9)
        _expect(self, "invalid_pairing_ttl", 400, create_pairing_challenge, self.ledger, ttl_sec=601)
        _expect(self, "invalid_pairing_ttl", 400, create_pairing_challenge, self.ledger, ttl_sec=10.0)
        _expect(self, "invalid_pairing_ttl", 400, create_pairing_challenge, self.ledger, ttl_sec=True)
        self.assertFalse(self.ledger.exists())
        created = create_pairing_challenge(
            self.ledger, role="operator", endpoint_url="  http://127.0.0.1:8765/pair  ", ttl_sec=600, now_ts=5,
        )
        self.assertEqual((created["expires_at"], created["endpoint_url"], created["ttl_sec"]), (605, "http://127.0.0.1:8765/pair", 600))
        self.assertRegex(created["challenge_id"], r"^chg-[0-9a-f]{12}$")
        qr = json.loads(created["qr_payload"])
        self.assertEqual(qr["v"], 1)
        self.assertEqual(qr["url"], created["endpoint_url"])
        self.assertEqual(qr["cid"], created["challenge_id"])
        self.assertEqual(qr["code"], created["one_time_code"])
        self.assertEqual(qr["role"], "operator")
        defaulted = create_pairing_challenge(self.ledger, now_ts=1)
        self.assertEqual(defaulted["role"], "owner")
        self.assertEqual(defaulted["ttl_sec"], 60)
        self.assertEqual(defaulted["endpoint_url"], "http://127.0.0.1:8765")
        self.assertEqual(defaulted["expires_at"], 61)

    def test_replay_expiry_and_code_mismatch(self):
        created = _issue(self.ledger, now_ts=2_000, ttl_sec=10, role="viewer")
        fields = {"challenge_id": created["challenge_id"], "one_time_code": created["one_time_code"]}
        _expect(self, "pairing_challenge_not_found", 404, complete_device_pairing, self.ledger, challenge_id="chg-missing", one_time_code="x", now_ts=2_001)
        _expect(self, "pairing_code_invalid", 403, complete_device_pairing, self.ledger, challenge_id=created["challenge_id"], one_time_code="wrong-code", now_ts=2_001)
        self.assertFalse(self._read()["challenges"][created["challenge_id"]]["consumed"])
        _expect(self, "pairing_challenge_expired", 410, complete_device_pairing, self.ledger, challenge_id=created["challenge_id"], one_time_code="wrong-code", now_ts=2_010.001)
        _expect(self, "pairing_challenge_expired", 410, complete_device_pairing, self.ledger, now_ts=2_010.001, **fields)
        self.assertFalse(self._read()["challenges"][created["challenge_id"]]["consumed"])
        paired = complete_device_pairing(self.ledger, device_label="  handset  ", now_ts=created["expires_at"], **fields)
        self.assertEqual(paired["paired_at"], created["expires_at"])
        self.assertEqual(paired["device_label"], "handset")
        self.assertEqual(paired["role"], "viewer")
        self.assertRegex(paired["device_id"], r"^dev-[0-9a-f]{12}$")
        _expect(self, "pairing_challenge_consumed", 409, complete_device_pairing, self.ledger, now_ts=created["expires_at"] + 9_999, **fields)
        self.assertEqual(len(self._read()["devices"]), 1)
        other = _finish(self.ledger, _issue(self.ledger, now_ts=3_000, ttl_sec=10))
        self.assertNotEqual(other["device_id"], paired["device_id"])

    def test_prune_keeps_grace_window_and_devices(self):
        old = _issue(self.ledger, now_ts=1_000, ttl_sec=10)
        paired = _finish(self.ledger, old, now_ts=1_001)
        border = _issue(self.ledger, now_ts=1_010 + 3_600, ttl_sec=10)
        payload = self._read()
        self.assertIn(old["challenge_id"], payload["challenges"])
        self.assertIn(border["challenge_id"], payload["challenges"])
        fresh = _issue(self.ledger, now_ts=1_010 + 3_600 + 1, ttl_sec=10)
        payload = self._read()
        self.assertNotIn(old["challenge_id"], payload["challenges"])
        self.assertIn(border["challenge_id"], payload["challenges"])
        self.assertIn(fresh["challenge_id"], payload["challenges"])
        self.assertEqual(payload["devices"][paired["device_id"]]["revoked"], False)
        self.assertNotIn(old["one_time_code"], payload["challenges"][border["challenge_id"]].values())

    def test_disk_keeps_hashes_without_plaintext_secrets(self):
        created = _issue(self.ledger, now_ts=30, role="owner")
        paired = _finish(self.ledger, created, device_pubkey="pk-1", device_label="pocket")
        payload = self._read()
        self.assertEqual(payload["schema"], DEVICE_LEDGER_SCHEMA)
        challenge = payload["challenges"][created["challenge_id"]]
        self.assertEqual(set(challenge), {"role", "expires_at", "code_sha256", "consumed"})
        self.assertTrue(challenge["consumed"])
        code_hash = hashlib.sha256(created["one_time_code"].encode("utf-8")).hexdigest()
        self.assertEqual(challenge["code_sha256"], code_hash)
        self.assertNotIn(created["one_time_code"], challenge.values())
        device = payload["devices"][paired["device_id"]]
        expected = {"device_id", "token_sha256", "device_label", "role", "device_pubkey", "paired_at", "revoked", "revoked_at"}
        self.assertEqual(set(device), expected)
        token_hash = hashlib.sha256(paired["device_token"].encode("utf-8")).hexdigest()
        self.assertEqual(device["token_sha256"], token_hash)
        self.assertNotIn(paired["device_token"], device.values())
        self.assertNotIn(created["qr_payload"], self.ledger.read_text(encoding="utf-8"))
        leftovers = [path.name for path in self.ledger.parent.iterdir() if path.name.startswith(".paired-devices-")]
        self.assertEqual(leftovers, [])

    def test_role_hierarchy_labels_and_pubkey(self):
        viewer = _finish(self.ledger, _issue(self.ledger, role="viewer", now_ts=10))
        operator = _finish(
            self.ledger, _issue(self.ledger, role="operator", now_ts=20), device_label="ops-handset",
        )
        owner = _finish(
            self.ledger, _issue(self.ledger, role="owner", now_ts=30), device_pubkey="pk-owner",
        )
        long_label = _finish(self.ledger, _issue(self.ledger, role="viewer", now_ts=40), device_label="  " + ("n" * 80))
        blank = _finish(self.ledger, _issue(self.ledger, role="viewer", now_ts=50), device_label=" \n ")
        self.assertEqual(long_label["device_label"], "n" * 64)
        self.assertEqual(blank["device_label"], "mobile-pwa")
        _expect(self, "insufficient_device_role", 403, verify_device_access, self.ledger, viewer["device_token"], required_role="operator")
        _expect(self, "insufficient_device_role", 403, verify_device_access, self.ledger, viewer["device_token"], required_role="owner")
        _expect(self, "insufficient_device_role", 403, verify_device_access, self.ledger, operator["device_token"], required_role="owner")
        ops = verify_device_access(self.ledger, operator["device_token"], required_role="operator")
        self.assertEqual(ops["device_label"], "ops-handset")
        self.assertFalse(ops["has_pubkey"])
        self.assertEqual(set(ops), _PUBLIC_KEYS)
        for required in DEVICE_ROLES:
            seen = verify_device_access(self.ledger, "\n " + owner["device_token"] + " ", required_role=required)
            self.assertEqual(seen["device_id"], owner["device_id"])
            self.assertTrue(seen["has_pubkey"])
            self.assertFalse(seen["revoked"])
            self.assertNotIn("device_token", seen)
        view = verify_device_access(self.ledger, viewer["device_token"], required_role="viewer")
        self.assertEqual(view["role"], "viewer")

    def test_revocation_auth_errors_and_readonly_list(self):
        missing = self.root / "missing" / "paired-devices.json"
        self.assertEqual(list_paired_devices(missing), [])
        _expect(self, "device_auth_required", 401, verify_device_access, missing, None)
        _expect(self, "device_auth_required", 401, verify_device_access, missing, "   ")
        _expect(self, "device_token_invalid", 401, verify_device_access, missing, "not-a-token")
        _expect(self, "invalid_device_role", 400, verify_device_access, missing, "token-value", required_role="admin")
        _expect(self, "device_not_found", 404, revoke_paired_device, missing, "dev-missing", now_ts=3)
        self.assertFalse(missing.exists())
        paired = _finish(self.ledger, _issue(self.ledger, now_ts=70), device_pubkey="")
        _expect(self, "device_token_invalid", 401, verify_device_access, self.ledger, paired["device_token"] + "x")
        revoked = revoke_paired_device(self.ledger, paired["device_id"], now_ts=80)
        self.assertTrue(revoked["revoked"])
        self.assertEqual(revoked["revoked_at"], 80)
        self.assertFalse(revoked["has_pubkey"])
        _expect(self, "device_revoked", 403, verify_device_access, self.ledger, paired["device_token"])
        _expect(self, "device_not_found", 404, revoke_paired_device, self.ledger, "dev-absent")
        rows = list_paired_devices(self.ledger)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["revoked"])
        self.assertNotIn("token_sha256", rows[0])
        self.assertNotIn("code_sha256", rows[0])
        self.assertEqual(sum(1 for row in rows if not row.get("revoked")), 0)
        before = self.ledger.read_bytes()
        self.assertEqual(list_paired_devices(self.ledger), rows)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_corrupt_ledger_fails_closed(self):
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text("{", encoding="utf-8")
        _expect(self, "ledger_unreadable", 500, list_paired_devices, self.ledger)
        self.ledger.write_text("[]", encoding="utf-8")
        _expect(self, "ledger_invalid", 500, verify_device_access, self.ledger, "token-value")
        self.ledger.write_text('{"challenges": {}, "devices": []}', encoding="utf-8")
        _expect(self, "ledger_invalid", 500, revoke_paired_device, self.ledger, "dev-x")
        _expect(self, "pairing_challenge_not_found", 404, complete_device_pairing, self.root / "absent.json", challenge_id="chg-none", one_time_code="nope", now_ts=1)
        self.assertFalse((self.root / "absent.json").exists())

    def test_concurrent_single_use_challenge_allows_only_one_winner(self):
        created = _issue(self.ledger, now_ts=5_000, ttl_sec=60)
        barrier = threading.Barrier(8)
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = [pool.submit(_race_complete, barrier, self.ledger, created) for _ in range(8)]
            results = [job.result() for job in jobs]
        winners = [item for item in results if isinstance(item, dict)]
        consumed = [item for item in results if isinstance(item, DevicePairingError)]
        self.assertEqual((len(winners), len(consumed)), (1, 7))
        self.assertTrue(all(item.code == "pairing_challenge_consumed" and item.status_code == 409 for item in consumed))
        payload = self._read()
        self.assertEqual(len(payload["devices"]), 1)
        self.assertTrue(payload["challenges"][created["challenge_id"]]["consumed"])


if __name__ == "__main__":
    unittest.main()
