"""CD-1：版本化 Skill、实时上下文、原生续接门禁与轮换恢复。"""

import ast
import hashlib
import json
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest import mock

from synodx.orchestration.sessions import session_rotation_coordinator as rotation
from synodx.policy.config import skill_binding_policy as policy
from synodx.orchestration.sessions.cross_session_messenger import CrossSessionError, register_session_thread
from synodx.orchestration.sessions.session_context_snapshot import SessionContextSnapshotError, build_session_context_snapshot
from synodx.orchestration.sessions.session_thread_handoff import SessionHandoffError, plan_session_continuation
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, commit_rotation_intent, read_rotation_intent
from synodx.storage.ledgers.store_session_thread_ledger import SessionThreadLedgerCorruptError, empty_session_ledger, load_session_ledger, save_session_ledger, validate_session_ledger
from tests.test_session_rotation_and_hub_queue import ROTATION_ID, _RotationEnv, _write_work_executor

DIGEST = "a" * 64
OTHER = "b" * 64
SESSION = dict(session_id="s", project_id="p", pool="pool", model="m", permission_set="readonly",
               revision="r", native_session_id="native")
DIGESTS = dict(context_fingerprint=DIGEST, skill_bindings_digest=OTHER)


def _binding(**overrides):
    item = dict(skill_id="build", version="1", source_kind="project_declared", enabled=True,
                content_sha256=DIGEST, effective_scope="readonly", external_state="verified_enabled")
    return {**item, **overrides}


def _manifest(*items):
    return {"schema": "skill-binding-manifest/1", "bindings": list(items)}


