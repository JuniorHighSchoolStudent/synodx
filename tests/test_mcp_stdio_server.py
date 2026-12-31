"""End-to-end tests for the stdio MCP JSON-RPC server."""

import io
import json
import unittest
from pathlib import Path

from synodx.interfaces.remote.mcp_stdio_server import MCP_PROTOCOL_VERSION, DASHBOARD_URI, handle_mcp_request, read_jsonrpc_message, serve_mcp_stdio, write_jsonrpc_message

ROOT = Path(__file__).resolve().parents[1]
TOOL_NAMES = (
    "coop_status_snapshot", "coop_pool_gate", "coop_config_get", "coop_config_preview",
    "coop_config_apply", "coop_onboard_project", "coop_docs_audit",
    "coop_self_host_status", "coop_review_plan", "coop_review_working_tree", "coop_dispatch_wave", "coop_verify_changed",
    "coop_session_register", "coop_session_rotate", "coop_session_preflight",
    "coop_trellis_status", "coop_handshake_offer", "coop_handshake_inbox",
    "coop_handshake_transition", "coop_handshake_wait",
    "coop_handoff_pack", "coop_session_chain_arm", "coop_session_chain_watch",
    "coop_lookback_audit",
)


def _pack(items, framing: str) -> bytes:
    chunks = []
    for kind, value in items:
        raw = value if kind == "raw" else json.dumps(value).encode("utf-8")
        if framing == "content-length":
            header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            chunks.append(header + raw + b"\n")
        else:
            chunks.append(raw + b"\n\n")
    return b"".join(chunks)


def _dialogue():
    def call(req_id, name, arguments):
        return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}

    return [
        ("json", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "sample-host", "version": "0.1.0"},
        }}),
        ("json", {"jsonrpc": "2.0", "method": "notifications/initialized"}),
        ("raw", b"{not-json"),
        ("json", {"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ("json", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        ("json", call(4, "coop_pool_gate", {"pool_id": "pool-alpha", "enable_pools": ["pool-alpha"]})),
        ("json", call(5, "coop_docs_audit", {})),
        ("json", call(6, "coop_pool_gate", {
            "enable_pools": ["pool-beta"], "disable_pools": ["pool-beta"],
        })),
        ("json", call(7, "missing-tool", {})),
        ("json", {"jsonrpc": "2.0", "id": 8, "method": "resources/list"}),
        ("json", {"jsonrpc": "2.0", "id": 9, "method": "resources/read",
                  "params": {"uri": DASHBOARD_URI}}),
    ]


def _serve(framing: str) -> list[dict]:
    outgoing = io.BytesIO()
    code = serve_mcp_stdio(ROOT, instream=io.BytesIO(_pack(_dialogue(), framing)), outstream=outgoing)
    if code != 0:
        raise AssertionError(code)
    outgoing.seek(0)
    messages = []
    while True:
        message, seen = read_jsonrpc_message(outgoing)
        if message is None:
            break
        if seen != framing:
            raise AssertionError(seen)
        messages.append(message)
    return messages


def _index(messages):
    found, errors = {}, []
    for message in messages:
        error = message.get("error")
        if isinstance(error, dict) and error.get("code") == -32700 and message.get("id") is None:
            errors.append(message)
        else:
            found[message.get("id")] = message
    return found, errors


class FramingTests(unittest.TestCase):
    def test_line_and_content_length_roundtrip(self):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        line_buf = io.BytesIO()
        write_jsonrpc_message(line_buf, payload)
        line_buf.seek(0)
        message, framing = read_jsonrpc_message(line_buf)
        self.assertEqual((framing, message["method"]), ("line", "ping"))
        raw = json.dumps(payload).encode("utf-8")
        header = f"content-length: {len(raw)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii")
        parsed, seen = read_jsonrpc_message(io.BytesIO(b"\r\n" + header + raw))
        self.assertEqual((seen, parsed["id"]), ("content-length", 1))
        flagged = io.BytesIO()
        write_jsonrpc_message(flagged, payload, use_content_length=True)
        self.assertTrue(flagged.getvalue().startswith(b"Content-Length:"))

    def test_eof_and_direct_parse_error(self):
        message, framing = read_jsonrpc_message(io.BytesIO(b""))
        self.assertEqual((message, framing), (None, "eof"))
        bad, seen = read_jsonrpc_message(io.BytesIO(b"\n{not-json}\n"))
        self.assertEqual((seen, bad["error"]["code"]), ("line", -32700))

    def test_empty_and_notification_write_nothing(self):
        silent = io.BytesIO()
        note = _pack([("json", {"jsonrpc": "2.0", "method": "notifications/initialized"})], "line")
        self.assertEqual(serve_mcp_stdio(ROOT, instream=io.BytesIO(b""), outstream=silent), 0)
        self.assertEqual(silent.getvalue(), b"")
        self.assertEqual(serve_mcp_stdio(ROOT, instream=io.BytesIO(note), outstream=silent), 0)
        self.assertEqual(silent.getvalue(), b"")


