import base64
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from synodx.interfaces.remote import e2ee_blind_relay as relay


def post(url, body):
    request = Request(url + "/relay/v1/push", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def pull(url, recipient, after_seq=0):
    query = urlencode({"channel_id": "pool-alpha", "recipient": recipient, "after_seq": after_seq})
    with urlopen(url + "/relay/v1/pull?" + query, timeout=5) as response:
        return json.load(response)["envelopes"]


class E2EEBlindRelayTests(unittest.TestCase):
    def setUp(self):
        self.server = relay.make_blind_relay_server()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])
        self.host = None
        self.mobile = None
        if relay.has_mobile_crypto():
            host_keys = relay.generate_x25519_keypair()
            mobile_keys = relay.generate_x25519_keypair()
            self.host = relay.derive_channel_session(host_keys["private_key"], mobile_keys["public_key"], channel_id="pool-alpha", role="host")
            self.mobile = relay.derive_channel_session(mobile_keys["private_key"], host_keys["public_key"], channel_id="pool-alpha", role="mobile")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def require_crypto(self):
        if self.host is None:
            self.skipTest("mobile-crypto is unavailable")

    def test_live_roundtrip_is_opaque(self):
        self.require_crypto()
        bridge = relay.HostOutboundRelayBridge(self.url, self.host, lambda msg: {"result": msg["project"], "diff": msg["diff"]})
        request = self.mobile.seal_message({"project": "sample-project", "diff": "secret-diff-line"})
        self.assertEqual(post(self.url, request), {"ok": True})
        self.assertEqual(bridge.pump_once(), 1)
        replies = pull(self.url, "mobile")
        self.assertEqual(len(replies), 1)
        self.assertEqual(self.mobile.open_message(replies[0]), {"result": "sample-project", "diff": "secret-diff-line"})
        with self.server.relay_state.lock:
            stored = json.dumps([list(queue) for queue in self.server.relay_state.queues.values()]).encode()
            self.assertEqual(self.server.relay_state.total_routed_frames, 2)
        self.assertNotIn(b"secret-diff-line", stored)
        self.assertNotIn(b"sample-project", stored)
        self.assertEqual(bridge.pump_once(), 0)
        with urlopen(self.url + "/relay/v1/health", timeout=5) as response:
            self.assertEqual(json.load(response), {"ok": True, "mode": "zero_knowledge_blind_relay", "routed_frames": 2})

    def test_rejects_plaintext_and_extra_fields(self):
        self.require_crypto()
        envelope = self.mobile.seal_message({"message": "safe"})
        for extra in ({"plaintext": "secret"}, {"unexpected": 1}):
            with self.subTest(extra=extra):
                with self.assertRaises(HTTPError) as error:
                    post(self.url, {**envelope, **extra})
                self.assertEqual(error.exception.code, 400)
                self.assertEqual(json.load(error.exception), {"error": "blind_envelope_schema_violation"})
                error.exception.close()
        self.assertEqual(self.server.relay_state.total_routed_frames, 0)

    def test_replay_and_reflection(self):
        self.require_crypto()
        envelope = self.mobile.seal_message({"message": "hello"})
        with self.assertRaises(relay.RelaySecurityError) as error:
            self.mobile.open_message(envelope)
        self.assertEqual(error.exception.code, "envelope_routing_mismatch")
        self.assertEqual(self.host.open_message(envelope), {"message": "hello"})
        with self.assertRaises(relay.RelaySecurityError) as error:
            self.host.open_message(envelope)
        self.assertEqual(error.exception.code, "e2ee_replay_detected")

    def test_ciphertext_and_aad_tampering(self):
        self.require_crypto()
        for field in ("ciphertext", "seq"):
            with self.subTest(field=field):
                envelope = self.mobile.seal_message({"message": "hello"})
                modified = dict(envelope)
                if field == "seq":
                    modified[field] += 1
                else:
                    data = bytearray(base64.urlsafe_b64decode(modified[field]))
                    data[0] ^= 1
                    modified[field] = base64.urlsafe_b64encode(data).decode()
                previous = self.host.last_recv_seq
                with self.assertRaises(relay.RelaySecurityError) as error:
                    self.host.open_message(modified)
                self.assertEqual(error.exception.code, "e2ee_integrity_failed")
                self.assertEqual(self.host.last_recv_seq, previous)
                self.assertEqual(self.host.open_message(envelope), {"message": "hello"})

    def test_missing_crypto_fails_closed(self):
        with patch.object(relay, "_FORCE_DISABLE_CRYPTO", True):
            self.assertFalse(relay.has_mobile_crypto())
            with self.assertRaises(relay.RelayCapabilityError) as error:
                relay.generate_x25519_keypair()
            self.assertEqual(error.exception.code, "capability_missing")
            with self.assertRaises(relay.RelayCapabilityError) as error:
                relay.derive_channel_session("", "", channel_id="pool-alpha", role="host")
            self.assertEqual(error.exception.code, "capability_missing")
            if self.host is not None:
                for operation in (lambda: self.host.open_message({}), lambda: self.mobile.seal_message({})):
                    with self.assertRaises(relay.RelayCapabilityError) as error:
                        operation()
                    self.assertEqual(error.exception.code, "capability_missing")

    def test_retry_pending_reply_after_post_failure(self):
        self.require_crypto()
        post(self.url, self.mobile.seal_message({"message": "hello"}))
        calls = []
        bridge = relay.HostOutboundRelayBridge(self.url, self.host, lambda msg: calls.append(msg) or {"ok": True})
        original = relay.urlopen
        with patch.object(relay, "urlopen", side_effect=[original(self.url + "/relay/v1/pull?" + urlencode({"channel_id": "pool-alpha", "recipient": "host", "after_seq": 0}), timeout=5), OSError("offline")]):
            with self.assertRaises(OSError):
                bridge.pump_once()
        self.assertEqual(bridge.last_pulled_seq, 0)
        self.assertEqual(bridge.pump_once(), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.mobile.open_message(pull(self.url, "mobile")[0]), {"ok": True})

    def test_bridge_drops_forged_poison_envelope_and_continues(self):
        self.require_crypto()
        forged = self.mobile.seal_message({"message": "forged"})
        raw = bytearray(base64.urlsafe_b64decode(forged["ciphertext"]))
        raw[0] ^= 1
        forged["ciphertext"] = base64.urlsafe_b64encode(raw).decode()
        valid = self.mobile.seal_message({"message": "kept"})
        self.assertEqual(post(self.url, forged), {"ok": True})
        self.assertEqual(post(self.url, valid), {"ok": True})
        bridge = relay.HostOutboundRelayBridge(self.url, self.host, lambda msg: {"echo": msg["message"]})
        self.assertEqual(bridge.pump_once(), 1)
        self.assertEqual(bridge.dropped_frames, 1)
        self.assertGreaterEqual(bridge.last_pulled_seq, 2)
        replies = pull(self.url, "mobile")
        self.assertEqual(len(replies), 1)
        self.assertEqual(self.mobile.open_message(replies[0]), {"echo": "kept"})


if __name__ == "__main__":
    unittest.main()
