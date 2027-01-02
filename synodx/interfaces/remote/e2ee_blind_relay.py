import base64
import binascii
import json
import os
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    _CRYPTO_AVAILABLE = True
except ImportError:
    _CRYPTO_AVAILABLE = False

BLIND_ENVELOPE_SCHEMA = "e2ee-blind-envelope/1"
_ENVELOPE_KEYS = frozenset({"schema", "channel_id", "sender", "recipient", "seq", "nonce", "ciphertext"})
_FORCE_DISABLE_CRYPTO = False


class RelayCapabilityError(RuntimeError):
    def __init__(self, code: str = "capability_missing", message: str = ""):
        self.code = code
        super().__init__(message or code)


class RelaySecurityError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def has_mobile_crypto() -> bool:
    return _CRYPTO_AVAILABLE and not _FORCE_DISABLE_CRYPTO


def _require_mobile_crypto():
    if not has_mobile_crypto():
        raise RelayCapabilityError("capability_missing", "Install optional extra mobile-crypto for E2EE blind relay")


def _b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii")


def _unb64(value):
    if not isinstance(value, str):
        raise ValueError("Expected base64 string")
    return base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)


def generate_x25519_keypair() -> dict:
    _require_mobile_crypto()
    private = X25519PrivateKey.generate()
    private_raw = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    public_raw = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"private_key": _b64(private_raw), "public_key": _b64(public_raw)}


def derive_channel_session(local_private_b64: str, peer_public_b64: str, *, channel_id: str, role: str) -> "E2EESessionChannel":
    if role not in ("host", "mobile") or not isinstance(channel_id, str) or not channel_id:
        raise RelaySecurityError("invalid_channel_role")
    _require_mobile_crypto()
    try:
        private = X25519PrivateKey.from_private_bytes(_unb64(local_private_b64))
        public = X25519PublicKey.from_public_bytes(_unb64(peer_public_b64))
        shared = private.exchange(public)
        keys = HKDF(algorithm=hashes.SHA256(), length=64, salt=channel_id.encode("utf-8"), info=b"synodx-e2ee-blind-relay/1").derive(shared)
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise RelaySecurityError("invalid_channel_key") from exc
    send_key, recv_key = (keys[:32], keys[32:]) if role == "host" else (keys[32:], keys[:32])
    return E2EESessionChannel(channel_id, role, send_key, recv_key)


class E2EESessionChannel:
    def __init__(self, channel_id, role, send_key, recv_key):
        self.channel_id = channel_id
        self.role = role
        self.peer_role = "mobile" if role == "host" else "host"
        self._send_key = send_key
        self._recv_key = recv_key
        self.send_seq = 0
        self.last_recv_seq = 0
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()

    def seal_message(self, payload: dict) -> dict:
        _require_mobile_crypto()
        if not isinstance(payload, dict):
            raise RelaySecurityError("invalid_payload")
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        with self._send_lock:
            self.send_seq += 1
            seq = self.send_seq
            nonce = os.urandom(12)
            aad = f"{self.channel_id}:{self.role}:{self.peer_role}:{seq}".encode("utf-8")
            ciphertext = AESGCM(self._send_key).encrypt(nonce, raw, aad)
        return {"schema": BLIND_ENVELOPE_SCHEMA, "channel_id": self.channel_id, "sender": self.role, "recipient": self.peer_role, "seq": seq, "nonce": _b64(nonce), "ciphertext": _b64(ciphertext)}

    def open_message(self, envelope: dict) -> dict:
        _require_mobile_crypto()
        if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS or envelope.get("schema") != BLIND_ENVELOPE_SCHEMA:
            raise RelaySecurityError("invalid_blind_envelope")
        if envelope["channel_id"] != self.channel_id or envelope["sender"] != self.peer_role or envelope["recipient"] != self.role:
            raise RelaySecurityError("envelope_routing_mismatch")
        with self._recv_lock:
            seq = envelope["seq"]
            if type(seq) is not int or seq <= self.last_recv_seq:
                raise RelaySecurityError("e2ee_replay_detected")
            aad = f"{self.channel_id}:{self.peer_role}:{self.role}:{seq}".encode("utf-8")
            try:
                nonce = _unb64(envelope["nonce"])
                if len(nonce) != 12:
                    raise ValueError("Invalid nonce")
                raw = AESGCM(self._recv_key).decrypt(nonce, _unb64(envelope["ciphertext"]), aad)
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Expected JSON object")
            except Exception as exc:
                raise RelaySecurityError("e2ee_integrity_failed") from exc
            self.last_recv_seq = seq
            return payload


def _valid_opaque_envelope(envelope):
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        return False
    if envelope.get("schema") != BLIND_ENVELOPE_SCHEMA:
        return False
    if not isinstance(envelope["channel_id"], str) or not envelope["channel_id"]:
        return False
    if (envelope["sender"], envelope["recipient"]) not in (("host", "mobile"), ("mobile", "host")):
        return False
    if type(envelope["seq"]) is not int or envelope["seq"] < 1:
        return False
    try:
        return len(_unb64(envelope["nonce"])) == 12 and len(_unb64(envelope["ciphertext"])) >= 16
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        return False


