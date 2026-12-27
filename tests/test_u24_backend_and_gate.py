"""U24 backend unknown-family, scan matrix, quota watermark, and gate regressions."""
import hashlib, json, tempfile, unittest
from pathlib import Path
from unittest import mock
from synodx.interfaces.cli import dispatch_command
from synodx.orchestration.dispatch import dispatch_seats
from synodx.runtime.discovery import runtime_model_probe
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.dashboard.dashboard_control_center_routes import _sync_scan_matrix, run_control_center_scan
from synodx.interfaces.governance.dispatch_governance_gate import verify_dispatch_governance
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.orchestration.projects.project_capability_matrix import load_model_metadata_index
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix, mark_project_model_quota
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy
from tests.test_s6_dispatch_gate_and_carry import _seat_audit
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, check_manifest, codes, make_receipt
from tests.test_u18_backend_and_gate import make_repo
from tests.test_u22_backend_and_gate import (
    PROBE_OUTPUT, PROBE_SPEC, approval_pair, setup_catalog_project, setup_probe_project, sync)
AUDIT_ROLES = ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2")
def catalog_rows(fifth):
    rows = [{"pool": "P", "model_id": f"M{i}", "origin_family": f"fam{i}",
             "capability_tier": "tier_e1" if i == 0 else "tier_s1"} for i in range(5)]
    rows.append({"pool": "P", "model_id": "M5", "origin_family": fifth, "capability_tier": "tier_s1"})
    return {"models": rows}
def seed_evidence(root, count):
    for i in range(count):
        tier = "verified_isolated_write" if i == 0 else "verified_readonly_invocation"
        record_evidence(root, pool="P", model=f"M{i}", evidence_tier=tier, now_ts=1000, ttl_seconds=500)
def audit_executor(pool, model):
    entry = executor(pool, model)
    entry["modes"] = ["ask"]
    entry["declared_readonly"] = True
    return entry

def select_models(root, models, policy=None, executors=None, audit_roles=AUDIT_ROLES):
    quota = {(row["pool"], row["model_id"]): {"quota_exhausted": False, "credit_multiplier": 0.5}
             for row in models}
    executors = list(executors or [executor("P", "M0")])
    covered = {(row["pool"], row["model_id"]) for row in executors}
    for row in models:
        key = (row["pool"], row["model_id"])
        if key not in covered and row.get("capability_tier") in ("tier_s1", "tier_s", "tier_s2"):
            executors.append(audit_executor(*key))
            covered.add(key)
    return dispatch_seats.select_seats(
        root, models=models, selection_policy=policy or {}, executors=executors,
        exec_roles=("EXEC-E1",), audit_roles=audit_roles, now_ts=1000, quota_evidence=quota)
def alloc_rows(families):
    rows = []
    for i, family in enumerate(families):
        exec_kind = i == 0
        rows.append({"profile_id": f"P:M{i}", "model_id": f"M{i}", "backend_pool_id": "P",
                     "origin_family": family, "tier": "tier_e1" if exec_kind else "tier_s1",
                     "permission_set_id": ("verified_isolated_worktree_write" if exec_kind
                                           else "readonly_zero_shell_zero_write"),
                     "evidence_tier": ("verified_isolated_write" if exec_kind
                                       else "verified_readonly_invocation"),
                     "available": True, "quota_exhausted": False, "handshake_passed": True,
                     "expires_at": 2000, "credit_multiplier": 0.5})
    return rows
