"""Unit tests for Layer 6 architecture-documentation truth & anti-rot auditor."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from synodx import REPO_ROOT
from synodx.interfaces.governance.arch_doc_sync_auditor import (
    audit_architecture_doc_sync,
    expand_brace_pattern,
    extract_mcp_tool_names,
)
from synodx.interfaces.remote.mcp_stdio_server import build_default_mcp_tools


class ArchDocSyncAuditorTests(unittest.TestCase):
    def test_expand_brace_pattern_handles_nested_and_plain_tokens(self) -> None:
        self.assertEqual(
            expand_brace_pattern("synodx/policy/config/config_{a,b}.py"),
            [
                "synodx/policy/config/config_a.py",
                "synodx/policy/config/config_b.py",
            ],
        )
        self.assertEqual(expand_brace_pattern("synodx/cli.py"), ["synodx/cli.py"])

    def test_static_mcp_extractor_matches_runtime_mcp_catalog(self) -> None:
        static_tools = extract_mcp_tool_names(REPO_ROOT)
        runtime_specs = build_default_mcp_tools(REPO_ROOT)["specs"]
        runtime_tools = sorted(spec["name"] for spec in runtime_specs)
        self.assertTrue(static_tools)
        self.assertEqual(static_tools, runtime_tools)

    def test_example_probe_and_executor_configs_are_valid(self) -> None:
        from synodx.orchestration.projects.project_capability_matrix_helpers import (
            _read_executor_file,
        )
        from synodx.runtime.discovery.runtime_model_probe_io import _read_specs_file

        probes = _read_specs_file(
            REPO_ROOT / "examples" / "model-probes.example.json", strict=True
        )
        self.assertIsNotNone(probes)
        self.assertGreaterEqual(len(probes), 2)

        executors = _read_executor_file(
            REPO_ROOT / "examples" / "turn-executors.example.json", strict=True
        )
        self.assertIsNotNone(executors)
        self.assertGreaterEqual(len(executors), 2)
        for item in executors:
            argv_joined = " ".join(item.get("argv_template") or ())
            delivers_prompt = (
                item.get("stdin_mode") == "prompt"
                or "{prompt_file}" in argv_joined
                or "{prompt}" in argv_joined
            )
            self.assertTrue(delivers_prompt, f"Executor loses prompt: {item}")

    def test_readme_onboard_then_config_set_stays_in_git_synodx_and_preserves_settings(self) -> None:
        import subprocess
        from synodx.orchestration.projects.project_external_onboarder import onboard_external_project
        from synodx.policy.config.layered_config_manager import (
            apply_config_patch,
            load_effective_config,
            preview_config_patch,
        )

        from tests._owner_auth_helper import isolated_owner_key, test_mode_auth

        with tempfile.TemporaryDirectory() as tmp, isolated_owner_key(Path(tmp)) as key_path:
            home_cfg = Path(tmp) / "global-user-config.json"
            reg_path = Path(tmp) / "onboarded-projects.json"
            repo = Path(tmp) / "target-repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            home_cfg.write_text('{"schema":"user-global-config/1"}\n', encoding="utf-8")
            onboard_external_project(repo, mode="observe", registry_path=reg_path)
            self.assertTrue((repo / ".git" / "synodx" / "project-config.json").is_file())
            self.assertFalse((repo / "coordination").exists())

            p1 = preview_config_patch(
                repo,
                {"audit_quorum_shortage_strategy": "advisory_plus_1r1s"},
                target_scope="project",
                global_config_path=home_cfg,
            )
            self.assertEqual(
                p1["next_effective"]["audit_quorum_shortage_strategy"],
                "advisory_plus_1r1s",
            )
            apply_config_patch(
                repo,
                {
                    "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                    "pool_gates": {"grok-pool": {"enabled": False}},
                },
                target_scope="project",
                require_cas=False,
                global_config_path=home_cfg,
            )
            pid = p1["next_effective"]["project_id"]
            apply_config_patch(
                repo,
                {"mode": "active"},
                target_scope="project",
                require_cas=False,
                global_config_path=home_cfg,
                owner_proof=test_mode_auth(repo, pid, key_path=key_path),
            )
            self.assertFalse((repo / "coordination").exists())
            eff = load_effective_config(repo, global_config_path=home_cfg)["effective"]
            self.assertEqual(eff["mode"], "active")
            self.assertEqual(eff["audit_quorum_shortage_strategy"], "advisory_plus_1r1s")
            self.assertFalse(eff["pool_gates"]["grok-pool"]["enabled"])

    def test_detects_dotted_modules_l_prefixed_lines_and_design_only_mcp_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "synodx" / "interfaces" / "governance").mkdir(parents=True)
            (root / "synodx" / "interfaces" / "governance" / "verification.py").write_text(
                "a = 1\nb = 2\n", encoding="utf-8"
            )
            (root / "synodx" / "interfaces" / "governance" / "arch_doc_sync_auditor.py").write_text(
                "a = 1\nb = 2\n", encoding="utf-8"
            )
            (root / "synodx" / "interfaces" / "remote").mkdir(parents=True)
            (root / "synodx" / "interfaces" / "remote" / "mcp_stdio_server.py").write_text(
                "def _catalog():\n    return (('coop_pool_gate', 'desc', {}, None),)\n",
                encoding="utf-8",
            )
            (root / "docs" / "design").mkdir(parents=True)
            (root / "docs" / "design.md").write_text(
                "# Design\nSubpackages: `synodx/interfaces/{governance,remote}`.\n",
                encoding="utf-8",
            )
            # Only roadmap mentions coop_pool_gate; design docs omit it
            (root / "docs" / "roadmap.md").write_text("# Roadmap\n`coop_pool_gate`\n", encoding="utf-8")
            (root / "README.md").write_text(
                "# Demo\n`coop_pool_gate`\n"
                "Valid path+L-range: `synodx/interfaces/governance/arch_doc_sync_auditor.py:L1-L2`\n"
                "Bad dot-slash path: `./synodx/interfaces/governance/old_missing.py`\n"
                "Bad dot-slash range: `./synodx/interfaces/governance/verification.py:L999-L1000`\n"
                "Bad dotted: `synodx.policy.quorum.deleted_legacy_ui`\n"
                "Bad L-range: `arch_doc_sync_auditor.py:L800-L900`\n"
                "Bad single-word py range: `verification.py:80000-81000`\n",
                encoding="utf-8",
            )
            rep = audit_architecture_doc_sync(root, policy_enabled=True)
            self.assertFalse(rep["ok"])
            by_code: dict[str, set[str]] = {}
            for v in rep["violations"]:
                by_code.setdefault(v["code"], set()).add(
                    v.get("reference") or v.get("tool") or v.get("path", "")
                )
            self.assertEqual(
                by_code.get("stale_doc_code_path"),
                {"synodx/interfaces/governance/old_missing.py"},
            )
            self.assertIn("synodx.policy.quorum.deleted_legacy_ui", by_code.get("stale_doc_module_ref", set()))
            self.assertIn(
                "synodx/interfaces/governance/verification.py:L999-L1000",
                by_code.get("stale_doc_code_line_ref", set()),
            )
            self.assertIn("arch_doc_sync_auditor.py:L800-L900", by_code.get("stale_doc_code_line_ref", set()))
            self.assertIn("verification.py:80000-81000", by_code.get("stale_doc_code_line_ref", set()))
            self.assertIn("coop_pool_gate", by_code.get("undocumented_mcp_tool", set()))

    def test_blocks_unimplemented_tokens_in_active_svgs_and_unmarked_roadmap_svgs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diagrams = root / "docs" / "diagrams"
            diagrams.mkdir(parents=True)
            (diagrams / "01-architecture-overview.svg").write_text(
                "<svg><text>team.yaml and handshakes/</text></svg>\n", encoding="utf-8"
            )
            (diagrams / "05-knowledge-loop.svg").write_text(
                "<svg><text>Knowledge Loop</text></svg>\n", encoding="utf-8"
            )
            rep = audit_architecture_doc_sync(root, policy_enabled=True)
            codes = {v["code"] for v in rep["violations"]}
            self.assertIn("unimplemented_feature_in_active_diagram", codes)
            self.assertIn("unmarked_roadmap_diagram", codes)

    def test_detects_stale_paths_deleted_modules_subpackages_mcp_and_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "synodx" / "policy" / "quorum").mkdir(parents=True)
            (root / "synodx" / "policy" / "quorum" / "family_quorum_policy.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            (root / "synodx" / "policy" / "quorum" / "line_target_mod.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            (root / "synodx" / "interfaces" / "remote").mkdir(parents=True)
            (root / "synodx" / "interfaces" / "remote" / "mcp_stdio_server.py").write_text(
                "def _catalog():\n"
                "    return (('coop_alpha', 'desc', {}, None), ('coop_beta', 'desc', {}, None))\n",
                encoding="utf-8",
            )
            (root / "synodx" / "interfaces" / "governance").mkdir(parents=True)
            (root / "synodx" / "interfaces" / "governance" / "semantic_ssot_gate.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            (root / "docs" / "design" / "governance").mkdir(parents=True)
            (root / "docs" / "design" / "collaboration").mkdir(parents=True)

            # README documents coop_alpha, omits coop_beta
            (root / "README.md").write_text("# Demo\nUse `coop_alpha`.\n", encoding="utf-8")
            # docs/design.md mentions synodx/interfaces/remote & governance, omits synodx/policy/quorum
            (root / "docs" / "design.md").write_text(
                "# Design\nLayers: `synodx/interfaces/{remote,governance}` and `coop_alpha`.\n",
                encoding="utf-8",
            )
            # collaboration doc still points to pre-refactor flat path + deleted module + out-of-range line, and omits bound file
            (root / "docs" / "design" / "collaboration" / "index.md").write_text(
                "# Collab\nSource: `synodx/old_moved_quorum.py`, `policy/old_rel.py`, "
                "`line_target_mod.py:50-60`, and `deleted_legacy_ui.py`.\n",
                encoding="utf-8",
            )
            # governance doc omits semantic_ssot_gate.py
            (root / "docs" / "design" / "governance" / "index.md").write_text(
                "# Gov\n", encoding="utf-8"
            )
            bindings = {
                "schema": "governed-doc-code-bindings/1",
                "documents": [{
                    "doc_slot": "collab",
                    "path": "docs/design/collaboration/index.md",
                    "owner_role": "design_contract_owner",
                    "required_headings": [],
                    "doc_sha256": "0" * 64,
                    "bound_code_paths": ["synodx/policy/quorum/family_quorum_policy.py"],
                    "bound_code_digest": "0" * 64,
                }],
            }

            report = audit_architecture_doc_sync(
                root, bindings_manifest=bindings, policy_enabled=True
            )
            self.assertFalse(report["ok"])
            codes = {v["code"] for v in report["violations"]}
            self.assertEqual(
                codes,
                {
                    "stale_doc_code_path",
                    "stale_doc_code_line_ref",
                    "stale_doc_module_ref",
                    "undocumented_layer_subpackage",
                    "undocumented_mcp_tool",
                    "unmentioned_bound_code_in_doc",
                    "undocumented_governance_gate",
                },
            )

            # Once docs are updated to match the live codebase, audit passes cleanly
            (root / "README.md").write_text(
                "# Demo\nTools: `coop_alpha`, `coop_beta`.\n", encoding="utf-8"
            )
            (root / "docs" / "design.md").write_text(
                "# Design\nSubpackages: `synodx/policy/quorum`, "
                "`synodx/interfaces/{remote,governance}`.\n"
                "MCP: `coop_alpha`, `coop_beta`.\n",
                encoding="utf-8",
            )
            (root / "docs" / "design" / "collaboration" / "index.md").write_text(
                "# Collab\nSource: `synodx/policy/quorum/family_quorum_policy.py`.\n",
                encoding="utf-8",
            )
            (root / "docs" / "design" / "governance" / "index.md").write_text(
                "# Gov\nGate: `synodx/interfaces/governance/semantic_ssot_gate.py`.\n",
                encoding="utf-8",
            )
            clean_report = audit_architecture_doc_sync(
                root, bindings_manifest=bindings, policy_enabled=True
            )
            self.assertTrue(clean_report["ok"], clean_report["violations"])


if __name__ == "__main__":
    unittest.main()