class SessionTests(unittest.TestCase):
    def test_line_and_content_length_sessions(self):
        for framing in ("line", "content-length"):
            self._assert_session(_serve(framing))

    def _assert_session(self, messages):
        self.assertEqual(len(messages), 10)
        found, errors = _index(messages)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["error"]["code"], -32700)
        self._assert_handshake(found)
        self._assert_tools(found)
        self._assert_resources(found)

    def _assert_handshake(self, found):
        init = found[1]["result"]
        self.assertEqual(init["protocolVersion"], MCP_PROTOCOL_VERSION)
        self.assertEqual(init["serverInfo"], {"name": "synodx", "version": "0.1.0"})
        self.assertEqual(set(init["capabilities"]), {"tools", "resources"})
        self.assertEqual(found[2]["result"], {})
        names = [item["name"] for item in found[3]["result"]["tools"]]
        self.assertEqual(tuple(names), TOOL_NAMES)
        for item in found[3]["result"]["tools"]:
            self.assertEqual(item["inputSchema"]["type"], "object")

    def _assert_tools(self, found):
        gate = found[4]["result"]
        self.assertFalse(gate["isError"])
        verdict = gate["structuredContent"]["verdict"]
        self.assertEqual(verdict["backend_pool_id"], "pool-alpha")
        self.assertTrue(verdict["allowed"])
        text = json.loads(gate["content"][0]["text"])
        self.assertEqual(text["verdict"]["backend_pool_id"], "pool-alpha")
        audit = found[5]["result"]
        self.assertFalse(audit["isError"])
        self.assertIn("aligned", audit["structuredContent"])
        failed = found[6]["result"]
        self.assertTrue(failed["isError"])
        body = json.loads(failed["content"][0]["text"])
        self.assertEqual(body["error"], "conflicting_pool_gate_override")
        self.assertEqual(found[7]["error"]["code"], -32602)
        self.assertNotIn("result", found[7])

    def _assert_resources(self, found):
        listed = found[8]["result"]["resources"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["uri"], DASHBOARD_URI)
        self.assertEqual(listed[0]["name"], "Project Status & Config Summary")
        self.assertEqual(listed[0]["mimeType"], "application/json")
        content = found[9]["result"]["contents"][0]
        self.assertEqual(content["uri"], DASHBOARD_URI)
        summary = json.loads(content["text"])
        self.assertIn("pool_gates", summary)
        self.assertIn("doc_audit", summary)

    def test_unknown_method_and_direct_notification(self):
        unknown = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 3, "method": "no/such"}, project_root=ROOT,
        )
        self.assertEqual(unknown["error"]["code"], -32601)
        note = handle_mcp_request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, project_root=ROOT,
        )
        self.assertIsNone(note)

    def test_dynamic_project_root_and_project_id_routing(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            alt_root = Path(tmp).resolve()
            resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 21, "method": "tools/call",
                 "params": {"name": "coop_config_get",
                            "arguments": {"project_root": str(alt_root)}}},
                project_root=ROOT,
            )
            self.assertFalse(resp["result"]["isError"])
            self.assertEqual(
                Path(resp["result"]["structuredContent"]["project_root"]).resolve(),
                alt_root,
            )

            with mock.patch(
                "synodx.orchestration.projects.onboarded_project_registry.resolve_registered_project",
                return_value={"project_id": "ext-proj", "target_root": str(alt_root), "config_path": ""},
            ):
                by_id = handle_mcp_request(
                    {"jsonrpc": "2.0", "id": 22, "method": "tools/call",
                     "params": {"name": "coop_config_get",
                                "arguments": {"project_id": "ext-proj"}}},
                    project_root=ROOT,
                )
                self.assertFalse(by_id["result"]["isError"])
                self.assertEqual(
                    Path(by_id["result"]["structuredContent"]["project_root"]).resolve(),
                    alt_root,
                )

            bad_root = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 23, "method": "tools/call",
                 "params": {"name": "coop_config_get",
                            "arguments": {"project_root": str(alt_root / "missing")}}},
                project_root=ROOT,
            )
            self.assertTrue(bad_root["result"]["isError"])
            self.assertIn("invalid_project_root", bad_root["result"]["content"][0]["text"])

    def test_coop_dispatch_wave_mcp_dry_run_verifier_and_raw_cmd_rejection(self):
        import subprocess
        import tempfile
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            bind_testcase_owner_key(self, repo)
            subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], capture_output=True, check=True)
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            (repo / "src/b.py").write_text("B = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)
            write_active_test_config(repo, {
                "project_id": repo.name, "tier_taxonomy_version": 2,
                "approved_verifiers": {"unit-a": "python -m unittest a", "unit-b": "python -m unittest b"},
            })

            # 1) Valid dry-run with project-approved verifier_id succeeds cleanly
            ok_resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 31, "method": "tools/call",
                 "params": {"name": "coop_dispatch_wave", "arguments": {
                     "project_root": str(repo), "dry_run": True, "max_workers": 2,
                     "work_packages": [
                         {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verifier_id": "unit-a"},
                         {"wp_id": "WP-B", "declared_write_set": ["src/b.py"], "task_markdown": "edit b", "verifier_id": "unit-b"},
                     ],
                 }}},
                project_root=ROOT,
            )
            self.assertFalse(ok_resp["result"]["isError"], ok_resp)
            sc = ok_resp["result"]["structuredContent"]
            self.assertEqual((sc["ok"], sc["status"], sc["wp_count"]), (True, "dry_run_ok", 2))

            # 2) Raw verify_cmd is rejected fail-closed by require_approved_verifier=True
            raw_resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 32, "method": "tools/call",
                 "params": {"name": "coop_dispatch_wave", "arguments": {
                     "project_root": str(repo), "dry_run": True,
                     "work_packages": [
                         {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verify_cmd": "echo pwn"},
                     ],
                 }}},
                project_root=ROOT,
            )
            self.assertTrue(raw_resp["result"]["isError"])
            self.assertIn("wave_raw_verify_cmd_forbidden", raw_resp["result"]["content"][0]["text"])

            # 3) Unknown verifier_id fails closed
            unk_resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 33, "method": "tools/call",
                 "params": {"name": "coop_dispatch_wave", "arguments": {
                     "project_root": str(repo), "dry_run": True,
                     "work_packages": [
                         {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verifier_id": "not-registered"},
                     ],
                 }}},
                project_root=ROOT,
            )
            self.assertTrue(unk_resp["result"]["isError"])
            self.assertIn("unknown_approved_verifier", unk_resp["result"]["content"][0]["text"])

    def test_coop_dispatch_wave_mcp_maps_failure_receipts_to_is_error(self):
        import subprocess
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], capture_output=True, check=True)
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("A = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)
            cfg_dir = repo / ".git" / "synodx"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "project-config.json").write_text(json.dumps({
                "schema": "project-coop-config/1", "project_id": repo.name, "mode": "observe",
                "tier_taxonomy_version": 2, "approved_verifiers": {"unit-a": "python -m unittest a"},
            }), encoding="utf-8")

            # 1) Observe-only refusal returns isError=True while preserving full structuredContent
            obs_resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 34, "method": "tools/call",
                 "params": {"name": "coop_dispatch_wave", "arguments": {
                     "project_root": str(repo), "dry_run": False,
                     "work_packages": [
                         {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verifier_id": "unit-a"},
                     ],
                 }}},
                project_root=ROOT,
            )
            self.assertTrue(obs_resp["result"]["isError"], obs_resp)
            obs_sc = obs_resp["result"]["structuredContent"]
            self.assertEqual((obs_sc["ok"], obs_sc["exit_code"], obs_sc["code"]), (False, 1, "project_observe_only"))
            self.assertNotIn("_mcp_is_error", obs_sc)

            # 2) Verification-failed wave receipt maps to isError=True with full structuredContent
            fake_fail = ({"schema": "wave-worktree-integration/1", "ok": False,
                          "status": "aborted", "code": "ephemeral_worktree_verification_failed"}, 1)
            with mock.patch("synodx.interfaces.cli.dispatch_wave_manifest.run_wave_manifest_dispatch", return_value=fake_fail):
                fail_resp = handle_mcp_request(
                    {"jsonrpc": "2.0", "id": 35, "method": "tools/call",
                     "params": {"name": "coop_dispatch_wave", "arguments": {
                         "project_root": str(repo), "dry_run": False,
                         "work_packages": [
                             {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verifier_id": "unit-a"},
                         ],
                     }}},
                    project_root=ROOT,
                )
            self.assertTrue(fail_resp["result"]["isError"], fail_resp)
            fail_sc = fail_resp["result"]["structuredContent"]
            self.assertEqual((fail_sc["ok"], fail_sc["exit_code"], fail_sc["code"]),
                             (False, 1, "ephemeral_worktree_verification_failed"))
            self.assertNotIn("_mcp_is_error", fail_sc)
