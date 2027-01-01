"""Release-store isolation, fail-closed activation and recovery tests."""
from __future__ import annotations

import concurrent.futures
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from synodx.interfaces.remote import mcp_release as releases, mcp_worker as workers
from synodx.interfaces.remote.mcp_gateway import _execute

_STUB = """
METHOD_NOT_FOUND = -32601
def handle_mcp_request(message, **kwargs):
    method = message['method']
    values = {
        'initialize': {'protocolVersion': 'v', 'serverInfo': {'name': 'test', 'version': '1'}},
        'tools/list': {'tools': [{'name': 'one'}]},
        'resources/list': {'resources': [{'uri': 'test://one'}]},
        'ping': {'value': 'A'},
    }
    if method not in values:
        return {'error': {'code': METHOD_NOT_FOUND}}
    return {'jsonrpc':'2.0', 'id':message['id'], 'result':values[method]}
"""
_SERVER = "synodx/interfaces/remote/mcp_stdio_server.py"
_STORAGE = "synodx/storage/__init__.py"
_WORKER = "synodx/interfaces/remote/mcp_worker.py"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.files = {
            "synodx/__init__.py": b"", _STORAGE: b"",
            _WORKER: Path(workers.__file__).read_bytes(), _SERVER: _STUB.encode(),
            "synodx/interfaces/remote/mcp_release.py": b"class ReleaseError(ValueError): pass",
        }
        self.enterContext(patch.object(releases, "release_home", return_value=self.home))
        for name in ("_git_package", "_wheel_package"):
            self.enterContext(patch.object(releases, name, side_effect=self.source))
        self.original = releases.manage_release("publish", 0)

    def source(self, root):
        return dict(self.files), "fixture"

    def ping(self):
        version = releases.pin_release(self.home)
        return _execute(self.home, version, {"jsonrpc": "2.0", "id": 9, "method": "ping"}, {})

    def test_discovery_storage_and_startup_rejections_do_not_change_active(self):
        for before, after in (
            ("'version': '1'", "'version': '2'"),
            ("'test://one'", "'test://two'"),
            ("'one'", "'two'"),
            ("'ping':", "'prompts/list': {}, 'ping':"),
            ("'ping':", "'resources/templates/list': {}, 'ping':"),
            ("'tools':", "'nextCursor': '2', 'tools':"),
            ("METHOD_NOT_FOUND =", "invalid syntax"),
        ):
            with self.subTest(change=after):
                self.files[_SERVER] = _STUB.replace(before, after).encode()
                with self.assertRaises(releases.ReleaseError):
                    releases.manage_release("publish", 1)
                self.assertEqual(releases.manage_release("status", None), self.original)
        self.files[_SERVER] = _STUB.encode()
        self.files[_STORAGE] = b"ABI = 2"
        with self.assertRaisesRegex(ValueError, "incompatible"):
            releases.manage_release("publish", 1)
        self.assertEqual(self.ping()["result"]["value"], "A")

    def test_slow_preflight_allows_admission_and_publishers_compare_generation(self):
        self.files[_SERVER] = _STUB.replace("'A'", "'B'").encode()
        barrier = threading.Barrier(3, timeout=30)
        release = threading.Event()
        invoke = workers.invoke

        def probe(path, payload, **options):
            if payload.get("preflight"):
                barrier.wait()
                if not release.wait(30):
                    raise TimeoutError("test barrier")
            return invoke(path, payload, **options)

        with patch.object(workers, "invoke", side_effect=probe), concurrent.futures.ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(releases.manage_release, "publish", 1) for _ in range(2)]
            try:
                barrier.wait()
                self.assertEqual(self.ping()["result"]["value"], "A")
            finally:
                release.set()
        errors = [str(job.exception()) for job in jobs if job.exception()]
        self.assertEqual(errors, ["mcp_generation_changed"])
        self.assertEqual(self.ping()["result"]["value"], "B")
        self.assertEqual(releases.manage_release("publish", 2)["generation"], 2)

    def test_corruption_fails_closed_then_rollback_recovers(self):
        self.files[_SERVER] = _STUB.replace("'A'", "'B'").encode()
        version = releases.manage_release("publish", 1)
        (self.home / version["release_id"] / _SERVER).write_bytes(b"raise SystemExit(88)")
        self.assertEqual(self.ping()["error"]["data"]["code"], "mcp_release_corrupt")
        restored = releases.manage_release("rollback", 2)
        self.assertEqual(restored["release_id"], self.original["release_id"])
        self.assertEqual(self.ping()["result"]["value"], "A")
        pointer = self.home / "active.json"
        pointer.write_bytes(b"not-json")
        with self.assertRaisesRegex(ValueError, "pointer_invalid"):
            releases.pin_release(self.home, bootstrap=True)
        self.assertEqual(pointer.read_bytes(), b"not-json")

    def test_preflight_timeout_and_invalid_worker_response(self):
        self.files[_SERVER] = _STUB.replace("'A'", "'B'").encode()
        with patch.object(workers.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 30)):
            with self.assertRaisesRegex(ValueError, "preflight_timeout"):
                releases.manage_release("publish", 1)
        with patch("synodx.interfaces.remote.mcp_gateway.invoke", return_value={"jsonrpc": "2.0", "id": 7, "result": {}}):
            self.assertEqual(self.ping()["error"]["data"]["code"], "mcp_worker_invalid_reply")
        self.assertEqual(releases.manage_release("status", None), self.original)

    def test_transient_directory_lock_retries_only_staging(self):
        self.files[_SERVER] = _STUB.replace("'A'", "'B'").encode()
        rename = Path.rename
        attempts = []

        def temporarily_locked(stage, target):
            attempts.append(target)
            if len(attempts) == 1:
                raise PermissionError("simulation: staging handle still open")
            return rename(stage, target)

        with patch.object(Path, "rename", temporarily_locked):
            self.assertEqual(releases.manage_release("publish", 1)["generation"], 2)
        self.assertEqual(len(attempts), 2)
        self.files[_SERVER] = _STUB.replace("'A'", "'C'").encode()
        with patch.object(Path, "rename", side_effect=PermissionError("locked")):
            with self.assertRaisesRegex(ValueError, "mcp_stage_locked"):
                releases.manage_release("publish", 2)
        self.assertEqual(self.ping()["result"]["value"], "B")

    def test_no_cold_bootstrap_after_active_pointer_disappears(self):
        (self.home / "active.json").unlink()
        with self.assertRaisesRegex(ValueError, "mcp_no_active_release"):
            releases.pin_release(self.home, bootstrap=True)
