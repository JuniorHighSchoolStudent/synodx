"""Regression tests for Slice 2A-1: 192 KiB packaged context SSOT & policy normalization."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_cmd_audit_preflight as preflight
from synodx.orchestration.dispatch import dispatch_prompt as dp
from synodx.orchestration.dispatch import working_tree_audit as wta
from synodx.policy.config import layered_config_manager as lcm
from synodx.policy.routing import selection_audit_and_roles as sar
from synodx.policy.routing import user_selection_policy as usp

_EXPECTED_BASE_POLICY_DIGEST = (
    "0581fda658495b333c4ef854a900f82cfe5affab9b29b531c5c1f539b775623a"
)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def _legacy_default_policy() -> dict:
    return {**usp.default_audit_capability_policy(), "packaged_context_max_bytes": 65536}


def _load_effective(raw_audit_policy: dict | None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proj_dir = root / "coordination"
        proj_dir.mkdir()
        global_cfg = root / "global.json"
        global_cfg.write_text("{}", encoding="utf-8")
        proj_cfg: dict = {"schema": "project-coop-config/1", "project_id": "p"}
        if raw_audit_policy is not None:
            proj_cfg["audit_capability_policy"] = dict(raw_audit_policy)
        (proj_dir / "project-config.json").write_text(
            json.dumps(proj_cfg), encoding="utf-8"
        )
        return lcm.load_effective_config(root, global_config_path=global_cfg)["effective"]


def _legacy_digests(raw_audit_policy: dict | None) -> tuple[str, str]:
    """Compute pre-upgrade (65536 default) selection & governance digests via SSOT override."""
    with mock.patch.object(sar, "DEFAULT_PACKAGED_CONTEXT_MAX_BYTES", 65536):
        sel_policy = usp.validate_selection_policy(
            None if raw_audit_policy is None else {"audit_capability_policy": dict(raw_audit_policy)}
        )
        sel_digest = usp._digest(sel_policy)
        eff = _load_effective(raw_audit_policy)
        gov_digest = lcm.compute_effective_governance_policy_digest(eff)
    return sel_digest, gov_digest


def _current_digests(raw_audit_policy: dict | None) -> tuple[str, str]:
    """Compute post-upgrade (196608 default) selection & governance digests."""
    sel_policy = usp.validate_selection_policy(
        None if raw_audit_policy is None else {"audit_capability_policy": dict(raw_audit_policy)}
    )
    eff = _load_effective(raw_audit_policy)
    return usp._digest(sel_policy), lcm.compute_effective_governance_policy_digest(eff)


class Slice2A1PackagedContext192kTests(unittest.TestCase):
    def test_ac1_ssot_constant_shared_across_policy_and_builders(self) -> None:
        self.assertEqual(sar.DEFAULT_PACKAGED_CONTEXT_MAX_BYTES, 196608)
        self.assertEqual(usp.DEFAULT_PACKAGED_CONTEXT_MAX_BYTES, 196608)
        self.assertEqual(
            usp.default_audit_capability_policy()["packaged_context_max_bytes"], 196608
        )
        self.assertEqual(
            inspect.signature(dp.build_packaged_repo_context).parameters["max_bytes"].default,
            196608,
        )
        self.assertEqual(
            inspect.signature(wta.build_working_tree_packaged_context).parameters["max_bytes"].default,
            196608,
        )

    def test_ac2_combined_snapshot_plus_diff_fits_192k_and_fail_closed_over_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            lines = [f"line-{i:04d}:" + ("a" * 88) + "\n" for i in range(1020)]
            target = root / "module.py"
            target.write_text("".join(lines), encoding="utf-8")
            _git(root, "add", "module.py")
            base_sha = _git(root, "commit", "-m", "add 100k file") and _git(root, "rev-parse", "HEAD")

            lines[10] = "line-0010:edited-content\n"
            target.write_text("".join(lines), encoding="utf-8")
            wt_pkg = wta.build_working_tree_packaged_context(root, write_set=["module.py"])
            self.assertTrue(wt_pkg["ok"])
            self.assertFalse(wt_pkg["overflow"])
            wt_sum = wt_pkg["summary"]
            self.assertEqual(wt_sum["total_bytes"], wt_sum["snapshot_bytes"] + wt_sum["diff_bytes"])
            self.assertGreater(wt_sum["total_bytes"], 65536)
            self.assertLessEqual(wt_sum["total_bytes"], 196608)

            _git(root, "add", "module.py")
            _git(root, "commit", "-m", "small edit")
            head_sha = _git(root, "rev-parse", "HEAD")
            repo_pkg = dp.build_packaged_repo_context(
                root, code_anchor=head_sha, base_commit=base_sha, write_set=["module.py"]
            )
            self.assertTrue(repo_pkg["ok"])
            self.assertFalse(repo_pkg["overflow"])
            repo_sum = repo_pkg["summary"]
            self.assertEqual(repo_sum["total_bytes"], repo_sum["snapshot_bytes"] + repo_sum["diff_bytes"])
            self.assertGreater(repo_sum["total_bytes"], 65536)
            self.assertLessEqual(repo_sum["total_bytes"], 196608)

            prompt, _ = dp.compose_prompt_with_blocks("Review module.py", [], repo_pkg["blocks"])
            ok_budget = dp.evaluate_executor_prompt_budget(
                {"max_input_bytes": 262144}, prompt, 196608, allow_attachment_offload=False
            )
            self.assertTrue(ok_budget["fits"])
            tight_budget = dp.evaluate_executor_prompt_budget(
                {"max_input_bytes": 65536}, prompt, 196608, allow_attachment_offload=False
            )
            self.assertFalse(tight_budget["fits"])

            # Counterexample A: snapshot alone <= 196608, but snapshot + diff > 196608 (new ~110 KiB file).
            new_110k = root / "added_110k.py"
            new_110k.write_text(("x" * 99 + "\n") * 1120, encoding="utf-8")
            self.assertLessEqual(new_110k.stat().st_size, 196608)
            wt_combo = wta.build_working_tree_packaged_context(root, write_set=["added_110k.py"])
            self.assertFalse(wt_combo["ok"])
            self.assertTrue(wt_combo["overflow"])
            self.assertEqual(wt_combo["reason"], "packaged_context_exceeds_byte_limit")
            _git(root, "add", "added_110k.py")
            _git(root, "commit", "-m", "add 110k")
            head_110k = _git(root, "rev-parse", "HEAD")
            repo_combo = dp.build_packaged_repo_context(
                root, code_anchor=head_110k, base_commit=head_sha, write_set=["added_110k.py"]
            )
            self.assertFalse(repo_combo["ok"])
            self.assertTrue(repo_combo["overflow"])
            self.assertEqual(repo_combo["reason"], "packaged_context_exceeds_byte_limit")

            # Counterexample B: snapshot alone > 196608.
            big_210k = root / "big_210k.py"
            big_210k.write_text("y" * 215040, encoding="utf-8")
            wt_big = wta.build_working_tree_packaged_context(root, write_set=["big_210k.py"])
            self.assertFalse(wt_big["ok"])
            self.assertTrue(wt_big["overflow"])
            self.assertEqual(wt_big["reason"], "packaged_context_exceeds_byte_limit")

            # Boundary check: exact 196608 packaged body still fails full-prompt policy cap once headers added.
            exact_body = "z" * 196608
            exact_rec = {
                "kind": "file",
                "path": "exact_cap.py",
                "sha256": hashlib.sha256(exact_body.encode("utf-8")).hexdigest(),
                "bytes": 196608,
            }
            full_prompt, _ = dp.compose_prompt_with_blocks(
                "Review exact cap", [], [(exact_rec, exact_body)]
            )
            cap_budget = dp.evaluate_executor_prompt_budget(
                {"max_input_bytes": 262144}, full_prompt, 196608, allow_attachment_offload=False
            )
            self.assertFalse(cap_budget["fits"])

    def test_ac3_audit_capability_policy_normalization_and_fail_closed(self) -> None:
        normalized_eff = {"audit_capability_policy": usp.default_audit_capability_policy()}
        self.assertEqual(
            preflight._audit_capability_policy(normalized_eff),
            usp.default_audit_capability_policy(),
        )

        partial_eff = {"audit_capability_policy": {"formal_seat_tool_access": "readonly_repo"}}
        resolved = preflight._audit_capability_policy(partial_eff)
        self.assertEqual(resolved["formal_seat_tool_access"], "readonly_repo")
        self.assertEqual(resolved["packaged_context_max_bytes"], 196608)
        self.assertEqual(resolved["packaged_context_max_files"], 20)
        self.assertEqual(resolved["max_wave_overflow_reroutes"], 4)
        self.assertIs(resolved["allow_auto_overflow_to_readonly_repo"], True)
        self.assertEqual(set(resolved), set(usp.default_audit_capability_policy()))
        budget = preflight._audit_overflow_budget(argparse.Namespace(), partial_eff)
        self.assertEqual(budget.max, 4)

        for bad in (
            {"audit_capability_policy": {"unknown_key": 1}},
            {"audit_capability_policy": {"packaged_context_max_bytes": True}},
            {"audit_capability_policy": "bad"},
        ):
            with self.assertRaises(usp.SelectionPolicyError):
                preflight._audit_capability_policy(bad)
            with self.assertRaises(usp.SelectionPolicyError):
                preflight._audit_overflow_budget(argparse.Namespace(), bad)

    def test_ac4_four_way_selection_and_governance_digest_matrix(self) -> None:
        base_sel, base_gov = _current_digests(None)
        self.assertEqual(base_sel, _EXPECTED_BASE_POLICY_DIGEST)

        # (1) All-default (omitted policy or omitted byte key with default fields): both digests unchanged.
        for cfg in (None, {"formal_seat_tool_access": "any"}):
            old_sel, old_gov = _legacy_digests(cfg)
            new_sel, new_gov = _current_digests(cfg)
            self.assertEqual(new_sel, old_sel)
            self.assertEqual(new_gov, old_gov)
            self.assertEqual(new_sel, _EXPECTED_BASE_POLICY_DIGEST)
            self.assertEqual(new_gov, base_gov)

        # (2) Non-default other field with byte key omitted: both digests change.
        cfg_partial = {"formal_seat_tool_access": "readonly_repo"}
        old_sel, old_gov = _legacy_digests(cfg_partial)
        new_sel, new_gov = _current_digests(cfg_partial)
        self.assertNotEqual(new_sel, old_sel)
        self.assertNotEqual(new_gov, old_gov)

        # (3) Explicit 65536 alone or persisted legacy 10-key default dict: both digests change.
        for cfg in ({"packaged_context_max_bytes": 65536}, _legacy_default_policy()):
            old_sel, old_gov = _legacy_digests(cfg)
            new_sel, new_gov = _current_digests(cfg)
            self.assertNotEqual(new_sel, old_sel)
            self.assertNotEqual(new_gov, old_gov)

        # (4) Explicit 65536 plus another non-default field: both digests unchanged.
        cfg_both = {
            "formal_seat_tool_access": "readonly_repo",
            "packaged_context_max_bytes": 65536,
        }
        old_sel, old_gov = _legacy_digests(cfg_both)
        new_sel, new_gov = _current_digests(cfg_both)
        self.assertEqual(new_sel, old_sel)
        self.assertEqual(new_gov, old_gov)


if __name__ == "__main__":
    unittest.main()
