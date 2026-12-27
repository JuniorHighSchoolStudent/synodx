import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_hygiene_auditor import DOC_GOVERNANCE_PLUGIN_ID, discover_default_doc_governance_policy_path, is_doc_governance_plugin_enabled
from synodx.interfaces.governance.governed_doc_lifecycle import doc_governance_plugin_enabled
from synodx.policy.config.layered_config_manager import EFFECTIVE_CONFIG_VIEW_SCHEMA
from synodx.orchestration.projects.project_external_onboarder import _project_config


class SoftDocGovernancePluginBoundaryTests(unittest.TestCase):
    def test_repo_with_policy_or_explicit_path_cannot_be_downgraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = root / "coordination" / "doc-governance-policy.json"
            policy.parent.mkdir(parents=True)
            policy.write_text("{}\n", encoding="utf-8")
            downgrade_cfg = {
                "enabled_plugins": [],
                "plugin_configs": {DOC_GOVERNANCE_PLUGIN_ID: {"enabled": False}},
            }
            self.assertTrue(is_doc_governance_plugin_enabled(root, effective_config=downgrade_cfg))
            self.assertTrue(
                is_doc_governance_plugin_enabled(
                    root / "other",
                    effective_config=downgrade_cfg,
                    explicit_policy_path=policy,
                )
            )

    def test_external_non_git_and_linked_worktree_default_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_git = Path(tmp) / "non_git"
            non_git.mkdir()
            (non_git / ".synodx").mkdir()
            (non_git / ".synodx" / "project-config.json").write_text(
                json.dumps({"schema": "project-coop-config/1", "mode": "observe"}),
                encoding="utf-8",
            )
            self.assertFalse(is_doc_governance_plugin_enabled(non_git))

            main_repo = Path(tmp) / "main_repo"
            main_repo.mkdir()
            subprocess.run(["git", "init"], cwd=main_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=main_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=main_repo, check=True, capture_output=True)
            (main_repo / "README.md").write_text("# hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=main_repo, check=True, capture_output=True)
            wt = Path(tmp) / "wt"
            subprocess.run(["git", "worktree", "add", str(wt)], cwd=main_repo, check=True, capture_output=True)
            self.assertFalse(is_doc_governance_plugin_enabled(wt))

    def test_external_explicit_opt_in_and_effective_view_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(
                is_doc_governance_plugin_enabled(
                    root,
                    effective_config={"enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID]},
                )
            )
            wrapped = {
                "schema": EFFECTIVE_CONFIG_VIEW_SCHEMA,
                "effective": {"enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID]},
            }
            self.assertTrue(is_doc_governance_plugin_enabled(root, effective_config=wrapped))
            self.assertFalse(
                is_doc_governance_plugin_enabled(
                    root,
                    effective_config={
                        "enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID],
                        "plugin_configs": {DOC_GOVERNANCE_PLUGIN_ID: {"enabled": False}},
                    },
                )
            )

    def test_corrupt_or_invalid_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "coordination" / "project-config.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(DocGovernanceError) as ctx:
                is_doc_governance_plugin_enabled(root)
            self.assertEqual(ctx.exception.args[0], "doc_governance_config_unverifiable")

            bad_configs = [
                {"enabled_plugins": DOC_GOVERNANCE_PLUGIN_ID},
                {"enabled_plugins": [123]},
                {"enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID], "plugin_configs": "bad"},
                {"enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID], "plugin_configs": {DOC_GOVERNANCE_PLUGIN_ID: "bad"}},
                {
                    "enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID],
                    "plugin_configs": {DOC_GOVERNANCE_PLUGIN_ID: {"enabled": "yes"}},
                },
            ]
            for bad in bad_configs:
                with self.assertRaises(DocGovernanceError) as err:
                    is_doc_governance_plugin_enabled(root, effective_config=bad)
                self.assertEqual(err.exception.args[0], "doc_governance_config_unverifiable")

    def test_onboarder_omits_doc_governance_plugin_by_default(self) -> None:
        cfg = _project_config(
            "ext-proj",
            "observe",
            {
                "recommended_gate_commands": [],
                "protected_paths": [],
                "discovered_swimlanes": [],
                "discovered_workflow_stages": [],
            },
            8765,
        )
        self.assertNotIn("enabled_plugins", cfg)

    def test_lifecycle_forwards_and_discover_policy_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(discover_default_doc_governance_policy_path(root))
            self.assertFalse(doc_governance_plugin_enabled(root))
            self.assertTrue(
                doc_governance_plugin_enabled(
                    root,
                    effective_config={"enabled_plugins": [DOC_GOVERNANCE_PLUGIN_ID]},
                )
            )
            policy = root / "coordination" / "doc-governance-policy.json"
            policy.parent.mkdir(parents=True)
            policy.write_text("{}\n", encoding="utf-8")
            self.assertEqual(discover_default_doc_governance_policy_path(root), policy)
            self.assertTrue(doc_governance_plugin_enabled(root))


if __name__ == "__main__":
    unittest.main()
