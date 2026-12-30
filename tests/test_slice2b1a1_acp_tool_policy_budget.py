"""Contract tests for Micro-Slice 2B-1a-1: ACP readonly budget tool-policy primitives."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.acp import acp_tool_policy as tp
from synodx.runtime.acp import acp_usage_catalog as uc


_MIXED_OPTS = [
    {"optionId": "aa", "kind": "allow_always"},
    {"optionId": "ao", "kind": "allow_once"},
    {"optionId": "ra", "kind": "reject_always"},
    {"optionId": "ro", "kind": "reject_once"},
]
_ALWAYS_ONLY_OPTS = [
    {"optionId": "aa", "kind": "allow_always"},
    {"optionId": "ra", "kind": "reject_always"},
]
_ALLOW_ONCE_REJECT_ALWAYS = [
    {"optionId": "ao", "kind": "allow_once"},
    {"optionId": "ra", "kind": "reject_always"},
]


class AcpToolPolicyBudgetPrimitiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "a.txt").write_text("alpha\n", encoding="utf-8")
        (self.root / "b.txt").write_text("beta\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "secret.pem").write_text("secret\n", encoding="utf-8")
        (self.root / ".env").write_text("API_KEY=1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ac1_normalize_defaults_stats_and_positive_boundaries(self) -> None:
        self.assertEqual(tp.DEFAULT_MAX_READONLY_TOOL_CALLS, 12)
        self.assertEqual(tp.DEFAULT_MAX_READONLY_RETURN_BYTES, 262144)
        self.assertEqual(tp.MAX_CONSECUTIVE_READONLY_BUDGET_DENIALS, 3)
        self.assertIsNone(uc.normalize_readonly_budget_limit(None))
        self.assertEqual(uc.normalize_readonly_budget_limit(0), 0)
        self.assertEqual(uc.normalize_readonly_budget_limit(12), 12)
        for bad in (True, False, -1, "12", 1.5, []):
            with self.assertRaises(ValueError):
                uc.normalize_readonly_budget_limit(bad)

        stats = uc._new_turn_stats()
        self.assertEqual(stats["readonly_call_budget_enforcement"], "unconfigured")
        self.assertEqual(stats["readonly_byte_budget_enforcement"], "unconfigured")
        self.assertEqual(stats["readonly_budget_consumed_calls"], 0)
        self.assertEqual(stats["readonly_return_bytes"], 0)
        self.assertFalse(stats["readonly_budget_exhausted"])
        self.assertFalse(stats["readonly_budget_circuit_broken"])

        # Dormant (no budgets): existing behavior preserved, including reject_always fallback.
        out = tp.select_permission_outcome(
            _ALWAYS_ONLY_OPTS, "allow_readonly", tool_kind="write",
            tool_call={"kind": "write", "rawInput": {"path": "a.txt"}},
            workspace_root=self.root, stats=uc._new_turn_stats(),
        )
        self.assertEqual(out["outcome"], {"outcome": "selected", "optionId": "ra"})

        # used_readonly_tool_calls defaults to readonly_budget_consumed_calls, NOT readonly_tool_calls.
        stats["readonly_tool_calls"] = 99
        stats["readonly_budget_consumed_calls"] = 2
        read_call = {"kind": "read", "rawInput": {"path": "a.txt"}}
        # Positive call boundary: max_calls - 1 (2 < 3) allowed; at limit (3 >= 3) denied + zero FS.
        ok_call = tp.select_permission_outcome(
            _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
            workspace_root=self.root, stats=stats, max_readonly_tool_calls=3,
        )
        self.assertEqual(ok_call["outcome"], {"outcome": "selected", "optionId": "ao"})
        stats["readonly_budget_consumed_calls"] = 3
        with mock.patch.object(tp, "is_safe_readonly_path") as m_safe:
            den_call = tp.select_permission_outcome(
                _ALLOW_ONCE_REJECT_ALWAYS, "allow_readonly", tool_kind="read", tool_call=read_call,
                workspace_root=self.root, stats=stats, max_readonly_tool_calls=3,
            )
            m_safe.assert_not_called()
        self.assertEqual(den_call["outcome"], {"outcome": "cancelled"})
        self.assertTrue(stats["readonly_budget_exhausted"])

        # Positive byte boundary: max_bytes - 1 (99 < 100) allowed; at limit (100 >= 100) denied + zero FS.
        b_stats = uc._new_turn_stats()
        b_stats["readonly_return_bytes"] = 99
        ok_b = tp.select_permission_outcome(
            _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
            workspace_root=self.root, stats=b_stats, max_readonly_return_bytes=100,
        )
        self.assertEqual(ok_b["outcome"], {"outcome": "selected", "optionId": "ao"})
        with mock.patch.object(tp, "is_safe_readonly_path") as m_safe:
            den_b = tp.select_permission_outcome(
                _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
                workspace_root=self.root, stats=b_stats,
                max_readonly_return_bytes=100, used_readonly_return_bytes=100,
            )
            m_safe.assert_not_called()
        self.assertEqual(den_b["outcome"], {"outcome": "selected", "optionId": "ro"})
        self.assertTrue(b_stats["readonly_budget_exhausted"])

    def test_ac2_sticky_circuit_breaker_exhaustion_zero_fs_and_missing_root(self) -> None:
        read_call = {"kind": "read", "rawInput": {"path": "a.txt"}}
        # Explicit circuit_broken=True cancels unconditionally across all policies with 0 FS.
        for pol in ("allow_readonly", "deny_all", "allow_all"):
            with mock.patch.object(tp, "is_safe_readonly_path") as m_safe, \
                 mock.patch.object(tp, "_is_directory_search_tool") as m_dir, \
                 mock.patch("os.scandir") as m_scan:
                out = tp.select_permission_outcome(
                    _ALWAYS_ONLY_OPTS, pol, tool_kind="read", tool_call=read_call,
                    workspace_root=self.root, stats=uc._new_turn_stats(), circuit_broken=True,
                )
                m_safe.assert_not_called()
                m_dir.assert_not_called()
                m_scan.assert_not_called()
            self.assertEqual(out["outcome"], {"outcome": "cancelled"})

        # Latched exhaustion / max_bytes=0 rejects with 0 FS and never selects reject_always.
        for kw in ({"byte_budget_exhausted": True}, {"max_readonly_return_bytes": 0}):
            st = uc._new_turn_stats()
            with mock.patch.object(tp, "is_safe_readonly_path") as m_safe, \
                 mock.patch.object(tp, "_is_directory_search_tool") as m_dir:
                out = tp.select_permission_outcome(
                    _ALLOW_ONCE_REJECT_ALWAYS, "allow_readonly", tool_kind="read",
                    tool_call=read_call, workspace_root=self.root, stats=st, **kw,
                )
                m_safe.assert_not_called()
                m_dir.assert_not_called()
            self.assertEqual(out["outcome"], {"outcome": "cancelled"})
            self.assertTrue(st["readonly_budget_exhausted"])

        # Missing workspace_root under byte budget fails closed with 0 FS and does NOT set exhausted.
        st_no_root = uc._new_turn_stats()
        with mock.patch.object(tp, "is_safe_readonly_path") as m_safe, \
             mock.patch("os.scandir") as m_scan:
            out = tp.select_permission_outcome(
                _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
                workspace_root=None, stats=st_no_root, max_readonly_return_bytes=1024,
            )
            m_safe.assert_not_called()
            m_scan.assert_not_called()
        self.assertEqual(out["outcome"], {"outcome": "selected", "optionId": "ro"})
        self.assertFalse(st_no_root["readonly_budget_exhausted"])
        self.assertEqual(st_no_root["denied_readonly_budget_calls"], 1)

    def test_ac3_total_budget_gate_zero_scandir_non_persistent_denials_and_sticky_stats(self) -> None:
        # Directory searches / fetch / pathless read / directory path under byte budget -> 0 scandir, exhausted=False.
        search_cases = [
            ("search", {"kind": "search", "rawInput": {"pattern": "foo", "path": "."}}),
            ("grep", {"kind": "grep", "rawInput": {"query": "bar"}}),
            ("glob", {"kind": "glob", "rawInput": {"glob": "*.py"}}),
            ("list", {"kind": "list", "rawInput": {"dir": "sub"}}),
            ("fetch", {"kind": "fetch", "rawInput": {"url": "https://example.com"}}),
            ("read", {"kind": "read", "rawInput": {}}),
            ("read", {"kind": "read", "rawInput": {"path": "sub"}}),
        ]
        for kind, call in search_cases:
            st = uc._new_turn_stats()
            with mock.patch("os.scandir") as m_scan:
                out = tp.select_permission_outcome(
                    _MIXED_OPTS, "allow_readonly", tool_kind=kind, tool_call=call,
                    workspace_root=self.root, stats=st, max_readonly_return_bytes=4096,
                )
                m_scan.assert_not_called()
            self.assertEqual(out["outcome"], {"outcome": "selected", "optionId": "ro"})
            self.assertFalse(st["readonly_budget_exhausted"])
            self.assertEqual(st["denied_readonly_budget_calls"], 1)

        # Multi-path read: security denials take precedence over directory budget regardless of path order.
        for locs, exp_key, exp_budget in (
            (["a.txt", ".env"], "denied_sensitive_read_calls", 0),
            (["a.txt", "../escape.txt"], "denied_tool_calls", 0),
            (["a.txt", "sub"], "denied_readonly_budget_calls", 1),
            (["sub", ".env"], "denied_sensitive_read_calls", 0),
            ([".env", "sub"], "denied_sensitive_read_calls", 0),
            (["sub", "../escape.txt"], "denied_tool_calls", 0),
            (["../escape.txt", "sub"], "denied_tool_calls", 0),
        ):
            st = uc._new_turn_stats()
            call = {"kind": "read", "rawInput": {"locations": [{"path": p} for p in locs]}}
            with mock.patch("os.scandir") as m_scan:
                for _ in range(4):
                    out = tp.select_permission_outcome(
                        _ALLOW_ONCE_REJECT_ALWAYS, "allow_readonly", tool_kind="read", tool_call=call,
                        workspace_root=self.root, stats=st, max_readonly_return_bytes=4096,
                    )
                    self.assertEqual(out["outcome"], {"outcome": "cancelled"})
                m_scan.assert_not_called()
            self.assertEqual(st["denied_tool_calls"], 4)
            self.assertEqual(st["denied_readonly_budget_calls"], 4 if exp_budget else 0)
            if exp_key == "denied_sensitive_read_calls":
                self.assertEqual(st["denied_sensitive_read_calls"], 4)
            follow_up = tp.select_permission_outcome(
                _MIXED_OPTS, "allow_readonly", tool_kind="read",
                tool_call={"kind": "read", "rawInput": {"path": "a.txt"}},
                workspace_root=self.root, stats=st, max_readonly_return_bytes=4096,
            )
            if exp_budget:
                self.assertTrue(st["readonly_budget_circuit_broken"])
                self.assertEqual(follow_up["outcome"], {"outcome": "cancelled"})
            else:
                self.assertFalse(st["readonly_budget_circuit_broken"])
                self.assertEqual(follow_up["outcome"], {"outcome": "selected", "optionId": "ao"})

        # All safety-denial exits under active budget must use strict reject_once (cancelled when only reject_always).
        safety_cases = [
            ("write", {"kind": "write", "rawInput": {"path": "a.txt"}}, {"max_readonly_tool_calls": 5}, "denied_mutating_tool_calls"),
            ("write", {"kind": "write", "rawInput": {"path": "a.txt"}}, {"byte_budget_exhausted": True}, "denied_mutating_tool_calls"),
            ("search", {"kind": "search", "rawInput": {"query": ".env"}}, {"max_readonly_return_bytes": 4096}, "denied_sensitive_read_calls"),
            ("read", {"kind": "read", "rawInput": {"path": ".env"}}, {"max_readonly_return_bytes": 4096}, "denied_sensitive_read_calls"),
            ("read", {"kind": "read", "rawInput": {"path": "../x.txt"}}, {"max_readonly_tool_calls": 5}, "denied_tool_calls"),
        ]
        for kind, call, kw, exp_key in safety_cases:
            st = uc._new_turn_stats()
            with mock.patch("os.scandir") as m_scan:
                out = tp.select_permission_outcome(
                    _ALLOW_ONCE_REJECT_ALWAYS, "allow_readonly", tool_kind=kind, tool_call=call,
                    workspace_root=self.root, stats=st, **kw,
                )
                if "max_readonly_return_bytes" in kw or "byte_budget_exhausted" in kw:
                    m_scan.assert_not_called()
            self.assertEqual(out["outcome"], {"outcome": "cancelled"})
            self.assertEqual(st["denied_tool_calls"], 1)
            self.assertEqual(st[exp_key], 1)

    def test_ac3_sticky_circuit_breaker_after_four_denials_and_reset(self) -> None:
        # Missing allow_once (only allow_always) denied without exhausted=True; 4 denials latch sticky breaker.
        st_brk = uc._new_turn_stats()
        read_call = {"kind": "read", "rawInput": {"path": "a.txt"}}
        search_call = {"kind": "search", "rawInput": {"pattern": "x"}}
        out_no_once = tp.select_permission_outcome(
            _ALWAYS_ONLY_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
            workspace_root=self.root, stats=st_brk, max_readonly_return_bytes=4096,
        )
        self.assertEqual(out_no_once["outcome"], {"outcome": "cancelled"})
        self.assertFalse(st_brk["readonly_budget_exhausted"])
        # Mid-sequence valid allow_once resets consecutive counter back to 0.
        ok_mid = tp.select_permission_outcome(
            _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
            workspace_root=self.root, stats=st_brk, max_readonly_return_bytes=4096,
        )
        self.assertEqual(ok_mid["outcome"], {"outcome": "selected", "optionId": "ao"})
        self.assertEqual(st_brk["consecutive_readonly_budget_denials"], 0)
        # 4 consecutive in-budget search denials: 1-3 reject_once, 4th latches breaker & returns cancelled.
        for idx in range(1, 5):
            out = tp.select_permission_outcome(
                _MIXED_OPTS, "allow_readonly", tool_kind="search", tool_call=search_call,
                workspace_root=self.root, stats=st_brk, max_readonly_return_bytes=4096,
            )
            if idx < 4:
                self.assertEqual(out["outcome"], {"outcome": "selected", "optionId": "ro"})
                self.assertFalse(st_brk["readonly_budget_circuit_broken"])
            else:
                self.assertEqual(out["outcome"], {"outcome": "cancelled"})
                self.assertTrue(st_brk["readonly_budget_circuit_broken"])
        self.assertFalse(st_brk["readonly_budget_exhausted"])
        # 5th valid read reusing same stats with explicit circuit_broken=False stays sticky cancelled across policies.
        for pol in ("allow_readonly", "deny_all", "allow_all"):
            with mock.patch.object(tp, "is_safe_readonly_path") as m_safe:
                out5 = tp.select_permission_outcome(
                    _MIXED_OPTS, pol, tool_kind="read", tool_call=read_call,
                    workspace_root=self.root, stats=st_brk,
                    max_readonly_return_bytes=4096, circuit_broken=False,
                )
                m_safe.assert_not_called()
            self.assertEqual(out5["outcome"], {"outcome": "cancelled"})
        self.assertEqual(st_brk["consecutive_readonly_budget_denials"], 4)
        # New turn stats resets cleanly.
        fresh = tp.select_permission_outcome(
            _MIXED_OPTS, "allow_readonly", tool_kind="read", tool_call=read_call,
            workspace_root=self.root, stats=uc._new_turn_stats(), max_readonly_return_bytes=4096,
        )
        self.assertEqual(fresh["outcome"], {"outcome": "selected", "optionId": "ao"})


if __name__ == "__main__":
    unittest.main()
