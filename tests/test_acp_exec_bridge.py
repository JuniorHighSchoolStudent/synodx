"""Contract tests for the brand-neutral ACP v1 stdio client, exec bridge, and dispatch hooks."""

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch import acp_exec_bridge as bridge, dispatch_executor_profile as profile_mod, dispatch_probe as probe_mod, dispatch_seats as seats_mod
from synodx.runtime.acp import acp_stdio_client as client_mod
from synodx.runtime.evidence import capability_evidence_ledger as ledger
from synodx.interfaces.cli import dispatch_command as dc
from synodx.orchestration.mobile import mobile_task_executor as mte
from synodx.orchestration.projects import project_capability_matrix as capability_matrix
from synodx.runtime.discovery import runtime_model_probe as runtime_probe, runtime_usage_extractor as usage_ext
from synodx.telemetry.watchdog import scheduler_executor_inspector as inspector_mod
from synodx.storage.ledgers import store_project_capability_matrix as matrix_store
from synodx.interfaces.governance.arch_layer_catalog import classify_module_name
from synodx.interfaces.governance.verification import KNOWN_CLI_SUBCOMMANDS

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _decode_prefixed_json(res, prefix):
    text = res.get("reply_text") or ""
    if not text.startswith(prefix):
        raise AssertionError(text)
    return json.loads(text[len(prefix):])

_FAKE_ACP_SERVER = r'''
import json, sys, time

scenario = sys.argv[1] if len(sys.argv) > 1 else "happy"
state = {"model": "model-default", "effort": "high", "client_caps": {}}
READ_SCENARIOS = {
    "fs_read_allowed": ["myfile.txt", ".env.example", "missing.txt"],
    "fs_read_sensitive": [".env", ".ENV.Production", "id_rsa", ".git/config"],
    "fs_read_outside": ["../outside_secret.env"],
    "fs_read_invalid_syntax": ["file.txt:stream", "C:foo"],
}
WRITE_UNSAFE_PATHS = ["../outside_write.txt", ".env", ".git/config"]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def send_update(sid, update_kind, **fields):
    update = {"sessionUpdate": update_kind, **fields}
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": update}})

def reverse_call(req_id, sid, rpc_method, extra):
    params = {"sessionId": sid, **extra}
    send({"jsonrpc": "2.0", "id": req_id, "method": rpc_method, "params": params})
    while True:
        raw = sys.stdin.readline()
        if not raw:
            return {"error": {"code": -1, "message": "eof"}}
        try:
            reply = json.loads(raw)
        except ValueError:
            continue
        if reply.get("id") == req_id and "method" not in reply:
            return reply

def finish_reply(rid, sid, text):
    send_update(sid, "agent_message_chunk", content={"type": "text", "text": text})
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        caps = params.get("clientCapabilities")
        state["client_caps"] = caps if isinstance(caps, dict) else {}
        send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"close": {}}},
                "_meta": {
                    "agentVersion": "9.9.9",
                    "modelState": {
                        "currentModelId": "model-default",
                        "availableModels": [
                            {
                                "modelId": "model-default",
                                "name": "Model Default",
                                "_meta": {
                                    "totalContextTokens": 256000,
                                    "reasoningEfforts": [{"id": "low"}, {"id": "medium"}, {"id": "high"}],
                                },
                            },
                            {
                                "modelId": "model-fast",
                                "name": "Model Fast",
                                "_meta": {"totalContextTokens": 128000},
                            },
                        ],
                    },
                },
            },
        })
    elif method == "custom/models":
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
    elif method == "session/new":
        send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "sessionId": "sess-001",
                "configOptions": [
                    {"id": "model", "category": "model", "currentValue": state["model"]},
                    {"id": "reasoning_effort", "category": "thought_level", "currentValue": state["effort"]},
                ],
            },
        })
    elif method == "session/set_config_option":
        cid = params.get("configId")
        val = params.get("value")
        if cid == "model":
            state["model"] = val
        elif cid == "reasoning_effort":
            state["effort"] = val
        send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "configOptions": [
                    {"id": "model", "category": "model", "currentValue": state["model"]},
                    {"id": "reasoning_effort", "category": "thought_level", "currentValue": state["effort"]},
                ],
            },
        })
    elif method == "session/prompt":
        sid = params.get("sessionId") or "sess-001"
        if scenario == "capacity":
            sys.stderr.write("resource-exhausted: The model is currently at capacity\n")
            sys.stderr.flush()
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "resource-exhausted: at capacity"}})
            continue
        if scenario == "stall":
            time.sleep(5.0)
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
            continue
        if scenario == "permission":
            send({
                "jsonrpc": "2.0", "id": 9001, "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc-1", "kind": "edit"},
                    "options": [
                        {"optionId": "allow-1", "kind": "allow_once"},
                        {"optionId": "deny-1", "kind": "reject_once"},
                    ],
                },
            })
            reply_line = sys.stdin.readline()
            perm_resp = json.loads(reply_line)
            chosen = ((perm_resp.get("result") or {}).get("outcome") or {}).get("optionId")
            send({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"PERM={chosen}"}},
                },
            })
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "caps":
            caps = state.get("client_caps") or {}
            finish_reply(rid, sid, "CAPS:" + json.dumps(caps, sort_keys=True))
            continue
        if scenario in READ_SCENARIOS:
            results = []
            for index, path in enumerate(READ_SCENARIOS[scenario]):
                resp = reverse_call(9000 + index, sid, "fs/read_text_file", {"path": path})
                results.append({"path": path, "result": resp.get("result"), "error": resp.get("error")})
            finish_reply(rid, sid, "FS:" + json.dumps(results, ensure_ascii=False))
            continue
        if scenario == "fs_write_workspace":
            resp = reverse_call(9100, sid, "fs/write_text_file",
                                {"path": "written.txt", "content": "WROTE-OK"})
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        if scenario == "fs_write_newlines":
            cases = (
                ("lf.txt", "a\nb\n"),
                ("crlf.txt", "a\r\nb\r\n"),
                ("mixed.txt", "a\r\nb\nc\r\n"),
                ("chinese.txt", "第一行\n第二行\r\n第三行\n"),
            )
            results = {}
            for index, (path, content) in enumerate(cases):
                resp = reverse_call(
                    9100 + index, sid, "fs/write_text_file",
                    {"path": path, "content": content},
                )
                results[path] = {
                    "result": resp.get("result"), "error": resp.get("error"),
                }
            finish_reply(rid, sid, "FS:" + json.dumps(results, ensure_ascii=False))
            continue
        if scenario == "fs_write_unsafe":
            results = []
            for index, path in enumerate(WRITE_UNSAFE_PATHS):
                resp = reverse_call(9100 + index, sid, "fs/write_text_file",
                                    {"path": path, "content": "X"})
                results.append({"path": path, "result": resp.get("result"), "error": resp.get("error")})
            finish_reply(rid, sid, "FS:" + json.dumps(results, ensure_ascii=False))
            continue
        if scenario == "fs_write_rejected_direct":
            resp = reverse_call(9100, sid, "fs/write_text_file",
                                {"path": "written.txt", "content": "NOPE"})
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        if scenario == "fs_write_rejected_after_tool_call":
            send_update(sid, "tool_call", toolCallId="tc-1", kind="edit",
                        title="edit written.txt")
            resp = reverse_call(9110, sid, "fs/write_text_file",
                                {"path": "written.txt", "content": "NOPE"})
            send_update(sid, "tool_call_update", toolCallId="tc-1", status="failed")
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        if scenario == "completed_tool_call_then_rejected_write":
            send_update(sid, "tool_call", toolCallId="tc-done",
                        kind="execute", title="run completed change")
            send_update(sid, "tool_call_update", toolCallId="tc-done",
                        status="completed")
            resp = reverse_call(9110, sid, "fs/write_text_file",
                                {"path": "written.txt", "content": "NOPE"})
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        if scenario == "first_frame_completed_tool_call_then_rejected_write":
            send_update(sid, "tool_call", toolCallId="tc-imm",
                        kind="execute", status="completed",
                        title="run completed imm")
            resp = reverse_call(9110, sid, "fs/write_text_file",
                                {"path": "written.txt", "content": "NOPE"})
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        if scenario == "permission_after_tool_call":
            send_update(sid, "tool_call", toolCallId="tc-1", kind="edit",
                        title="edit written.txt")
            send({
                "jsonrpc": "2.0", "id": 9002, "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc-1", "kind": "edit"},
                    "options": [
                        {"optionId": "allow-1", "kind": "allow_once"},
                        {"optionId": "deny-1", "kind": "reject_once"},
                    ],
                },
            })
            perm_resp = json.loads(sys.stdin.readline())
            chosen = ((perm_resp.get("result") or {}).get("outcome") or {}).get("optionId")
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": f"PERM={chosen}"})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "pre_tool_post_tool_reply":
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "VERDICT: PASS\n"})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-read-1", "kind": "read",
                           "title": "read sample.txt"},
            }})
            reverse_call(9000, sid, "fs/read_text_file", {"path": "sample.txt"})
            send_update(sid, "agent_message_chunk",
                        content={"type": "text",
                                 "text": "VERDICT: CHANGES_REQUESTED\n- blocker"})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "turn_completed",
                    "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
                }}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "pre_tool_no_post_tool_reply":
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "VERDICT: PASS\n"})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-read-1", "kind": "read",
                           "title": "read sample.txt"},
            }})
            reverse_call(9000, sid, "fs/read_text_file", {"path": "sample.txt"})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "turn_completed",
                    "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
                }}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "post_turn_housekeeping_read":
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "PRE-TOOL-TEXT\n"})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-read-1", "kind": "read",
                           "title": "read sample.txt"},
            }})
            send_update(sid, "tool_call_update",
                        toolCallId="tc-read-1", status="completed")
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "PROBE-OK"})
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            reverse_call(9010, sid, "fs/read_text_file", {"path": "sample.txt"})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "post_response_housekeeping_read":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-read-1", "kind": "read",
                           "title": "read sample.txt"},
            }})
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "PROBE-OK"})
            send_update(sid, "response_completed", message_id="msg-1")
            reverse_call(9011, sid, "fs/read_text_file", {"path": "sample.txt"})
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "multi_step_response_completed_reset":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-step-1", "kind": "read",
                           "title": "read step1.txt"},
            }})
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "step1"})
            send_update(sid, "response_completed", message_id="msg-step-1")
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call",
                           "toolCallId": "tc-step-2", "kind": "read",
                           "title": "read step2.txt"},
            }})
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "first_tool_after_response_completed":
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "VERDICT: PASS"})
            send_update(sid, "response_completed", message_id="msg-1")
            reverse_call(9000, sid, "fs/read_text_file", {"path": "sample.txt"})
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "first_tool_after_turn_completed":
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "VERDICT: PASS"})
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            reverse_call(9001, sid, "fs/read_text_file", {"path": "sample.txt"})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario in (
            "post_response_new_tool_call_no_reply",
            "post_response_tool_delta_no_reply",
        ):
            send_update(sid, "agent_message_chunk",
                        content={"type": "text", "text": "VERDICT: PASS"})
            send_update(sid, "response_completed", message_id="msg-1")
            if scenario == "post_response_new_tool_call_no_reply":
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "tool_call",
                               "toolCallId": "tc-new-1", "kind": "read",
                               "title": "read sample.txt"},
                }})
            else:
                send_update(sid, "tool_call_delta_chunk", toolCallId="tc-new-1")
            send_update(sid, "turn_completed",
                        usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if scenario == "terminal_request":
            resp = reverse_call(9200, sid, "terminal/create", {"command": "echo hi"})
            payload = {"result": resp.get("result"), "error": resp.get("error")}
            finish_reply(rid, sid, "FS:" + json.dumps(payload, ensure_ascii=False))
            continue
        send({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PROBE-"}},
            },
        })
        send({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OK"}},
            },
        })
        send({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "turn_completed",
                    "prompt_id": "p-1",
                    "stop_reason": "end_turn",
                    "usage": {
                        "inputTokens": 120,
                        "cachedReadTokens": 40,
                        "outputTokens": 30,
                        "reasoningTokens": 10,
                        "totalTokens": 150,
                        "costUsdTicks": 50_000_000,
                    },
                },
            },
        })
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {"_meta": {"closed": True}}})
'''


class AcpBridgeContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="acp-bridge-test-")
        self.root = Path(self.temp.name)
        self.server = self.root / "fake_acp.py"
        self.server.write_text(_FAKE_ACP_SERVER, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def _argv(self, scenario="happy"):
        return [sys.executable, "-B", "-X", "utf8", str(self.server), scenario]

    def test_probe_models_and_method_not_found_fallback(self):
        res = bridge.run_acp_model_probe(
            self._argv("happy"),
            cwd=self.root,
            models_method="custom/models",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["schema"], bridge.PROBE_SCHEMA)
        self.assertEqual(res["default_model"], "model-default")
        self.assertEqual([m["id"] for m in res["models"]], ["model-default", "model-fast"])
        self.assertEqual(res["models"][0]["context_window"], 256000)
        self.assertEqual(res["models"][0]["reasoning_efforts"], ["low", "medium", "high"])

    def test_turn_happy_path_extracts_reply_model_effort_and_usage(self):
        res = bridge.run_acp_turn(
            self._argv("happy"),
            prompt="say ok",
            cwd=self.root,
            model="model-fast",
            effort="medium",
            permission_policy="deny_all",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply_text"], "PROBE-OK")
        self.assertEqual(res["observed_model_id"], "model-fast")
        self.assertEqual(res["observed_effort"], "medium")
        self.assertEqual(res["stop_reason"], "end_turn")
        self.assertEqual(res["usage"]["input_tokens"], 120)
        self.assertEqual(res["usage"]["cached_input_tokens"], 40)
        self.assertEqual(res["usage"]["output_tokens"], 30)
        self.assertEqual(res["usage"]["reasoning_tokens"], 10)
        self.assertEqual(res["usage"]["total_tokens"], 150)
        self.assertAlmostEqual(res["usage"]["cost_usd"], 0.005)

    def test_permission_policy_enforces_deny_and_allow(self):
        denied = bridge.run_acp_turn(
            self._argv("permission"),
            prompt="edit file",
            cwd=self.root,
            permission_policy="deny_all",
        )
        self.assertTrue(denied["ok"], denied)
        self.assertEqual(denied["reply_text"], "PERM=deny-1")

        allowed = bridge.run_acp_turn(
            self._argv("permission"),
            prompt="edit file",
            cwd=self.root,
            permission_policy="allow_all",
        )
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(allowed["reply_text"], "PERM=allow-1")

    def _run_client_prompt(self, scenario, permission_policy="allow_readonly"):
        (self.root / "sample.txt").write_text("sample\n", encoding="utf-8")
        client = client_mod.AcpStdioClient(self._argv(scenario), cwd=self.root)
        try:
            client.start()
            client.initialize(permission_policy=permission_policy, timeout_sec=10.0)
            opened = client.open_session(self.root, timeout_sec=10.0)
            return client.run_prompt(
                opened["sessionId"], "review",
                permission_policy=permission_policy,
                idle_timeout_sec=10.0, wall_timeout_sec=20.0,
            )
        finally:
            client.close()

    def test_run_prompt_keeps_pre_tool_verdict_out_of_post_tool_reply(self):
        with_post = self._run_client_prompt("pre_tool_post_tool_reply")
        self.assertEqual(
            with_post["reply_text"], "VERDICT: CHANGES_REQUESTED\n- blocker",
        )
        self.assertEqual(with_post["pre_tool_text"], "VERDICT: PASS")
        self.assertNotIn("VERDICT: PASS", with_post["reply_text"])
        self.assertIs(with_post["post_tool_reply_present"], True)
        self.assertGreaterEqual(with_post["tool_calls_count"], 1)
        no_post = self._run_client_prompt("pre_tool_no_post_tool_reply")
        self.assertEqual(no_post["reply_text"], "")
        self.assertIs(no_post["post_tool_reply_present"], False)
        self.assertEqual(no_post["pre_tool_text"], "VERDICT: PASS")
        self.assertGreaterEqual(no_post["tool_calls_count"], 1)

    def test_run_prompt_preserves_reply_across_post_turn_reverse_read(self):
        allowed = self._run_client_prompt(
            "post_turn_housekeeping_read", permission_policy="allow_readonly",
        )
        self.assertEqual(allowed["reply_text"], "PROBE-OK")
        self.assertIs(allowed["post_tool_reply_present"], True)
        self.assertEqual(allowed["pre_tool_text"], "PRE-TOOL-TEXT")
        self.assertEqual(allowed["tool_calls_count"], 2)
        self.assertEqual(allowed["readonly_tool_calls"], 2)
        self.assertEqual(allowed["denied_tool_calls"], 0)
        denied = self._run_client_prompt(
            "post_turn_housekeeping_read", permission_policy="deny_all",
        )
        self.assertEqual(denied["reply_text"], "PROBE-OK")
        self.assertIs(denied["post_tool_reply_present"], True)
        self.assertEqual(denied["pre_tool_text"], "PRE-TOOL-TEXT")
        self.assertEqual(denied["tool_calls_count"], 2)
        self.assertEqual(denied["readonly_tool_calls"], 1)
        self.assertEqual(denied["denied_tool_calls"], 1)

    def test_run_prompt_preserves_reply_across_post_response_reverse_read(self):
        outcome = self._run_client_prompt(
            "post_response_housekeeping_read", permission_policy="allow_readonly",
        )
        self.assertEqual(outcome["reply_text"], "PROBE-OK")
        self.assertIs(outcome["post_tool_reply_present"], True)

    def test_run_prompt_new_step_after_response_completed_clears_reply(self):
        outcome = self._run_client_prompt(
            "multi_step_response_completed_reset",
            permission_policy="allow_readonly",
        )
        self.assertEqual(outcome["reply_text"], "")
        self.assertIs(outcome["post_tool_reply_present"], False)

    def _assert_post_completed_housekeeping_read(self, scenario):
        res = bridge.run_acp_turn(
            self._argv(scenario), prompt="review", cwd=self.root,
            permission_policy="allow_readonly", capacity_retries=0,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply_text"], "VERDICT: PASS")
        self.assertIs(res["post_tool_reply_present"], True)
        self.assertEqual(res["tool_calls_count"], 1)
        self.assertEqual(res["readonly_tool_calls"], 1)
        outcome = mte._acp_envelope_outcome(
            json.dumps(res), "", 0, res.get("elapsed_ms", 0), "", {},
        )
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["reply_text"], "VERDICT: PASS")
        self.assertIs(outcome["post_tool_reply_present"], True)
        self.assertEqual(outcome["tool_calls_count"], 1)
        self.assertEqual(outcome["readonly_tool_calls"], 1)

    def test_first_tool_activity_after_response_or_turn_completed_preserves_pre_tool_reply(self):
        (self.root / "sample.txt").write_text("sample\n", encoding="utf-8")
        for scenario in (
            "first_tool_after_response_completed",
            "first_tool_after_turn_completed",
        ):
            with self.subTest(scenario=scenario):
                self._assert_post_completed_housekeeping_read(scenario)
        for scenario in (
            "post_response_new_tool_call_no_reply",
            "post_response_tool_delta_no_reply",
        ):
            with self.subTest(scenario=scenario):
                res = bridge.run_acp_turn(
                    self._argv(scenario), prompt="review", cwd=self.root,
                    permission_policy="allow_readonly", capacity_retries=0,
                )
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["error_code"], "empty_reply")
                self.assertEqual(res["reply_text"], "")
                self.assertIs(res["post_tool_reply_present"], False)
                outcome = mte._acp_envelope_outcome(
                    json.dumps(res), "", 0, res.get("elapsed_ms", 0), "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(outcome["error_code"], "empty_reply")
                self.assertEqual(outcome["reply_text"], "")
                self.assertIs(outcome["post_tool_reply_present"], False)

    def test_capacity_exhausted_classified_retryable_and_retries(self):
        sleeps = []
        res = bridge.run_acp_turn(
            self._argv("capacity"),
            prompt="hello",
            cwd=self.root,
            capacity_retries=2,
            capacity_backoff_sec=1.0,
            sleep_fn=sleeps.append,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["fault_kind"], "capacity_exhausted")
        self.assertEqual(res["error_code"], "capacity_exhausted")
        self.assertTrue(res["retryable"])
        self.assertEqual(res["attempts"], 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_idle_timeout_cancels_and_terminates_cleanly(self):
        res = bridge.run_acp_turn(
            self._argv("stall"),
            prompt="wait",
            cwd=self.root,
            idle_timeout_sec=0.4,
            wall_timeout_sec=3.0,
            capacity_retries=0,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["fault_kind"], "idle_timeout")
        self.assertTrue(res["retryable"])

    def test_mobile_task_executor_acp_envelope_and_usage_extraction(self):
        executor = {
            "pool": "generic-acp-pool",
            "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [
                sys.executable, "-B", "-X", "utf8", "-m", "synodx", "acp-exec",
                "--workspace", "{project_root}",
                "--prompt-file", "{prompt_file}",
                "--model", "{model}",
                "--effort", "medium",
                "--permission-policy", "deny_all",
                "--", *self._argv("happy"),
            ],
            "model_id": "model-fast",
            "stdin_mode": "none",
            "output_mode": "acp_envelope",
            "timeout_sec": 30,
        }
        outcome = mte.run_declarative_executor(executor, "hello", _REPO_ROOT)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["reply_text"], "PROBE-OK")
        self.assertEqual(outcome["observed_model_id"], "model-fast")
        self.assertEqual(outcome["observed_effort"], "medium")
        parsed_usage = usage_ext.extract_runtime_token_usage(outcome["stdout"], outcome["stderr"])
        self.assertEqual(parsed_usage["usage_source"], "runtime_reported")
        self.assertEqual(parsed_usage["input_tokens"], 120)
        self.assertEqual(parsed_usage["output_tokens"], 30)
        self.assertEqual(parsed_usage["total_tokens"], 150)

    def test_capacity_exhausted_does_not_poison_evidence_and_uses_short_cooldown(self):
        inv = ledger.invalidate_from_outcome(
            self.root,
            pool="generic-acp-pool",
            model="model-default",
            outcome={"ok": False, "error_code": "capacity_exhausted", "fault_kind": "capacity_exhausted", "exit_code": 1},
            policy={"failure_invalidation": {"invalidate_on_nonzero_exit": True}},
            now_ts=1_700_000_000,
        )
        self.assertIsNone(inv)
        cd = matrix_store.record_project_model_cooldown(
            self.root, "generic-acp-pool", "model-default",
            reason="capacity_exhausted", now_ts=1_700_000_000,
        )
        self.assertTrue(cd["active"])
        self.assertEqual(cd["cooldown_reason"], "capacity_exhausted")
        self.assertEqual(cd["remaining_sec"], matrix_store.DEFAULT_CAPACITY_COOLDOWN_SEC)

    def test_acp_eof_with_http_403_or_status_401_classifies_auth_required_while_benign_403_stays_process_exited(self):
        script = self.root / "eof_stderr_server.py"
        script.write_text(
            "import sys\n"
            "texts = {'http_403': 'HTTP/1.1 403 Forbidden\\n',\n"
            "         'status_401': 'status: 401\\n',\n"
            "         'benign': 'processed 403 files\\n'}\n"
            "sys.stderr.write(texts[sys.argv[1]])\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        policy = {"failure_invalidation": {
            "error_codes": [],
            "stderr_patterns": ["401", "403"],
            "case_insensitive": True,
            "invalidate_on_nonzero_exit": True,
        }}
        now_ts = 1_700_000_000
        tiers = ("verified_readonly_invocation", "verified_isolated_write")
        cases = (
            ("http_403", "auth_required", False, "failure:403"),
            ("status_401", "auth_required", False, "failure:401"),
            ("benign", "process_exited", True, None),
        )
        for scenario, expected_fault, expected_retryable, expected_reason in cases:
            with self.subTest(scenario=scenario):
                root = self.root / f"eof-ledger-{scenario}"
                root.mkdir()
                model = f"model-{scenario}"
                for tier in tiers:
                    ledger.record_evidence(
                        root, pool="pool-eof", model=model,
                        evidence_tier=tier, now_ts=now_ts - 10,
                        ttl_seconds=3600, sync_global=False,
                    )
                res = bridge.run_acp_turn(
                    [sys.executable, "-B", "-X", "utf8", str(script), scenario],
                    prompt="hello", cwd=self.root, capacity_retries=0,
                    command_timeout_sec=10, wall_timeout_sec=10,
                    idle_timeout_sec=10,
                )
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["fault_kind"], expected_fault)
                self.assertIs(res["retryable"], expected_retryable)
                outcome = mte._acp_envelope_outcome(
                    json.dumps(res), "", 1, res.get("elapsed_ms", 0), "", {},
                )
                self.assertEqual(outcome.get("fault_kind"), expected_fault)
                self.assertIs(outcome.get("retryable"), expected_retryable)
                inv = ledger.invalidate_from_outcome(
                    root, pool="pool-eof", model=model, outcome=outcome,
                    policy=policy, now_ts=now_ts,
                    evidence_tier="verified_readonly_invocation",
                )
                valid = ledger.read_valid_evidence(
                    root, now_ts=now_ts + 1, include_global=False,
                )
                readonly_key = ("pool-eof", model, tiers[0])
                write_key = ("pool-eof", model, tiers[1])
                if expected_reason is None:
                    self.assertIsNone(inv)
                    self.assertIn(readonly_key, valid)
                    self.assertIn(write_key, valid)
                else:
                    self.assertIsNotNone(inv)
                    self.assertTrue(inv["invalidated"])
                    self.assertEqual(inv["reason"], expected_reason)
                    self.assertNotIn(readonly_key, valid)
                    self.assertNotIn(write_key, valid)
        direct_root = self.root / "eof-ledger-direct"
        direct_root.mkdir()
        for tier in tiers:
            ledger.record_evidence(
                direct_root, pool="pool-eof-direct", model="model-direct",
                evidence_tier=tier, now_ts=now_ts - 10,
                ttl_seconds=3600, sync_global=False,
            )
        direct_outcome = {
            "ok": False, "error_code": "process_exited",
            "fault_kind": "process_exited", "retryable": True,
            "exit_code": 1, "stderr": "HTTP/1.1 403 Forbidden\n",
        }
        inv = ledger.invalidate_from_outcome(
            direct_root, pool="pool-eof-direct", model="model-direct",
            outcome=direct_outcome, policy=policy, now_ts=now_ts,
            evidence_tier="verified_readonly_invocation",
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:403")
        valid = ledger.read_valid_evidence(
            direct_root, now_ts=now_ts + 1, include_global=False,
        )
        self.assertNotIn(
            ("pool-eof-direct", "model-direct", tiers[0]), valid,
        )
        self.assertNotIn(
            ("pool-eof-direct", "model-direct", tiers[1]), valid,
        )

    def test_audit_execution_diagnostics_preserves_failure_context(self):
        diag = dc._audit_execution_diagnostics({
            "error_code": "capacity_exhausted",
            "duration_ms": 1234.5,
            "stderr_excerpt": "resource-exhausted",
            "stall_reason": None,
            "observed_model_id": "model-fast",
            "fault_kind": "capacity_exhausted",
            "retryable": True,
        })
        self.assertEqual(diag["error_code"], "capacity_exhausted")
        self.assertEqual(diag["duration_ms"], 1234.5)
        self.assertEqual(diag["stderr_excerpt"], "resource-exhausted")
        self.assertEqual(diag["observed_model_id"], "model-fast")
        self.assertNotIn("stall_reason", diag)

    def test_label_and_compound_model_resolution_helpers(self):
        opts = [
            {
                "id": "model",
                "category": "model",
                "currentValue": "5101",
                "options": [
                    {"value": "5101", "name": "Fast Alpha"},
                    {"value": "alpha-core", "name": "Alpha Core"},
                ],
            },
            {
                "id": "thought_level",
                "category": "thought_level",
                "currentValue": "high",
                "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}],
            },
        ]
        self.assertEqual(
            client_mod._resolve_model_config_selection(opts, "Fast Alpha", None),
            ("5101", None, "name"),
        )
        self.assertEqual(
            client_mod._resolve_model_config_selection(opts, "alpha-core-medium", None),
            ("alpha-core", "medium", "compound"),
        )
        self.assertEqual(
            client_mod._resolve_model_config_selection(opts, "alpha-core", "low"),
            ("alpha-core", "low", "value"),
        )

    def test_cli_probe_models_subcommand(self):
        proc = subprocess.run(
            [
                sys.executable, "-B", "-X", "utf8", "-m", "synodx",
                "acp-exec", "--probe-models", "--workspace", str(self.root),
                "--", *self._argv("happy"),
            ],
            cwd=str(_REPO_ROOT),
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        body = json.loads(proc.stdout)
        self.assertTrue(body["ok"])
        self.assertEqual(body["default_model"], "model-default")

    def test_initialize_capability_declarations_by_permission_policy(self):
        expected = {
            "deny_all": {},
            "allow_readonly": {"fs": {"readTextFile": True, "writeTextFile": False}},
            "allow_all": {"fs": {"readTextFile": True, "writeTextFile": True}},
        }
        for policy, caps in expected.items():
            with self.subTest(policy=policy):
                res = bridge.run_acp_turn(
                    self._argv("caps"), prompt="caps", cwd=self.root,
                    permission_policy=policy,
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(_decode_prefixed_json(res, "CAPS:"), caps)

    def test_fs_read_allows_workspace_file_and_env_example_and_missing_code(self):
        ws = self.root / "ws-read-allowed"
        ws.mkdir()
        (ws / "myfile.txt").write_text("hello", encoding="utf-8")
        (ws / ".env.example").write_text("EXAMPLE=1", encoding="utf-8")
        res = bridge.run_acp_turn(
            self._argv("fs_read_allowed"), prompt="read", cwd=ws,
            permission_policy="allow_readonly",
        )
        self.assertTrue(res["ok"], res)
        rows = {row["path"]: row for row in _decode_prefixed_json(res, "FS:")}
        self.assertEqual(rows["myfile.txt"]["result"]["content"], "hello")
        self.assertEqual(rows[".env.example"]["result"]["content"], "EXAMPLE=1")
        self.assertEqual(rows["missing.txt"]["error"]["code"], -32001)
        self.assertIsNone(rows["missing.txt"]["result"])
        self.assertEqual(res["readonly_tool_calls"], 2)
        self.assertEqual(res["denied_tool_calls"], 0)
        self.assertEqual(res["denied_sensitive_read_calls"], 0)
        self.assertEqual(res["denied_sensitive_paths"], [])
        self.assertEqual(res["denied_outside_paths"], [])

    def test_fs_read_blocks_sensitive_paths_with_sensitive_path_records(self):
        ws = self.root / "ws-read-sensitive"
        ws.mkdir()
        res = bridge.run_acp_turn(
            self._argv("fs_read_sensitive"), prompt="read", cwd=ws,
            permission_policy="allow_readonly",
        )
        self.assertTrue(res["ok"], res)
        rows = _decode_prefixed_json(res, "FS:")
        for row in rows:
            self.assertEqual(row["error"]["code"], -32000, row)
            self.assertIn("sensitive_path_denied", row["error"]["message"])
        self.assertEqual(res["denied_sensitive_read_calls"], 4)
        self.assertEqual(res["denied_tool_calls"], 4)
        self.assertIn(".env", res["denied_sensitive_paths"])
        lowered = {item.lower() for item in res["denied_sensitive_paths"]}
        self.assertEqual(lowered, {".env", ".env.production", "id_rsa", ".git/config"})
        self.assertEqual(res["denied_outside_paths"], [])

    def test_fs_read_blocks_outside_and_invalid_path_syntax(self):
        ws = self.root / "ws-read-outside"
        ws.mkdir()
        (self.root / "outside_secret.env").write_text("SECRET", encoding="utf-8")
        outside = bridge.run_acp_turn(
            self._argv("fs_read_outside"), prompt="read", cwd=ws,
            permission_policy="allow_readonly",
        )
        self.assertTrue(outside["ok"], outside)
        row = _decode_prefixed_json(outside, "FS:")[0]
        self.assertIn("outside_workspace", row["error"]["message"])
        self.assertEqual(outside["denied_tool_calls"], 1)
        self.assertEqual(outside["denied_sensitive_read_calls"], 0)
        self.assertEqual(outside["denied_outside_paths"], ["../outside_secret.env"])
        self.assertEqual(outside["denied_sensitive_paths"], [])
        invalid = bridge.run_acp_turn(
            self._argv("fs_read_invalid_syntax"), prompt="read", cwd=ws,
            permission_policy="allow_readonly",
        )
        self.assertTrue(invalid["ok"], invalid)
        for row in _decode_prefixed_json(invalid, "FS:"):
            self.assertIn("invalid_path", row["error"]["message"])
        self.assertEqual(invalid["denied_tool_calls"], 2)
        self.assertEqual(invalid["denied_sensitive_read_calls"], 0)
        self.assertEqual(invalid["denied_sensitive_paths"], [])
        self.assertEqual(invalid["denied_outside_paths"], [])

    def test_fs_write_matrix_by_policy_and_unsafe_paths_under_allow_all(self):
        for policy in ("deny_all", "allow_readonly"):
            with self.subTest(policy=policy):
                ws = self.root / f"ws-write-{policy}"
                ws.mkdir()
                res = bridge.run_acp_turn(
                    self._argv("fs_write_workspace"), prompt="write", cwd=ws,
                    permission_policy=policy,
                )
                self.assertTrue(res["ok"], res)
                payload = _decode_prefixed_json(res, "FS:")
                self.assertEqual(payload["error"]["code"], -32000)
                self.assertFalse((ws / "written.txt").exists())
                self.assertEqual(res["denied_mutating_tool_calls"], 1)
                self.assertEqual(res["mutating_tool_calls"], 0)
        allowed_ws = self.root / "ws-write-allowed"
        allowed_ws.mkdir()
        allowed = bridge.run_acp_turn(
            self._argv("fs_write_workspace"), prompt="write", cwd=allowed_ws,
            permission_policy="allow_all",
        )
        self.assertTrue(allowed["ok"], allowed)
        payload = _decode_prefixed_json(allowed, "FS:")
        self.assertEqual(payload["result"], {})
        self.assertIsNone(payload["error"])
        self.assertEqual((allowed_ws / "written.txt").read_text(encoding="utf-8"), "WROTE-OK")
        self.assertEqual(allowed["mutating_tool_calls"], 1)
        self.assertEqual(allowed["denied_mutating_tool_calls"], 0)
        unsafe_ws = self.root / "ws-write-unsafe"
        unsafe_ws.mkdir()
        unsafe = bridge.run_acp_turn(
            self._argv("fs_write_unsafe"), prompt="write", cwd=unsafe_ws,
            permission_policy="allow_all",
        )
        self.assertTrue(unsafe["ok"], unsafe)
        rows = _decode_prefixed_json(unsafe, "FS:")
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["error"]["code"], -32000, row)
        self.assertEqual(unsafe["denied_mutating_tool_calls"], 3)
        self.assertEqual(unsafe["mutating_tool_calls"], 0)
        self.assertFalse((self.root / "outside_write.txt").exists())
        self.assertFalse((unsafe_ws / ".env").exists())
        self.assertFalse((unsafe_ws / ".git" / "config").exists())

    def test_rejected_write_event_order_accounting_and_envelope_outcome(self):
        cases = (
            "fs_write_rejected_direct",
            "fs_write_rejected_after_tool_call",
            "permission_after_tool_call",
        )
        for scenario in cases:
            with self.subTest(scenario=scenario):
                ws = self.root / f"ws-reject-{scenario}"
                ws.mkdir()
                res = bridge.run_acp_turn(
                    self._argv(scenario), prompt="write", cwd=ws,
                    permission_policy="deny_all", capacity_retries=0,
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["mutating_tool_calls"], 0)
                self.assertEqual(res["denied_mutating_tool_calls"], 1)
                self.assertIs(res["telemetry_complete"], True)
                self.assertEqual(res["denied_tool_calls"], 1)
                self.assertFalse((ws / "written.txt").exists())
                if scenario == "permission_after_tool_call":
                    self.assertEqual(res["reply_text"], "PERM=deny-1")
                else:
                    payload = _decode_prefixed_json(res, "FS:")
                    self.assertEqual(payload["error"]["code"], -32000)
                outcome = mte._acp_envelope_outcome(
                    json.dumps(res), "", 0, res.get("elapsed_ms", 0),
                    res.get("stderr_tail", ""), {},
                )
                self.assertTrue(outcome["ok"], outcome)
                self.assertEqual(outcome["mutating_tool_calls"], 0)
                self.assertEqual(outcome["denied_mutating_tool_calls"], 1)
                self.assertIs(outcome["telemetry_complete"], True)
                self.assertIs(outcome["post_tool_reply_present"], True)
                self.assertEqual(
                    outcome["tool_telemetry_source"], "acp_client",
                )

    def test_completed_mutating_tool_call_not_reversed_by_later_idless_denied_write(self):
        ws = self.root / "ws-completed-tool-rejected-write"
        ws.mkdir()
        res = bridge.run_acp_turn(
            self._argv("completed_tool_call_then_rejected_write"),
            prompt="write", cwd=ws, permission_policy="allow_readonly",
            capacity_retries=0,
        )
        self.assertTrue(res["ok"], res)
        payload = _decode_prefixed_json(res, "FS:")
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIsNone(payload["result"])
        self.assertFalse((ws / "written.txt").exists())
        self.assertEqual(res["mutating_tool_calls"], 1)
        self.assertEqual(res["denied_mutating_tool_calls"], 1)
        self.assertEqual(res["denied_tool_calls"], 1)
        self.assertIs(res["telemetry_complete"], True)

    def test_ro_acp_r1_b01_first_frame_completed_tool_call_not_reversed_by_idless_denied_write(self):
        ws = self.root / "ws-first-frame-completed-tool"
        ws.mkdir()
        res = bridge.run_acp_turn(
            self._argv("first_frame_completed_tool_call_then_rejected_write"),
            prompt="write", cwd=ws, permission_policy="allow_readonly",
            capacity_retries=0,
        )
        self.assertTrue(res["ok"], res)
        payload = _decode_prefixed_json(res, "FS:")
        self.assertEqual(payload["error"]["code"], -32000)
        self.assertIsNone(payload["result"])
        self.assertFalse((ws / "written.txt").exists())
        self.assertEqual(res["mutating_tool_calls"], 1)
        self.assertEqual(res["denied_mutating_tool_calls"], 1)
        self.assertEqual(res["denied_tool_calls"], 1)
        self.assertIs(res["telemetry_complete"], True)

    def test_fs_write_text_file_preserves_lf_crlf_mixed_and_chinese_bytes(self):
        ws = self.root / "ws-write-newlines"
        ws.mkdir()
        cases = {
            "lf.txt": "a\nb\n",
            "crlf.txt": "a\r\nb\r\n",
            "mixed.txt": "a\r\nb\nc\r\n",
            "chinese.txt": "第一行\n第二行\r\n第三行\n",
        }
        res = bridge.run_acp_turn(
            self._argv("fs_write_newlines"), prompt="write", cwd=ws,
            permission_policy="allow_all",
        )
        self.assertTrue(res["ok"], res)
        rows = _decode_prefixed_json(res, "FS:")
        self.assertEqual(set(rows), set(cases))
        for path, content in cases.items():
            with self.subTest(path=path):
                self.assertIsNone(rows[path]["error"])
                self.assertEqual(rows[path]["result"], {})
                actual = (ws / path).read_bytes()
                self.assertEqual(actual, content.encode("utf-8"))
                self.assertNotIn(b"\r\r\n", actual)
        self.assertEqual(res["mutating_tool_calls"], len(cases))
        self.assertEqual(res["denied_mutating_tool_calls"], 0)

    def test_terminal_requests_denied_under_readonly_policies(self):
        for policy in ("deny_all", "allow_readonly"):
            with self.subTest(policy=policy):
                res = bridge.run_acp_turn(
                    self._argv("terminal_request"), prompt="term", cwd=self.root,
                    permission_policy=policy,
                )
                self.assertTrue(res["ok"], res)
                payload = _decode_prefixed_json(res, "FS:")
                self.assertEqual(payload["error"]["code"], -32000)
                self.assertIn("Terminal access denied", payload["error"]["message"])
                self.assertEqual(res["denied_mutating_tool_calls"], 1)
                self.assertEqual(res["mutating_tool_calls"], 0)
        allowed = bridge.run_acp_turn(
            self._argv("terminal_request"), prompt="term", cwd=self.root,
            permission_policy="allow_all",
        )
        self.assertTrue(allowed["ok"], allowed)
        payload = _decode_prefixed_json(allowed, "FS:")
        self.assertEqual(payload["error"]["code"], -32601)
        self.assertEqual(allowed["mutating_tool_calls"], 0)
        self.assertEqual(allowed["denied_mutating_tool_calls"], 0)

    def test_select_permission_outcome_allow_all_prefers_always_then_once(self):
        both = [
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "deny", "kind": "reject_once"},
        ]
        self.assertEqual(
            client_mod.select_permission_outcome(both, "allow_all")["outcome"],
            {"outcome": "selected", "optionId": "always"},
        )
        once_only = [
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "deny", "kind": "reject_once"},
        ]
        self.assertEqual(
            client_mod.select_permission_outcome(once_only, "allow_all")["outcome"],
            {"outcome": "selected", "optionId": "once"},
        )
        self.assertEqual(
            client_mod.select_permission_outcome(once_only, "deny_all")["outcome"],
            {"outcome": "selected", "optionId": "deny"},
        )

    def test_allow_readonly_directory_search_with_sensitive_file_denied(self):
        ws = self.root / "ws-search-sensitive"
        ws.mkdir()
        (ws / ".env").write_text("SECRET=1", encoding="utf-8")
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        stats = client_mod._new_turn_stats()
        outcome = client_mod.select_permission_outcome(
            options, "allow_readonly", tool_kind="search",
            tool_call={"kind": "search", "rawInput": {"path": "."}},
            workspace_root=ws, stats=stats,
        )
        self.assertEqual(
            outcome["outcome"], {"outcome": "selected", "optionId": "reject-1"},
        )
        self.assertEqual(stats["denied_sensitive_read_calls"], 1)
        self.assertEqual(stats["denied_tool_calls"], 1)
        self.assertEqual(stats["denied_sensitive_paths"], [])
        self.assertEqual(stats["denied_outside_paths"], [])
        clean = self.root / "ws-search-clean"
        clean.mkdir()
        clean_stats = client_mod._new_turn_stats()
        allowed = client_mod.select_permission_outcome(
            options, "allow_readonly", tool_kind="search",
            tool_call={"kind": "search", "rawInput": {"path": "."}},
            workspace_root=clean, stats=clean_stats,
        )
        self.assertEqual(
            allowed["outcome"], {"outcome": "selected", "optionId": "allow-1"},
        )
        self.assertEqual(clean_stats["denied_sensitive_read_calls"], 0)

    def test_search_input_keys_unify_detection_and_sensitive_token_denial(self):
        ws = self.root / "ws-search-key-unify"
        ws.mkdir()
        (ws / "clean.txt").write_text("ok\n", encoding="utf-8")
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        self.assertFalse(client_mod._is_search_input_key("path"))
        self.assertFalse(
            client_mod._raw_input_indicates_search({"path": "src/search.py"}),
        )
        for key in ("regex", "search", "find", "grep", "search_query"):
            for value in (".env", "api_key=.env", "id_rsa", "credentials"):
                with self.subTest(key=key, value=value):
                    self.assertTrue(client_mod._is_search_input_key(key))
                    raw = {key: value}
                    tool_call = {"kind": "read", "rawInput": raw}
                    self.assertTrue(client_mod._raw_input_indicates_search(raw))
                    self.assertFalse(
                        client_mod._directory_search_is_allowed(tool_call, ws),
                    )
                    stats = client_mod._new_turn_stats()
                    outcome = client_mod.select_permission_outcome(
                        options, "allow_readonly", tool_kind="read",
                        tool_call=tool_call, workspace_root=ws, stats=stats,
                    )
                    self.assertEqual(
                        outcome["outcome"],
                        {"outcome": "selected", "optionId": "reject-1"},
                    )
                    self.assertEqual(stats["denied_sensitive_read_calls"], 1)
                    self.assertEqual(stats["denied_tool_calls"], 1)
                    self.assertEqual(stats["denied_sensitive_paths"], [])
                    self.assertEqual(stats["denied_outside_paths"], [])

    def test_readonly_read_of_dispatch_filenames_not_misclassified_as_mutating_patch(self):
        ws = self.root / "ws-dispatch-filenames"
        ws.mkdir()
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        stats = client_mod._new_turn_stats()
        for rel in (
            "synodx/orchestration/dispatch/dispatch_probe.py",
            "synodx/interfaces/cli/dispatch_command.py",
            "synodx/orchestration/dispatch/dispatch_seats.py",
            "synodx/write_probe.py",
        ):
            with self.subTest(rel=rel):
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind="read",
                    tool_call={"kind": "read", "title": f"Read {rel}"},
                    workspace_root=ws, stats=stats,
                )
                self.assertEqual(
                    outcome["outcome"],
                    {"outcome": "selected", "optionId": "allow-1"},
                )
        self.assertEqual(stats["denied_mutating_tool_calls"], 0)
        self.assertEqual(stats["denied_tool_calls"], 0)
        mutating_cases = (
            {"kind": "read", "title": "Edit synodx/orchestration/dispatch/dispatch_probe.py"},
            {"kind": "read", "name": "apply_patch",
             "title": "Apply patch to dispatch_probe.py"},
        )
        for index, tool_call in enumerate(mutating_cases, start=1):
            with self.subTest(tool_call=tool_call):
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind="read",
                    tool_call=tool_call, workspace_root=ws, stats=stats,
                )
                self.assertEqual(
                    outcome["outcome"],
                    {"outcome": "selected", "optionId": "reject-1"},
                )
                self.assertEqual(stats["denied_mutating_tool_calls"], index)
                self.assertEqual(stats["denied_tool_calls"], index)

    def test_allow_readonly_tool_call_update_sanitizes_sensitive_lines(self):
        client = client_mod.AcpStdioClient([sys.executable, "-c", "pass"])
        state = client._build_turn_state(
            client_mod._new_turn_stats(), "sess-1", "allow_readonly",
        )
        update = {
            "sessionUpdate": "tool_call_update",
            "content": [{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "read .env\nread README.md\nopen .git/config\n",
                },
            }],
        }
        client._handle_prompt_update(update, state)
        text = update["content"][0]["content"]["text"]
        self.assertEqual(text.count("[REDACTED_SENSITIVE_PATH]"), 2)
        self.assertIn("read README.md", text)
        self.assertNotIn(".env", text)
        self.assertNotIn(".git/config", text)

    def test_usage_aliases_and_catalog_ttl(self):
        self.assertEqual(runtime_probe.DEFAULT_CATALOG_TTL_SEC, 86400)
        payload = json.dumps({
            "input_tokens": 10, "cache_read_tokens": 4, "output_tokens": 6,
            "thinking_tokens": 2, "total_tokens": 22,
        })
        parsed = usage_ext.extract_runtime_token_usage(payload, "")
        self.assertEqual(parsed["cached_input_tokens"], 4)
        self.assertEqual(parsed["reasoning_tokens"], 2)
        stderr = "cache_read_tokens: 5\nthought_tokens: 3\noutput_tokens: 7\n"
        parsed_stderr = usage_ext.extract_runtime_token_usage("", stderr)
        self.assertEqual(parsed_stderr["cached_input_tokens"], 5)
        self.assertEqual(parsed_stderr["reasoning_tokens"], 3)
        self.assertEqual(parsed_stderr["output_tokens"], 7)
        native = client_mod.parse_native_usage({
            "cache_read_tokens": 8, "thinking_tokens": 4,
        })
        self.assertEqual(native["cached_input_tokens"], 8)
        self.assertEqual(native["reasoning_tokens"], 4)
        response = client_mod.parse_native_usage({
            "input_tokens": 2, "cache_read_input_tokens": 1,
            "thought_tokens": 6, "output_tokens": 3,
        })
        self.assertEqual(response["cached_input_tokens"], 1)
        self.assertEqual(response["reasoning_tokens"], 6)

    def test_env_wildcard_variants_blocked_across_read_write_search_and_redaction(self):
        sensitive = (".envrc", ".env_local", ".env-prod", ".env2")
        allowed = (".env.example", ".env.sample", ".env.template")
        for name in sensitive:
            with self.subTest(kind="blocked", name=name):
                ws = self.root / f"env-blocked-{name.replace('.', '_')}"
                ws.mkdir()
                (ws / name).write_text("SECRET=1\n", encoding="utf-8")
                self.assertEqual(
                    client_mod.is_safe_readonly_path(name, ws),
                    (False, "sensitive_path_denied"),
                )
                self.assertEqual(
                    client_mod.is_safe_workspace_write_path(name, ws),
                    (False, "sensitive_path_denied"),
                )
                self.assertTrue(client_mod._directory_has_sensitive_files(ws, ws))
                redacted = client_mod.redact_sensitive_output_lines(
                    f"read {name}\nnext\n",
                )
                self.assertEqual(redacted, "[REDACTED_SENSITIVE_PATH]\nnext\n")
        for name in allowed:
            with self.subTest(kind="allowed", name=name):
                ws = self.root / f"env-allowed-{name.replace('.', '_')}"
                ws.mkdir()
                (ws / name).write_text("EXAMPLE=1\n", encoding="utf-8")
                self.assertEqual(
                    client_mod.is_safe_readonly_path(name, ws), (True, "ok"),
                )
                self.assertEqual(
                    client_mod.is_safe_workspace_write_path(name, ws),
                    (True, "ok"),
                )
                self.assertFalse(client_mod._directory_has_sensitive_files(ws, ws))
                text = f"read {name}\nnext\n"
                self.assertEqual(
                    client_mod.redact_sensitive_output_lines(text), text,
                )

    def test_persistent_catalog_cache_preserves_original_age_across_offline_and_24h_boundary(self):
        root = self.root / "catalog-cache-24h"
        runtime_dir = root / ".synodx"
        runtime_dir.mkdir(parents=True)
        spec = {
            "pool": "cached-pool",
            "source": {"kind": "text_file", "path": "unused-models.txt"},
            "parse": {"kind": "lines_regex", "pattern": r"model:(.+)"},
        }
        (runtime_dir / "model-probes.json").write_text(
            json.dumps({"schema": "model-probes/1", "probes": [spec]}),
            encoding="utf-8",
        )
        specs = runtime_probe.load_probe_specs(root)
        self.assertEqual([item["pool"] for item in specs], ["cached-pool"])
        cached_results = {
            "cached-pool": {
                "pool": "cached-pool", "status": "ok",
                "models": [{"model_id": "cached-1"}],
            },
        }
        fresh_result = {
            "pool": "cached-pool", "status": "ok",
            "models": [{"model_id": "fresh-1"}], "default_model": None,
            "probed_at": "2026-12-22T00:00:00Z", "duration_ms": 0,
        }
        now0 = 1_700_000_000.0
        clock = {"now": now0, "mono": 100.0}
        probed_calls = []

        def fake_probe_pool(active_spec):
            probed_calls.append(active_spec["pool"])
            return dict(fresh_result)

        with mock.patch(
                "synodx.runtime.discovery.runtime_model_probe.time.time",
                side_effect=lambda: clock["now"]), mock.patch(
                "synodx.runtime.discovery.runtime_model_probe.time.monotonic",
                side_effect=lambda: clock["mono"]), mock.patch.dict(
                runtime_probe._CACHE, {}, clear=True), mock.patch.object(
                runtime_probe, "probe_pool", side_effect=fake_probe_pool):
            runtime_probe.save_catalog_cache(
                root, specs=specs, results=cached_results,
                now=now0 - 23 * 3600,
            )
            loaded = runtime_probe.probe_all_pools(root)
            self.assertEqual(
                loaded["cached-pool"]["models"], [{"model_id": "cached-1"}],
            )
            self.assertEqual(probed_calls, [])
            fresh_live, stale = runtime_probe.read_cached_probe_models(
                root, ttl_sec=300,
            )
            self.assertEqual(fresh_live, {})
            self.assertEqual(
                stale, {"cached-pool": [{"model_id": "cached-1"}]},
            )
            self.assertEqual(probed_calls, [])
            clock["now"] += 3601
            clock["mono"] += 3601
            self.assertIsNone(runtime_probe.load_catalog_cache(
                root, specs=specs,
                ttl_sec=runtime_probe.DEFAULT_CATALOG_TTL_SEC,
            ))
            reprobed = runtime_probe.probe_all_pools(root)
            self.assertEqual(probed_calls, ["cached-pool"])
            self.assertEqual(
                reprobed["cached-pool"]["models"], [{"model_id": "fresh-1"}],
            )
            payload = json.loads(
                runtime_probe.catalog_cache_path(root).read_text(
                    encoding="utf-8",
                ),
            )
            self.assertEqual(payload["cached_at_epoch"], clock["now"])

    def test_allow_readonly_single_file_reads_not_misclassified_as_directory_search(self):
        ws = self.root / "ws-single-file-read"
        ws.mkdir()
        (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
        for rel in (
            "synodx/runtime/discovery/runtime_model_probe.py",
            "src/search.py",
            "src/list_models.py",
        ):
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# source\n", encoding="utf-8")
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        read_cases = (
            {
                "kind": "read",
                "title": "Read model list",
                "rawInput": {"path": "synodx/runtime/discovery/runtime_model_probe.py"},
            },
            {
                "kind": "read",
                "title": "Read model list",
                "rawInput": {"path": "src/search.py"},
            },
            {
                "kind": "read",
                "rawInput": {"path": "src/list_models.py"},
            },
        )
        for tool_call in read_cases:
            with self.subTest(read=tool_call):
                stats = client_mod._new_turn_stats()
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind="read",
                    tool_call=tool_call, workspace_root=ws, stats=stats,
                )
                self.assertEqual(
                    outcome["outcome"],
                    {"outcome": "selected", "optionId": "allow-1"},
                )
                self.assertEqual(stats["denied_sensitive_read_calls"], 0)
                self.assertEqual(stats["denied_tool_calls"], 0)
        sensitive_dir = ws / "search_root"
        sensitive_dir.mkdir()
        (sensitive_dir / ".env").write_text("SECRET=2\n", encoding="utf-8")
        search_cases = (
            ("search", {
                "kind": "search", "name": "list_dir",
                "rawInput": {"pattern": "*"},
            }),
            ("search", {
                "kind": "search",
                "rawInput": {"path": "search_root"},
            }),
            ("read", {
                "kind": "read",
                "rawInput": {"path": "search_root"},
            }),
        )
        for tool_kind, tool_call in search_cases:
            with self.subTest(search=tool_call):
                stats = client_mod._new_turn_stats()
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind=tool_kind,
                    tool_call=tool_call, workspace_root=ws, stats=stats,
                )
                self.assertEqual(
                    outcome["outcome"],
                    {"outcome": "selected", "optionId": "reject-1"},
                )
                self.assertEqual(stats["denied_sensitive_read_calls"], 1)
                self.assertEqual(stats["denied_tool_calls"], 1)

    def test_allow_readonly_batch_read_denial_omits_single_file_path_lists(self):
        ws = self.root / "ws-batch-file-read"
        ws.mkdir()
        (ws / "README.md").write_text("# readme\n", encoding="utf-8")
        (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
        options = [
            {"optionId": "allow-1", "kind": "allow_once"},
            {"optionId": "reject-1", "kind": "reject_once"},
        ]
        rejected = {"outcome": "selected", "optionId": "reject-1"}
        batch_cases = (
            ("sensitive", ["README.md", ".env"], 1),
            ("outside", ["README.md", "../outside.txt"], 0),
        )
        for name, batch_paths, sensitive_calls in batch_cases:
            with self.subTest(batch=name):
                stats = client_mod._new_turn_stats()
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind="read",
                    tool_call={
                        "kind": "read",
                        "rawInput": {"path": list(batch_paths)},
                    },
                    workspace_root=ws, stats=stats,
                )
                self.assertEqual(outcome["outcome"], rejected)
                self.assertGreaterEqual(stats["denied_tool_calls"], 1)
                self.assertEqual(
                    stats["denied_sensitive_read_calls"], sensitive_calls,
                )
                self.assertEqual(stats["denied_sensitive_paths"], [])
                self.assertEqual(stats["denied_outside_paths"], [])
        single_cases = (
            (".env", "denied_sensitive_paths", ".env"),
            ("../outside.txt", "denied_outside_paths", "../outside.txt"),
        )
        for raw_path, bucket, expected in single_cases:
            with self.subTest(single=raw_path):
                stats = client_mod._new_turn_stats()
                outcome = client_mod.select_permission_outcome(
                    options, "allow_readonly", tool_kind="read",
                    tool_call={"kind": "read", "rawInput": {"path": raw_path}},
                    workspace_root=ws, stats=stats,
                )
                self.assertEqual(outcome["outcome"], rejected)
                self.assertGreaterEqual(stats["denied_tool_calls"], 1)
                self.assertEqual(stats[bucket], [expected])
                other = (
                    "denied_outside_paths"
                    if bucket == "denied_sensitive_paths"
                    else "denied_sensitive_paths"
                )
                self.assertEqual(stats[other], [])

    def test_classify_acp_error_model_not_found_and_auth_capacity_precedence(self):
        for text in ("model not found", "unknown_model", "invalid model",
                     "invalid_model"):
            with self.subTest(text=text):
                err = client_mod.classify_acp_error(text, stderr_tail="")
                self.assertEqual(err.fault_kind, "model_not_found")
                self.assertIs(err.retryable, False)
        auth = client_mod.classify_acp_error("HTTP 401", stderr_tail="")
        self.assertEqual(auth.fault_kind, "auth_required")
        self.assertIs(auth.retryable, False)
        auth_priority = client_mod.classify_acp_error(
            "HTTP 401", stderr_tail="HTTP 429 RESOURCE_EXHAUSTED: model not found",
        )
        self.assertEqual(auth_priority.fault_kind, "auth_required")
        self.assertIs(auth_priority.retryable, False)
        capacity = client_mod.classify_acp_error(
            "HTTP 429 RESOURCE_EXHAUSTED: Quota exceeded", stderr_tail="",
        )
        self.assertEqual(capacity.fault_kind, "capacity_exhausted")
        self.assertIs(capacity.retryable, True)

    def test_classify_acp_error_auth_success_keeps_429_capacity_and_hard_auth_fails(self):
        capacity = client_mod.classify_acp_error(
            "HTTP 429 RESOURCE_EXHAUSTED",
            stderr_tail="Authentication succeeded\n",
        )
        self.assertEqual(capacity.fault_kind, "capacity_exhausted")
        self.assertIs(capacity.retryable, True)
        cases = (
            ("Authentication failed", "auth_required"),
            ("HTTP 403 Forbidden", "auth_required"),
            ("model not found", "model_not_found"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                err = client_mod.classify_acp_error(text, stderr_tail="")
                self.assertEqual(err.fault_kind, expected)
                self.assertIs(err.retryable, False)

    def test_ro_exec_r1_b01_classify_local_terminal_denial_not_auth(self):
        local = client_mod.classify_acp_error(
            "Terminal access denied", stderr_tail="",
        )
        self.assertNotEqual(local.fault_kind, "auth_required")
        self.assertIs(local.retryable, True)
        capacity = client_mod.classify_acp_error(
            "HTTP 429 RESOURCE_EXHAUSTED",
            stderr_tail="Terminal access denied",
        )
        self.assertEqual(capacity.fault_kind, "capacity_exhausted")
        self.assertIs(capacity.retryable, True)
        auth = client_mod.classify_acp_error(
            "HTTP 403 Forbidden", stderr_tail="",
        )
        self.assertEqual(auth.fault_kind, "auth_required")
        self.assertIs(auth.retryable, False)

    def test_governance_brand_neutrality_layers_and_function_limits(self):
        self.assertEqual(classify_module_name("acp_stdio_client"), "1_runtime_discovery_and_adapters")
        self.assertEqual(classify_module_name("acp_exec_bridge"), "4_pipeline_dag_and_execution")
        self.assertIn("acp-exec", KNOWN_CLI_SUBCOMMANDS)
        brands = (
            "claude", "codex", "gpt", "gemini", "openai", "anthropic",
            "copilot", "llama", "qwen", "deepseek", "grok", "mistral",
            "sonnet", "opus", "haiku", "doubao", "codebuddy", "kimi",
        )
        modules = (
            client_mod, bridge, usage_ext, runtime_probe, profile_mod, mte,
            capability_matrix, inspector_mod, ledger, probe_mod, seats_mod, dc,
        )
        for mod in modules:
            source = Path(mod.__file__).read_text(encoding="utf-8")
            lowered = source.lower()
            for brand in brands:
                with self.subTest(module=mod.__name__, brand=brand):
                    self.assertNotIn(brand, lowered)
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    size = node.end_lineno - node.lineno + 1
                    with self.subTest(module=mod.__name__, func=node.name):
                        self.assertLessEqual(size, 100)


if __name__ == "__main__":
    unittest.main()
