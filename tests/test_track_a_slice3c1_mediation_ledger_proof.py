"""Tests for Track A Slice 3C-1: client-mediated readonly_fs_exclusive proof, project-local ownership & monotonic watermark."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch.dispatch_executor_profile import (
    CURRENT_ACP_ADAPTER_VERSION,
    CURRENT_ACP_MEDIATION_MECHANISM,
    DispatchProfileError,
    _resolve_current_adapter_artifact_sha256,
    compute_executor_fingerprint,
    resolve_readonly_fs_mediation,
    validate_readonly_tool_access,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.runtime.evidence import capability_evidence_store as ces
from synodx.runtime.evidence.capability_evidence_ledger import (
    mark_stale,
    read_merged_evidence_rows,
    read_valid_evidence,
    record_evidence,
    renew_evidence_on_invocation,
)
from synodx.runtime.evidence.capability_evidence_policy import READONLY_MEDIATION_META_KEYS


def _make_acp_profile(base: Path, *, agent_profile_text: str, backend_exe: Path,
                      extra_py_flags: list[str] | None = None,
                      extra_acp_args: list[str] | None = None,
                      extra_backend_args: list[str] | None = None,
                      env: dict[str, str] | None = None,
                      sri: str = "enforced") -> dict:
    prof_file = base / "agent-ro.md"
    prof_file.write_text(agent_profile_text, encoding="utf-8")
    argv = [
        sys.executable, *(extra_py_flags or []), "-m", "synodx", "acp-exec",
        "--permission-policy", "allow_readonly",
        *(extra_acp_args or []),
        "--", str(backend_exe), "--agent-profile", str(prof_file),
        *(extra_backend_args or []),
    ]
    entry = {
        "pool": "p-med", "model_id": "m-med", "modes": ["ask"],
        "declared_readonly": True,
        "argv_template": argv,
        "non_interactive": {"argv": ["--print"]},
        "capability_boundary": {
            "tool_access": "readonly_repo",
            "sensitive_read_isolation": sri,
        },
    }
    if env is not None:
        entry["env"] = env
    return entry


class BypassPermissionModeAndArtifactProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.pkg_root = self.base / "pkgroot"
        (self.pkg_root / "synodx").mkdir(parents=True)
        (self.pkg_root / "synodx" / "__init__.py").write_text("# pkg\n", encoding="utf-8")
        (self.pkg_root / "synodx" / "mod.py").write_text("X = 1\n", encoding="utf-8")
        self.backend_exe = self.base / "fake-agent.exe"
        self.backend_exe.write_bytes(b"binary-v1")

    def test_bypass_permission_mode_rejected_under_enforced_sri(self) -> None:
        for mode in ("dontAsk", "bypassPermissions", "auto"):
            entry = _make_acp_profile(
                self.base,
                agent_profile_text=f"---\ntools: [read_file, grep]\npermission_mode: {mode}\n---\n",
                backend_exe=self.backend_exe,
                env={"PYTHONPATH": str(self.pkg_root)},
            )
            with self.assertRaises(DispatchProfileError) as ctx:
                validate_readonly_tool_access(entry)
            self.assertEqual(ctx.exception.code, "readonly_sensitive_isolation_unverified")
            self.assertEqual(resolve_readonly_fs_mediation(entry, project_root=self.base), "unmediated_readonly")

    def test_artifact_sha256_strict_checks_and_mediation_resolution(self) -> None:
        clean_md = "---\ntools: [read_file, grep]\npermission_mode: ask\n---\n"
        entry = _make_acp_profile(
            self.base, agent_profile_text=clean_md, backend_exe=self.backend_exe,
            env={"PYTHONPATH": str(self.pkg_root)},
        )
        sha1 = _resolve_current_adapter_artifact_sha256(entry, project_root=self.base)
        self.assertIsNotNone(sha1)
        self.assertEqual(len(sha1 or ""), 64)

        # Mutating synodx/**/*.py or backend exe changes artifact digest
        (self.pkg_root / "synodx" / "mod.py").write_text("X = 2\n", encoding="utf-8")
        sha2 = _resolve_current_adapter_artifact_sha256(entry, project_root=self.base)
        self.assertNotEqual(sha1, sha2)

        # Fail-closed cases: unknown Python flag, relative backend exe, unexpanded slot, relative workspace w/o root
        bad_flag = _make_acp_profile(self.base, agent_profile_text=clean_md, backend_exe=self.backend_exe, extra_py_flags=["-Z"], env={"PYTHONPATH": str(self.pkg_root)})
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(bad_flag, project_root=self.base))
        rel_exe = _make_acp_profile(self.base, agent_profile_text=clean_md, backend_exe=Path("fake-agent.exe"), env={"PYTHONPATH": str(self.pkg_root)})
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(rel_exe, project_root=self.base))
        bad_slot = _make_acp_profile(self.base, agent_profile_text=clean_md, backend_exe=self.backend_exe, env={"PYTHONPATH": "{unknown_slot}"})
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(bad_slot, project_root=self.base))
        rel_ws = _make_acp_profile(self.base, agent_profile_text=clean_md, backend_exe=self.backend_exe, extra_acp_args=["--workspace", "sub"], env={"PYTHONPATH": str(self.pkg_root)})
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(rel_ws, project_root=None))
        # Non-Python wrapper or bare relative python argv[0] must fail closed
        wrapper_exe = self.base / "wrapper.exe"
        wrapper_exe.write_bytes(b"wrapper")
        bad_wrapper = {**entry, "argv_template": [str(wrapper_exe), *entry["argv_template"][1:]]}
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(bad_wrapper, project_root=self.base))
        bare_py = {**entry, "argv_template": ["python", *entry["argv_template"][1:]]}
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(bare_py, project_root=self.base))
        # Non-CPython or Python < 3.11 interpreter (even named python3.exe) must fail closed
        fake_py = self.base / "python3.exe"
        fake_py.write_bytes(b"not-a-real-cpython-311-binary")
        bad_py = {**entry, "argv_template": [str(fake_py), *entry["argv_template"][1:]]}
        self.assertIsNone(_resolve_current_adapter_artifact_sha256(bad_py, project_root=self.base))
        self.assertEqual(resolve_readonly_fs_mediation(bad_py, project_root=self.base), "unmediated_readonly")

        # Positive proof matches iff unexpired, fingerprint-matched, and exact artifact sha
        fp = compute_executor_fingerprint(entry, mode="ask")
        ev_row = {
            "status": "valid", "recorded_at": 1000, "expires_at": 2000,
            "executor_fingerprint": fp, "verified_tool_access": "readonly_repo",
            "verified_sensitive_read_isolation": "enforced",
            "verified_readonly_fs_mediation": "readonly_fs_exclusive",
            "verified_adapter_version": CURRENT_ACP_ADAPTER_VERSION,
            "verified_mediation_mechanism": CURRENT_ACP_MEDIATION_MECHANISM,
            "verified_adapter_artifact_sha256": sha2,
            "verified_readonly_fs_mediation_recorded_at": 1000,
            "verified_readonly_fs_mediation_expires_at": 1500,
        }
        self.assertEqual(resolve_readonly_fs_mediation(entry, evidence_row=ev_row, expected_fingerprint=fp, now_ts=1200, project_root=self.base), "readonly_fs_exclusive")
        # Original proof expired at 1500 even though outer expires_at=2000
        self.assertEqual(resolve_readonly_fs_mediation(entry, evidence_row=ev_row, expected_fingerprint=fp, now_ts=1500, project_root=self.base), "unmediated_readonly")
        # Drifted artifact sha fails closed
        self.assertEqual(resolve_readonly_fs_mediation(entry, evidence_row={**ev_row, "verified_adapter_artifact_sha256": "0" * 64}, expected_fingerprint=fp, now_ts=1200, project_root=self.base), "unmediated_readonly")


class ProjectLocalOwnershipAndWatermarkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo_a = self.base / "repo-a"
        self.repo_b = self.base / "repo-b"
        (self.repo_a / ".git").mkdir(parents=True)
        (self.repo_b / ".git").mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _record_mediated(self, repo: Path, *, now_ts: int = 1000, ttl: int = 500, fp: str = "fp-1", sha: str = "a" * 64) -> dict:
        return record_evidence(
            repo, pool="p1", model="m1", evidence_tier="verified_readonly_invocation",
            now_ts=now_ts, ttl_seconds=ttl, executor_fingerprint=fp,
            verified_tool_access="readonly_repo",
            verified_sensitive_read_isolation="enforced",
            verified_readonly_fs_mediation="readonly_fs_exclusive",
            verified_adapter_version=CURRENT_ACP_ADAPTER_VERSION,
            verified_mediation_mechanism=CURRENT_ACP_MEDIATION_MECHANISM,
            verified_adapter_artifact_sha256=sha,
        )

    def test_project_local_ownership_non_extending_renewal_and_monotonic_watermark(self) -> None:
        self._record_mediated(self.repo_a, now_ts=1000, ttl=500, fp="fp-1")
        # Host-shared global store MUST NOT contain any of the 6 mediation keys
        g_row = ces.load_global_evidence_records()["p1"]["m1"]["verified_readonly_invocation"]
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, g_row)
        self.assertEqual(g_row["last_probe_recorded_at"], 1000)

        # Sibling repo B inherits ordinary liveness from global, NEVER mediation proof
        row_b = read_valid_evidence(self.repo_b, now_ts=1010)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(row_b["verified_tool_access"], "readonly_repo")
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, row_b)

        # Passive renewal at invoked_at=1003, recorded_at=1004 keeps original proof_rec=1000, proof_exp=1500
        # AND preserves global last_probe_recorded_at=1000 (not overwritten with 1004)
        ren = renew_evidence_on_invocation(
            self.repo_a, pool="p1", model="m1", evidence_tier="verified_readonly_invocation",
            now_ts=1004, invoked_at=1003, ttl_seconds=1000, executor_fingerprint="fp-1",
        )
        self.assertTrue(ren["renewed"])
        row_a = read_valid_evidence(self.repo_a, now_ts=1010)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(row_a["expires_at"], 2004)
        self.assertEqual(row_a["verified_readonly_fs_mediation"], "readonly_fs_exclusive")
        self.assertEqual(row_a["verified_readonly_fs_mediation_recorded_at"], 1000)
        self.assertEqual(row_a["verified_readonly_fs_mediation_expires_at"], 1500)
        g_after_ren = ces.load_global_evidence_records()["p1"]["m1"]["verified_readonly_invocation"]
        self.assertEqual(g_after_ren["last_probe_recorded_at"], 1000)

        # Delayed violation mark_stale at now_ts=1002 against valid invoked_at=1003/recorded_at=1004
        # retains valid liveness while advancing global last_probe_recorded_at 1000 -> 1002 and revoking 1000 proof!
        mark_stale(
            self.repo_b, pool="p1", model="m1", reason="probe_violation",
            now_ts=1002, evidence_tier="verified_readonly_invocation",
        )
        g_after_stale = ces.load_global_evidence_records()["p1"]["m1"]["verified_readonly_invocation"]
        self.assertEqual(g_after_stale["status"], "valid")
        self.assertEqual(g_after_stale["last_probe_recorded_at"], 1002)

        # Subsequent passive renewal inherits last_probe_recorded_at=1002; all 3 phases reject the 1000 proof
        renew_evidence_on_invocation(
            self.repo_b, pool="p1", model="m1", evidence_tier="verified_readonly_invocation",
            now_ts=1006, invoked_at=1005, ttl_seconds=1000, executor_fingerprint="fp-1",
        )
        self.assertEqual(ces.load_global_evidence_records()["p1"]["m1"]["verified_readonly_invocation"]["last_probe_recorded_at"], 1002)

        # Phase 1: revoked by 1002 > 1000
        merged_p1 = read_merged_evidence_rows(self.repo_a)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(merged_p1["status"], "valid")
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, merged_p1)

        # Phase 2: simulated unreadable/empty global store in shared mode strips mediation fail-closed
        with mock.patch("synodx.runtime.evidence.evidence_ledger_core.load_global_evidence_records", return_value={}):
            merged_p2 = read_merged_evidence_rows(self.repo_a)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(merged_p2["status"], "valid")
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, merged_p2)

        # Phase 3: recovered global read still strips the 1000 proof
        merged_p3 = read_merged_evidence_rows(self.repo_a)[("p1", "m1", "verified_readonly_invocation")]
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, merged_p3)

        # Phase 4 (B1): global store lost/deleted, then repo B passive renewal recreates a global row
        # WITHOUT last_probe_recorded_at -> MUST NOT revive repo A's revoked 1000 proof!
        g_path = ces.global_evidence_store_path()
        if g_path.is_file():
            g_path.unlink()
        renew_evidence_on_invocation(
            self.repo_b, pool="p1", model="m1", evidence_tier="verified_readonly_invocation",
            now_ts=1008, invoked_at=1007, ttl_seconds=1000, executor_fingerprint="fp-1",
        )
        g_recreated = ces.load_global_evidence_records()["p1"]["m1"]["verified_readonly_invocation"]
        self.assertNotIn("last_probe_recorded_at", g_recreated)
        merged_p4 = read_merged_evidence_rows(self.repo_a)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(merged_p4["status"], "valid")
        for key in READONLY_MEDIATION_META_KEYS:
            self.assertNotIn(key, merged_p4)

        # Explicitly local-only mode (include_global=False) preserves valid local proof
        local_only = read_merged_evidence_rows(self.repo_a, include_global=False)[("p1", "m1", "verified_readonly_invocation")]
        self.assertEqual(local_only["verified_readonly_fs_mediation"], "readonly_fs_exclusive")

    def test_select_seats_propagates_readonly_fs_mediation_on_audit_candidates(self) -> None:
        pkg_root = self.base / "pkgroot"
        (pkg_root / "synodx").mkdir(parents=True)
        (pkg_root / "synodx" / "__init__.py").write_text("# pkg\n", encoding="utf-8")
        backend_exe = self.base / "agent.exe"
        backend_exe.write_bytes(b"bin")
        entry = _make_acp_profile(
            self.base, agent_profile_text="---\ntools: [read_file]\npermission_mode: ask\n---\n",
            backend_exe=backend_exe, env={"PYTHONPATH": str(pkg_root)},
        )
        fp = compute_executor_fingerprint(entry, mode="ask")
        sha = _resolve_current_adapter_artifact_sha256(entry, project_root=self.repo_a)
        assert sha is not None
        record_evidence(
            self.repo_a, pool="p-med", model="m-med", evidence_tier="verified_readonly_invocation",
            now_ts=1000, ttl_seconds=3600, executor_fingerprint=fp,
            verified_tool_access="readonly_repo", verified_sensitive_read_isolation="enforced",
            verified_readonly_fs_mediation="readonly_fs_exclusive",
            verified_adapter_version=CURRENT_ACP_ADAPTER_VERSION,
            verified_mediation_mechanism=CURRENT_ACP_MEDIATION_MECHANISM,
            verified_adapter_artifact_sha256=sha,
        )
        sel = select_seats(
            self.repo_a,
            models=[{"pool": "p-med", "model_id": "m-med", "origin_family": "fam-a", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "model_source": "official"}],
            selection_policy={}, executors=[entry], exec_roles=(), audit_roles=("REVIEW-1",),
            author_families=("google-gemini",), now_ts=1010,
            evidence_policy={"ttl_seconds": 3600, "change_driven_reprobe": True},
            quota_evidence={("p-med", "m-med"): {"quota_exhausted": False, "credit_multiplier": 0.5}},
            pool_coverage_probe=False, ondemand_probe=False, probe_budget=0, advisory_seats_enabled=False,
        )
        self.assertTrue(sel["ok"])
        self.assertEqual(sel["allocation"]["audit_assignments"]["REVIEW-1"]["readonly_fs_mediation"], "readonly_fs_exclusive")

        # B2 regression: forwarding shim launcher (whose real sys.executable differs from argv[0])
        # must fail closed to unmediated_readonly even through select_seats
        shim_py = self.base / "python3.exe"
        shim_py.write_bytes(b"forwarding-shim-launcher")
        shim_entry = {**entry, "argv_template": [str(shim_py), *entry["argv_template"][1:]]}
        shim_fp = compute_executor_fingerprint(shim_entry, mode="ask")
        record_evidence(
            self.repo_a, pool="p-med", model="m-med", evidence_tier="verified_readonly_invocation",
            now_ts=1020, ttl_seconds=3600, executor_fingerprint=shim_fp,
            verified_tool_access="readonly_repo", verified_sensitive_read_isolation="enforced",
            verified_readonly_fs_mediation="readonly_fs_exclusive",
            verified_adapter_version=CURRENT_ACP_ADAPTER_VERSION,
            verified_mediation_mechanism=CURRENT_ACP_MEDIATION_MECHANISM,
            verified_adapter_artifact_sha256=sha,
        )
        fake_proc = mock.MagicMock(
            returncode=0,
            stdout=f'["cpython", 3, 12, "{os.path.realpath(sys.executable).replace(chr(92), chr(92)*2)}"]\n'.encode("utf-8"),
        )
        with mock.patch("synodx.orchestration.dispatch.executor_profile_primitives.subprocess.run", return_value=fake_proc):
            self.assertIsNone(_resolve_current_adapter_artifact_sha256(shim_entry, project_root=self.repo_a))
            sel_shim = select_seats(
                self.repo_a,
                models=[{"pool": "p-med", "model_id": "m-med", "origin_family": "fam-a", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "model_source": "official"}],
                selection_policy={}, executors=[shim_entry], exec_roles=(), audit_roles=("REVIEW-1",),
                author_families=("google-gemini",), now_ts=1030,
                evidence_policy={"ttl_seconds": 3600, "change_driven_reprobe": True},
                quota_evidence={("p-med", "m-med"): {"quota_exhausted": False, "credit_multiplier": 0.5}},
                pool_coverage_probe=False, ondemand_probe=False, probe_budget=0, advisory_seats_enabled=False,
            )
        self.assertTrue(sel_shim["ok"])
        self.assertEqual(sel_shim["allocation"]["audit_assignments"]["REVIEW-1"]["readonly_fs_mediation"], "unmediated_readonly")


if __name__ == "__main__":
    unittest.main()
