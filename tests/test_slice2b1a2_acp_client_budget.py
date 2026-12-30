"""Contract tests for Micro-Slice 2B-1a-2: ACP client monotonic budget ledger, UTF-8 cap, and cancel-drain."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.acp import acp_client_requests as req_mod
from synodx.runtime.acp import acp_tool_policy as tp_mod
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient, AcpTransportError

_MIXED = [
    {"optionId": "aa", "kind": "allow_always"},
    {"optionId": "ao", "kind": "allow_once"},
    {"optionId": "ra", "kind": "reject_always"},
    {"optionId": "ro", "kind": "reject_once"},
]
_RA_ONLY = [{"optionId": "ao", "kind": "allow_once"}, {"optionId": "ra", "kind": "reject_always"}]
_END = {"_use_prompt_id": True, "result": {"stopReason": "end_turn"}}


def _perm(mid: int, path: str = "a.txt", *, cid: str | None = None, opts=_MIXED) -> dict:
    tc: dict = {"kind": "read", "rawInput": {"path": path}}
    if cid is not None:
        tc["toolCallId"] = cid
    return {"id": mid, "method": "session/request_permission", "params": {"options": opts, "toolCall": tc}}


def _read(mid: int, path: str = "a.txt", *, cid: str | None = None) -> dict:
    p: dict = {"sessionId": "sess-1", "path": path}
    if cid is not None:
        p["toolCallId"] = cid
    return {"id": mid, "method": "fs/read_text_file", "params": p}


class _FakeProc:
    def __init__(self) -> None:
        self._alive = True
        self.stdin, self.stdout, self.stderr = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        self.stdin.closed = False

    def poll(self):
        return None if self._alive else 0

    def wait(self, timeout=None):
        self._alive = False
        return 0


class AcpClientBudgetContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "a.txt").write_text("0123456789", encoding="utf-8")
        (self.root / "b.txt").write_text("abcdefghij", encoding="utf-8")
        (self.root / "zh.txt").write_text("中文测试", encoding="utf-8")  # 12 UTF-8 bytes

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_client(self) -> tuple[AcpStdioClient, list[dict]]:
        client = AcpStdioClient(["dummy-acp"], cwd=self.root)
        client.session_id, client._session_cwd, client._proc = "sess-1", str(self.root), _FakeProc()
        client.initialize_result = {"agentCapabilities": {"sessionCapabilities": {"close": {}}}}
        sent: list[dict] = []
        base_send = lambda msg: sent.append(dict(msg))
        client._base_send_json = base_send  # type: ignore[attr-defined]
        client._send_json = base_send  # type: ignore[method-assign]
        return client, sent

    def _feed(self, client: AcpStdioClient, script: list[dict]) -> None:
        base_send = getattr(client, "_base_send_json", client._send_json)

        def _capture(msg: dict) -> None:
            base_send(msg)
            if msg.get("method") == "session/prompt":
                req_id = msg["id"]
                for item in script:
                    p = dict(item)
                    if p.pop("_use_prompt_id", False):
                        p["id"] = req_id
                    client._messages.put({"_kind": "msg", "payload": p})

        client._send_json = _capture  # type: ignore[method-assign]

    def test_ac1_irrevocable_ledger_idless_billing_ext_id_and_prior_handoff(self) -> None:
        c, s = self._make_client()
        self._feed(c, [_perm(10, "a.txt", cid="A"), _perm(11, "a.txt", cid="A"), _perm(12, "b.txt", cid="B"), _END])
        res = c.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=1)
        by_id = {m["id"]: m["result"]["outcome"] for m in s if m.get("id") in (10, 11, 12)}
        self.assertEqual((by_id[10], by_id[11], by_id[12]), ({"outcome": "selected", "optionId": "ao"}, {"outcome": "selected", "optionId": "ro"}, {"outcome": "selected", "optionId": "ro"}))
        self.assertEqual(res["readonly_budget_consumed_calls"], 1)
        self.assertEqual(res["readonly_call_budget_enforcement"], "client_mediated_permission_and_fs")

        c2, s2 = self._make_client()
        self._feed(c2, [_perm(20, cid="P1"), _perm(21, cid="P1"), _read(22, "a.txt"), _read(23, "b.txt"), _END])
        res2 = c2.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=3)
        self.assertIn("result", next(m for m in s2 if m.get("id") == 22))
        self.assertIn("error", next(m for m in s2 if m.get("id") == 23))
        self.assertEqual(res2["readonly_budget_consumed_calls"], 3)

        c3, s3 = self._make_client()
        self._feed(c3, [_perm(30, cid="R1"), _read(31, "a.txt", cid="R1"), _read(32, "b.txt", cid="R1"), _read(33, "missing.txt", cid="NEW"), _read(34, "a.txt", cid="NEW2"), _END])
        res3 = c3.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=4, prior_readonly_tool_calls=1)
        self.assertIn("result", next(m for m in s3 if m.get("id") == 31))
        self.assertIn("result", next(m for m in s3 if m.get("id") == 32))
        self.assertEqual(next(m for m in s3 if m.get("id") == 33)["error"]["code"], -32001)
        self.assertEqual(next(m for m in s3 if m.get("id") == 34)["error"]["code"], -32000)
        self.assertEqual(res3["readonly_budget_consumed_calls"], 3)

    def test_ac2_honest_scope_utf8_exact_cap_zero_fs_and_close_protection(self) -> None:
        c0, _ = self._make_client()
        self._feed(c0, [_perm(10, cid="N1"), _END])
        r0 = c0.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=2, max_readonly_return_bytes=64)
        self.assertEqual((r0["readonly_budget_consumed_calls"], r0["readonly_return_bytes"], r0["readonly_byte_budget_enforcement"]), (1, 0, "client_fs_return_bytes_only"))

        for fname, cap, exp_text, exp_trunc, exp_err in (("a.txt", 10, "0123456789", False, False), ("zh.txt", 7, "中文", True, False), ("zh.txt", 2, None, False, True)):
            c, s = self._make_client()
            self._feed(c, [_read(40, fname), _END])
            res = c.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_return_bytes=cap)
            m40 = next(m for m in s if m.get("id") == 40)
            self.assertIn("error", m40) if exp_err else self.assertEqual(m40["result"]["content"], exp_text)
            self.assertTrue(res["readonly_budget_exhausted"] and c._readonly_byte_budget_exhausted)
            self.assertEqual(res["readonly_return_truncated"], exp_trunc)

            close_sent: list[dict] = []
            def _close_feed(msg: dict, _c=c, _cs=close_sent) -> None:
                _cs.append(dict(msg))
                if msg.get("method") == "session/close":
                    for pl in (_perm(90, opts=_RA_ONLY), _read(91, "a.txt"), {"id": msg["id"], "result": {}}):
                        _c._messages.put({"_kind": "msg", "payload": pl})
            c._send_json = _close_feed  # type: ignore[method-assign]
            with mock.patch.object(c, "_resolve_workspace_root") as m_ws, mock.patch.object(req_mod, "is_safe_readonly_path") as m_sr, \
                 mock.patch.object(tp_mod, "_is_directory_search_tool") as m_ds, mock.patch.object(Path, "is_file") as m_if, \
                 mock.patch.object(req_mod, "_read_text_file_bounded") as m_rb:
                c.close(close_timeout_sec=0.5)
                for m in (m_ws, m_sr, m_ds, m_if, m_rb):
                    m.assert_not_called()
            self.assertEqual(next(m for m in close_sent if m.get("id") == 90)["result"]["outcome"], {"outcome": "cancelled"})
            self.assertEqual(next(m for m in close_sent if m.get("id") == 91)["error"]["code"], -32000)

        cp, sp = self._make_client()
        self._feed(cp, [_perm(50, opts=_RA_ONLY), _read(51), _END])
        with mock.patch.object(cp, "_resolve_workspace_root") as m_ws, mock.patch.object(req_mod, "_read_text_file_bounded") as m_rb:
            rp = cp.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_return_bytes=10, prior_readonly_return_bytes=10)
            m_ws.assert_not_called()
            m_rb.assert_not_called()
        self.assertTrue(rp["readonly_budget_exhausted"])
        sp.clear()
        self._feed(cp, [_read(52), _END])
        ra = cp.run_prompt("sess-1", "code", permission_policy="allow_all", max_readonly_tool_calls=0, max_readonly_return_bytes=0)
        self.assertEqual((next(m for m in sp if m.get("id") == 52)["result"]["content"], ra["readonly_byte_budget_enforcement"]), ("0123456789", "unconfigured"))

    def test_ac3_direct_fs_four_strike_breaker_confirmed_race_and_terminal_validation(self) -> None:
        c1, s1 = self._make_client()
        late = {"method": "session/update", "params": {"sessionId": "sess-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "late"}}}}
        self._feed(c1, [_read(1), _read(2), _read(3), _read(4), _perm(5, opts=_RA_ONLY), late, {"_use_prompt_id": True, "result": {"stopReason": "cancelled"}}])
        with self.assertRaises(AcpTransportError) as ctx:
            c1.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=0, cancel_drain_timeout_sec=0.5)
        self.assertEqual((ctx.exception.fault_kind, ctx.exception.retryable, c1._turn_cancel_unconfirmed), ("readonly_budget_circuit_broken", False, False))
        self.assertEqual(len([m for m in s1 if m.get("method") == "session/cancel"]), 1)
        self.assertEqual(next(m for m in s1 if m.get("id") == 5)["result"]["outcome"], {"outcome": "cancelled"})
        with mock.patch("synodx.runtime.acp.acp_client_transport.terminate_process_tree") as m_term:
            c1._abort_stalled_transport(1)
            m_term.assert_not_called()
        s1.clear()
        self._feed(c1, [_END])
        self.assertEqual(c1.run_prompt("sess-1", "next", permission_policy="allow_readonly", max_readonly_tool_calls=1)["stop_reason"], "end_turn")

        for bad_resp in ({"_use_prompt_id": True, "error": {"code": -32000, "message": "cancel failed"}}, {"_use_prompt_id": True, "result": {}}, {"_use_prompt_id": True, "result": {"stopReason": "unknown"}}):
            cb, sb = self._make_client()
            self._feed(cb, [_read(1), _read(2), _read(3), _read(4), bad_resp])
            with self.assertRaises(AcpTransportError) as bctx:
                cb.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=0, cancel_drain_timeout_sec=0.5)
            self.assertEqual((bctx.exception.fault_kind, cb._turn_cancel_unconfirmed), ("readonly_budget_circuit_broken", True))
            with self.assertRaises(AcpTransportError) as nctx:
                cb.run_prompt("sess-1", "reuse", permission_policy="allow_readonly")
            self.assertEqual(nctx.exception.fault_kind, "session_unconfirmed_after_cancel")
            sb.clear()
            with mock.patch("synodx.runtime.acp.acp_client_transport.terminate_process_tree") as m_term:
                cb.close(close_timeout_sec=0.2)
                m_term.assert_called_once()
            self.assertTrue(cb._closed)
            self.assertEqual([m for m in sb if m.get("method") == "session/close"], [])

    def test_ac3_watchdog_race_valueerror_timeout_precedence_and_invalid_args(self) -> None:
        cw, _ = self._make_client()
        orig = cw._base_send_json  # type: ignore[attr-defined]
        cw._base_send_json = lambda msg: (_ for _ in ()).throw(ValueError("I/O operation on closed file")) if msg.get("id") == 4 else orig(msg)  # type: ignore[attr-defined]
        self._feed(cw, [_read(1), _read(2), _read(3), _read(4)])
        with self.assertRaises(AcpTransportError) as vctx:
            cw.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=0, cancel_drain_timeout_sec=0.1)
        self.assertEqual((vctx.exception.fault_kind, vctx.exception.retryable, cw._turn_cancel_unconfirmed), ("readonly_budget_circuit_broken", False, True))
        self.assertIn("closed file", str(vctx.exception.diagnostic or ""))

        cr, _ = self._make_client()
        ga = cr._begin_prompt_breaker_generation()
        cr._arm_circuit_breaker(ga, 5.0)
        start_ev, done_ev = threading.Event(), threading.Event()
        with mock.patch("synodx.runtime.acp.acp_client_transport.terminate_process_tree") as m_term:
            th = threading.Thread(target=lambda: (start_ev.wait(2.0), cr._abort_stalled_transport(ga), done_ev.set()), daemon=True)
            th.start()
            cr._finalize_circuit_breaker_drain(ga, confirmed=True)
            start_ev.set()
            self.assertTrue(done_ev.wait(2.0))
            m_term.assert_not_called()
            self.assertFalse(cr._turn_cancel_unconfirmed)
            cr._cleanup_circuit_breaker_drain(ga)
            gb = cr._begin_prompt_breaker_generation()
            cr._arm_circuit_breaker(gb, 5.0)
            cr._abort_stalled_transport(gb)
            m_term.assert_called_once()
            cr._finalize_circuit_breaker_drain(gb, confirmed=True)
            self.assertTrue(cr._turn_cancel_unconfirmed)
            cr._cleanup_circuit_breaker_drain(gb)

        ct, st = self._make_client()
        with mock.patch("synodx.runtime.acp.acp_client_transport.terminate_process_tree") as m_term:
            self._feed(ct, [_read(1), _read(2), _read(3), _read(4)])
            t0 = time.monotonic()
            with self.assertRaises(AcpTransportError) as tctx:
                ct.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=0, wall_timeout_sec=0.05, idle_timeout_sec=0.01, cancel_drain_timeout_sec=0.06)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual((tctx.exception.fault_kind, tctx.exception.retryable, ct._turn_cancel_unconfirmed), ("readonly_budget_circuit_broken", False, True))
            st.clear()
            ct.close(close_timeout_sec=0.2)
            self.assertTrue(ct._closed and not [m for m in st if m.get("method") == "session/close"])
            m_term.assert_called()

        ci, _ = self._make_client()
        for bad_kw in ({"max_readonly_tool_calls": -1}, {"max_readonly_return_bytes": True}, {"prior_readonly_tool_calls": -1}, {"prior_readonly_return_bytes": "5"}, {"cancel_drain_timeout_sec": 0}, {"cancel_drain_timeout_sec": False}, {"cancel_drain_timeout_sec": float("inf")}):
            with self.assertRaises(ValueError):
                ci.run_prompt("sess-1", "hi", permission_policy="allow_readonly", **bad_kw)

    def test_ac3_r2_b01_drain_late_rpc_pipe_error_and_b02_zero_char_cut_billing(self) -> None:
        for late_rpc in ({"id": 60, "method": "terminal/create", "params": {"command": "echo hi"}}, {"id": 61, "method": "fs/write_text_file", "params": {"sessionId": "sess-1", "path": "a.txt", "content": "x"}}):
            cl, _ = self._make_client()
            orig = cl._base_send_json  # type: ignore[attr-defined]
            cl._base_send_json = lambda msg, _o=orig, _lid=late_rpc["id"]: (_ for _ in ()).throw(AcpTransportError("process_exited", "closed", retryable=True)) if msg.get("id") == _lid else _o(msg)  # type: ignore[attr-defined]
            self._feed(cl, [_read(1), _read(2), _read(3), _read(4), late_rpc])
            with self.assertRaises(AcpTransportError) as ectx:
                cl.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=0, cancel_drain_timeout_sec=0.5)
            self.assertEqual((ectx.exception.fault_kind, ectx.exception.retryable, cl._turn_cancel_unconfirmed), ("readonly_budget_circuit_broken", False, True))

        for mode in ("idless", "unreserved", "reserved"):
            cz, sz = self._make_client()
            sc = [_perm(70, "zh.txt", cid="RZ"), _read(71, "zh.txt", cid="RZ"), _END] if mode == "reserved" else [_read(71, "zh.txt", cid="UZ" if mode == "unreserved" else None), _END]
            self._feed(cz, sc)
            rz = cz.run_prompt("sess-1", "hi", permission_policy="allow_readonly", max_readonly_tool_calls=1, max_readonly_return_bytes=2)
            self.assertEqual((next(m for m in sz if m.get("id") == 71)["error"]["code"], rz["readonly_budget_consumed_calls"], rz["readonly_return_bytes"]), (-32000, 1, 0), mode)
            self.assertTrue(rz["readonly_budget_exhausted"] and cz._readonly_byte_budget_exhausted, mode)
            sz.clear()
            self._feed(cz, [_read(72, "a.txt"), _END])
            cz.run_prompt("sess-1", "t2", permission_policy="allow_readonly", max_readonly_tool_calls=1, max_readonly_return_bytes=10, prior_readonly_tool_calls=rz["readonly_budget_consumed_calls"], prior_readonly_return_bytes=rz["readonly_return_bytes"])
            self.assertEqual(next(m for m in sz if m.get("id") == 72)["error"]["code"], -32000, mode)


if __name__ == "__main__":
    unittest.main()
