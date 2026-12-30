"""Contract tests for Micro-Slice 2B-1b: ACP bridge & CLI readonly budget forwarding and retry conservation."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.orchestration.dispatch import acp_exec_bridge as bridge
from synodx.runtime.acp.acp_stdio_client import AcpTransportError

_FAKE_SERVER = r'''
import json, sys

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def rev_call(rid, sid, method, extra):
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": {"sessionId": sid, **extra}})
    for raw in sys.stdin:
        msg = json.loads(raw)
        if msg.get("id") == rid and "method" not in msg:
            return msg
    return {"error": {"code": -1, "message": "eof"}}

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"close": {}}}, "_meta": {"agentVersion": "1.0"}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        if mode == "read_once_ok":
            r = rev_call("r1", "s1", "fs/read_text_file", {"path": "sample.txt"})
            text = (r.get("result") or {}).get("content", "ERR:" + str((r.get("error") or {}).get("message")))
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        elif mode == "read_then_cap":
            rev_call("r1", "s1", "fs/read_text_file", {"path": "sample.txt"})
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "HTTP 429 rate limit capacity exhausted"}})
        elif mode == "breaker_trip":
            for i in range(4):
                rev_call(f"r{i}", "s1", "fs/read_text_file", {"path": "sample.txt"})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
'''


def _server_argv(tmp: Path, mode: str) -> list[str]:
    script = tmp / "fake_acp_2b1b.py"
    if not script.exists():
        script.write_text(_FAKE_SERVER, encoding="utf-8")
    return [sys.executable, "-u", str(script), mode]


def _make_stub_client(
    *,
    run_fn,
    start_fn=None,
    accepts_budget: bool = True,
    use_kwargs: bool = False,
    stats_seq: list[object] | None = None,
):
    access = {"count": 0}
    seq = list(stats_seq) if stats_seq is not None else [{}]

    class _Base:
        stderr_tail = ""

        def __init__(self, argv, **kw):
            self.argv = argv
            self.kw = kw

        @property
        def last_turn_stats(self):
            idx = access["count"]
            access["count"] += 1
            val = seq[idx] if idx < len(seq) else seq[-1]
            if isinstance(val, BaseException):
                raise val
            return val

        def start(self):
            if start_fn is not None:
                start_fn()

        def initialize(self, **kw):
            return {"protocolVersion": 1}

        def open_session(self, cwd, **kw):
            return {"sessionId": "stub-s1"}

        def configure_session(self, sid, **kw):
            return ("m1", "high")

        def close(self):
            return None

    if use_kwargs:
        class _KwStub(_Base):
            def run_prompt(self, sid, prompt, **kw):
                return run_fn(self, sid, prompt, kw)
        return _KwStub, access
    if accepts_budget:
        class _FullStub(_Base):
            def run_prompt(
                self, sid, prompt, *, permission_policy="deny_all", idle_timeout_sec=120.0,
                wall_timeout_sec=480.0, usage_method=None, on_heartbeat=None,
                max_readonly_tool_calls=None, max_readonly_return_bytes=None,
                prior_readonly_tool_calls=0, prior_readonly_return_bytes=0,
                cancel_drain_timeout_sec=1.5,
            ):
                return run_fn(self, sid, prompt, {
                    "permission_policy": permission_policy,
                    "max_readonly_tool_calls": max_readonly_tool_calls,
                    "max_readonly_return_bytes": max_readonly_return_bytes,
                    "prior_readonly_tool_calls": prior_readonly_tool_calls,
                    "prior_readonly_return_bytes": prior_readonly_return_bytes,
                    "cancel_drain_timeout_sec": cancel_drain_timeout_sec,
                })
        return _FullStub, access

    class _LegacyStub(_Base):
        def run_prompt(self, sid, prompt, *, permission_policy="deny_all", idle_timeout_sec=120.0,
                       wall_timeout_sec=480.0, usage_method=None, on_heartbeat=None):
            return run_fn(self, sid, prompt, {"permission_policy": permission_policy})
    return _LegacyStub, access


class AcpBridgeCliBudgetTests(unittest.TestCase):
    def test_ac1_cli_forwarding_zero_negative_allowlist_and_three_policies(self):
        captured: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pfile = root / "prompt.txt"
            pfile.write_text("hi", encoding="utf-8")

            def fake_turn(argv, **kw):
                captured.append(kw)
                return {"schema": "acp-exec-result/1", "ok": True, "reply_text": "ok"}

            buf = io.StringIO()
            with mock.patch("synodx.interfaces.cli.cli_commands_helpers_core.run_acp_turn", side_effect=fake_turn), redirect_stdout(buf):
                rc = cli.main([
                    "acp-exec", "--workspace", str(root), "--prompt-file", str(pfile),
                    "--permission-policy", "allow_readonly",
                    "--max-readonly-tool-calls", "0", "--max-readonly-return-bytes", "0",
                    "--", "dummy-bin",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(captured[0]["max_readonly_tool_calls"], 0)
            self.assertEqual(captured[0]["max_readonly_return_bytes"], 0)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_neg = cli.main([
                    "acp-exec", "--workspace", str(root), "--prompt-file", str(pfile),
                    "--max-readonly-tool-calls", "-1", "--", "dummy-bin",
                ])
            self.assertEqual(rc_neg, 2)
            payload_neg = json.loads(buf2.getvalue())
            self.assertEqual(payload_neg["error_code"], "invalid_readonly_budget_limit")
            self.assertFalse(payload_neg["retryable"])

            buf3 = io.StringIO()
            with mock.patch("synodx.interfaces.cli.cli_commands_helpers_core.run_acp_turn", side_effect=ValueError("secret_internal_msg")), redirect_stdout(buf3):
                rc_unk = cli.main(["acp-exec", "--workspace", str(root), "--prompt-file", str(pfile), "--", "dummy-bin"])
            self.assertEqual(rc_unk, 2)
            self.assertEqual(json.loads(buf3.getvalue())["error_code"], "invalid_acp_exec_argument")

            (root / "sample.txt").write_text("hello", encoding="utf-8")
            for policy, expect_enf, expect_content in (
                ("deny_all", "unconfigured", "ERR:"),
                ("allow_all", "unconfigured", "hello"),
                ("allow_readonly", "client_mediated_permission_and_fs", "ERR:"),
            ):
                res = bridge.run_acp_turn(
                    _server_argv(root, "read_once_ok"), prompt="go", cwd=root,
                    permission_policy=policy, max_readonly_tool_calls=0, max_readonly_return_bytes=0,
                    capacity_retries=0,
                )
                self.assertEqual(res["readonly_call_budget_enforcement"], expect_enf)
                self.assertTrue(res["reply_text"].startswith(expect_content), (policy, res["reply_text"]))

    def test_ac2_retry_conservation_sticky_7byte_2byte_call_cap_and_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 7-byte UTF-8 truncation ("中文测试" -> 2 chars = 6 bytes, truncated=True) then capacity_exhausted
            (root / "sample.txt").write_text("中文测试", encoding="utf-8")
            modes = iter(["read_then_cap", "read_once_ok"])
            seen_prior: list[tuple[int, int]] = []
            real_cls = bridge.AcpStdioClient

            class _SpyClient(real_cls):
                def run_prompt(self, *a, **kw):
                    seen_prior.append((kw.get("prior_readonly_tool_calls", 0), kw.get("prior_readonly_return_bytes", 0)))
                    return super().run_prompt(*a, **kw)

            def _fac(argv, **kw):
                return _SpyClient(_server_argv(root, next(modes)), **kw)

            res7 = bridge.run_acp_turn(
                ["unused"], prompt="go", cwd=root, permission_policy="allow_readonly",
                max_readonly_tool_calls=5, max_readonly_return_bytes=7,
                capacity_retries=1, capacity_backoff_sec=0.0, client_factory=_fac,
            )
            self.assertEqual(res7["attempts"], 2)
            self.assertEqual(seen_prior, [(0, 0), (1, 7)])
            self.assertEqual(res7["readonly_return_bytes"], 6)
            self.assertTrue(res7["readonly_return_truncated"])
            self.assertTrue(res7["readonly_budget_exhausted"])
            self.assertIn("readonly_return_bytes_budget_exceeded", res7["reply_text"])

            # 2) 2-byte cap 0-char multibyte cut -> ambiguous exhausted stop: attempts==1, retryable==False
            res2 = bridge.run_acp_turn(
                _server_argv(root, "read_then_cap"), prompt="go", cwd=root,
                permission_policy="allow_readonly", max_readonly_tool_calls=5, max_readonly_return_bytes=2,
                capacity_retries=2, capacity_backoff_sec=0.0,
            )
            self.assertEqual(res2["attempts"], 1)
            self.assertFalse(res2["retryable"])
            self.assertEqual(res2["fault_kind"], "capacity_exhausted")
            self.assertEqual(res2["readonly_return_bytes"], 0)
            self.assertTrue(res2["readonly_budget_exhausted"])
            self.assertFalse(res2["readonly_return_truncated"])

            # 3) Pure call-budget exhaustion (not byte-exhausted) still retries without saturating prior_bytes
            call_calls: list[dict] = []
            attempt_n = {"n": 0}
            def _run_pure_call(self, sid, prompt, kw):
                call_calls.append(kw)
                attempt_n["n"] += 1
                if attempt_n["n"] == 1:
                    raise AcpTransportError("capacity_exhausted", "429", retryable=True)
                return {"reply_text": "done", "stop_reason": "end_turn", "usage": {}}
            stub_c, _ = _make_stub_client(
                run_fn=_run_pure_call,
                stats_seq=[
                    {"readonly_budget_consumed_calls": 1, "readonly_return_bytes": 4, "denied_readonly_budget_calls": 1,
                     "readonly_budget_exhausted": True, "readonly_return_truncated": False,
                     "readonly_call_budget_enforcement": "client_mediated_permission_and_fs",
                     "readonly_byte_budget_enforcement": "client_fs_return_bytes_only"},
                    {"readonly_budget_consumed_calls": 0, "readonly_return_bytes": 0, "denied_readonly_budget_calls": 0,
                     "readonly_budget_exhausted": False, "readonly_return_truncated": False,
                     "readonly_call_budget_enforcement": "client_mediated_permission_and_fs",
                     "readonly_byte_budget_enforcement": "client_fs_return_bytes_only"},
                ],
            )
            res_call = bridge.run_acp_turn(
                ["unused"], prompt="go", cwd=root, permission_policy="allow_readonly",
                max_readonly_tool_calls=1, max_readonly_return_bytes=100,
                capacity_retries=1, capacity_backoff_sec=0.0, client_factory=stub_c,
            )
            self.assertTrue(res_call["ok"])
            self.assertEqual(call_calls[1]["prior_readonly_tool_calls"], 1)
            self.assertEqual(call_calls[1]["prior_readonly_return_bytes"], 4)

            # 4) Circuit breaker never retries (attempts == 1)
            res_brk = bridge.run_acp_turn(
                _server_argv(root, "breaker_trip"), prompt="go", cwd=root,
                permission_policy="allow_readonly", max_readonly_tool_calls=0,
                capacity_retries=2, capacity_backoff_sec=0.0,
            )
            self.assertEqual(res_brk["attempts"], 1)
            self.assertEqual(res_brk["fault_kind"], "readonly_budget_circuit_broken")
            self.assertTrue(res_brk["readonly_budget_circuit_broken"])
            self.assertFalse(res_brk["retryable"])

    def test_ac3_single_snapshot_unverified_accounting_legacy_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Property stub changing stats on 2nd read -> read STRICTLY ONCE, retry sees saturated 7
            seen_kw: list[dict] = []
            tries = {"n": 0}
            def _run_flaky_prop(self, sid, prompt, kw):
                seen_kw.append(kw)
                tries["n"] += 1
                if tries["n"] == 1:
                    raise AcpTransportError("capacity_exhausted", "429", retryable=True)
                return {"reply_text": "ok", "stop_reason": "end_turn", "usage": {}}
            good_stat = {
                "readonly_budget_consumed_calls": 1, "readonly_return_bytes": 6,
                "readonly_budget_exhausted": True, "readonly_return_truncated": True,
                "readonly_call_budget_enforcement": "client_mediated_permission_and_fs",
                "readonly_byte_budget_enforcement": "client_fs_return_bytes_only",
            }
            flaky_cls, access = _make_stub_client(
                run_fn=_run_flaky_prop, use_kwargs=True, stats_seq=[good_stat, {}],
            )
            # First attempt uses flaky_cls (reads once), second attempt reads once
            res_snap = bridge.run_acp_turn(
                ["unused"], prompt="go", cwd=root, permission_policy="allow_readonly",
                max_readonly_tool_calls=5, max_readonly_return_bytes=7,
                capacity_retries=1, capacity_backoff_sec=0.0, client_factory=flaky_cls,
            )
            self.assertTrue(res_snap["ok"])
            self.assertEqual(access["count"], 2)  # strictly 1 read per attempt!
            self.assertEqual(seen_kw[1]["prior_readonly_return_bytes"], 7)

            # 2) **kwargs stub missing/bad stats or raising on stats -> accounting_unverified, attempts==1
            for bad_stats in ({}, {"readonly_return_bytes": -1}, RuntimeError("boom")):
                def _cap_err(self, sid, prompt, kw):
                    raise AcpTransportError("capacity_exhausted", "429", retryable=True)
                bad_cls, _ = _make_stub_client(run_fn=_cap_err, use_kwargs=True, stats_seq=[bad_stats])
                res_bad = bridge.run_acp_turn(
                    ["unused"], prompt="go", cwd=root, permission_policy="allow_readonly",
                    max_readonly_return_bytes=10, capacity_retries=2, capacity_backoff_sec=0.0,
                    client_factory=bad_cls,
                )
                self.assertEqual(res_bad["attempts"], 1)
                self.assertEqual(res_bad["error_code"], "readonly_budget_accounting_unverified")
                self.assertFalse(res_bad["retryable"])

            # 3) Pre-prompt startup capacity_exhausted still retries; normal retry exhaustion stays retryable=True
            starts = {"n": 0}
            def _fail_start():
                starts["n"] += 1
                raise AcpTransportError("capacity_exhausted", "429", retryable=True)
            pre_cls, _ = _make_stub_client(run_fn=lambda *a: {}, start_fn=_fail_start, stats_seq=[{}])
            res_pre = bridge.run_acp_turn(
                ["unused"], prompt="go", cwd=root, permission_policy="allow_readonly",
                max_readonly_tool_calls=5, capacity_retries=1, capacity_backoff_sec=0.0,
                client_factory=pre_cls,
            )
            self.assertEqual(res_pre["attempts"], 2)
            self.assertTrue(res_pre["retryable"])

            # 4) Legacy stub: compatible when unbudgeted, fail-closed unsupported_readonly_budget when budgeted
            leg_cls, _ = _make_stub_client(
                run_fn=lambda s, sid, p, kw: {"reply_text": "legacy", "stop_reason": "end_turn", "usage": {}},
                accepts_budget=False,
            )
            self.assertTrue(bridge.run_acp_turn(["u"], prompt="p", cwd=root, client_factory=leg_cls)["ok"])
            res_unsup = bridge.run_acp_turn(
                ["u"], prompt="p", cwd=root, max_readonly_tool_calls=1, client_factory=leg_cls,
            )
            self.assertFalse(res_unsup["ok"])
            self.assertEqual(res_unsup["error_code"], "unsupported_readonly_budget")
            self.assertFalse(res_unsup["retryable"])

            # 5) Eager input validation raises ValueError before spawning client
            for bad_kw in (
                {"max_readonly_tool_calls": -1},
                {"max_readonly_return_bytes": True},
                {"cancel_drain_timeout_sec": 0.0},
                {"cancel_drain_timeout_sec": float("nan")},
            ):
                with self.assertRaises(ValueError):
                    bridge.run_acp_turn(["u"], prompt="p", cwd=root, **bad_kw)
