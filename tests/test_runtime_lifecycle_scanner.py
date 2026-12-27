"""Runtime GC policy, layered config wiring, and unified lifecycle scan tests."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from synodx.telemetry.gc import runtime_lifecycle_scanner as scanner
from synodx.policy.config.layered_config_manager import GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, LayeredConfigError, load_effective_config
from synodx.policy.lifecycle.runtime_gc_policy import DEFAULT_ALLOWED_EVIDENCE_CLASSES, DEFAULT_PROTECTED_SUBDIRS, RuntimeGcPolicyError, default_runtime_gc_policy, evaluate_gc_eligibility, normalize_runtime_gc_policy
from synodx.telemetry.gc.runtime_gc_executor import plan_runtime_gc
from synodx.telemetry.gc.runtime_lifecycle_scanner import RUNTIME_LIFECYCLE_SCHEMA, scan_runtime_lifecycle, summarize_runtime_lifecycle

_DAY = 86400.0
_STAMP = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
_ENV = dict(os.environ)
_ENV.update({"GIT_AUTHOR_NAME": "dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
             "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": "dev@example.com"})


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                    encoding="utf-8")


def _git(cwd: Path, *args: str, env=None) -> str:
    done = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, encoding="utf-8", env=env or _ENV)
    return done.stdout


class RuntimeGcPolicyTests(unittest.TestCase):
    def test_defaults_are_fail_closed(self):
        policy = default_runtime_gc_policy()
        self.assertEqual(policy, {
            "enabled": False, "max_runtime_mb": 512.0, "max_runtime_files": 20000,
            "terminal_retention_days": 0.0, "auto_gc_on_terminal": False,
            "protected_subdirs": list(DEFAULT_PROTECTED_SUBDIRS), "hold_ids": [],
            "allow_worktree_prune": True, "allow_unlinked_runtime_dirs": False,
            "allowed_evidence_classes": list(DEFAULT_ALLOWED_EVIDENCE_CLASSES),
            "require_archive_verification": True, "backup_mode": "required",
            "local_only_reason": None})
        self.assertEqual(normalize_runtime_gc_policy(None), policy)
        overridden = normalize_runtime_gc_policy({
            "enabled": True, "max_runtime_mb": 64, "max_runtime_files": 10,
            "terminal_retention_days": 2, "hold_ids": [" hold-a ", "hold-a"],
            "allow_unlinked_runtime_dirs": True})
        self.assertTrue(overridden["enabled"] and overridden["allow_unlinked_runtime_dirs"])
        self.assertEqual((overridden["max_runtime_mb"], overridden["max_runtime_files"],
                          overridden["terminal_retention_days"]), (64.0, 10, 2.0))
        self.assertEqual(overridden["hold_ids"], ["hold-a"])
        self.assertEqual(normalize_runtime_gc_policy(overridden), overridden)

    def test_unknown_bool_masquerade_non_finite_and_path_names_fail_closed(self):
        cases = (
            ({"bogus": 1}, "runtime_gc_policy_unknown_field"),
            ({"max_runtime_mb": -1, "extra": True}, "runtime_gc_policy_unknown_field"),
            ({"max_runtime_mb": True}, "runtime_gc_policy_invalid"),
            ({"max_runtime_mb": 0}, "runtime_gc_policy_invalid"),
            ({"max_runtime_mb": -1}, "runtime_gc_policy_invalid"),
            ({"max_runtime_mb": float("nan")}, "runtime_gc_policy_invalid"),
            ({"max_runtime_files": True}, "runtime_gc_policy_invalid"),
            ({"max_runtime_files": 1.5}, "runtime_gc_policy_invalid"),
            ({"max_runtime_files": 0}, "runtime_gc_policy_invalid"),
            ({"terminal_retention_days": True}, "runtime_gc_policy_invalid"),
            ({"terminal_retention_days": -0.5}, "runtime_gc_policy_invalid"),
            ({"enabled": "yes"}, "runtime_gc_policy_invalid"),
            ({"allow_unlinked_runtime_dirs": "yes"}, "runtime_gc_policy_invalid"),
            ({"protected_subdirs": "gc-receipts"}, "runtime_gc_policy_invalid"),
            ({"protected_subdirs": [""]}, "runtime_gc_policy_invalid"),
            ({"protected_subdirs": [".."]}, "runtime_gc_policy_invalid"),
            ({"protected_subdirs": ["a/b"]}, "runtime_gc_policy_invalid"),
            ({"hold_ids": ["a\\b"]}, "runtime_gc_policy_invalid"),
            ({"hold_ids": [".."]}, "runtime_gc_policy_invalid"),
            (["enabled"], "runtime_gc_policy_invalid"),
        )
        for raw, code in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(RuntimeGcPolicyError) as caught:
                    normalize_runtime_gc_policy(raw)
                self.assertEqual(caught.exception.code, code)

    def test_gc_receipts_is_always_forced_into_protected_subdirs(self):
        self.assertIn("gc-receipts", DEFAULT_PROTECTED_SUBDIRS)
        for raw in ({}, {"protected_subdirs": []}, {"protected_subdirs": ["toolchains"]}):
            self.assertEqual(normalize_runtime_gc_policy(raw)["protected_subdirs"][0],
                             "gc-receipts")
        stripped = normalize_runtime_gc_policy(
            {"protected_subdirs": [" gc-receipts ", "gc-receipts", "toolchains"]})
        self.assertEqual(stripped["protected_subdirs"],
                         ["gc-archives", "gc-leases", "gc-fences", "gc-receipts", "toolchains"])

    def test_evaluate_eligibility_requires_trusted_terminal_time(self):
        policy = {"enabled": True}
        terminal = {"lifecycle_state": "reclaimable_terminal", "terminal_ts": 1000.0}
        self.assertEqual(evaluate_gc_eligibility(terminal, policy, 1000.0),
                         (True, "eligible_terminal"))
        self.assertEqual(evaluate_gc_eligibility(terminal, {"enabled": False}, 2000.0),
                         (False, "policy_disabled"))
        missing = {key: value for key, value in terminal.items() if key != "terminal_ts"}
        for entry in (missing, {**terminal, "terminal_ts": None},
                      {**terminal, "terminal_ts": float("nan")}):
            self.assertEqual(evaluate_gc_eligibility(entry, policy, 2000.0),
                             (False, "terminal_time_unknown"))
        for state in ("active_in_flight", "resumable_open_request"):
            self.assertEqual(
                evaluate_gc_eligibility({**terminal, "lifecycle_state": state}, policy, 2000.0),
                (False, f"state_not_reclaimable:{state}"))
        retained = {"enabled": True, "terminal_retention_days": 2}
        self.assertEqual(evaluate_gc_eligibility(terminal, retained, 1000.0 + _DAY),
                         (False, "retention_window_active"))
        self.assertEqual(evaluate_gc_eligibility(terminal, retained, 1000.0 + 2 * _DAY),
                         (True, "eligible_terminal"))
        norm = normalize_runtime_gc_policy({"enabled": True})
        self.assertEqual(evaluate_gc_eligibility(terminal, None, 1000.0,
                         normalized_policy=norm), (True, "eligible_terminal"))


class LayeredRuntimeGcConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "project"
        self.global_path = base / "home" / ".synodx" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def _load(self) -> dict:
        return load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=self.project_path)

    def test_default_policy_and_project_override(self):
        default_view = self._load()
        self.assertEqual(default_view["effective"]["runtime_gc_policy"],
                         default_runtime_gc_policy())
        self.assertEqual(default_view["provenance"]["runtime_gc_policy"], "default")
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "runtime_gc_policy": {"max_runtime_mb": 64, "terminal_retention_days": 3}})
        view = self._load()
        policy = view["effective"]["runtime_gc_policy"]
        self.assertEqual((policy["max_runtime_mb"], policy["terminal_retention_days"]),
                         (64.0, 3.0))
        self.assertEqual(policy["protected_subdirs"], list(DEFAULT_PROTECTED_SUBDIRS))
        self.assertEqual(view["provenance"]["runtime_gc_policy"], "global")
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "runtime_gc_policy": {"max_runtime_mb": 32}})
        with self.assertRaises(LayeredConfigError) as project_err:
            self._load()
        self.assertEqual(project_err.exception.code, "global_only_field_in_project_config")

    def test_invalid_policy_fails_closed_as_layered_config_error(self):
        cases = (
            ({"max_runtime_mb": 0}, "runtime_gc_policy_invalid"),
            ({"max_runtime_mb": True}, "runtime_gc_policy_invalid"),
            ({"terminal_retention_days": -1}, "runtime_gc_policy_invalid"),
            ({"bogus": 1}, "runtime_gc_policy_unknown_field"),
            ("512", "runtime_gc_policy_invalid"),
        )
        for raw, code in cases:
            with self.subTest(raw=raw):
                _write(self.global_path, {
                    "schema": GLOBAL_USER_CONFIG_SCHEMA, "runtime_gc_policy": raw})
                with self.assertRaises(LayeredConfigError) as caught:
                    self._load()
                self.assertEqual(caught.exception.code, code)


def _build_repo(base: Path) -> Path:
    repo = base / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo / "README.md", "base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    runtime = repo / "coordination" / ".runtime"
    worktrees = runtime / "worktrees"
    # `worktrees/req-merged` links to the terminal `req-merged` request; the other
    # worktrees stay unlinked so the fail-closed r3 rules are exercised.
    for name in ("req-merged", "wt-dirty", "wt-ahead", "wt-orphan"):
        _git(repo, "worktree", "add", "-q", str(worktrees / name), "-b", f"br-{name}")
    _write(worktrees / "wt-dirty" / "dirty.txt", "uncommitted\n")
    _write(worktrees / "wt-ahead" / "ahead.txt", "next\n")
    _git(worktrees / "wt-ahead", "add", "-A")
    _git(worktrees / "wt-ahead", "commit", "-q", "-m", "ahead")
    requests = repo / "coordination" / "requests"
    _write(requests / "req-open" / "request.md", "# still open\n")
    _write(requests / "req-merged" / "result.md", f"状态: 已接收并快进合入 {_STAMP}\n")
    _write(requests / "req-blocked" / "result.md", "状态: BLOCK 待审\n\n历史: 已合入\n")
    _write(requests / "req-history" / "result.md", "状态: 待审\n\n历史段: 已合入\n")
    _write(requests / "req-no-ts" / "result.md", "状态: 已接收\n")
    for rel_path, text in (
            ("gc-receipts/receipt.json", "{}\n"), ("toolchains/tool.bin", "x\n"),
            ("held-dir/.gc-hold", ""), ("pid-dir.log/agent.pid", str(os.getpid())),
            ("lock-dir.log/agent.lock", ""), ("orphan.log/run.log", "x\n"),
            ("bad-pid.log/agent.pid", "not-a-number"),
            ("req-merged/run.log", "done\n"), ("req-open/run.log", "started\n"),
            ("req-blocked/run.log", "blocked\n"), ("req-history/run.log", "h\n"),
            ("req-no-ts/run.log", "n\n")):
        _write(runtime / rel_path, text)
    return repo


def _build_old_commit_linked_repo(base: Path) -> Path:
    """Linked worktree whose commit predates the fresh request terminal stamp."""
    repo = base / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo / "README.md", "base\n")
    _git(repo, "add", "-A")
    old = {**_ENV, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00+0000",
           "GIT_COMMITTER_DATE": "2020-01-01T00:00:00+0000"}
    _git(repo, "commit", "-q", "-m", "old", env=old)
    runtime = repo / "coordination" / ".runtime"
    _git(repo, "worktree", "add", "-q", str(runtime / "worktrees" / "req-fresh"),
         "-b", "br-fresh")
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _write(repo / "coordination" / "requests" / "req-fresh" / "result.md",
           f"状态: 已接收并快进合入 {fresh}\n")
    _write(runtime / "req-fresh" / "run.log", "x\n")
    return repo


class RuntimeLifecycleScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = _build_repo(Path(cls._tmp.name))
        cls.now = time.time() + 60
        cls.scan = scan_runtime_lifecycle(cls.repo, policy={"enabled": True}, now_ts=cls.now)
        cls.by_id = {entry["entry_id"]: entry for entry in cls.scan["entries"]}
        cls.gc_ids = {entry["entry_id"] for entry in cls.scan["gc_candidates"]}
        cls.resume = {entry["entry_id"]: entry for entry in cls.scan["resumable_items"]}
        cls.blocked_by = {item["entry_id"]: item["block_reason"]
                          for item in cls.scan["protected_items"]}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _policy_scan(self, **policy) -> dict:
        return scan_runtime_lifecycle(
            self.repo, policy={"enabled": True, **policy}, now_ts=self.now)

    def test_every_entry_state_follows_objective_facts(self):
        self.assertEqual(self.scan["schema"], RUNTIME_LIFECYCLE_SCHEMA)
        expected = {
            "worktrees/req-merged": ("reclaimable_terminal", "terminal_or_orphan"),
            "worktrees/wt-dirty": ("resumable_dirty_or_unmerged", "dirty_or_unmerged"),
            "worktrees/wt-ahead": ("resumable_dirty_or_unmerged", "dirty_or_unmerged"),
            "worktrees/wt-orphan": ("unknown_protected", "unclassified_unlinked_entry"),
            "req-merged": ("reclaimable_terminal", "terminal_or_orphan"),
            "req-no-ts": ("resumable_open_request", "open_request"),
            "req-open": ("resumable_open_request", "open_request"),
            "req-blocked": ("resumable_open_request", "open_request"),
            "req-history": ("resumable_open_request", "open_request"),
            "gc-receipts": ("protected_by_policy_or_hold", "protected_subdir"),
            "toolchains": ("protected_by_policy_or_hold", "protected_subdir"),
            "held-dir": ("protected_by_policy_or_hold", "hold_active"),
            "pid-dir.log": ("active_in_flight", "live_lock_or_pid"),
            "lock-dir.log": ("unknown_protected", "lock_state_unknown"),
            "orphan.log": ("unknown_protected", "unclassified_unlinked_entry"),
            "bad-pid.log": ("unknown_protected", "lock_state_unknown"),
        }
        for entry_id, pair in expected.items():
            with self.subTest(entry_id=entry_id):
                entry = self.by_id[entry_id]
                self.assertEqual((entry["lifecycle_state"], entry["state_reason"]), pair)

    def test_only_verified_terminals_reach_gc_candidates(self):
        self.assertEqual(self.gc_ids, {"worktrees/req-merged", "req-merged"})
        clean = self.by_id["worktrees/req-merged"]
        self.assertEqual((clean["kind"], clean["is_worktree"]), ("worktree", True))
        self.assertEqual(clean["rel_path"], "coordination/.runtime/worktrees/req-merged")
        self.assertEqual(clean["gc_reason"], "eligible_terminal")
        self.assertEqual(self.blocked_by["req-no-ts"],
                         "state_not_reclaimable:resumable_open_request")
        self.assertEqual(self.blocked_by["worktrees/wt-dirty"],
                         "state_not_reclaimable:resumable_dirty_or_unmerged")
        self.assertFalse(self.gc_ids & set(self.resume))

    def test_git_and_request_facts_are_objective(self):
        dirty, ahead = self.by_id["worktrees/wt-dirty"], self.by_id["worktrees/wt-ahead"]
        self.assertGreaterEqual(dirty["dirty_count"], 1)
        self.assertEqual((dirty["unmerged_commits"], ahead["dirty_count"]), (0, 0))
        self.assertEqual(ahead["unmerged_commits"], 1)
        self.assertTrue(dirty["git_inspect_ok"] and ahead["git_inspect_ok"])
        self.assertIs(self.by_id["req-merged"]["request_terminal"], True)
        self.assertIsNone(self.by_id["req-open"]["request_terminal"])
        self.assertIs(self.by_id["req-blocked"]["request_terminal"], False)
        self.assertIs(self.by_id["req-history"]["request_terminal"], False)
        self.assertIs(self.by_id["req-no-ts"]["request_terminal"], False)
        self.assertIsNone(self.by_id["req-no-ts"]["terminal_ts"])
        self.assertEqual(self.by_id["req-merged"]["linked_request_id"], "req-merged")
        self.assertEqual(self.by_id["worktrees/req-merged"]["linked_request_id"], "req-merged")
        self.assertTrue(self.by_id["pid-dir.log"]["lock_active"])
        self.assertTrue(self.by_id["held-dir"]["hold_active"])

    def test_default_policy_stays_disabled(self):
        scan = scan_runtime_lifecycle(self.repo, now_ts=self.now)
        self.assertEqual(scan["gc_candidates"], [])
        self.assertEqual({item["block_reason"] for item in scan["protected_items"]},
                         {"policy_disabled"})

    def test_policy_gates_block_gc(self):
        held = self._policy_scan(hold_ids=["req-merged"])
        self.assertNotIn("req-merged",
                         {entry["entry_id"] for entry in held["gc_candidates"]})
        self.assertNotIn("worktrees/req-merged",
                         {entry["entry_id"] for entry in held["gc_candidates"]})
        retained = self._policy_scan(terminal_retention_days=7)
        self.assertEqual(retained["gc_candidates"], [])
        reasons = {item["entry_id"]: item["block_reason"]
                   for item in retained["protected_items"]}
        self.assertEqual((reasons["worktrees/req-merged"], reasons["req-merged"]),
                         ("retention_window_active", "retention_window_active"))
        unlinked = self._policy_scan(allow_unlinked_runtime_dirs=True)
        states = {entry["entry_id"]: entry for entry in unlinked["entries"]}
        self.assertEqual(states["orphan.log"]["lifecycle_state"], "reclaimable_terminal")
        # Opt-in unlinked dirs now carry an mtime terminal_ts, so they are eligible.
        self.assertIn("orphan.log",
                      {entry["entry_id"] for entry in unlinked["gc_candidates"]})
        self.assertEqual(self.by_id["orphan.log"]["lifecycle_state"], "unknown_protected")

    def test_unreadable_requests_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "coordination" / ".runtime" / "orphan" / "x.log", "x")
            (root / "coordination" / "requests").write_text("not a dir", encoding="utf-8")
            scan = scan_runtime_lifecycle(root, policy={"enabled": True})
            self.assertEqual(scan["gc_candidates"], [])
            pairs = {(e["lifecycle_state"], e["state_reason"]) for e in scan["entries"]}
            self.assertEqual(pairs, {("unknown_protected", "requests_dir_unreadable")})

    def test_fast_mode_skips_deep_scan_and_git(self):
        with mock.patch.object(scanner, "_stats", side_effect=AssertionError("deep")), \
                mock.patch.object(scanner.subprocess, "run", side_effect=AssertionError("git")):
            summary = summarize_runtime_lifecycle(self.repo)
        self.assertEqual(summary["schema"], RUNTIME_LIFECYCLE_SCHEMA)
        self.assertTrue(summary["runtime_health"]["fast_mode"])
        self.assertGreater(summary["runtime_health"]["top_level_entry_count"], 0)
        # A complete fast scan now publishes a preview consistent with its items;
        # no deep scan or git subprocess was invoked (both mocks would have raised).
        fields = scanner._PREVIEW_FIELDS
        expected = [{key: item.get(key) for key in fields}
                    for item in summary["resumable_items"][:10]]
        self.assertEqual(summary["resumable_preview"], expected)
        self.assertEqual(summary["resumable_truncated"],
                         summary["runtime_health"]["resumable_count"] > 10)

    def test_health_limits_fingerprints_and_preview(self):
        health = self.scan["runtime_health"]
        self.assertEqual((health["reclaimable_count"], health["resumable_count"]),
                         (2, len(self.resume)))
        self.assertEqual(health["protected_count"], len(self.scan["entries"]) - 2)
        self.assertTrue(health["bloat_warning"])
        self.assertFalse(health["exceeds_size_limit"] or health["exceeds_file_limit"])
        tight = self._policy_scan(max_runtime_mb=1e-6, max_runtime_files=1)["runtime_health"]
        self.assertTrue(tight["exceeds_size_limit"] and tight["exceeds_file_limit"])
        self.assertEqual(len(self.by_id["req-merged"]["target_fingerprint"]), 64)
        self.assertEqual(len({e["target_fingerprint"] for e in self.scan["entries"]}),
                         len(self.scan["entries"]))
        candidate = self.scan["gc_candidates"][0]
        self.assertIsNot(candidate, self.by_id[candidate["entry_id"]])
        summary = summarize_runtime_lifecycle(self.repo, max_resumable_preview=100,
                                              fast_mode=False)
        self.assertNotIn("entries", summary)
        self.assertEqual(len(summary["resumable_preview"]), len(self.resume))
        self.assertEqual(set(summary["resumable_preview"][0]),
                         {"entry_id", "rel_path", "kind", "linked_request_id",
                          "lifecycle_state", "state_reason", "resume_hint"})
        truncated = summarize_runtime_lifecycle(self.repo, max_resumable_preview=2,
                                                fast_mode=False)
        self.assertEqual((len(truncated["resumable_preview"]),
                          truncated["resumable_truncated"]), (2, True))
        empty = summarize_runtime_lifecycle(self.repo, max_resumable_preview=0,
                                            fast_mode=False)
        self.assertEqual((empty["resumable_preview"], empty["resumable_truncated"]),
                         ([], True))

    # --- C.1 pid-less lock file fails closed ---------------------------------
    def test_pidless_lock_file_fails_closed(self):
        entry = self.by_id["lock-dir.log"]
        self.assertEqual((entry["lifecycle_state"], entry["state_reason"]),
                         ("unknown_protected", "lock_state_unknown"))
        self.assertNotIn("lock-dir.log", self.gc_ids)

    # --- C.2 standalone 已接收 is NOT terminal --------------------------------
    def test_standalone_yishou_is_not_terminal(self):
        entry = self.by_id["req-no-ts"]
        self.assertIs(entry["request_terminal"], False)
        self.assertEqual(entry["lifecycle_state"], "resumable_open_request")
        self.assertNotIn("req-no-ts", self.gc_ids)

    # --- C.3 orphan worktree fails closed by default -------------------------
    def test_orphan_worktree_is_unknown_protected_by_default(self):
        entry = self.by_id["worktrees/wt-orphan"]
        self.assertEqual((entry["is_worktree"], entry["linked_request_id"]), (True, None))
        self.assertEqual((entry["lifecycle_state"], entry["state_reason"]),
                         ("unknown_protected", "unclassified_unlinked_entry"))
        self.assertNotIn("worktrees/wt-orphan", self.gc_ids)

    # --- C.4 linked worktree uses request terminal_ts, never head commit ----
    def test_linked_worktree_uses_request_terminal_ts_not_head_commit_ts(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _build_old_commit_linked_repo(Path(tmp))
            now = time.time() + 60
            scan = scan_runtime_lifecycle(
                repo, policy={"enabled": True, "terminal_retention_days": 7}, now_ts=now)
            worktree = {e["entry_id"]: e for e in scan["entries"]}["worktrees/req-fresh"]
            self.assertTrue(worktree["is_worktree"])
            self.assertEqual(worktree["linked_request_id"], "req-fresh")
            self.assertGreaterEqual(worktree["terminal_ts"], now - 120)
            self.assertLess(worktree["head_commit_ts"], worktree["terminal_ts"])
            self.assertEqual(worktree["gc_reason"], "retention_window_active")
            self.assertNotIn("worktrees/req-fresh",
                             {e["entry_id"] for e in scan["gc_candidates"]})

    # --- C.4b unlinked+allowed worktree uses max(mtime, head commit) ---------
    def test_unlinked_allowed_worktree_uses_max_of_mtime_and_head_commit(self):
        scan = self._policy_scan(allow_unlinked_runtime_dirs=True)
        entry = {e["entry_id"]: e for e in scan["entries"]}["worktrees/wt-orphan"]
        self.assertEqual(entry["lifecycle_state"], "reclaimable_terminal")
        self.assertIsNotNone(entry["terminal_ts"])
        self.assertAlmostEqual(
            entry["terminal_ts"],
            max(entry["last_modified_ts"], entry["head_commit_ts"]), places=3)
        self.assertIn("worktrees/wt-orphan",
                      {e["entry_id"] for e in scan["gc_candidates"]})

    # --- C.5 bare YYYY-MM-DD parsed as UTC ----------------------------------
    def test_bare_date_is_parsed_as_utc(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write(repo / "coordination" / "requests" / "req-date" / "result.md",
                   "状态: 已接收并快进合入 2026-01-01\n")
            terminal, ts = scanner._request_terminal(repo, "req-date")
            self.assertIs(terminal, True)
            self.assertAlmostEqual(ts, datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp(),
                                   places=3)

    # --- SUP2-M01 negation phrases are never terminal -----------------------
    def test_negation_phrases_never_classify_terminal(self):
        phrases = ("status: not closed 2026-12-12",
                   "status: not merged 2026-12-12",
                   "status: unmerged 2026-12-12",
                   "状态: 未合入 2026-12-12",
                   "状态: 未关闭 2026-12-12",
                   "状态: 未结束 2026-12-12")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for index, text in enumerate(phrases):
                request_id = f"req-neg-{index}"
                _write(repo / "coordination" / "requests" / request_id / "result.md",
                       text + "\n")
                terminal, ts = scanner._request_terminal(repo, request_id)
                with self.subTest(text=text):
                    self.assertIs(terminal, False)
                    self.assertIsNone(ts)

    def test_unknown_pid_liveness_fails_closed(self):
        with mock.patch.object(scanner, "probe_pid_liveness", return_value="unknown"):
            scan = scan_runtime_lifecycle(self.repo, policy={"enabled": True}, now_ts=self.now)
        states = {e["entry_id"]: (e["lifecycle_state"], e["state_reason"]) for e in scan["entries"]}
        self.assertEqual(states["pid-dir.log"], ("unknown_protected", "lock_state_unknown"))

    def test_toplevel_lock_file_is_probed_not_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(Path(tmp) / "coordination" / ".runtime" / "live.lock", str(os.getpid()))
            _write(Path(tmp) / "coordination" / ".runtime" / "garbage.lock", "not-a-pid")
            entries = {e["entry_id"]: e for e in scan_runtime_lifecycle(
                Path(tmp), policy={"enabled": True})["entries"]}
        self.assertEqual([entries[k]["lock_active"] for k in ("live.lock", "garbage.lock")],
                         [True, "unknown"])

    def test_fingerprint_cap_exceeded_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(3):
                _write(Path(tmp) / "coordination" / ".runtime" / "big-logs" / f"{index}.log",
                       "x")
            scan = scan_runtime_lifecycle(Path(tmp), policy={"enabled": True},
                                          max_hash_files=2)
        entry = {e["entry_id"]: e for e in scan["entries"]}["big-logs"]
        self.assertEqual((entry["fingerprint_capped"], entry["lifecycle_state"],
                          entry["state_reason"]),
                         (True, "unknown_protected", "fingerprint_cap_exceeded"))
        self.assertEqual(scan["gc_candidates"], [])

    def test_explicit_status_prefix_and_structured_result_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(Path(tmp) / "coordination" / "requests" / "prose" / "result.md",
                   "| closed 2026-12-12 |\n说明: closed 2026-12-12\n")
            _write(Path(tmp) / "coordination" / "requests" / "json" / "result.json",
                   {"request_id": "json", "status": "merged_to_main",
                    "terminal_at": "2026-12-12T00:00:00Z"})
            self.assertEqual(scanner._request_terminal(Path(tmp), "prose"), (None, None))
            terminal, ts = scanner._request_terminal(Path(tmp), "json")
        self.assertEqual((terminal, ts), (True, datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp()))


class RuntimeLifecycleHardeningTests(unittest.TestCase):
    """WP-2: terminal parsing, long paths, fast-scan fairness, external worktrees."""

    def test_terminal_false_negatives_and_fail_closed(self):
        cases = (
            ("structured-current", "- **当前状态**：已接收并快进合入 2026-12-12", True),
            ("bullet-status", "- 状态：merged_to_local_main 2026-12-12", True),
            ("local-merge", "状态: 已快进合入本地 2026-12-12", True),
            ("bare-local-merge-not-terminal", "状态: 快进合入本地 2026-12-12", False),
            ("zero-blockers", "状态: 已接收并快进合入，0 Blocker / 0 Major", True),
            ("historical-prose", "状态: 已接收并快进合入 2026-12-12\n"
             "- **未完成边界**：首轮被替代回执原件完整留存于 reviews_r1/", True),
            ("standalone-yishou", "状态: 已接收 2026-12-12", False),
            ("candidate-frozen", "状态: candidate_frozen 2026-12-12", False),
            ("in-progress", "状态: in_progress 2026-12-12", False),
            ("not-closed", "状态: not closed 2026-12-12", False),
            ("not-merged", "状态: not merged 2026-12-12", False),
            ("unmerged", "状态: unmerged 2026-12-12", False),
            ("wei-he-ru", "状态: 未合入 2026-12-12", False),
            ("table-row", "| closed 2026-12-12 |", None),
            ("prose", "说明: closed 2026-12-12", None),
            ("superseded-by", "状态: 已接收并快进合入\nsuperseded_by: req-new", False),
            ("status-superseded", "状态: 被替代 2026-12-12", False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, (name, text, expected) in enumerate(cases):
                request_id = f"req-{index}"
                _write(root / "coordination" / "requests" / request_id / "result.md", text + "\n")
                terminal, _ = scanner._request_terminal(root, request_id)
                with self.subTest(name=name):
                    self.assertEqual(terminal, expected)

    def test_win_long_path_formatting(self):
        drive = "C:\\" + "a" * 250
        unc = "\\\\server\\share\\" + "a" * 250
        prefixed = "\\\\?\\" + "b" * 250
        with mock.patch.object(scanner.os, "name", "nt"), \
                mock.patch.object(scanner.os.path, "abspath", lambda value: value):
            self.assertTrue(scanner._win_long_path(Path(drive)).startswith("\\\\?\\C:\\"))
            self.assertTrue(scanner._win_long_path(Path(unc)).startswith(
                "\\\\?\\UNC\\server\\share\\"))
            self.assertEqual(scanner._win_long_path(Path("C:\\short")), "C:\\short")
            self.assertEqual(scanner._win_long_path(Path(prefixed)), prefixed)
        with mock.patch.object(scanner.os, "name", "posix"):
            self.assertEqual(scanner._win_long_path(Path(drive)), drive)

    def test_win_long_path_always_prefix(self):
        with mock.patch.object(scanner.os, "name", "nt"), \
                mock.patch.object(scanner.os.path, "abspath", lambda value: value):
            self.assertEqual(
                scanner._win_long_path(Path("C:\\short"), always_prefix=True),
                "\\\\?\\C:\\short")
            self.assertEqual(scanner._win_long_path(Path("C:\\short")), "C:\\short")
        with mock.patch.object(scanner.os, "name", "posix"):
            self.assertEqual(
                scanner._win_long_path(Path("C:\\short"), always_prefix=True), "C:\\short")

    @unittest.skipIf(os.name != "nt", "Windows long-path passthrough needs a Windows host")
    def test_stats_scans_deep_long_path_tree(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(
            Path(scanner._win_long_path(base, always_prefix=True))))
        deep = Path(scanner._win_long_path(base, always_prefix=True))
        for _ in range(12):
            deep = deep / ("d" * 30)
        deep.mkdir(parents=True)
        (deep / "payload.bin").write_bytes(b"payload")
        stats = scanner._stats(deep.parent, max_hash_files=10)
        self.assertEqual(stats["file_count"], 1)
        self.assertIsNotNone(stats["content_sha256"])

    @unittest.skipIf(os.name != "nt", "Windows long-path passthrough needs a Windows host")
    def test_classify_walk_scans_deep_file_from_short_root(self):
        # REVIEW-1 B-01 / REVIEW-2 Minor-01: a short, unprefixed root (<240 chars)
        # must still be walked into a >270-char descendant by BOTH `_stats` and
        # `_classify_evidence_class`, or the terminal entry fails closed into
        # `unknown` / `evidence_class_not_reclaimable`.
        base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(
            Path(scanner._win_long_path(base, always_prefix=True))))
        repo = base / "project"
        req = repo / "coordination" / ".runtime" / "req-deep"
        self.assertLess(len(str(req)), 240)
        self.assertFalse(str(req).startswith("\\\\?\\"))
        deep = Path(scanner._win_long_path(req, always_prefix=True))
        for _ in range(8):
            deep = deep / ("d" * 30)
        deep.mkdir(parents=True)
        (deep / "payload.bin").write_bytes(b"deep-payload")
        self.assertGreater(len(str(deep / "payload.bin")), 270)
        _write(repo / "coordination" / "requests" / "req-deep" / "result.md",
               f"状态: 已接收并快进合入 {_STAMP}\n")
        scan = scan_runtime_lifecycle(
            repo, policy={"enabled": True, "terminal_retention_days": 0})
        entry = {item["entry_id"]: item for item in scan["entries"]}["req-deep"]
        self.assertEqual(entry["file_count"], 1)
        self.assertFalse(entry["fingerprint_capped"])
        self.assertIsNotNone(entry["content_sha256"])
        self.assertEqual(entry["evidence_class"], "scratch_runtime")
        self.assertTrue(entry["gc_eligible"])

    def test_stats_and_classify_walk_always_prefix_paths(self):
        # Cross-platform mock assertion: on a short root, the two `os.walk` calls
        # made by a scan (`_stats` then `_classify_evidence_class`) both receive a
        # `\\?\`-prefixed path. Force Win32 semantics and record each walk target.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "coordination" / ".runtime" / "req-data" / "x.log", "x")
            _write(root / "coordination" / "requests" / "req-data" / "result.md",
                   f"状态: 已接收并快进合入 {_STAMP}\n")

            def is_prefixed(value):
                return str(value).startswith("\\\\?\\")

            def unprefix(value):
                text = str(value)
                return Path(text[4:] if is_prefixed(text) else text)

            seen = []
            def record_walk(top, *_args, **_kwargs):
                seen.append(is_prefixed(top))
                return iter(())

            real_lstat, real_is_dir, real_is_symlink = (
                Path.lstat, Path.is_dir, Path.is_symlink)
            def fake_lstat(self):
                return real_lstat(unprefix(self))
            def fake_is_dir(self):
                return real_is_dir(unprefix(self))
            def fake_is_symlink(self):
                return real_is_symlink(unprefix(self))

            with mock.patch.object(scanner.os, "name", "nt"), \
                    mock.patch.object(scanner.os, "walk", record_walk), \
                    mock.patch.object(Path, "lstat", fake_lstat), \
                    mock.patch.object(Path, "is_dir", fake_is_dir), \
                    mock.patch.object(Path, "is_symlink", fake_is_symlink):
                scan_runtime_lifecycle(root, policy={"enabled": True})
        self.assertEqual(seen, [True, True])

    def test_fast_scan_protected_dir_does_not_starve_siblings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "coordination" / ".runtime"
            for index in range(60):
                _write(runtime / "toolchains" / f"t{index:02d}.bin", "x")
            _write(root / "coordination" / "requests" / "req-open" / "result.md", "状态: 待审\n")
            _write(runtime / "req-open" / "run.log", "x")
            summary = summarize_runtime_lifecycle(root, fast_file_budget=32)
        health = summary["runtime_health"]
        self.assertEqual(health["metrics_status"], "complete_excluding_protected")
        self.assertIsNone(health["total_bytes"])
        self.assertIsNone(health["total_files"])
        self.assertFalse(health["bloat_warning"])
        self.assertTrue(health["deep_scan_skipped"])
        self.assertEqual(health["protected_subdirs_skipped"], ["toolchains"])
        self.assertEqual(health["non_protected_files"], 1)
        self.assertEqual(health["resumable_count"], 1)
        items = {item["entry_id"] for item in summary["resumable_items"]}
        preview = {item["entry_id"] for item in summary["resumable_preview"]}
        self.assertIn("req-open", items)
        self.assertIn("req-open", preview)
        self.assertNotIn("toolchains", items)
        self.assertFalse(summary["resumable_truncated"])

    def test_fast_scan_only_protected_dir_never_fabricates_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "coordination" / ".runtime"
            for index in range(60):
                _write(runtime / "toolchains" / f"t{index:02d}.bin", "x")
            summary = summarize_runtime_lifecycle(root, fast_file_budget=32)
        health = summary["runtime_health"]
        self.assertEqual(health["metrics_status"], "complete_excluding_protected")
        self.assertIsNone(health["total_bytes"])
        self.assertIsNone(health["total_files"])
        self.assertFalse(health["bloat_warning"])
        self.assertEqual(health["resumable_count"], 0)
        self.assertEqual(health["non_protected_bytes"], 0)
        self.assertEqual(health["non_protected_files"], 0)
        self.assertEqual(health["protected_subdirs_skipped"], ["toolchains"])

    def test_fast_scan_small_and_large_protected_dirs_keep_non_protected_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "coordination" / ".runtime"
            for index in range(60):
                _write(runtime / "toolchains" / f"t{index:02d}.bin", "x")
            _write(runtime / "gc-receipts" / "r.json", "{}\n")
            summary = summarize_runtime_lifecycle(root, fast_file_budget=32)
        health = summary["runtime_health"]
        self.assertEqual(health["metrics_status"], "complete_excluding_protected")
        self.assertIsNone(health["total_bytes"])
        self.assertIsNone(health["total_files"])
        self.assertEqual(health["non_protected_bytes"], 0)
        self.assertEqual(health["non_protected_files"], 0)
        self.assertEqual(health["protected_count"], 2)
        self.assertEqual(health["protected_subdirs_skipped"], ["toolchains"])
        self.assertFalse(health["bloat_warning"])

    def test_fast_scan_unskipped_oversized_protected_file_never_warns_bloat(self):
        # REVIEW-1 M-01 / REVIEW-2 Blocker-01: a protected file far over the size
        # budget but under the private skip ceiling is NOT skipped, yet its bytes
        # must never drive `bloat_warning` — only non-protected data may warn.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "coordination" / ".runtime"
            _write(runtime / "toolchains" / "big.bin", "x" * 2048)
            summary = summarize_runtime_lifecycle(
                root, policy={"max_runtime_mb": 0.001}, fast_mode=True)
        health = summary["runtime_health"]
        self.assertEqual(health["metrics_status"], "complete")
        self.assertIs(health["deep_scan_skipped"], False)
        self.assertEqual(health["protected_subdirs_skipped"], [])
        self.assertEqual(health["total_bytes"], 2048)
        self.assertEqual(health["non_protected_bytes"], 0)
        self.assertEqual(health["non_protected_files"], 0)
        self.assertIs(health["exceeds_size_limit"], False)
        self.assertIs(health["bloat_warning"], False)

    def test_fast_scan_non_protected_over_budget_still_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "coordination" / ".runtime"
            for index in range(60):
                _write(runtime / "big-scratch" / f"b{index:02d}.bin", "x")
            _write(root / "coordination" / "requests" / "req-open" / "result.md", "状态: 待审\n")
            _write(runtime / "req-open" / "run.log", "x")
            summary = summarize_runtime_lifecycle(root, fast_file_budget=32)
        health = summary["runtime_health"]
        self.assertEqual(health["metrics_status"], "unknown_budget_exceeded")
        self.assertIsNone(health["total_bytes"])
        self.assertTrue(health["bloat_warning"])
        self.assertTrue(summary["resumable_truncated"])
        items = {item["entry_id"] for item in summary["resumable_items"]}
        self.assertIn("req-open", items)

    def test_discover_external_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "project"
            repo.mkdir()
            _git(repo, "init", "-q")
            _write(repo / "README.md", "base\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "init")
            internal = repo / "coordination" / ".runtime" / "worktrees" / "wt-internal"
            _git(repo, "worktree", "add", "-q", str(internal), "-b", "br-internal")
            clean = base / "external-clean"
            _git(repo, "worktree", "add", "-q", str(clean), "-b", "br-clean")
            dirty = base / "external-dirty"
            _git(repo, "worktree", "add", "-q", str(dirty), "-b", "br-dirty")
            _write(dirty / "pending.txt", "unsaved\n")
            missing = base / "external-missing"
            _git(repo, "worktree", "add", "-q", str(missing), "-b", "br-missing")
            shutil.rmtree(missing)
            rows = {Path(row["path"]).name: row
                    for row in scanner.discover_external_worktrees(repo)}
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True})
        self.assertEqual(set(rows), {"external-clean", "external-dirty", "external-missing"})
        self.assertEqual(rows["external-clean"]["lifecycle_state"], "reclaimable_clean_worktree")
        self.assertIsNone(rows["external-clean"]["resume_hint"])
        self.assertIn("git worktree remove", rows["external-clean"]["cleanup_command"])
        self.assertEqual(rows["external-dirty"]["lifecycle_state"],
                         "resumable_dirty_or_unmerged")
        self.assertEqual(rows["external-dirty"]["resume_hint"], "resume_dirty_worktree")
        self.assertEqual(rows["external-missing"]["lifecycle_state"], "missing_prunable")
        self.assertEqual(rows["external-missing"]["cleanup_command"], "git worktree prune")
        self.assertIn("external_worktrees", scan)

    # --- REVIEW-1 Blocker-01: pending/negated/self-superseded stay resumable ---
    def test_review1_blocker01_pending_negated_self_superseded_stay_resumable(self):
        cases = (
            ("req-pending-ff", "状态: 待合入本地 main 2026-12-10\n"),
            ("req-not-ff", "状态: 已接收，尚未快进合入本地 2026-12-10\n"),
            ("req-self-superseded", "状态: 已合入 2026-12-10\n本请求已被替代\n"),
        )
        merged_id = "req-merged-unpushed"
        merged_text = (
            "- **状态**：merged_to_local_main（已快进合入本地 main；尚未推送至远端）\n")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for request_id, text in (*cases, (merged_id, merged_text)):
                _write(repo / "coordination" / "requests" / request_id / "result.md", text)
                _write(repo / "coordination" / ".runtime" / request_id / "run.log", "x\n")
            scan = scan_runtime_lifecycle(
                repo, policy={"enabled": True}, now_ts=time.time() + 60)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id, _text in cases:
            with self.subTest(request_id=request_id):
                entry = by_id[request_id]
                self.assertIs(entry["request_terminal"], False)
                self.assertEqual(entry["lifecycle_state"], "resumable_open_request")
                self.assertNotIn(request_id, gc_ids)
        self.assertIs(by_id[merged_id]["request_terminal"], True)
        self.assertEqual(by_id[merged_id]["lifecycle_state"], "reclaimable_terminal")
        # A bare "尚未" would wrongly negate real merged docs ("尚未推送至远端").
        self.assertNotIn("尚未", scanner._UNRESOLVED_MARKERS)

    def test_review1_self_superseded_regex_catches_verdicts_not_history(self):
        for text in ("本请求已被替代", "本记录被替代", "本候选已被 R2 替代"):
            with self.subTest(text=text):
                self.assertTrue(scanner._superseded_marker([text]))
        self.assertFalse(scanner._superseded_marker(
            ["首轮被替代回执原件完整留存于 reviews_r1/"]))


class R3FinalMergeNegationGuardTests(unittest.TestCase):
    """WP-R3-FINAL-GUARDS / REVIEW-1 r2 Blocker-01: 结构化合并否定词正则。"""

    _PENDING = (
        "状态: 已接收，未快进合入本地 main 2026-12-10",
        "状态: 已接收，计划快进合入本地 main 2026-12-10",
        "状态: 已接收，待本地快进合入 main 2026-12-10",
    )
    _MERGED = "状态: 已快进合入本地 main，尚未推送至远端 2026-12-10"

    def test_structural_regex_flags_pending_but_not_real_merge(self):
        for text in self._PENDING:
            with self.subTest(text=text):
                self.assertTrue(scanner._has_unresolved_marker(text.lower()))
        for text in ("status: not merged 2026-12-12",
                     "status: to be merged 2026-12-12"):
            with self.subTest(text=text):
                self.assertTrue(scanner._has_unresolved_marker(text.lower()))
        for text in (self._MERGED,
                     "状态: merged_to_local_main（已快进合入本地 main；尚未推送至远端）",
                     "已接收并快进合入本地 main（未推送远端、未发布）"):
            with self.subTest(text=text):
                self.assertFalse(scanner._has_unresolved_marker(text.lower()))

    def test_pending_merge_statuses_stay_out_of_gc_candidates(self):
        texts = (*self._PENDING, self._MERGED)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = []
            for index, text in enumerate(texts):
                request_id = f"r3-merge-{index}"
                ids.append(request_id)
                _write(repo / "coordination" / "requests" / request_id / "result.md",
                       text + "\n")
                _write(repo / "coordination" / ".runtime" / request_id / "run.log", "x\n")
            scan = scan_runtime_lifecycle(
                repo, policy={"enabled": True}, now_ts=time.time() + 60)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id in ids[:3]:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], False)
                self.assertNotIn(request_id, gc_ids)
        self.assertIs(by_id[ids[3]]["request_terminal"], True)
        self.assertEqual(by_id[ids[3]]["gc_reason"], "eligible_terminal")
        self.assertIn(ids[3], gc_ids)


class R3Blocker01PositiveTenseGuardTests(unittest.TestCase):
    """REVIEW-1 r3 Blocker-01: 正向时态白名单 + 跨分句否定/待办守卫（scan 与 plan 双验证）。"""

    _PENDING = (
        "状态: 已接收，没有快进合入本地 main 2026-12-01",
        "状态: 已接收，待 REVIEW-1 复审通过后快进合入本地 main 2026-12-01",
        "状态: 已接收，待复审通过后，再快进合入本地 main 2026-12-01",
    )
    _MERGED = (
        "状态: 已快进合入本地 main，尚未推送至远端 2020-01-01",
        "状态: merged_to_local_main（已快进合入本地 main；尚未推送至远端、未发布） 2020-01-01",
        "状态: 已接收（r1 四席跨家族 tier_s1 审监全部通过，0 blocker / 0 major），"
        "合入本地 main（未推送远端） 2020-01-01",
    )
    _POLICY = {"enabled": True, "terminal_retention_days": 7}

    def _seed(self, root: Path, texts):
        ids = []
        for index, text in enumerate(texts):
            request_id = f"r3-lock-{index}"
            ids.append(request_id)
            _write(root / "coordination" / "requests" / request_id / "result.md", text + "\n")
            _write(root / "coordination" / ".runtime" / request_id / "run.log", "x\n")
        return ids

    def test_pending_phrases_never_reach_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._PENDING)
            now = time.time() + 60
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=now)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=now)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id in ids:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], False)
                self.assertEqual(by_id[request_id]["lifecycle_state"],
                                 "resumable_open_request")
                self.assertNotIn(request_id, gc_ids)
        self.assertEqual(plan["targets"], [])

    def test_real_merged_controls_enter_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._MERGED)
            now = time.time() + 60
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=now)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=now)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id in ids:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], True)
                self.assertEqual(by_id[request_id]["gc_reason"], "eligible_terminal")
                self.assertIn(request_id, gc_ids)
        self.assertEqual({item["entry_id"] for item in plan["targets"]}, set(ids))


class R4Blocker01PreMergeNounSealTests(unittest.TestCase):
    """REVIEW-1 r4 Blocker-01: pre-merge 合入 nouns never close a request (scan + plan)."""

    _PRE_MERGE = (
        "状态: 已完成合入前检查，等待用户授权 2026-12-01",
        "状态: 已完成合入准备，尚未获批 2026-12-01",
    )
    _MERGED = (
        "状态: 已完成本地 main --ff-only 快进合入；远端尚未推送 2026-12-01",
    )
    _POLICY = {"enabled": True, "terminal_retention_days": 7}

    def _seed(self, root: Path, texts):
        ids = []
        for index, text in enumerate(texts):
            request_id = f"r4-seal-{index}"
            ids.append(request_id)
            _write(root / "coordination" / "requests" / request_id / "result.md", text + "\n")
            _write(root / "coordination" / ".runtime" / request_id / "run.log", "x\n")
        return ids

    def test_pre_merge_nouns_never_reach_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._PRE_MERGE)
            now = time.time() + 60
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=now)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=now)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        for request_id in ids:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], False)
                self.assertEqual(by_id[request_id]["lifecycle_state"],
                                 "resumable_open_request")
        self.assertEqual(scan["gc_candidates"], [])
        self.assertEqual(plan["targets"], [])

    def test_real_merged_control_still_enters_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._MERGED)
            now = time.time() + 60
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=now)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=now)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id in ids:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], True)
                self.assertIn(request_id, gc_ids)
        self.assertEqual({item["entry_id"] for item in plan["targets"]}, set(ids))


class R5Blocker01SameClauseAndApprovalGuardTests(unittest.TestCase):
    """REVIEW-1 r5 Blocker-01 / WP-R6-SEAL: same-clause _NO_MOD + approval guards."""

    _PRE_MERGE = (
        "状态: 已完成合入本地 main 前检查，等待授权 2026-12-01",
        "状态: 已完成合入主线前检查，待批准 2026-12-01",
        "状态: 已完成合入 main 前的检查，尚未批准 2026-12-01",
    )
    _REQUIRED_MARKERS = (
        "等待用户授权", "等待授权", "等待批准", "等待确认", "等待验收",
        "尚未获批", "尚未批准", "尚未授权", "尚未通过", "尚未验收",
        "未获批", "未批准", "未授权",
        "待批准", "待授权", "待验收", "待确认",
        "合入前检查", "合入准备",
    )
    _MERGED = (
        "状态: 已完成本地 main --ff-only 快进合入；远端尚未推送 2026-12-01",
        "状态: 已快进合入本地 main，尚未推送至远端 2026-12-01",
        "状态: merged_to_local_main（已快进合入本地 main；尚未推送至远端、未发布） 2026-12-01",
        "状态: 已接收（r1 四席跨家族 tier_s1 审监全部通过，0 blocker / 0 major），"
        "合入本地 main（未推送远端） 2026-12-01",
    )
    _POLICY = {"enabled": True, "terminal_retention_days": 7}
    _NOW_TS = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()

    def _seed(self, root: Path, texts):
        ids = []
        for index, text in enumerate(texts):
            request_id = f"r5-seal-{index}"
            ids.append(request_id)
            _write(root / "coordination" / "requests" / request_id / "result.md", text + "\n")
            _write(root / "coordination" / ".runtime" / request_id / "run.log", "x\n")
        return ids

    def test_pre_merge_with_target_name_never_reaches_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._PRE_MERGE)
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=self._NOW_TS)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=self._NOW_TS)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        for request_id, text in zip(ids, self._PRE_MERGE):
            with self.subTest(request_id=request_id):
                self.assertIsNone(scanner._TERMINAL_RE.search(text.lower()))
                self.assertTrue(scanner._has_unresolved_marker(text.lower()))
                self.assertIs(by_id[request_id]["request_terminal"], False)
                self.assertEqual(by_id[request_id]["lifecycle_state"],
                                 "resumable_open_request")
        self.assertEqual(scan["gc_candidates"], [])
        self.assertEqual(plan["targets"], [])

    def test_required_pending_approval_markers_present(self):
        for marker in self._REQUIRED_MARKERS:
            with self.subTest(marker=marker):
                self.assertIn(marker, scanner._UNRESOLVED_MARKERS)

    def test_no_mod_rejects_target_name_variants_before_pre_merge_noun(self):
        for text in (
            "状态: 已完成合入本地 main 前检查 2026-12-01",
            "状态: 已完成合入主线前检查 2026-12-01",
            "状态: 已完成合入 main 的准备 2026-12-01",
            "状态: 已完成合入 main 的检查 2026-12-01",
        ):
            with self.subTest(text=text):
                self.assertIsNone(scanner._TERMINAL_RE.search(text.lower()))

    def test_real_merged_controls_still_enter_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ids = self._seed(repo, self._MERGED)
            scan = scan_runtime_lifecycle(repo, policy={"enabled": True}, now_ts=self._NOW_TS)
            plan = plan_runtime_gc(repo, policy=self._POLICY, now_ts=self._NOW_TS)
        by_id = {entry["entry_id"]: entry for entry in scan["entries"]}
        gc_ids = {entry["entry_id"] for entry in scan["gc_candidates"]}
        for request_id in ids:
            with self.subTest(request_id=request_id):
                self.assertIs(by_id[request_id]["request_terminal"], True)
                self.assertEqual(by_id[request_id]["gc_reason"], "eligible_terminal")
                self.assertIn(request_id, gc_ids)
        self.assertEqual({item["entry_id"] for item in plan["targets"]}, set(ids))
