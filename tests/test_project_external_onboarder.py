"""Tests for read-only external project inspection and onboarding."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects, prune_stale_registered_projects, resolve_registered_project
from synodx.orchestration.scheduler.owner_intent_gateway import resolve_mobile_sync_dir
from synodx.orchestration.projects.project_external_onboarder import ONBOARDING_RECEIPT_SCHEMA, PROJECT_SNAPSHOT_SCHEMA, ExternalOnboardingError, import_remote_project, inspect_allowed_project, inspect_external_project, onboard_external_project
from synodx.orchestration.projects.project_swimlane_topology import PROJECT_WORKFLOW_SCHEMA, _explicit as explicit_swimlane_workflow, build_project_swimlane_topology
from tests._owner_auth_helper import isolated_owner_key, test_mode_auth

def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=30)

def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    _git(root, "config", "user.email", "dev@example.com")
    _git(root, "config", "user.name", "dev")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")

def _commit_all(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init", "--allow-empty")

def _status(root: Path) -> str:
    return _git(root, "status", "--porcelain").stdout

def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").stdout.strip()

def _branch(root: Path) -> str:
    return _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))

class ExternalProjectOnboarderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.registry = self.root / "onboarded-projects.json"
        self._saved_registry = os.environ.get("SYNODX_REGISTRY_PATH")
        os.environ["SYNODX_REGISTRY_PATH"] = str(self.registry)
        self.addCleanup(self._restore_registry_env)
        self._key_ctx = isolated_owner_key(self.root)
        self.owner_key_path = self._key_ctx.__enter__()
        self.addCleanup(lambda: self._key_ctx.__exit__(None, None, None))

    def _restore_registry_env(self) -> None:
        if self._saved_registry is None:
            os.environ.pop("SYNODX_REGISTRY_PATH", None)
            return
        os.environ["SYNODX_REGISTRY_PATH"] = self._saved_registry

    def _repo(self, name: str) -> Path:
        path = self.root / name
        _init_repo(path)
        return path

    def test_inspect_python_git_repo_is_read_only(self) -> None:
        repo = self._repo("sample-repo")
        (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")
        agents = b"# sample agents\n"
        (repo / "AGENTS.md").write_bytes(agents)
        (repo / "docs").mkdir()
        design = b"# design\n"
        (repo / "docs" / "design.md").write_bytes(design)
        _commit_all(repo)
        before = _status(repo)
        snap = inspect_external_project(repo)
        self.assertEqual(_status(repo), before)
        self.assertEqual(before, "")
        self.assertEqual(snap["schema"], PROJECT_SNAPSHOT_SCHEMA)
        self.assertEqual(snap["project_id"], "sample-repo")
        self.assertEqual(snap["target_root"], str(repo.resolve()))
        self.assertEqual(snap["git_branch"], _branch(repo))
        self.assertEqual(snap["git_head"], _head(repo))
        self.assertEqual(snap["detected_ecosystems"], ["python"])
        self.assertEqual(snap["recommended_gate_commands"], [["python", "-m", "unittest", "discover"]])
        self.assertEqual(snap["protected_paths"], ["AGENTS.md", "docs/design.md"])
        self.assertEqual(snap["detected_docs"][0]["sha256"], hashlib.sha256(agents).hexdigest())
        self.assertEqual(snap["detected_docs"][1], {"path": "docs/design.md", "sha256": hashlib.sha256(design).hexdigest()})
        self.assertFalse(snap["already_onboarded"])
        self.assertIsNone(snap["existing_config_path"])

    def test_inspect_node_and_rust_git_repos(self) -> None:
        node = self._repo("node-sample")
        (node / "package.json").write_text('{"name":"sample"}\n', encoding="utf-8")
        _commit_all(node)
        before = _status(node)
        snap = inspect_external_project(node)
        self.assertEqual(_status(node), before)
        self.assertEqual(snap["detected_ecosystems"], ["node"])
        self.assertEqual(snap["recommended_gate_commands"], [["npm", "test"]])
        self.assertEqual(snap["git_head"], _head(node))
        rust = self._repo("rust-sample")
        (rust / "Cargo.toml").write_text('[package]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8")
        _commit_all(rust)
        before = _status(rust)
        snap = inspect_external_project(rust)
        self.assertEqual(_status(rust), before)
        self.assertEqual(snap["detected_ecosystems"], ["rust"])
        self.assertEqual(snap["recommended_gate_commands"], [["cargo", "test"]])
        self.assertTrue(snap["is_git_repo"])
        self.assertEqual(snap["detected_docs"], [])

    def test_python_gate_variants_and_ecosystem_order(self) -> None:
        pytest_repo = self.root / "pytest-sample"
        pytest_repo.mkdir()
        (pytest_repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        snap = inspect_external_project(pytest_repo)
        self.assertEqual(snap["recommended_gate_commands"], [["python", "-m", "pytest"]])
        tests_repo = self.root / "tests-sample"
        tests_repo.mkdir()
        (tests_repo / "tests").mkdir()
        snap = inspect_external_project(tests_repo)
        self.assertEqual(snap["recommended_gate_commands"], [["python", "-m", "unittest", "discover"]])
        verify_repo = self.root / "verify-sample"
        verify_repo.mkdir()
        (verify_repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (verify_repo / "synodx").mkdir()
        snap = inspect_external_project(verify_repo)
        self.assertEqual(snap["recommended_gate_commands"], [["python", "-B", "-m", "synodx", "verify"]])
        multi = self.root / "multi-sample"
        multi.mkdir()
        (multi / "setup.py").write_text("print('ok')\n", encoding="utf-8")
        (multi / "package.json").write_text("{}\n", encoding="utf-8")
        (multi / "Cargo.toml").write_text("[package]\nname = 'sample'\n", encoding="utf-8")
        (multi / "go.mod").write_text("module sample\n", encoding="utf-8")
        snap = inspect_external_project(multi)
        self.assertEqual(snap["detected_ecosystems"], ["python", "node", "rust", "go"])
        self.assertEqual(snap["recommended_gate_commands"][3], ["go", "test", "./..."])

    def test_git_without_commits_has_null_identity(self) -> None:
        repo = self._repo("empty-git")
        snap = inspect_external_project(repo)
        self.assertTrue(snap["is_git_repo"])
        self.assertIsNone(snap["git_branch"])
        self.assertIsNone(snap["git_head"])
        self.assertEqual(snap["detected_ecosystems"], [])
        self.assertEqual(snap["recommended_gate_commands"], [])

    def test_observe_mode_keeps_git_status_clean(self) -> None:
        repo = self._repo("observe-sample")
        (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")
        (repo / "README.md").write_text("# sample\n", encoding="utf-8")
        _commit_all(repo)
        self.assertEqual(_status(repo), "")
        receipt = onboard_external_project(repo, mode="observe", project_id="  ")
        self.assertEqual(_status(repo), "")
        self.assertEqual(receipt["schema"], ONBOARDING_RECEIPT_SCHEMA)
        self.assertTrue(receipt["zero_tracked_tree_pollution"])
        self.assertEqual(receipt["project_id"], "observe-sample")
        self.assertEqual(receipt["onboarding_status"], "created")
        self.assertIs(receipt["config_preserved"], False)
        cfg = repo / ".git" / "synodx" / "project-config.json"
        snap = repo / ".git" / "synodx" / "project-snapshot.json"
        self.assertEqual(receipt["config_path"], str(cfg))
        self.assertEqual(_load(cfg), receipt["project_config"])
        self.assertEqual(_load(snap)["schema"], PROJECT_SNAPSHOT_SCHEMA)
        self.assertEqual(receipt["project_config"]["quorum_min_reviewers"], 2)
        self.assertEqual(receipt["project_config"]["quorum_min_supervisors"], 1)
        self.assertNotIn("dashboard_port", receipt["project_config"])
        binding = receipt["dashboard_binding"]
        self.assertEqual(binding["port"], 8765)
        self.assertEqual(binding["dashboard_url"], "http://127.0.0.1:8765/?project=observe-sample")
        self.assertEqual(binding["archify_workflow_url"], "http://127.0.0.1:8765/archify/workflow?project=observe-sample")
        self.assertIsInstance(binding["server_running"], bool)
        command = f'python -m synodx dashboard --project "{repo.resolve()}" --port 8765'
        self.assertEqual(binding["start_server_command"], command)
        again = inspect_external_project(repo)
        self.assertTrue(again["already_onboarded"])
        self.assertEqual(again["existing_config_path"], str(cfg.resolve()))

    def test_active_mode_wal_rejects_duplicate_until_force(self) -> None:
        repo = self._repo("active-sample")
        (repo / "go.mod").write_text("module sample\n", encoding="utf-8")
        _commit_all(repo)
        proof = test_mode_auth(repo, "active-sample", key_path=self.owner_key_path)
        receipt = onboard_external_project(repo, mode="active", owner_proof=proof)
        self.assertTrue(receipt["zero_tracked_tree_pollution"])
        self.assertEqual(_status(repo), "")
        self.assertEqual(receipt["mode"], "active")
        cfg = repo / ".git" / "synodx" / "project-config.json"
        snap = repo / ".git" / "synodx" / "project-snapshot.json"
        self.assertEqual(_load(cfg)["gate_commands"], [["go", "test", "./..."]])
        self.assertEqual(_load(snap)["project_id"], "active-sample")
        with self.assertRaises(ExternalOnboardingError) as ctx:
            onboard_external_project(repo, mode="active", reuse_existing=False, owner_proof=proof)
        self.assertEqual(ctx.exception.code, "already_onboarded")
        reused = onboard_external_project(repo, mode="active", owner_proof=proof)
        self.assertEqual((reused["onboarding_status"], reused["config_preserved"]), ("reused_existing", True))
        proof_renamed = test_mode_auth(repo, "pool-alpha", key_path=self.owner_key_path)
        updated = onboard_external_project(repo, mode="active", force_update=True, project_id="  pool-alpha  ", owner_proof=proof_renamed)
        self.assertEqual((updated["onboarding_status"], updated["config_preserved"], updated["project_id"]), ("force_updated", False, "pool-alpha"))
        self.assertEqual(_load(cfg)["project_id"], "pool-alpha")
        self.assertEqual(_status(repo), "")

    def test_state_dir_and_plain_tree_locations(self) -> None:
        repo = self._repo("state-sample")
        _commit_all(repo)
        state = self.root / "external-state"
        proof = test_mode_auth(repo, "state-sample", key_path=self.owner_key_path)
        receipt = onboard_external_project(repo, mode="active", state_dir=state, owner_proof=proof)
        self.assertTrue(receipt["zero_tracked_tree_pollution"])
        self.assertEqual(_status(repo), "")
        self.assertTrue((state / "project-config.json").is_file())
        self.assertTrue((state / "project-snapshot.json").is_file())
        self.assertFalse((repo / "coordination").exists())
        self.assertFalse((state / ".runtime").exists())
        plain = self.root / "plain-sample"
        plain.mkdir()
        (plain / "README.md").write_text("# sample\n", encoding="utf-8")
        plain_receipt = onboard_external_project(plain, mode="observe")
        cfg = plain / ".synodx" / "project-config.json"
        self.assertFalse(plain_receipt["zero_tracked_tree_pollution"])
        self.assertFalse(plain_receipt["inspection"]["is_git_repo"])
        self.assertEqual(_load(cfg)["protected_paths"], ["README.md"])

    def test_invalid_mode_and_target_fail_closed(self) -> None:
        repo = self._repo("bad-sample")
        with self.assertRaises(ExternalOnboardingError) as bad_mode:
            onboard_external_project(repo, mode="sideways")
        self.assertEqual(bad_mode.exception.code, "invalid_onboarding_mode")
        self.assertFalse((repo / "coordination").exists())
        self.assertFalse((repo / ".synodx").exists())
        for invalid_port in (80, 65536, True):
            with self.assertRaises(ExternalOnboardingError) as bad_port:
                onboard_external_project(repo, mode="observe", dashboard_port=invalid_port)
            self.assertEqual(bad_port.exception.code, "dashboard_port_invalid")
        self.assertFalse(self.registry.exists())
        missing = self.root / "missing-root"
        with self.assertRaises(ExternalOnboardingError) as missing_inspect:
            inspect_external_project(missing)
        self.assertEqual(missing_inspect.exception.code, "invalid_target_root")
        with self.assertRaises(ExternalOnboardingError) as missing_onboard:
            onboard_external_project(missing, mode="observe")
        self.assertEqual(missing_onboard.exception.code, "invalid_target_root")
        file_root = self.root / "not-a-dir.txt"
        file_root.write_text("x", encoding="utf-8")
        with self.assertRaises(ExternalOnboardingError) as file_err:
            onboard_external_project(file_root, mode="active")
        self.assertEqual(file_err.exception.code, "invalid_target_root")

    def test_registry_resolves_project_id_and_rejects_traversal(self) -> None:
        bare = self.root / "bare-primary"
        bare.mkdir()
        ahead = list_registered_projects(registry_path=self.registry, primary_root=bare)
        self.assertEqual(ahead[0]["project_id"], "bare-primary")
        self.assertEqual(ahead[0]["target_root"], str(bare.resolve()))
        repo = self._repo("listed-sample")
        other = self._repo("other-sample")
        _commit_all(repo)
        _commit_all(other)
        onboard_external_project(other, mode="observe", registry_path=self.registry)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        self.assertEqual(_status(repo), "")
        self.assertEqual(_status(other), "")
        listed = list_registered_projects(registry_path=self.registry, primary_root=repo)
        self.assertEqual([item["project_id"] for item in listed], ["listed-sample", "other-sample"])
        found = resolve_registered_project("  other-sample  ", repo, registry_path=self.registry)
        self.assertEqual(found["target_root"], str(other.resolve()))
        first = resolve_registered_project(None, repo, registry_path=self.registry)
        self.assertEqual(first["project_id"], "listed-sample")
        with self.assertRaises(ValueError) as ctx:
            resolve_registered_project("../secret", repo, registry_path=self.registry)
        self.assertEqual(str(ctx.exception), "unknown_registered_project")

    def test_repeat_observe_onboard_preserves_custom_weights_and_gates(self) -> None:
        repo = self._repo("repeat-observe")
        _commit_all(repo)
        onboard_external_project(repo, mode="observe")
        cfg = repo / ".git" / "synodx" / "project-config.json"
        custom = {"schema": "project-coop-config/1", "project_id": "custom-id", "mode": "observe", "dashboard_port": 8912, "pool_usage_weights": {"pool-alpha": 8.0}, "pool_gates": {"pool-beta": {"enabled": False, "reason": "paused"}}}
        cfg.write_text(json.dumps(custom) + "\n", encoding="utf-8")
        raw_before = cfg.read_bytes()
        again = onboard_external_project(repo, mode="observe")
        binding = again["dashboard_binding"]
        self.assertEqual((again["onboarding_status"], again["config_preserved"], again["project_id"]), ("reused_existing", True, "custom-id"))
        self.assertIs(again["config_preserved"], True)
        self.assertEqual(cfg.read_bytes(), raw_before)
        self.assertEqual((binding["port"], binding["dashboard_url"]), (8912, "http://127.0.0.1:8912/?project=custom-id"))

    def test_prune_stale_registered_projects(self) -> None:
        valid_with_cfg = self._repo("valid-cfg")
        _commit_all(valid_with_cfg)
        onboard_external_project(valid_with_cfg, mode="observe", registry_path=self.registry)
        valid_empty_cfg = self.root / "valid-empty-cfg"
        valid_empty_cfg.mkdir()
        stale_missing_cfg = self.root / "stale-missing-cfg"
        stale_missing_cfg.mkdir()
        stale_missing_root = self.root / "stale-missing-root"
        raw = _load(self.registry)
        raw["projects"]["valid-empty-cfg"] = {
            "project_id": "valid-empty-cfg",
            "target_root": str(valid_empty_cfg.resolve()),
            "config_path": "",
            "mode": "",
            "dashboard_port": 8765,
        }
        raw["projects"]["stale-missing-cfg"] = {
            "project_id": "stale-missing-cfg",
            "target_root": str(stale_missing_cfg.resolve()),
            "config_path": str((stale_missing_cfg / "missing-config.json").resolve()),
            "mode": "observe",
            "dashboard_port": 8765,
        }
        raw["projects"]["stale-missing-root"] = {
            "project_id": "stale-missing-root",
            "target_root": str(stale_missing_root),
            "config_path": "",
            "mode": "observe",
            "dashboard_port": 8765,
        }
        self.registry.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        result = prune_stale_registered_projects(registry_path=self.registry)
        self.assertEqual(result, {
            "kept": ["valid-cfg", "valid-empty-cfg"],
            "removed": ["stale-missing-cfg", "stale-missing-root"],
            "changed": True,
        })
        self.assertEqual(sorted(_load(self.registry)["projects"].keys()), ["valid-cfg", "valid-empty-cfg"])
        second = prune_stale_registered_projects(registry_path=self.registry)
        self.assertEqual(second, {
            "kept": ["valid-cfg", "valid-empty-cfg"],
            "removed": [],
            "changed": False,
        })
        missing = prune_stale_registered_projects(registry_path=self.root / "absent-registry.json")
        self.assertEqual(missing, {"kept": [], "removed": [], "changed": False})

    def test_linked_worktree_resolves_to_main_common_runtime_dir(self) -> None:
        main_repo = self._repo("main-repo")
        (main_repo / "README.md").write_text("# main\n", encoding="utf-8")
        _commit_all(main_repo)
        wt = self.root / "linked-wt"
        _git(main_repo, "worktree", "add", "-b", "wt-branch", str(wt))
        self.addCleanup(lambda: subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt)],
            capture_output=True, check=False))
        self.assertTrue((wt / ".git").is_file())
        self.assertTrue((wt / ".git").read_text(encoding="utf-8").startswith("gitdir:"))
        common_runtime = (main_repo / ".git" / "synodx").resolve()
        self.assertEqual(resolve_mobile_sync_dir(wt).resolve(), common_runtime / "mobile_sync")
        receipt = onboard_external_project(wt, mode="observe", registry_path=self.registry)
        expected_cfg = common_runtime / "project-config.json"
        expected_snap = common_runtime / "project-snapshot.json"
        self.assertTrue(receipt["zero_tracked_tree_pollution"])
        self.assertEqual(Path(receipt["config_path"]).resolve(), expected_cfg)
        self.assertEqual(Path(receipt["snapshot_path"]).resolve(), expected_snap)
        self.assertTrue(expected_cfg.is_file())
        self.assertTrue(expected_snap.is_file())
        self.assertEqual(_status(wt), "")
        self.assertEqual(_status(main_repo), "")
        inspected = inspect_external_project(wt)
        self.assertTrue(inspected["already_onboarded"])
        self.assertEqual(Path(inspected["existing_config_path"]).resolve(), expected_cfg)
        workflow = {
            "schema": PROJECT_WORKFLOW_SCHEMA,
            "swimlanes": [{"id": "core", "label": "Core"}],
            "workflow_stages": [{"id": "build", "lane_id": "core", "title": "Build"}],
        }
        (common_runtime / "project-workflow.json").write_text(json.dumps(workflow), encoding="utf-8")
        lanes, stages = explicit_swimlane_workflow(wt)
        self.assertEqual([lane["id"] for lane in lanes], ["core"])
        self.assertEqual([stage["id"] for stage in stages], ["build"])
        topo = build_project_swimlane_topology(wt)
        self.assertEqual(topo["topology_source"], "explicit_workflow_file")
        self.assertEqual([node["id"] for node in topo["nodes"]], ["build"])

    def test_inspect_allowed_project_scope_registry_conflict_and_non_git(self):
        allowed = self.root / "allowed-imports"
        allowed.mkdir()
        outside = self._repo("outside-repo")
        with self.assertRaises(ExternalOnboardingError) as rejected:
            inspect_allowed_project(outside, allowed_import_roots=[allowed])
        self.assertEqual(rejected.exception.code, "import_root_not_allowed")
        inside = self._repo("allowed-imports/inside-repo")
        _commit_all(inside)
        info = inspect_allowed_project(inside, allowed_import_roots=[allowed])
        self.assertFalse(info["ownership_conflict"])
        self.assertTrue(info["zero_intrusion_eligible"])
        self.assertEqual(info["allowed_root_scope"], "allowed_import_root")
        registered = self._repo("registered-repo")
        _commit_all(registered)
        explicit = inspect_allowed_project(registered, registered_roots=[registered])
        self.assertEqual(explicit["allowed_root_scope"], "registered_root")
        onboard_external_project(registered, mode="observe", registry_path=self.registry)
        via_registry = inspect_allowed_project(registered, registry_path=self.registry)
        self.assertFalse(via_registry["ownership_conflict"])
        plain = self.root / "plain-non-git"
        plain.mkdir()
        plain_info = inspect_allowed_project(plain, registered_roots=[plain])
        self.assertEqual(plain_info["non_git_state_boundary"],
                         "local_dot_synodx_required")
        self.assertFalse(plain_info["zero_intrusion_eligible"])
        with self.assertRaises(ExternalOnboardingError) as zero:
            onboard_external_project(plain, mode="observe", require_zero_intrusion=True)
        self.assertEqual(zero.exception.code, "non_git_zero_intrusion_unsupported")
        main_repo = self._repo("owner-main")
        _commit_all(main_repo)
        wt = self.root / "owner-wt"
        _git(main_repo, "worktree", "add", "-b", "owner-wt-branch", str(wt))
        self.addCleanup(lambda: subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt)],
            capture_output=True, check=False))
        onboard_external_project(main_repo, mode="observe", registry_path=self.registry)
        conflict = inspect_allowed_project(
            wt, allowed_import_roots=[self.root], registry_path=self.registry)
        self.assertTrue(conflict["ownership_conflict"])
        with self.assertRaises(ExternalOnboardingError) as ownership:
            onboard_external_project(wt, mode="observe", registry_path=self.registry)
        self.assertEqual(ownership.exception.code, "runtime_dir_ownership_conflict")

    def test_import_remote_rejects_unsafe_urls_and_destinations(self):
        allowed = self.root / "remote-allowed"
        parent = allowed / "clones"
        parent.mkdir(parents=True)
        base = dict(dest_parent=parent, allowed_import_roots=[allowed],
                    allowed_remote_hosts=["github.com"],
                    dns_resolver=lambda host, port, **kw: [("93.184.216.34",)])
        cases = (
            ("-oProxyCommand=evil", "option_injection_rejected"),
            ("https://user:pass@github.com/org/repo.git", "url_credentials_rejected"),
            ("https://user@github.com/org/repo.git", "url_credentials_rejected"),
            ("file:///etc/passwd", "remote_scheme_not_allowed"),
            ("http://github.com/org/repo.git", "remote_scheme_not_allowed"),
            ("git://github.com/org/repo.git", "remote_scheme_not_allowed"),
            ("ext::sh -c evil", "option_injection_rejected"),
            ("https://evil.example/org/repo.git", "remote_host_not_allowed"),
            ("https://github.com/org/repo.git extra", "option_injection_rejected"),
        )
        for url, code in cases:
            with self.subTest(url=url):
                with self.assertRaises(ExternalOnboardingError) as caught:
                    import_remote_project(url, **base)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ExternalOnboardingError) as empty_hosts:
            import_remote_project(
                "https://github.com/org/repo.git", dest_parent=parent,
                allowed_import_roots=[allowed], allowed_remote_hosts=[],
                dns_resolver=base["dns_resolver"])
        self.assertEqual(empty_hosts.exception.code, "remote_host_not_allowed")
        http_url = "https://github.com/org/repo.git"
        with self.assertRaises(ExternalOnboardingError) as outside_parent:
            import_remote_project(http_url, dest_parent=self.root / "outside",
                                  allowed_import_roots=[allowed],
                                  allowed_remote_hosts=["github.com"],
                                  dns_resolver=base["dns_resolver"])
        self.assertEqual(outside_parent.exception.code, "import_root_not_allowed")
        existing = parent / "repo"
        existing.mkdir()
        with self.assertRaises(ExternalOnboardingError) as exists:
            import_remote_project(http_url, **base)
        self.assertEqual(exists.exception.code, "import_dest_already_exists")
        for bad_name in ("../escape", "-evil", ".hidden", "a/b", "a\\b"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ExternalOnboardingError) as bad:
                    import_remote_project(http_url, dest_name=bad_name, **base)
                self.assertEqual(bad.exception.code, "invalid_dest_name")

    def test_import_remote_blocks_private_ips_dns_rebinding_and_cleans_failures(self):
        allowed = self.root / "egress-allowed"
        parent = allowed / "clones"
        parent.mkdir(parents=True)
        url = "https://github.com/org/repo.git"
        common = dict(dest_parent=parent, allowed_import_roots=[allowed],
                      allowed_remote_hosts=["github.com"])
        private = lambda host, port, **kw: [("127.0.0.1",)]
        with self.assertRaises(ExternalOnboardingError) as blocked:
            import_remote_project(url, dns_resolver=private, **common)
        self.assertEqual(blocked.exception.code, "remote_private_ip_blocked")
        answers = iter([[("93.184.216.34",)], [("10.0.0.7",)]])
        rebinding = lambda host, port, **kw: next(answers)
        with self.assertRaises(ExternalOnboardingError) as drift:
            import_remote_project(url, dns_resolver=rebinding, **common)
        self.assertEqual(drift.exception.code, "remote_dns_rebinding_blocked")

        def failing_runner(command, **kwargs):
            dest = Path(command[-1])
            dest.mkdir(parents=True)
            (dest / "partial.txt").write_text("partial", encoding="utf-8")
            return subprocess.CompletedProcess(command, 128, "", "fatal: private-token")

        public = lambda host, port, **kw: [("93.184.216.34",)]
        with self.assertRaises(ExternalOnboardingError) as failed:
            import_remote_project(url, dns_resolver=public, runner=failing_runner, **common)
        self.assertEqual(failed.exception.code, "remote_clone_failed")
        self.assertNotIn("private-token", str(failed.exception))
        self.assertFalse((parent / "repo").exists())

        def timeout_runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 1)

        with self.assertRaises(ExternalOnboardingError) as timeout:
            import_remote_project(url, dns_resolver=public, runner=timeout_runner, **common)
        self.assertEqual(timeout.exception.code, "remote_clone_timeout")
        self.assertFalse((parent / "repo").exists())

    def test_import_remote_happy_path_mounts_observe_and_reports_no_credentials(self):
        allowed = self.root / "happy-allowed"
        parent = allowed / "clones"
        parent.mkdir(parents=True)
        calls = []

        def fake_runner(command, **kwargs):
            calls.append((command, kwargs))
            dest = Path(command[-1])
            dest.mkdir(parents=True)
            _init_repo(dest)
            (dest / "README.md").write_text("# imported\n", encoding="utf-8")
            _commit_all(dest)
            return subprocess.CompletedProcess(command, 0, "", "")

        public = lambda host, port, **kw: [("93.184.216.34",)]
        result = import_remote_project(
            "https://github.com/org/demo-repo.git", dest_parent=parent,
            allowed_import_roots=[allowed], allowed_remote_hosts=["github.com"],
            registry_path=self.registry, runner=fake_runner, dns_resolver=public)
        self.assertIs(result["credentials_handled_by_coop"], False)
        self.assertEqual(result["mode"], "observe")
        self.assertEqual(result["onboarding_status"], "created")
        self.assertEqual(result["project_id"], "demo-repo")
        self.assertEqual(result["receipt"]["mode"], "observe")
        self.assertEqual(result["host"], "github.com")
        self.assertEqual(result["pinned_ip"], "93.184.216.34")
        dest = parent / "demo-repo"
        self.assertTrue((dest / ".git").exists())
        self.assertTrue(Path(result["config_path"]).is_file())
        command, kwargs = calls[0]
        self.assertIn("http.followRedirects=false", command)
        self.assertIn("protocol.file.allow=never", command)
        self.assertIn("protocol.ext.allow=never", command)
        self.assertEqual(kwargs["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(kwargs["timeout"], 120)
        registered = {row["project_id"]: row for row in
                      list_registered_projects(registry_path=self.registry)}
        self.assertIn("demo-repo", registered)
        again = inspect_allowed_project(dest, registry_path=self.registry)
        self.assertFalse(again["ownership_conflict"])