class SkillPolicyTests(unittest.TestCase):
    def assertInvalid(self, code, raw, **kwargs):
        with self.assertRaises(policy.SkillBindingPolicyError) as caught:
            policy.normalize_skill_binding_manifest(raw, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_schema_bindings_and_required_fields(self):
        for raw in (None, [], {}, {"schema": "skill-binding-manifest/2"}):
            self.assertInvalid("invalid_skill_manifest_schema", raw)
        self.assertInvalid("invalid_skill_bindings", dict(_manifest(), bindings={}))
        self.assertInvalid("invalid_skill_binding", _manifest(None))
        self.assertInvalid("duplicate_skill_id", _manifest(_binding(), _binding(version="2")))
        for field, code, invalid in (
            ("skill_id", "invalid_skill_id", ("", "x" * 65, "A", "-x", "a\n", 1)),
            ("version", "invalid_skill_version", (1, "", " ", "x" * 65, "x\n", "\tx", "a\x7fb")),
            ("source_kind", "invalid_skill_source_kind", ("external", [])),
            ("enabled", "invalid_skill_enabled", (0, 1, "true")),
            ("content_sha256", "invalid_skill_content_sha256", (DIGEST.upper(), DIGEST[:-1], 1)),
            ("effective_scope", "unknown_permission_set", ("admin", 1)),
            ("external_state", "invalid_skill_external_state", ("enabled", {})),
        ):
            item = _binding()
            del item[field]
            with self.subTest(missing=field):
                self.assertInvalid(code, _manifest(item))
            for value in invalid:
                with self.subTest(field=field, value=value):
                    self.assertInvalid(code, _manifest(_binding(**{field: value})))

    def test_normalization_order_and_version_binding_include_excluded_skills(self):
        first = _binding(skill_id="0", version=" 1 ", effective_scope=" READONLY ")
        last = _binding(skill_id="z" * 64, version="v" * 64, enabled=False)
        normalize = policy.normalize_skill_binding_manifest
        result = normalize(_manifest(last, first))
        self.assertEqual(result, normalize(_manifest(first, last)))
        self.assertEqual(result["bindings"], [_binding(skill_id="0"), last])
        self.assertEqual(result["skill_bindings_digest"], canonical_digest(_manifest(*result["bindings"])))
        for field, value in (("version", "2"), ("content_sha256", OTHER), ("external_state", "unknown")):
            changed = normalize(_manifest(first, {**last, field: value}))
            self.assertNotEqual(changed["skill_bindings_digest"], result["skill_bindings_digest"])

    def test_all_sources_and_states_require_positive_evidence(self):
        sources = ("project_declared", "knowledge_entry", "runtime_imported_readonly")
        reasons = {"verified_enabled": None, "verified_disabled": "skill_externally_disabled",
                   "unknown": "skill_external_state_unverified"}
        for source, state, enabled in product(sources, reasons, (True, False)):
            with self.subTest(source=source, state=state, enabled=enabled):
                item = _binding(source_kind=source, external_state=state, enabled=enabled)
                result = policy.normalize_skill_binding_manifest(_manifest(item))
                reason = reasons[state] if enabled else "skill_disabled"
                self.assertEqual(result["active_skill_ids"], [] if reason else ["build"])
                excluded = [{"skill_id": "build", "reason": reason}] if reason else []
                self.assertEqual(result["excluded_skills"], excluded)

    def test_role_limit_is_enforced_before_exclusion(self):
        self.assertInvalid("unknown_permission_set", _manifest(), role_permission_set="admin")
        raw = _manifest(_binding(effective_scope=" WORKSPACE_WRITE ", enabled=False))
        self.assertInvalid("skill_scope_exceeds_role_permission", raw)
        result = policy.normalize_skill_binding_manifest(raw, role_permission_set=" Workspace_Write ")
        self.assertEqual(result["bindings"][0]["effective_scope"], "workspace_write")

    def test_imported_readonly_skill_cannot_inherit_role_write_access(self):
        raw = _manifest(_binding(source_kind="runtime_imported_readonly",
                                 effective_scope="workspace_write"))
        for role in ("workspace_write", "full_write"):
            with self.subTest(role=role):
                self.assertInvalid("skill_scope_exceeds_role_permission", raw, role_permission_set=role)

    def test_fingerprint_validates_and_binds_all_digests(self):
        fields = dict(instruction_sha256=DIGEST, skill_bindings_digest=DIGEST, policy_digest=DIGEST)
        expected = policy.compute_context_fingerprint(**fields)
        self.assertEqual(expected, canonical_digest(fields))
        for field in fields:
            changed = policy.compute_context_fingerprint(**{**fields, field: OTHER})
            self.assertNotEqual(expected, changed)
            for value in (1, DIGEST.upper(), DIGEST[:-1], DIGEST + "\n"):
                with self.assertRaises(policy.SkillBindingPolicyError) as error:
                    policy.compute_context_fingerprint(**{**fields, field: value})
                self.assertEqual(error.exception.code, "invalid_digest_field")

    def test_layer_two_has_only_pure_imports_and_no_io(self):
        tree = ast.parse(Path(policy.__file__).read_text(encoding="utf-8"))
        allowed = {"__future__", "collections.abc", "hashlib", "json", "re"}
        forbidden = {"open", "read", "write", "read_bytes", "read_text", "write_bytes",
                     "write_text", "input", "print", "load", "dump", "__import__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertTrue(all(alias.name in allowed for alias in node.names))
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, allowed)
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", None))
                self.assertNotIn(name, forbidden)


class ProjectCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.ledger = self.base / "ledger.json"


class SnapshotTests(ProjectCase):
    def assertSnapshotError(self, code, **kwargs):
        with self.assertRaises(SessionContextSnapshotError) as caught:
            build_session_context_snapshot(self.root, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_empty_then_sorted_discovery_and_raw_bytes(self):
        empty = build_session_context_snapshot(self.root)
        self.assertEqual(empty, build_session_context_snapshot(str(self.root)))
        self.assertEqual(empty["instruction_paths"], [])
        self.assertEqual(empty["instruction_sha256"], hashlib.sha256(b"[]").hexdigest())
        files = {"AGENTS.md": b"one\r\n", "CLAUDE.md": b"\xfftwo"}
        for name, data in files.items():
            (self.root / name).write_bytes(data)
        snapshot = build_session_context_snapshot(self.root)
        self.assertEqual(snapshot["instruction_paths"], list(files))
        self.assertEqual(snapshot["instruction_sha256"], canonical_digest([
            {"path": name, "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()
        ]))
        self.assertEqual(snapshot, build_session_context_snapshot(self.root, instruction_paths=reversed(files)))
        self.assertNotEqual(snapshot["context_fingerprint"], empty["context_fingerprint"])

    def test_discovery_rejects_directory_instead_of_ignoring_it(self):
        (self.root / "AGENTS.md").mkdir()
        self.assertSnapshotError("instruction_source_unreadable")

    def test_discovery_rejects_unreadable_file(self):
        (self.root / "AGENTS.md").write_bytes(b"rules")
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError):
            self.assertSnapshotError("instruction_source_unreadable")

    def test_discovery_rejects_external_and_dangling_symlinks(self):
        outside = self.base / "outside"
        outside.write_bytes(b"external")
        link = self.root / "AGENTS.md"
        try:
            link.symlink_to(outside)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            # Windows 无建链权限时只模拟链接的文件系统行为，仍走真实项目边界校验。
            resolve = Path.resolve

            def resolve_link(path, **kwargs):
                return resolve(outside if path == link else path, **kwargs)

            with mock.patch.object(Path, "resolve", resolve_link), \
                    mock.patch.object(Path, "is_symlink", lambda path: path == link), \
                    mock.patch.object(Path, "exists", lambda path: path == link and outside.is_file()):
                self.assertSnapshotError("instruction_source_unreadable")
                outside.unlink()
                self.assertSnapshotError("instruction_source_unreadable")
            return
        self.assertSnapshotError("instruction_source_unreadable")
        outside.unlink()
        self.assertSnapshotError("instruction_source_unreadable")

    def test_explicit_paths_are_unique_after_resolution(self):
        for name in ("a.md", "b.md"):
            (self.root / name).write_bytes(b"same")
        unique = build_session_context_snapshot(self.root, instruction_paths=["a.md", "b.md"])
        paths = ["b.md", "./a.md", "b.md", self.root / "a.md"]
        self.assertEqual(unique["instruction_paths"], ["a.md", "b.md"])
        self.assertEqual(unique, build_session_context_snapshot(self.root, instruction_paths=paths))

    def test_invalid_root_and_explicit_paths_fail_closed(self):
        outside = self.base / "outside"
        outside.write_bytes(b"[]")
        for root in (outside, self.root / "missing"):
            with self.assertRaisesRegex(SessionContextSnapshotError, "invalid_project_root"):
                build_session_context_snapshot(root)
        for paths in (3, "file", b"file", ["."], ["missing"], [None], ["../outside"], [outside]):
            with self.subTest(paths=paths):
                self.assertSnapshotError("instruction_source_unreadable", instruction_paths=paths)
        (self.root / "broken").write_bytes(b"{")
        for path in ("missing", ".", "broken", "../outside"):
            self.assertSnapshotError("skill_manifest_unreadable", skill_manifest_path=path)
        for path in ("missing", ".", "../outside", None):
            raw = _manifest(_binding(content_path=path))
            self.assertSnapshotError("skill_source_unreadable", skill_manifest=raw)

    def test_local_skill_checked_and_policy_errors_translated(self):
        path = self.root / "skill.md"
        path.write_bytes(b"skill")
        item = _binding(content_path=path.name, content_sha256=hashlib.sha256(b"skill").hexdigest())
        raw = _manifest(item)
        (self.root / "skills.json").write_text(json.dumps(raw), encoding="utf-8")
        snapshot = build_session_context_snapshot(self.root, skill_manifest_path="skills.json")
        self.assertEqual(snapshot, build_session_context_snapshot(self.root, skill_manifest=raw))
        self.assertEqual(snapshot["active_skill_ids"], ["build"])
        self.assertSnapshotError("invalid_digest_field", policy_digest="")
        self.assertSnapshotError("invalid_skill_version", skill_manifest=_manifest(_binding(version=1)))
        path.write_bytes(b"changed")
        self.assertSnapshotError("skill_content_digest_mismatch", skill_manifest_path="skills.json")
        self.assertSnapshotError("skill_content_digest_mismatch", skill_manifest=_manifest(dict(item, enabled=False)))


class SessionBindingTests(ProjectCase):
    def test_registration_requires_both_valid_digests_and_rejects_changes(self):
        for fields in ({}, {"context_fingerprint": DIGEST}, {"skill_bindings_digest": OTHER},
                       dict(DIGESTS, context_fingerprint=OTHER.upper()), dict(DIGESTS, skill_bindings_digest=1)):
            with self.assertRaises(CrossSessionError) as caught:
                register_session_thread(self.ledger, **SESSION, **fields)
            self.assertEqual(caught.exception.code, "context_fingerprint_required")
        self.assertFalse(self.ledger.exists())
        record = register_session_thread(self.ledger, **SESSION, **DIGESTS)
        self.assertEqual(record, register_session_thread(self.ledger, **SESSION, **DIGESTS))
        for field in DIGESTS:
            with self.assertRaises(CrossSessionError) as caught:
                register_session_thread(self.ledger, **SESSION, **{**DIGESTS, field: "c" * 64})
            self.assertEqual(caught.exception.code, "session_identity_conflict")
        self.assertEqual(load_session_ledger(self.ledger)["sessions"]["s"], record)

    def test_legacy_ledger_readable_but_never_backfilled(self):
        ledger = empty_session_ledger()
        for fields in ({}, {"context_fingerprint": None}, {"skill_bindings_digest": OTHER},
                       {"context_fingerprint": DIGEST}):
            ledger["sessions"]["s"] = {**SESSION, **fields}
            save_session_ledger(self.ledger, ledger)
            before = self.ledger.read_bytes()
            self.assertEqual(load_session_ledger(self.ledger), ledger)
            with self.assertRaises(CrossSessionError) as caught:
                register_session_thread(self.ledger, **SESSION, **DIGESTS)
            self.assertEqual(caught.exception.code, "session_identity_conflict")
            self.assertEqual(before, self.ledger.read_bytes())

    def test_storage_rejects_malformed_optional_digests(self):
        ledger = empty_session_ledger()
        for field, bad in product(DIGESTS, (1, "a" * 63, "A" * 64, DIGEST + "\n")):
            ledger["sessions"]["s"] = {**SESSION, field: bad}
            with self.assertRaises(SessionThreadLedgerCorruptError) as caught:
                validate_session_ledger(ledger)
            self.assertEqual(str(caught.exception), f"session_ledger_invalid_session_{field}")
            with self.assertRaises(ProjectSemanticStoreError) as caught:
                commit_rotation_intent(self.root, {"rotation_id": "rot", field: bad})
            self.assertEqual(caught.exception.code, "invalid_rotation_transition")
            self.assertEqual(str(caught.exception), f"invalid_{field}")

    def test_native_requires_verified_equal_context_and_plan_binds_evidence(self):
        unverified = "context_freshness_unverified"
        for source, current, status, reason in (
            (DIGEST, DIGEST, "fresh", None),
            (DIGEST, OTHER, "drifted", "context_fingerprint_drifted"),
            (None, DIGEST, "unverified", unverified),
            (DIGEST, None, "unverified", unverified),
            (None, None, "unverified", unverified),
            (DIGEST.upper(), DIGEST.upper(), "unverified", unverified),
            (DIGEST, 42, "unverified", unverified),
        ):
            with self.subTest(source=source, current=current):
                record = dict(SESSION) if source is None else dict(SESSION, context_fingerprint=source)
                args = dict(target_pool="pool", target_model="m", target_revision="r",
                            target_permission_set="readonly", allow_native_resume=True,
                            adapter_capability={"supports_native_resume": True})
                if current is not None:
                    args["current_context_fingerprint"] = current
                plan = plan_session_continuation(record, **args, summary_text="中" * 2000)
                self.assertEqual(plan["context_freshness_status"], status)
                self.assertEqual(plan["source_context_fingerprint"], DIGEST if source == DIGEST else None)
                self.assertEqual(plan["current_context_fingerprint"], current if current in (DIGEST, OTHER) else None)
                self.assertEqual(plan["fallback_reason"], reason)
                self.assertEqual(plan.pop("plan_digest"), canonical_digest(plan))
                if status == "fresh":
                    self.assertEqual((plan["mode"], plan["native_session_id"]), ("native_resume", "native"))
                    self.assertIsNone(plan["handoff"])
                else:
                    self.assertEqual(plan["mode"], "cross_executor_handoff")
                    self.assertIsNone(plan["native_session_id"])
                    self.assertEqual(len(plan["handoff"]["summary_text"].encode()), 4095)
                    with self.assertRaises(SessionHandoffError) as caught:
                        plan_session_continuation(record, **args)
                    self.assertEqual(caught.exception.code, reason)

    def test_recovery_uses_committed_snapshot_after_workspace_changes(self):
        env = _RotationEnv(self.base, "rotation")
        instructions = env.root / "AGENTS.md"
        instructions.write_bytes(b"before")
        snapshot = build_session_context_snapshot(env.root)
        with mock.patch.object(rotation, "reconcile_rotation_intent", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                env.plan()
        intent = read_rotation_intent(env.root, ROTATION_ID)
        self.assertEqual(intent["stage"], "committed")
        instructions.write_bytes(b"after")
        current = build_session_context_snapshot(env.root)
        self.assertNotEqual(snapshot["context_fingerprint"], current["context_fingerprint"])
        with mock.patch.object(rotation, "build_session_context_snapshot", side_effect=AssertionError):
            results = rotation.reconcile_pending_rotations(env.root, env.ledger)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        new = load_session_ledger(env.ledger)["sessions"][intent["new_session_id"]]
        for field in DIGESTS:
            self.assertEqual(intent[field], snapshot[field])
            self.assertEqual(new[field], intent[field])

    def test_rotation_freezes_explicit_instructions_skill_and_policy_before_recovery(self):
        env = _RotationEnv(self.base, "explicit")
        _write_work_executor(env.root)
        (env.root / "rules.md").write_bytes(b"rules")
        manifest = env.root / "skills.json"
        raw = _manifest(_binding(effective_scope="workspace_write"))
        manifest.write_text(json.dumps(raw), encoding="utf-8")
        inputs = dict(instruction_paths=["rules.md"], skill_manifest_path=manifest.name,
                      policy_digest=OTHER)
        expected = build_session_context_snapshot(env.root, role_permission_set="workspace_write", **inputs)
        self.assertEqual(expected["active_skill_ids"], ["build"])
        self.assertNotEqual(expected["skill_bindings_digest"],
                            build_session_context_snapshot(env.root)["skill_bindings_digest"])
        with mock.patch.object(rotation, "reconcile_rotation_intent", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                env.plan(new_permission_set="workspace_write", **inputs)
        intent = read_rotation_intent(env.root, ROTATION_ID)
        self.assertEqual(intent["stage"], "committed")
        manifest.unlink()
        (env.root / "rules.md").unlink()
        results = rotation.reconcile_pending_rotations(env.root, env.ledger)
        self.assertEqual([row["stage"] for row in results], ["completed"])
        new = load_session_ledger(env.ledger)["sessions"][intent["new_session_id"]]
        for field in DIGESTS:
            self.assertTrue(policy.is_sha256_digest(intent[field]))
            self.assertEqual(intent[field], expected[field])
            self.assertEqual(new[field], intent[field])

    def test_legacy_intent_inherits_available_old_digests(self):
        new = rotation._new_session_record({"new_session_id": "new"}, {**SESSION, **DIGESTS})
        for field in DIGESTS:
            self.assertEqual(new[field], DIGESTS[field])