class _RelayState:
    def __init__(self, max_queue_per_channel):
        self.lock = threading.Lock()
        self.queues = {}
        self.max_queue_per_channel = max_queue_per_channel
        self.total_routed_frames = 0

    def push(self, envelope):
        key = (envelope["channel_id"], envelope["recipient"])
        with self.lock:
            queue = self.queues.setdefault(key, deque(maxlen=self.max_queue_per_channel))
            queue.append(envelope.copy())
            self.total_routed_frames += 1

    def pull(self, channel_id, recipient, after_seq):
        with self.lock:
            return [item.copy() for item in self.queues.get((channel_id, recipient), ()) if item["seq"] > after_seq]


class BlindRelayServer(ThreadingHTTPServer):
    def __init__(self, server_address, max_queue_per_channel=64):
        if type(max_queue_per_channel) is not int or max_queue_per_channel < 1:
            raise ValueError("max_queue_per_channel must be a positive integer")
        self.relay_state = _RelayState(max_queue_per_channel)
        super().__init__(server_address, _BlindRelayHandler)


class _BlindRelayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _drain_unread_body(self):
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            pending = min(max(int(self.headers.get("Content-Length", "0")), 0), 1048576)
            if pending:
                self.rfile.read(pending)
        except (ValueError, OSError):
            return

    def _respond(self, status, body):
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if urlsplit(self.path).path != "/relay/v1/push":
            self._drain_unread_body()
            self._respond(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if length < 1 or length > 1048576:
                raise ValueError("Invalid body length")
            self._body_read = True
            envelope = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeError):
            self._drain_unread_body()
            self._respond(400, {"error": "blind_envelope_schema_violation"})
            return
        if not _valid_opaque_envelope(envelope):
            self._respond(400, {"error": "blind_envelope_schema_violation"})
            return
        self.server.relay_state.push(envelope)
        self._respond(200, {"ok": True})

    def do_GET(self):
        parsed = urlsplit(self.path)
        state = self.server.relay_state
        if parsed.path == "/relay/v1/health":
            with state.lock:
                count = state.total_routed_frames
            self._respond(200, {"ok": True, "mode": "zero_knowledge_blind_relay", "routed_frames": count})
            return
        if parsed.path != "/relay/v1/pull":
            self._respond(404, {"error": "not_found"})
            return
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if set(query) != {"channel_id", "recipient", "after_seq"} or any(len(v) != 1 for v in query.values()):
                raise ValueError("Invalid query")
            channel_id, recipient = query["channel_id"][0], query["recipient"][0]
            after_seq = int(query["after_seq"][0])
            if not channel_id or recipient not in ("host", "mobile") or after_seq < 0:
                raise ValueError("Invalid query")
        except ValueError:
            self._respond(400, {"error": "invalid_pull_query"})
            return
        self._respond(200, {"envelopes": state.pull(channel_id, recipient, after_seq)})


def make_blind_relay_server(host: str = "127.0.0.1", port: int = 0, *, max_queue_per_channel: int = 64) -> ThreadingHTTPServer:
    return BlindRelayServer((host, port), max_queue_per_channel)


class HostOutboundRelayBridge:
    def __init__(self, relay_url: str, session: E2EESessionChannel, local_handler):
        if session.role != "host":
            raise RelaySecurityError("invalid_channel_role")
        self.relay_url = relay_url.rstrip("/")
        self.session = session
        self.local_handler = local_handler
        self.last_pulled_seq = 0
        self.dropped_frames = 0
        self._pending = None
        self._lock = threading.Lock()

    def _post_pending(self, timeout_sec):
        seam = require_replay_seam_or_none("io.net.e2ee_blind_relay")
        if seam is not None:
            seam.deny_network_egress("io.net.e2ee_blind_relay", self.relay_url + "/relay/v1/push")
        seq, envelope = self._pending
        raw = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        request = Request(self.relay_url + "/relay/v1/push", data=raw, headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=timeout_sec) as response:
            result = json.load(response)
        if result.get("ok") is not True:
            raise RelaySecurityError("relay_push_failed")
        self.last_pulled_seq = seq
        self._pending = None

    def pump_once(self, *, timeout_sec: float = 5.0) -> int:
        seam = require_replay_seam_or_none("io.net.e2ee_blind_relay")
        if seam is not None:
            seam.deny_network_egress("io.net.e2ee_blind_relay", self.relay_url + "/relay/v1/pull")
        with self._lock:
            count = 0
            if self._pending is not None:
                self._post_pending(timeout_sec)
                count += 1
            query = urlencode({"channel_id": self.session.channel_id, "recipient": "host", "after_seq": self.last_pulled_seq})
            with urlopen(self.relay_url + "/relay/v1/pull?" + query, timeout=timeout_sec) as response:
                envelopes = json.load(response)["envelopes"]
            for envelope in envelopes:
                try:
                    message = self.session.open_message(envelope)
                except RelaySecurityError:
                    self.dropped_frames += 1
                    self.last_pulled_seq = max(self.last_pulled_seq, envelope["seq"])
                    continue
                reply = self.local_handler(message)
                sealed = self.session.seal_message(reply)
                self._pending = (envelope["seq"], sealed)
                self._post_pending(timeout_sec)
                count += 1
            return count