class U24BackendAndGateTests(unittest.TestCase):
    def setUp(self):
        runtime_model_probe._CACHE.clear()
    def tearDown(self):
        runtime_model_probe._CACHE.clear()
    def test_r24_b02_unknown_family_never_converted_to_local_runtime_and_holds_audit_quorum(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json(root / ".synodx" / "discovered-models.json", catalog_rows("unknown"))
            scan = dispatch_command._scan_project(root, {}, False)
            unknown = next(row for row in scan["models"] if row["model_id"] == "M5")
            self.assertEqual(unknown["origin_family"], "unknown")
            seed_evidence(root, 6)
            held = select_models(root, scan["models"])
            self.assertIs(held["ok"], False)
            self.assertEqual([row["model"] for row in held["skipped"]["family_unknown"]], ["M5"])
            self.assertEqual(held.get("audit_seats", []), [])
            for family in ("local-runtime", "configured-pool"):
                with self.subTest(family=family):
                    self.assertIs(select_models(root, catalog_rows(family)["models"])["ok"], False)
                    with self.assertRaises(AllocationHoldError):
                        allocate_diverse_topology(
                            alloc_rows(["fam0", "fam1", "fam2", "fam3", "fam4", family]),
                            exec_roles=("EXEC-E1",), audit_roles=AUDIT_ROLES)
            write_json(root / ".synodx" / "discovered-models.json", catalog_rows("fam5"))
            ok = select_models(root, dispatch_command._scan_project(root, {}, False)["models"])
            self.assertIs(ok["ok"], True, ok)
            self.assertEqual(len(ok["audit_seats"]), 5)
    def exercise_active_scan(self, root):
        write_json(root / "coordination" / "project-config.json",
                   {"schema": "project-coop-config/1", "exclude_families": ["new"]})
        cfg = {"global_config_path": root / "absent-global.json"}
        view = load_effective_config(root, **cfg)
        setup_probe_project(root, {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "old"}]})
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            first = run_control_center_scan(root, effective_config=view["effective"], force_probe=True)
            _sync_scan_matrix(root, {"root": root}, cfg, view, first)
            self.assertEqual(load_project_capability_matrix(root)["models"]["P:M1"]["origin_family"], "old")
            setup_probe_project(root, {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "new"}]})
            runtime_model_probe._CACHE.clear()
            with mock.patch("synodx.runtime.discovery.runtime_model_probe.save_catalog_cache", return_value=False):
                second = run_control_center_scan(root, effective_config=view["effective"], force_probe=True)
            _sync_scan_matrix(root, {"root": root}, cfg, view, second)
        row = load_project_capability_matrix(root)["models"]["P:M1"]
        self.assertEqual((row["origin_family"], row["block_reason"]), ("new", "excluded_by_family_filter"))
        self.assertEqual(approval_pair(root, view["effective"]), (None, None))
    def exercise_catalog_update(self, root):
        setup_catalog_project(root, origin_family="old")
        cfg = {"exclude_families": ["new"]}
        sync(root, {}, live=False)
        write_json(root / ".synodx" / "discovered-models.json",
                   {"models": [{"pool": "P", "model_id": "M1", "origin_family": "new"}]})
        row = sync(root, cfg, live=False)["models"]["P:M1"]
        self.assertEqual((row["origin_family"], row["block_reason"]), ("new", "excluded_by_family_filter"))
        self.assertEqual(load_model_metadata_index(root)[("P", "M1")]["origin_family"], "new")
        self.assertEqual(approval_pair(root, cfg), (None, None))
    def exercise_variant_a(self, root):
        write_json(root / ".synodx" / "discovered-models.json",
                   {"models": [{"pool": "P", "model_id": "M1", "origin_family": "unknown",
                                "declared_family": "new", "capability_tier": "tier_e1"}]})
        write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])
        cfg = {"exclude_families": ["new"]}
        self.assertEqual(approval_pair(root, cfg), (None, None))
        row = sync(root, cfg)["models"]["P:M1"]
        self.assertIs(row["dispatchable"], False)
        self.assertEqual(row["block_reason"], "excluded_by_family_filter")
    def exercise_variant_b(self, root):
        setup_catalog_project(root, observed_model_id="Real-M1", origin_family="fam-a")
        cfg = {"exclude_model_prefixes": ["Real-"]}
        sync(root, cfg)
        write_json(root / ".synodx" / "discovered-models.json",
                   {"models": [{"pool": "P", "model_id": "M1", "origin_family": "fam-a"}]})
        profiles = dispatch_seats._selection_profiles(dispatch_command._scan_project(root, cfg, False)["models"])
        selection = apply_user_selection_policy(profiles, cfg)
        self.assertEqual(profiles[0]["observed_model_id"], "Real-M1")
        self.assertEqual(selection["selected_profiles"], [])
        self.assertEqual(selection["deselected_profiles"][0]["deselection_reason"], "excluded_by_model_prefix")
    def test_r24_m02_and_m03_active_scan_failed_cache_and_catalog_update_and_five_way_identity_parity(self):
        exercises = (self.exercise_active_scan, self.exercise_catalog_update,
                     self.exercise_variant_a, self.exercise_variant_b)
        for exercise in exercises:
            with self.subTest(exercise=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))
    def setup_recovered_quota(self, root):
        setup_probe_project(root)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
            recovered = sync(root, {}, live=True, force=True, now_ts=500)
        self.assertEqual(recovered["models"]["P:M1"]["quota_verified_at"], 500)
        self.assertIs(recovered["models"]["P:M1"]["quota_exhausted"], False)
    def exercise_quota_toggle_watermarks(self, root):
        self.setup_recovered_quota(root)
        disabled = {"enforce_pool_gates": True, "pool_gates": {"P": False}}
        enabled = {"enforce_pool_gates": True, "pool_gates": {"P": True}}
        sync(root, disabled, live=False, now_ts=510)
        sync(root, enabled, live=False, now_ts=520)
        late = mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=450)
        row = load_project_capability_matrix(root)["models"]["P:M1"]
        self.assertEqual((late["quota_verified_at"], late["quota_exhausted"]), (500, False))
        self.assertEqual((row["quota_verified_at"], row["quota_exhausted"]), (500, False))
        self.assertEqual(approval_pair(root, enabled), ("P", "M1"))
    def exercise_quota_cache_expiry(self, root):
        self.setup_recovered_quota(root)
        enabled = {"enforce_pool_gates": True, "pool_gates": {"P": True}}
        runtime_model_probe._CACHE.clear()
        (root / ".synodx" / "model-probes-cache.json").unlink()
        history = sync(root, enabled, live=False, now_ts=530)["historical_quotas"]["P:M1"]
        self.assertEqual((history["quota_verified_at"], history["quota_exhausted"]), (500, False))
        late = mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=450)
        self.assertIsNot(late.get("quota_exhausted"), True)
        self.assertIsNot(load_project_capability_matrix(root)["models"]["P:M1"]["quota_exhausted"], True)
        self.assertEqual(approval_pair(root, enabled), ("P", "M1"))
    def exercise_composite_profiles(self, root):
        models = [{"pool": "P:sub", "model_id": "M1", "origin_family": "fam-a",
                   "capability_tier": "tier_e1"},
                  {"pool": "P", "model_id": "sub:M1", "origin_family": "fam-b",
                   "capability_tier": "tier_s1"}]
        models += [{"pool": "P", "model_id": f"M{i}", "origin_family": f"fam-{i}",
                    "capability_tier": "tier_s1"} for i in range(2, 6)]
        record_evidence(root, pool="P:sub", model="M1", evidence_tier="verified_isolated_write",
                        now_ts=1000, ttl_seconds=500)
        for pool, model in [("P", "sub:M1"), *[("P", f"M{i}") for i in range(2, 6)]]:
            record_evidence(root, pool=pool, model=model, evidence_tier="verified_readonly_invocation",
                            now_ts=1000, ttl_seconds=500)
        policy = {"role_model_bindings": {"EXEC-E1": "P%3Asub:M1"}}
        result = select_models(root, models, policy, [executor("P:sub", "M1")])
        profiles = dispatch_seats._selection_profiles(models)
        self.assertIs(result["ok"], True, result)
        self.assertEqual([profiles[0]["profile_id"], profiles[1]["profile_id"]], ["P%3Asub:M1", "P:sub:M1"])
        self.assertEqual(result["exec_seats"][0]["profile_id"], "P%3Asub:M1")
        self.assertEqual(len(result["audit_seats"]), 5)
    def test_r24_m04_and_m05_pool_toggle_preserves_recovery_watermark_and_cli_allocates_colon_profiles(self):
        exercises = (self.exercise_quota_toggle_watermarks, self.exercise_quota_cache_expiry,
                     self.exercise_composite_profiles)
        for exercise in exercises:
            with self.subTest(exercise=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))
    def exercise_g01_revoked_write_sets(self, base):
        scopes = ("## Allowed Write Set (revoked)\n- `tests/test_a.py`\n",
                  "## Allowed Write Set (not authorized)\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\nNo edits are permitted.\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\n- Do not edit the following files:\n- `tests/test_a.py`\n")
        for index, scope in enumerate(scopes):
            fixture = base / f"g01-{index}"
            fixture.mkdir()
            repo, evidence, base_commit = make_repo(fixture)
            make_receipt(evidence, "receipt-b", "task-b.md", scope)
            entry = add_commit(repo, "tests/test_a.py", 1, "receipt-b", "task-b.md", "WP-B")
            result = check_manifest(repo, evidence, base_commit, [entry])
            self.assertIs(result["ok"], False, result)
    def exercise_arch_blocker1(self, base):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "receipt-b", "task-b.md", "tests/test_a.py")
        entry = add_commit(repo, "tests/test_a.py", 1, "receipt-b", "task-b.md", "WP-U24-X")
        missing = "deadbeef" * 5
        output = evidence / "receipt-b.txt"
        output.write_text(output.read_text(encoding="utf-8") + missing + "\n", encoding="utf-8")
        entry["source_commit"] = missing
        result = check_manifest(repo, evidence, base_commit, [entry])
        self.assertIs(result["ok"], False, result)
        self.assertIn("source_commit_not_found", codes(result), result)
    def build_g02_fixture(self, base):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "direct-1", "task-direct.md", "tests/test_a.py")
        make_receipt(evidence, "author-1", "task-author.md", "tests/test_a.py")
        entry = add_commit(repo, "tests/test_a.py", 1, "direct-1", "task-direct.md", "WP-U24-X")
        entry.update(authoring_receipt_path="author-1.json", exec_profile="profile-a")
        for name in ("direct-1", "author-1"):
            path = evidence / f"{name}.json"
            receipt = json.loads(path.read_text(encoding="utf-8"))
            receipt["seats"]["execution"][0]["profile_id"] = "profile-a"
            if name == "direct-1":
                output = evidence / "direct-1.txt"
                data = output.read_bytes() + (entry["commit"] + "\n").encode()
                output.write_bytes(data)
                receipt["output"].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
                entry["source_commit"] = entry["commit"]
            write_json(path, receipt)
        manifest = {"schema": "dispatch-governance-manifest/1", "commits": [entry],
                    "final_audit_seats": _seat_audit(),
                    "slice_id": "AC-FRONTEND-LAYOUT-AND-MIRA-TAKEOVER-U24",
                    "base_commit": base_commit, "code_anchor_commit": entry["commit"]}
        return repo, evidence, base_commit, entry, manifest
    def exercise_g02(self, base):
        repo, evidence, base_commit, entry, manifest = self.build_g02_fixture(base)
        def verify(document):
            write_json(evidence / "dispatch-manifest.json", document)
            result = verify_dispatch_governance(repo, base_commit=base_commit, request_dir=evidence)
            self.assertIs(result["ok"], False, result)
            return codes(result)
        mutated = {key: value for key, value in entry.items() if key != "source_commit"}
        self.assertIn("missing_source_commit", verify({**manifest, "commits": [mutated]}))
        mutated = {key: value for key, value in entry.items()
                   if key not in ("authoring_receipt_path", "exec_profile")}
        self.assertIn("exec_profile_missing", verify({**manifest, "commits": [mutated]}))
        for key, code in (("base_commit", "manifest_base_commit_mismatch"),
                          ("code_anchor_commit", "manifest_code_anchor_mismatch")):
            with self.subTest(key=key):
                self.assertIn(code, verify({**manifest, key: "0" * 40}))
    def test_r24_g01_g02_and_arch_blocker1_closed_write_set_nonexistent_source_commit_and_anchor_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g01_revoked_write_sets(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_arch_blocker1(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g02(Path(tmp))
if __name__ == "__main__":
    unittest.main()
