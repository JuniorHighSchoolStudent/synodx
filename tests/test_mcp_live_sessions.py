"""Exercise real long-lived transports against a disposable Git installation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from synodx.runtime.paths import win_long_path
from synodx.interfaces.remote.mcp_stdio_server import read_jsonrpc_message, write_jsonrpc_message


# Instrument the disposable install only. The test tool is unreachable in production.
_FIXTURE = '''
    if method == "ping" and params.get("fixture"):
        import os, time
        from synodx.storage.ledgers.store_locked_json import locked_file
        folder = Path(os.environ["SYNODX_TEST_ROOT"])
        name = params["fixture"]
        os.write(1, b"stray native output")
        print("stray Python output")
        if name.startswith("hold"):
            (folder / name).write_text("started")
            while not (folder / (name + ".go")).is_file():
                time.sleep(.02)
        counts = folder / "events"
        with locked_file(counts, lock_error_factory=lambda: ValueError("locked")):
            with counts.open("a", encoding="utf-8") as stream:
                stream.write(name + "\\n")
        if name == "crash":
            os._exit(73)
        from synodx.live_fixture import RELEASE
        return _ok(req_id, {"code": RELEASE, "pid": os.getpid()})
'''


class Connection:
    def __init__(self, install, env, project, framing):
        self.framing = framing
        self.worker = subprocess.Popen(
            [sys.executable, "-B", "-m", "synodx", "mcp", "--project", str(project)],
            cwd=install, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.results = queue.Queue()
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        while True:
            payload, framing = read_jsonrpc_message(self.worker.stdout)
            self.results.put((payload, framing))
            if payload is None:
                break

    def send(self, key, name="", method="ping", params=None):
        msg = {"jsonrpc": "2.0", "id": key, "method": method, "params": params or {"fixture": name}}
        write_jsonrpc_message(self.worker.stdin, msg, framing=self.framing)

    def receive(self, key):
        reply, framing = self.results.get(timeout=60)
        if not reply or reply.get("id") != key or framing != self.framing:
            raise AssertionError((key, reply, framing))
        return reply

    def close(self):
        self.worker.stdin.close()
        try:
            self.worker.wait(timeout=45)
        except subprocess.TimeoutExpired:
            self.worker.kill()
            self.worker.wait()
            raise
        finally:
            self.thread.join(timeout=5)
            self.worker.stdout.close()


class LiveSessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        # Keep the process cwd below Win32's limit while nested resources exceed MAX_PATH.
        home = self.base / ("r" * max(1, 115 - len(str(self.base))))
        home.mkdir()
        self.addCleanup(shutil.rmtree, win_long_path(home, always_prefix=True))
        self.install = self.base / "install"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(HOME=str(home), USERPROFILE=str(home), SYNODX_TEST_ROOT=str(self.base),
                        PYTHONDONTWRITEBYTECODE="1", SYNODX_REGISTRY_PATH=str(self.base / "projects.json"))
        src = Path(__file__).resolve().parents[1] / "synodx"
        shutil.copytree(src, self.install / "synodx", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.server = self.install / "synodx/interfaces/remote/mcp_stdio_server.py"
        marker = "def _dispatch(method, params, req_id, ctx):"
        original = self.server.read_text(encoding="utf8")
        self.assertIn(marker, original)
        self.server.write_text(original.replace(marker, marker + _FIXTURE), encoding="utf8")
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.release("A")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args], env=self.env, cwd=self.install,
            check=True, capture_output=True, timeout=90)

    def release(self, label):
        (self.install / "synodx/live_fixture.py").write_text(f"RELEASE = {label!r}\n", encoding="utf8")
        self.git("add", "synodx")
        self.git("commit", "-qm", label)

    def admin(self, action, generation=None, *, success=True):
        cmd = [sys.executable, "-B", "-m", "synodx", "mcp", "--project", str(self.base),
               "--release", action]
        if generation is not None:
            cmd.extend(["--expect-generation", str(generation)])
        run = subprocess.run(cmd, cwd=self.install, env=self.env, capture_output=True, timeout=75)
        self.assertEqual(run.returncode == 0, success, (run.stdout, run.stderr))
        return json.loads(run.stdout)

    def connect(self, name, framing):
        project = self.base / name
        project.mkdir()
        peer = Connection(self.install, self.env, project, framing)
        self.addCleanup(peer.close)
        peer.send(1, method="initialize")
        handshake = peer.receive(1)
        self.assertIn("protocolVersion", handshake.get("result", {}), handshake)
        return peer

    def wait_for_entry(self, name):
        path = self.base / name
        self.addCleanup((self.base / (name + ".go")).touch)
        deadline = time.monotonic() + 45
        while not path.is_file() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(path.is_file(), "request failed to enter fixture")

    def check_result(self, conn, key, expected, generation):
        res = conn.receive(key)["result"]
        self.assertEqual(res["code"], expected)
        meta = res["_meta"]["synodx"]
        self.assertEqual(meta["generation"], generation)
        self.assertEqual(meta["gateway_pid"], conn.worker.pid)
        self.assertNotEqual(res["pid"], conn.worker.pid)
        return meta["release_id"]

    def test_live_cutover_crash_and_rollback(self):
        self.assertEqual(self.admin("status")["generation"], 0)
        (self.install / "synodx/live_fixture.py").write_text("RELEASE='dirty'", encoding="utf8")
        one = self.connect("one", "line")
        two = self.connect("two", "content-length")
        a = self.admin("status")
        one.send(10, method="tools/call", params={
            "name": "coop_review_plan",
            "arguments": {"review_metadata": {"kind": "architecture_change"},
                          "plan_id": "preflight", "plan_markdown": "missing priors",
                          "author_family": "fixture", "wait_seconds": 20},
        })
        preflight = one.receive(10)
        self.assertIn("missing_architecture_external_priors", json.dumps(preflight))
        one.send(2, "hold-A")
        self.wait_for_entry("hold-A")
        self.release("B")
        b = self.admin("publish", 1)
        self.assertNotEqual(a["release_id"], b["release_id"])
        for peer, project in ((one, "one"), (two, "two")):
            peer.send(30, method="tools/call", params={"name": "coop_config_get", "arguments": {}})
            info = peer.receive(30)["result"]
            self.assertEqual(info["structuredContent"]["effective"]["project_id"], project)
            self.assertEqual(info["_meta"]["synodx"]["release_id"], b["release_id"])
            peer.send(3, "after-publish")
            self.assertEqual(self.check_result(peer, 3, "B", 2), b["release_id"])
        (self.base / "hold-A.go").touch()
        self.assertEqual(self.check_result(one, 2, "A", 1), a["release_id"])
        one.send(4, "crash")
        self.assertEqual(one.receive(4)["error"]["data"]["code"], "mcp_worker_failed")
        one.send(5, "recovered")
        self.check_result(one, 5, "B", 2)
        two.send(6, "hold-B")
        self.wait_for_entry("hold-B")
        self.assertFalse(self.admin("rollback", 1, success=False)["ok"])
        rollback = self.admin("rollback", 2)
        self.assertEqual(rollback["release_id"], a["release_id"])
        for peer in (one, two):
            peer.send(7, "after-rollback")
            self.check_result(peer, 7, "A", 3)
        (self.base / "hold-B.go").touch()
        self.check_result(two, 6, "B", 2)
        self.assertCountEqual((self.base / "events").read_text().splitlines(),
                              ["hold-A", "after-publish", "after-publish", "crash", "recovered",
                               "hold-B", "after-rollback", "after-rollback"])
        self.assertEqual(one.worker.poll(), None)
        self.assertEqual(two.worker.poll(), None)
