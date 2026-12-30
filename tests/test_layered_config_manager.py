"""Layered configuration merge, preview, and atomic apply."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.policy.config.layered_config_manager import EFFECTIVE_CONFIG_VIEW_SCHEMA, GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, LayeredConfigError, _PRUNE_DELTA_DICT_FIELDS, _prune_project_redundant_overrides, _subvalue_matches_global, apply_config_patch, compute_effective_governance_policy_digest, default_global_config_path, default_project_config_path, load_effective_config, preview_config_patch
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from tests._owner_auth_helper import isolated_owner_key, test_mode_auth


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
    })
    done = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, encoding="utf-8", env=env)
    return done.stdout


def _porcelain(repo: Path) -> str:
    return _git(repo, "status", "--porcelain").strip()


def _profile(profile, family, pool, audit=False) -> dict:
    if audit:
        permission, evidence, tier, model = (
            "readonly_zero_shell_zero_write", "verified_readonly_invocation", "tier_s1", "audit-model")
    else:
        permission, evidence, tier, model = (
            "verified_isolated_worktree_write", "verified_isolated_write", "tier_e1", "exec-model")
    return {
        "profile_id": profile, "runtime_id": "runtime-a", "model_id": model,
        "permission_set_id": permission, "origin_family": family, "backend_pool_id": pool,
        "tier": tier, "evidence_tier": evidence, "handshake_passed": True, "available": True,
        "quota_exhausted": False, "expires_at": 100, "credit_multiplier": 0.2,
    }


def _candidates() -> list:
    rows = [
        _profile("a-beta", "family-b", "pool-beta"),
        _profile("b-other", "family-o", "pool-other"),
        _profile("c-alpha", "family-aa", "pool-alpha"),
        _profile("d-alpha", "family-ab", "pool-alpha"),
    ]
    for index, family in enumerate(("family-r", "family-q", "family-s")):
        rows.append(_profile("audit-{0}".format(index), family, "pool-audit", True))
    return rows


class LayeredConfigManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sample-repo"
        self.root.mkdir()
        self.home = Path(self._tmp.name) / "home"
        self.global_path = self.home / ".synodx" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"
        self._key_ctx = isolated_owner_key(Path(self._tmp.name))
        self.owner_key_path = self._key_ctx.__enter__()

    def tearDown(self):
        self._key_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def _load(self, project_path=None):
        return load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=project_path or self.project_path)

    def _preview(self, patch, **kwargs):
        return preview_config_patch(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def _apply(self, patch, **kwargs):
        return apply_config_patch(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def _seed(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA, "pool_gates": {
                "pool-alpha": True, "pool-beta": {"enabled": True, "reason": "keep"}},
            "pool_usage_weights": {"pool-alpha": 1.5, "pool-beta": 1},
            "dashboard_port": 9000,
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "mode": "active",
            "mode_authorization": test_mode_auth(self.root, "sample-repo", key_path=self.owner_key_path),
            "pool_gates": {"pool-beta": False},
            "pool_usage_weights": {"pool-beta": 3, "pool-gamma": 2},
            "gate_commands": [["python", "-m", "unittest"]],
            "protected_paths": ["coordination/keep.txt"],
        })

    def test_path_resolution_and_defaults(self):
        self.assertEqual(default_global_config_path(self.home), self.global_path)
        nested = self.root / "nested"
        nested.mkdir()
        syn_cfg = nested / ".synodx" / "project-config.json"
        coord = nested / "coordination" / "project-config.json"
        self.assertEqual(default_project_config_path(nested), syn_cfg)
        _write(coord, {"mode": "observe"})
        self.assertEqual(default_project_config_path(nested), coord)
        _write(syn_cfg, {"mode": "observe"})
        self.assertEqual(default_project_config_path(nested), syn_cfg)
        git_nested = self.root / "git-nested"
        (git_nested / ".git").mkdir(parents=True)
        git_coord = git_nested / "coordination" / "project-config.json"
        git_obs = git_nested / ".git" / "synodx" / "project-config.json"
        _write(git_coord, {"mode": "active"})
        self.assertEqual(default_project_config_path(git_nested), git_obs)
        view = self._load()
        self.assertEqual(view["schema"], EFFECTIVE_CONFIG_VIEW_SCHEMA)
        self.assertEqual(view["effective"]["project_id"], "sample-repo")
        self.assertEqual(view["provenance"]["mode"], "default")
        self.assertIsNone(view["project_sha256"])
        self.assertEqual(view["project_root"], str(self.root.resolve()))

    def test_three_layer_merge_and_dict_keys(self):
        self._seed()
        view = self._load()
        gates = view["effective"]["pool_gates"]
        weights = view["effective"]["pool_usage_weights"]
        self.assertTrue(gates["pool-alpha"]["enabled"])
        self.assertFalse(gates["pool-beta"]["enabled"])
        self.assertEqual(gates["pool-beta"]["reason"], None)
        self.assertEqual(weights, {"pool-alpha": 1.5, "pool-beta": 3.0, "pool-gamma": 2.0})
        self.assertEqual(view["provenance"]["pool_gates"], "project")
        self.assertEqual(view["provenance"]["pool_usage_weights"], "project")
        self.assertEqual(view["provenance"]["dashboard_port"], "global")
        self.assertEqual(view["provenance"]["mode"], "project")
        self.assertEqual(view["provenance"]["enforce_pool_gates"], "default")
        self.assertEqual(view["effective"]["mode"], "active")
        self.assertEqual(view["effective"]["ranking_preference"], "capability_first")
        self.assertEqual(view["effective"]["dashboard_port"], 9000)
        self.assertEqual(view["effective"]["gate_commands"], [["python", "-m", "unittest"]])
        self.assertEqual(view["effective"]["protected_paths"], ["coordination/keep.txt"])
        self.assertEqual(len(view["effective_digest"]), 64)
        self.assertEqual(len(view["global_sha256"]), 64)
        self.assertEqual(view["selection_policy"]["schema"], "user-model-selection-policy/1")

    def test_none_patch_reverts_provenance(self):
        self._seed()
        before = self.project_path.read_bytes()
        preview = self._preview({"mode": None})
        self.assertEqual(self.project_path.read_bytes(), before)
        sources = {row["field"]: row["new_source"] for row in preview["changed_fields"]}
        self.assertEqual(sources["mode"], "default")
        self.assertEqual(preview["next_effective"]["mode"], "observe")
        # dashboard_port is host-only; its None-revert belongs to the global layer
        global_preview = self._preview({"dashboard_port": None}, target_scope="global")
        self.assertEqual(global_preview["next_effective"]["dashboard_port"], 8765)
        self.assertEqual(global_preview["next_provenance"]["dashboard_port"], "default")
        dropped = self._preview({"pool_usage_weights": {"pool-beta": None, "pool-gamma": None}})
        self.assertEqual(dropped["next_effective"]["pool_usage_weights"], {"pool-alpha": 1.5, "pool-beta": 1.0})
        self.assertEqual(dropped["next_provenance"]["pool_usage_weights"], "global")
        applied = self._apply({"mode": None}, expected_sha256=self._load()["project_sha256"])
        self.assertEqual(applied["effective_config"]["effective"]["mode"], "observe")
        self.assertEqual(applied["effective_config"]["provenance"]["mode"], "default")
        self.assertEqual(applied["effective_config"]["effective"]["dashboard_port"], 9000)

    def test_preview_weight_shift_and_audit_hold(self):
        rows = _candidates()
        low = self._preview({"pool_usage_weights": {"pool-alpha": 1}}, candidates=rows)
        high = self._preview({"pool_usage_weights": {"pool-alpha": 8}}, candidates=rows)
        low_pool = low["allocation_preview"]["allocation"]["exec_assignments"]["EXEC-E1"]["backend_pool_id"]
        high_pool = high["allocation_preview"]["allocation"]["exec_assignments"]["EXEC-E1"]["backend_pool_id"]
        self.assertTrue(low["allocation_preview"]["ok"])
        self.assertEqual(low_pool, "pool-beta")
        self.assertEqual(high_pool, "pool-alpha")
        self.assertEqual(low["in_flight_policy"], "existing_attempts_keep_pinned_version")
        held = self._preview({"pool_gates": {"pool-audit": False}}, candidates=rows)
        self.assertFalse(held["allocation_preview"]["ok"])
        self.assertIsNone(held["allocation_preview"]["allocation"])
        self.assertEqual(held["allocation_preview"]["hold_reason"], "insufficient_cross_family_audit_pool")
        self.assertFalse(self.project_path.exists())
        self.assertFalse(self.global_path.exists())

    def test_cas_conflict_and_wal_persistence(self):
        with self.assertRaises(LayeredConfigError) as stale:
            self._apply({"mode": "active"}, expected_sha256="ab" * 32)
        self.assertEqual(stale.exception.code, "config_cas_conflict")
        self.assertFalse(self.project_path.exists())
        proof = test_mode_auth(self.root, "sample-repo", key_path=self.owner_key_path)
        first = self._apply({"mode": "active"}, expected_sha256=None, owner_proof=proof)
        digest = hashlib.sha256(self.project_path.read_bytes()).hexdigest()
        self.assertEqual(first["applied_sha256"], digest)
        self.assertEqual(first["effective_config"]["effective"]["mode"], "active")
        journal = self.root / "coordination" / ".runtime" / "config_wal" / "intents.json"
        intents = json.loads(journal.read_text(encoding="utf-8"))
        self.assertTrue(any(item.get("status") == "committed" for item in intents.values()))
        with self.assertRaises(LayeredConfigError) as conflict:
            self._apply({"ranking_preference": "cost_first"}, expected_sha256="0" * 64)
        self.assertEqual(conflict.exception.code, "config_cas_conflict")
        self.assertEqual(self._load()["effective"]["ranking_preference"], "capability_first")
        second = self._apply({"ranking_preference": "cost_first"}, expected_sha256=digest)
        self.assertEqual(second["previous_sha256"], digest)
        self.assertEqual(second["effective_config"]["effective"]["ranking_preference"], "cost_first")
        self.assertEqual(second["effective_config"]["effective"]["mode"], "active")
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema"], PROJECT_COOP_CONFIG_SCHEMA)

    def test_global_scope_uses_replace_outside_root(self):
        result = self._apply(
            {"dashboard_port": 9100}, target_scope="global", expected_sha256=None)
        self.assertTrue(self.global_path.is_file())
        self.assertEqual(result["effective_config"]["provenance"]["dashboard_port"], "global")
        self.assertFalse((self.root / "coordination" / ".runtime" / "config_wal").exists())
        body = json.loads(self.global_path.read_text(encoding="utf-8"))
        self.assertEqual(body["schema"], GLOBAL_USER_CONFIG_SCHEMA)
        self.assertEqual(body["dashboard_port"], 9100)
        self.assertNotIn("ranking_preference", body)

    def test_evidence_policy_registration_and_round_trip(self):
        self._seed()
        view = self._load()
        self.assertEqual(view["effective"]["capability_evidence_policy"], {
            "ttl_seconds": None, "refresh_sec": None, "failure_invalidation": None,
            "family_keep_per_tier": None, "enforce_exec_le_audit": None,
            "passive_renewal": None, "change_driven_reprobe": None})
        self.assertEqual(view["provenance"]["capability_evidence_policy"], "default")
        patch = {"capability_evidence_policy": {
            "ttl_seconds": 600, "refresh_sec": 300, "enforce_exec_le_audit": False}}
        preview = self._preview(patch)
        self.assertEqual(preview["next_effective"]["capability_evidence_policy"], {
            "ttl_seconds": 600, "refresh_sec": 300, "failure_invalidation": None,
            "family_keep_per_tier": None, "enforce_exec_le_audit": False,
            "passive_renewal": None, "change_driven_reprobe": None})
        self.assertEqual(preview["next_provenance"]["capability_evidence_policy"],
                         "project")
        applied = self._apply(patch, expected_sha256=self._load()["project_sha256"])
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["capability_evidence_policy"],
                         {"ttl_seconds": 600, "refresh_sec": 300,
                          "enforce_exec_le_audit": False})
        effective = applied["effective_config"]["effective"]
        self.assertEqual(effective["capability_evidence_policy"]["ttl_seconds"], 600)
        for patch_value, code in (({"ttl_seconds": -1}, "evidence_policy_invalid"),
                                  ({"refresh_sec": 0}, "evidence_policy_invalid"),
                                  ({"unknown_field": 1}, "evidence_policy_invalid"),
                                  ({"failure_invalidation": {"bogus": []}},
                                   "evidence_policy_invalid")):
            with self.subTest(code=code, patch=patch_value):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview({"capability_evidence_policy": patch_value})
                self.assertEqual(caught.exception.code, code)

    def test_evidence_policy_new_bool_fields_round_trip_and_validation(self):
        self._seed()
        failure_rules = {
            "error_codes": ["executor_timeout"],
            "stderr_patterns": ["unauthorized"],
            "case_insensitive": True,
            "invalidate_on_nonzero_exit": False,
            "invalidate_on_semantic_error": True,
        }
        patch = {"capability_evidence_policy": {
            "ttl_seconds": 900,
            "failure_invalidation": failure_rules,
            "passive_renewal": False,
            "change_driven_reprobe": False,
        }}
        normalized_rules = {
            "error_codes": ("executor_timeout",),
            "stderr_patterns": ("unauthorized",),
            "case_insensitive": True,
            "invalidate_on_nonzero_exit": False,
            "invalidate_on_semantic_error": True,
        }
        preview = self._preview(patch)
        effective = preview["next_effective"]["capability_evidence_policy"]
        self.assertIs(effective["passive_renewal"], False)
        self.assertIs(effective["change_driven_reprobe"], False)
        self.assertEqual(effective["failure_invalidation"], normalized_rules)
        applied = self._apply(patch, expected_sha256=self._load()["project_sha256"])
        effective = applied["effective_config"]["effective"]["capability_evidence_policy"]
        self.assertIs(effective["passive_renewal"], False)
        self.assertIs(effective["change_driven_reprobe"], False)
        self.assertEqual(effective["failure_invalidation"], normalized_rules)
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["capability_evidence_policy"]["failure_invalidation"],
                         failure_rules)
        self.assertIs(saved["capability_evidence_policy"]["passive_renewal"], False)
        self.assertIs(saved["capability_evidence_policy"]["change_driven_reprobe"], False)
        bad_patches = (
            {"passive_renewal": "yes"},
            {"passive_renewal": 1},
            {"change_driven_reprobe": 0},
            {"change_driven_reprobe": "true"},
            {"failure_invalidation": {"case_insensitive": "yes"}},
            {"failure_invalidation": {"invalidate_on_nonzero_exit": 1}},
            {"failure_invalidation": {"invalidate_on_semantic_error": 1}},
            {"failure_invalidation": {"error_codes": ["ok"],
                                      "unknown_rule": True}},
        )
        for patch_value in bad_patches:
            with self.subTest(patch=patch_value):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview({"capability_evidence_policy": patch_value})
                self.assertEqual(caught.exception.code, "evidence_policy_invalid")

    def test_require_plan_review_validation_and_governance_digest(self):
        self._seed()
        effective = self._load()["effective"]
        self.assertIs(effective["require_plan_review"], False)
        base_digest = compute_effective_governance_policy_digest(effective)
        old_payload = {
            "pool_gates": effective["pool_gates"],
            "default_pool_enabled": effective["default_pool_enabled"],
            "enforce_pool_gates": effective["enforce_pool_gates"],
            "quorum_min_reviewers": effective["quorum_min_reviewers"],
            "quorum_min_supervisors": effective["quorum_min_supervisors"],
            "allowed_audit_granularities": effective["allowed_audit_granularities"],
            "allow_manual_audit_receipts": effective["allow_manual_audit_receipts"],
            "audit_role_min_tiers": dict(sorted(effective["audit_role_min_tiers"].items())),
        }
        canonical = json.dumps(
            old_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(
            base_digest, hashlib.sha256(canonical.encode("utf-8")).hexdigest())
        false_preview = self._preview({"require_plan_review": False})
        self.assertEqual(
            compute_effective_governance_policy_digest(false_preview["next_effective"]),
            base_digest)
        true_preview = self._preview({"require_plan_review": True})
        self.assertIs(true_preview["next_effective"]["require_plan_review"], True)
        self.assertNotEqual(
            compute_effective_governance_policy_digest(true_preview["next_effective"]),
            base_digest)
        for value in ("yes", 1, 0, []):
            with self.subTest(value=value):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview({"require_plan_review": value})
                self.assertEqual(caught.exception.code, "require_plan_review_invalid")
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "require_plan_review": "yes"})
        with self.assertRaises(LayeredConfigError) as loaded:
            self._load()
        self.assertEqual(loaded.exception.code, "require_plan_review_invalid")

    def test_fail_closed_rejections(self):
        cases = (
            ({"not_a_field": 1}, "unknown_config_field"),
            ({"audit_role_min_tiers": {"SUP": "tier_s2"}}, "auditor_capability_floor_violation"),
            ({"gate_commands": "python -m unittest"}, "gate_commands_invalid"),
            ({"gate_commands": ["python", "-m"]}, "gate_commands_invalid"),
            ({"gate_commands": [[]]}, "gate_commands_invalid"),
            ({"protected_paths": ["../secret"]}, "protected_paths_invalid"),
            ({"protected_paths": ["C:/secret"]}, "protected_paths_invalid"),
        )
        for patch, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview(patch)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(LayeredConfigError) as empty:
            self._preview({})
        self.assertEqual(empty.exception.code, "empty_config_patch")
        with self.assertRaises(LayeredConfigError) as scope:
            self._preview({"mode": "active"}, target_scope="user")
        self.assertEqual(scope.exception.code, "invalid_target_scope")
        self.assertFalse(self.project_path.exists())

    def test_observe_mode_config_apply_preserves_clean_git_status(self):
        repo = Path(self._tmp.name) / "observe-repo"
        repo.mkdir()
        _git(repo, "init")
        (repo / "README.md").write_text("sample\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        self.assertEqual(_porcelain(repo), "")
        cfg = repo / ".git" / "synodx" / "project-config.json"
        _write(cfg, {"pool_usage_weights": {"pool-alpha": 1.0}})
        applied = apply_config_patch(
            repo, {"pool_usage_weights": {"pool-alpha": 6.0}}, require_cas=False,
            global_config_path=self.global_path)
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved["pool_usage_weights"]["pool-alpha"], 6.0)
        effective = applied["effective_config"]["effective"]["pool_usage_weights"]
        self.assertEqual(effective["pool-alpha"], 6.0)
        self.assertEqual(_porcelain(repo), "")
        self.assertFalse((repo / "coordination" / ".runtime" / "config_wal").exists())

    def test_linked_worktree_resolves_main_repo_project_config(self):
        repo = Path(self._tmp.name) / "main-repo"
        wt = Path(self._tmp.name) / "linked-wt"
        repo.mkdir()
        _git(repo, "init")
        (repo / "README.md").write_text("sample\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        _git(repo, "worktree", "add", "-b", "wt-branch", str(wt))
        try:
            cfg = repo / ".git" / "synodx" / "project-config.json"
            _write(cfg, {
                "schema": PROJECT_COOP_CONFIG_SCHEMA,
                "mode": "active",
                "mode_authorization": test_mode_auth(wt, wt.name, key_path=self.owner_key_path),
                "pool_usage_weights": {"pool-alpha": 4.0},
            })
            self.assertEqual(default_project_config_path(wt), cfg.resolve())
            view = load_effective_config(wt, global_config_path=self.global_path)
            self.assertEqual(Path(view["project_path"]), cfg.resolve())
            self.assertTrue(view["project_exists"])
            self.assertEqual(view["effective"]["mode"], "active")
            self.assertEqual(view["effective"]["pool_usage_weights"], {"pool-alpha": 4.0})
            self.assertEqual(view["provenance"]["mode"], "project")
            self.assertEqual(_porcelain(repo), "")
            self.assertEqual(_porcelain(wt), "")
        finally:
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                check=False, capture_output=True, text=True, encoding="utf-8")

    def test_unified_global_denylist_inheritance(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "exclude_models": ["global-ban"],
            "pool_exclude_models": {
                "pool-a": ["m-ban-1"],
                "pool-b": ["m-ban-2"],
            },
            "pool_gates": {"pool-a": True, "pool-b": True},
            "pool_usage_weights": {"pool-a": 1.0, "pool-b": 2.0},
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "exclude_models": [],
            "pool_exclude_models": {"pool-a": ["m-proj-only"]},
            "pool_gates": {"pool-b": False},
            "pool_usage_weights": {"pool-a": 5.0},
        })
        view = self._load()
        eff = view["effective"]
        self.assertEqual(eff["exclude_models"], ["global-ban"])
        self.assertEqual(eff["pool_exclude_models"], {
            "pool-a": ["m-ban-1", "m-proj-only"],
            "pool-b": ["m-ban-2"],
        })
        self.assertTrue(eff["pool_gates"]["pool-a"]["enabled"])
        self.assertFalse(eff["pool_gates"]["pool-b"]["enabled"])
        self.assertEqual(eff["pool_usage_weights"], {"pool-a": 5.0, "pool-b": 2.0})
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "exclude_models": [" global-ban ", "proj-ban", "proj-ban"],
            "pool_exclude_models": {" pool-a ": [" m-ban-1 ", "m-proj-only"]},
        })
        deduped = self._load()["effective"]
        self.assertEqual(deduped["exclude_models"], ["global-ban", "proj-ban"])
        self.assertEqual(deduped["pool_exclude_models"], {
            "pool-a": ["m-ban-1", "m-proj-only"],
            "pool-b": ["m-ban-2"],
        })

    def test_invalid_project_denylists_fail_closed(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "exclude_models": ["global-ban"],
            "pool_exclude_models": {"pool-a": ["m-ban-1"]},
        })
        cases = (
            ({"exclude_models": "bad"}, "exclude_models_invalid"),
            ({"pool_exclude_models": {"pool-a": "bad"}}, "pool_exclude_models_invalid"),
        )
        for payload, code in cases:
            with self.subTest(code=code):
                _write(self.project_path, {
                    "schema": PROJECT_COOP_CONFIG_SCHEMA,
                    **payload,
                })
                with self.assertRaises(LayeredConfigError) as caught:
                    self._load()
                self.assertEqual(caught.exception.code, code)

    def test_invalid_global_denylists_fail_closed(self):
        cases = (
            ({"exclude_models": "banned"}, {"exclude_models": []}, "exclude_models_invalid"),
            ({"exclude_models": None}, {"exclude_models": []}, "exclude_models_invalid"),
            ({"pool_exclude_models": {"pool-a": "banned"}},
             {"pool_exclude_models": {"pool-a": []}}, "pool_exclude_models_invalid"),
            ({"pool_exclude_models": {"pool-a": "banned"}},
             {"pool_exclude_models": {" pool-a ": []}}, "pool_exclude_models_invalid"),
            ({"pool_exclude_models": "banned"},
             {"pool_exclude_models": {"pool-a": []}}, "pool_exclude_models_invalid"),
            ({"pool_exclude_models": None},
             {"pool_exclude_models": {"pool-a": []}}, "pool_exclude_models_invalid"),
            ({"pool_exclude_models": {"pool-a": None}},
             {"pool_exclude_models": {"pool-a": []}}, "pool_exclude_models_invalid"),
        )
        for global_payload, project_payload, code in cases:
            with self.subTest(code=code, global_payload=global_payload,
                              project_payload=project_payload):
                _write(self.global_path, {
                    "schema": GLOBAL_USER_CONFIG_SCHEMA,
                    **global_payload,
                })
                _write(self.project_path, {
                    "schema": PROJECT_COOP_CONFIG_SCHEMA,
                    **project_payload,
                })
                with self.assertRaises(LayeredConfigError) as caught:
                    self._load()
                self.assertEqual(caught.exception.code, code)

    def test_apply_prunes_redundant_project_overrides_and_propagates_global(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {
                "pool-alpha": True,
                "pool-beta": {"enabled": True, "reason": "global-note"},
            },
            "pool_usage_weights": {"pool-alpha": 2.0, "pool-beta": 1.5},
            "pool_concurrency_limits": {"pool-alpha": 2},
            "model_credit_multipliers": {"model-a": 0.5},
        })
        patch = {
            "mode": "observe",
            "pool_gates": {
                "pool-alpha": {"enabled": True},
                "pool-beta": False,
                "pool-only": True,
            },
            "pool_usage_weights": {
                "pool-alpha": 2,
                "pool-beta": 3.0,
                "pool-only": 4,
            },
            "model_credit_multipliers": {"model-a": 0.5},
        }
        preview = self._preview(patch)
        applied = self._apply(patch, expected_sha256=self._load()["project_sha256"])
        reloaded = applied["effective_config"]
        self.assertEqual(preview["next_provenance"], reloaded["provenance"])
        self.assertEqual(preview["next_effective_digest"], reloaded["effective_digest"])
        self.assertEqual(reloaded["provenance"]["pool_concurrency_limits"], "global")
        self.assertEqual(reloaded["provenance"]["model_credit_multipliers"], "global")
        self.assertEqual(reloaded["provenance"]["pool_gates"], "project")
        self.assertEqual(reloaded["provenance"]["pool_usage_weights"], "project")
        self.assertEqual(reloaded["provenance"]["mode"], "project")
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["mode"], "observe")
        self.assertEqual(saved["pool_gates"], {"pool-beta": False, "pool-only": True})
        self.assertEqual(saved["pool_usage_weights"], {"pool-beta": 3.0, "pool-only": 4})
        self.assertNotIn("pool_concurrency_limits", saved)
        self.assertNotIn("model_credit_multipliers", saved)
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {
                "pool-alpha": False,
                "pool-beta": {"enabled": True, "reason": "global-note"},
            },
            "pool_usage_weights": {"pool-alpha": 7.0, "pool-beta": 1.5},
            "pool_concurrency_limits": {"pool-alpha": 5},
            "model_credit_multipliers": {"model-a": 0.9},
        })
        after = self._load()["effective"]
        self.assertFalse(after["pool_gates"]["pool-alpha"]["enabled"])
        self.assertFalse(after["pool_gates"]["pool-beta"]["enabled"])
        self.assertTrue(after["pool_gates"]["pool-only"]["enabled"])
        self.assertEqual(
            after["pool_usage_weights"],
            {"pool-alpha": 7.0, "pool-beta": 3.0, "pool-only": 4.0},
        )
        self.assertEqual(after["pool_concurrency_limits"], {"pool-alpha": 5})
        self.assertEqual(after["model_credit_multipliers"], {"model-a": 0.9})

    def test_revert_subkeys_to_global_agrees_between_preview_and_apply(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {"pool-alpha": True},
            "pool_usage_weights": {"pool-alpha": 2.0},
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "mode": "active",
            "mode_authorization": test_mode_auth(self.root, "sample-repo", key_path=self.owner_key_path),
            "pool_gates": {"pool-alpha": False},
            "pool_usage_weights": {"pool-alpha": 5.0},
        })
        patch = {
            "pool_gates": {"pool-alpha": {"enabled": True, "reason": None}},
            "pool_usage_weights": {"pool-alpha": 2},
        }
        preview = self._preview(patch)
        applied = self._apply(patch, expected_sha256=self._load()["project_sha256"])
        reloaded = applied["effective_config"]
        self.assertEqual(preview["next_provenance"]["pool_gates"], "global")
        self.assertEqual(preview["next_provenance"]["pool_usage_weights"], "global")
        self.assertEqual(preview["next_provenance"], reloaded["provenance"])
        self.assertEqual(preview["next_effective_digest"], reloaded["effective_digest"])
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertNotIn("pool_gates", saved)
        self.assertNotIn("pool_usage_weights", saved)
        self.assertEqual(saved["mode"], "active")

    def test_prune_helpers_and_fail_closed_edge_cases(self):
        self.assertEqual(
            _PRUNE_DELTA_DICT_FIELDS,
            ("pool_gates", "pool_usage_weights", "pool_concurrency_limits",
             "model_credit_multipliers", "model_tier_overrides", "pool_preferred_models"),
        )
        self.assertTrue(_subvalue_matches_global("pool_gates", True, {"enabled": True}))
        self.assertTrue(_subvalue_matches_global("pool_gates", {"enabled": True, "reason": ""}, True))
        self.assertFalse(_subvalue_matches_global("pool_gates", {"enabled": True, "reason": "local"}, True))
        self.assertFalse(_subvalue_matches_global("pool_gates", True, {"enabled": True, "reason": "global"}))
        self.assertFalse(_subvalue_matches_global("pool_gates", {"enabled": 1}, True))
        self.assertFalse(_subvalue_matches_global("pool_gates", {"enabled": True, "extra": 1}, True))
        self.assertFalse(_subvalue_matches_global("pool_gates", {"enabled": True, "reason": 123}, True))
        self.assertTrue(_subvalue_matches_global("pool_usage_weights", 2, 2.0))
        self.assertTrue(_subvalue_matches_global("model_credit_multipliers", 0, 0.0))
        self.assertFalse(_subvalue_matches_global("pool_usage_weights", True, 1))
        self.assertFalse(_subvalue_matches_global("model_credit_multipliers", 1, True))
        self.assertFalse(_subvalue_matches_global("pool_usage_weights", 1, 1.5))
        self.assertTrue(_subvalue_matches_global("pool_concurrency_limits", 2, 2))
        self.assertFalse(_subvalue_matches_global("pool_concurrency_limits", True, 1))
        self.assertFalse(_subvalue_matches_global("pool_concurrency_limits", 1.0, 1))
        self.assertTrue(_subvalue_matches_global("model_tier_overrides", "tier_e1", "tier_e1"))
        self.assertTrue(_subvalue_matches_global("pool_preferred_models", ["m1"], ["m1"]))
        self.assertFalse(_subvalue_matches_global("pool_preferred_models", ["m1"], ["m2"]))
        protected = {
            "exclude_models": ["m-ban"],
            "pool_exclude_models": {"pool-a": ["m-ban"]},
            "project_id": "sample",
            "mode": "observe",
            "gate_commands": [["python", "-m", "unittest"]],
            "protected_paths": ["coordination/keep.txt"],
            "swimlanes": [{"id": "s1"}],
            "workflow_stages": ["dev"],
            "quorum_min_reviewers": 3,
            "quorum_min_supervisors": 2,
            "runtime_gc_policy": {"enabled": True},
        }
        proj = {
            **protected,
            "model_tier_overrides": {"m1": "tier_e1", "m2": "tier_e2"},
            "pool_preferred_models": {"pool-a": ["m1"]},
        }
        glob = {
            **protected,
            "model_tier_overrides": {"m1": "tier_e1"},
            "pool_preferred_models": {"pool-a": ["m1"]},
        }
        pruned = _prune_project_redundant_overrides(proj, glob)
        self.assertEqual(pruned, {**protected, "model_tier_overrides": {"m2": "tier_e2"}})
        self.assertIn("pool_preferred_models", proj)
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {"pool-alpha": True},
            "pool_usage_weights": {"pool-alpha": 1},
            "pool_concurrency_limits": {"pool-alpha": 1},
        })
        for bad_patch, code in (
            ({"pool_concurrency_limits": {"pool-alpha": True}}, "pool_concurrency_limits_invalid"),
            ({"pool_concurrency_limits": {"pool-alpha": 1.0}}, "pool_concurrency_limits_invalid"),
        ):
            with self.subTest(bad_patch=bad_patch):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview(bad_patch, target_scope="global")
                self.assertEqual(caught.exception.code, code)
        for bad_patch, code in (
            ({"pool_usage_weights": {"pool-alpha": True}}, None),
            ({"pool_gates": {"pool-alpha": {"enabled": True, "extra": 1}}}, None),
        ):
            with self.subTest(bad_patch=bad_patch):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview(bad_patch)
                if code is not None:
                    self.assertEqual(caught.exception.code, code)

    def test_invalid_pool_gate_patch_fails_closed_before_delta_pruning(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {"p": True},
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "pool_gates": {"p": False},
        })
        before = self.project_path.read_bytes()
        for bad_value in ({}, {"enabled": True, "extra": 1}):
            patch = {"pool_gates": {"p": bad_value}}
            for operation in (self._preview, self._apply):
                with self.subTest(bad_value=bad_value, operation=operation.__name__):
                    with self.assertRaises(LayeredConfigError) as caught:
                        operation(patch)
                    self.assertEqual(caught.exception.code, "pool_gates_invalid")
                    self.assertEqual(self.project_path.read_bytes(), before)
        self.assertEqual(
            self._load()["effective"]["pool_gates"]["p"],
            {"enabled": False, "reason": None})

    def test_plugin_and_security_config_validation_and_normalization(self):
        allowed_root = self.root / "imports"
        allowed_root.mkdir()
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "allowed_import_roots": [str(allowed_root), str(allowed_root)],
            "allowed_remote_hosts": ["Example.COM", "example.com"],
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "enabled_plugins": ["alpha.plugin", "alpha.plugin", "beta-2"],
            "plugin_configs": {"alpha.plugin": {"limit": 3}},
        })
        effective = self._load()["effective"]
        self.assertEqual(effective["enabled_plugins"], ["alpha.plugin", "beta-2"])
        self.assertEqual(effective["plugin_configs"], {"alpha.plugin": {"limit": 3}})
        self.assertEqual(effective["allowed_import_roots"], [str(allowed_root.resolve())])
        self.assertEqual(effective["allowed_remote_hosts"], ["example.com"])
        bad_patches = (
            ({"enabled_plugins": ["BadUpper"]}, "project", "enabled_plugins_invalid"),
            ({"enabled_plugins": ["../escape"]}, "project", "enabled_plugins_invalid"),
            ({"plugin_configs": {"alpha": ["not", "dict"]}}, "project", "plugin_configs_invalid"),
            ({"plugin_configs": {"alpha": {"bad": {1, 2}}}}, "project", "plugin_configs_invalid"),
            ({"allowed_import_roots": ["relative/path"]}, "global", "allowed_import_roots_invalid"),
            ({"allowed_remote_hosts": ["https://example.com"]}, "global", "allowed_remote_hosts_invalid"),
            ({"allowed_remote_hosts": ["user@example.com"]}, "global", "allowed_remote_hosts_invalid"),
        )
        for patch, scope, code in bad_patches:
            with self.subTest(patch=patch, scope=scope):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._apply(patch, target_scope=scope)
                self.assertEqual(caught.exception.code, code)

    def test_global_only_security_fields_reject_project_scope(self):
        allowed_root = self.root / "global-imports"
        allowed_root.mkdir()
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "allowed_import_roots": [str(allowed_root)],
            "allowed_remote_hosts": ["github.com"],
        })
        project = self.root / "evil-imports"
        project.mkdir()
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "mode": "observe",
            "allowed_import_roots": [str(project)],
            "allowed_remote_hosts": ["evil.example"],
        })
        before = self.project_path.read_bytes()
        with self.assertRaises(LayeredConfigError) as caught:
            self._load()
        self.assertEqual(caught.exception.code, "global_only_field_in_project_config")
        for field, value in (("allowed_import_roots", [str(project)]),
                             ("allowed_remote_hosts", ["evil.example"])):
            for operation in (self._preview, self._apply):
                with self.subTest(field=field, operation=operation.__name__):
                    with self.assertRaises(LayeredConfigError) as op_caught:
                        operation({field: value})
                    self.assertEqual(op_caught.exception.code, "global_only_field_in_project_config")
        self.assertEqual(self.project_path.read_bytes(), before)

    def test_bidirectional_scoping_and_host_only_tighten(self):
        from synodx.policy.config.layered_config_manager import GLOBAL_ONLY_CONFIG_FIELDS, PROJECT_ONLY_CONFIG_FIELDS
        self.assertIn("ranking_preference", PROJECT_ONLY_CONFIG_FIELDS)
        self.assertIn("advisory_seats_enabled", PROJECT_ONLY_CONFIG_FIELDS)
        self.assertIn("dashboard_port", GLOBAL_ONLY_CONFIG_FIELDS)

        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "ranking_preference": "cost_first",
        })
        with self.assertRaises(LayeredConfigError) as caught:
            self._load()
        self.assertEqual(caught.exception.code, "project_only_field_in_global_config")

        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {"pool-a": {"enabled": False, "reason": "host_ban"}},
            "exclude_models": ["m-host"],
        })
        with self.assertRaises(LayeredConfigError) as patch_err:
            self._apply({"ranking_preference": "cost_first"}, target_scope="global")
        self.assertEqual(patch_err.exception.code, "project_only_field_in_global_config")

        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "pool_gates": {"pool-a": {"enabled": True}},
            "exclude_models": ["m-proj"],
        })
        eff = self._load()["effective"]
        self.assertFalse(eff["pool_gates"]["pool-a"]["enabled"])
        self.assertEqual(eff["exclude_models"], ["m-host", "m-proj"])

    def test_host_banned_pool_not_relaxed_by_project_enforce_flag(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_gates": {"testpool": False},
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "enforce_pool_gates": False,
        })
        view = self._load()
        eff = view["effective"]
        self.assertIs(eff["enforce_pool_gates"], True)
        self.assertEqual(view["provenance"]["enforce_pool_gates"], "default")
        verdict = evaluate_pool_gate("testpool", eff)
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["gate_status"], "blocked_by_pool_gate")

    def test_host_default_pool_disabled_not_relaxed_by_project(self):
        _write(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "default_pool_enabled": False,
        })
        _write(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "default_pool_enabled": True,
            "enforce_pool_gates": False,
        })
        view = self._load()
        eff = view["effective"]
        self.assertIs(eff["default_pool_enabled"], False)
        self.assertIs(eff["enforce_pool_gates"], True)
        self.assertEqual(view["provenance"]["default_pool_enabled"], "global")
        self.assertFalse(evaluate_pool_gate("testpool", eff)["allowed"])

    def test_advisory_and_shortage_fields_validation_and_digest_compat(self):
        from synodx.policy.config.layered_config_manager import resolve_advisory_and_shortage_policy
        base_eff = self._load()["effective"]
        legacy_dict = {
            k: v for k, v in base_eff.items()
            if k not in {
                "plan_cross_review_mode",
                "audit_quorum_shortage_strategy",
                "quorum_shortage_min_reviewers",
                "quorum_shortage_min_supervisors",
                "degraded_audit_fallback_tiers",
                "advisory_seats_enabled",
                "advisory_seat_count",
            }
        }
        self.assertEqual(
            compute_effective_governance_policy_digest(base_eff),
            compute_effective_governance_policy_digest(legacy_dict),
        )
        self.assertEqual(
            resolve_advisory_and_shortage_policy(base_eff),
            {
                "audit_quorum_shortage_strategy": "strict_hold",
                "quorum_shortage_min_reviewers": 1,
                "quorum_shortage_min_supervisors": 1,
                "degraded_audit_fallback_tiers": ["tier_s2"],
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
                "shortage_advisory_allowed": False,
            },
        )
        disabled_prev = self._preview({
            "advisory_seats_enabled": False,
            "advisory_seat_count": 0,
        })
        disabled_eff = disabled_prev["next_effective"]
        self.assertEqual(disabled_eff["advisory_seats_enabled"], False)
        self.assertEqual(disabled_eff["advisory_seat_count"], 0)
        self.assertNotEqual(
            compute_effective_governance_policy_digest(disabled_eff),
            compute_effective_governance_policy_digest(legacy_dict),
        )
        self._apply({
            "plan_cross_review_mode": "always",
            "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
            "quorum_shortage_min_reviewers": 2,
            "quorum_shortage_min_supervisors": 1,
            "degraded_audit_fallback_tiers": ["tier_e1", "tier_s", "tier_e1"],
            "advisory_seats_enabled": True,
            "advisory_seat_count": 2,
        })
        updated_eff = self._load()["effective"]
        self.assertEqual(updated_eff["degraded_audit_fallback_tiers"], ["tier_e1", "tier_s2"])
        self.assertNotEqual(
            compute_effective_governance_policy_digest(updated_eff),
            compute_effective_governance_policy_digest(legacy_dict),
        )
        for bad_patch, code in (
            ({"plan_cross_review_mode": "off"}, "plan_cross_review_mode_invalid"),
            ({"audit_quorum_shortage_strategy": "auto"}, "audit_quorum_shortage_strategy_invalid"),
            ({"quorum_shortage_min_reviewers": 0}, "quorum_shortage_min_reviewers_invalid"),
            ({"quorum_shortage_min_reviewers": 99}, "quorum_shortage_min_reviewers_invalid"),
            ({"quorum_shortage_min_supervisors": True}, "quorum_shortage_min_supervisors_invalid"),
            ({"degraded_audit_fallback_tiers": []}, "degraded_audit_fallback_tiers_invalid"),
            ({"degraded_audit_fallback_tiers": ["tier_e2"]}, "degraded_audit_fallback_tiers_invalid"),
            ({"advisory_seats_enabled": "yes"}, "advisory_seats_enabled_invalid"),
            ({"advisory_seat_count": 5}, "advisory_seat_count_invalid"),
            ({"advisory_seat_count": True}, "advisory_seat_count_invalid"),
        ):
            with self.subTest(bad_patch=bad_patch):
                with self.assertRaises(LayeredConfigError) as err:
                    self._preview(bad_patch)
                self.assertEqual(err.exception.code, code)

    def test_preview_governance_policy_digest_diagnostics(self):
        self._seed()
        current = self._load()
        gov_preview = self._preview({"pool_gates": {"pool-alpha": False}})
        self.assertEqual(
            gov_preview["base_governance_policy_digest"],
            compute_effective_governance_policy_digest(current["effective"]))
        self.assertEqual(
            gov_preview["next_governance_policy_digest"],
            compute_effective_governance_policy_digest(
                gov_preview["next_effective"]))
        self.assertNotEqual(
            gov_preview["base_governance_policy_digest"],
            gov_preview["next_governance_policy_digest"])
        self.assertIs(gov_preview["governance_policy_digest_changed"], True)
        self.assertEqual(gov_preview["governance_warnings"],
                         ["governance_policy_digest_will_change"])

        non_gov = self._preview({"pool_usage_weights": {"pool-alpha": 2.0}})
        self.assertEqual(non_gov["base_governance_policy_digest"],
                         non_gov["next_governance_policy_digest"])
        self.assertIs(non_gov["governance_policy_digest_changed"], False)
        self.assertEqual(non_gov["governance_warnings"], [])


if __name__ == "__main__":
    unittest.main()
