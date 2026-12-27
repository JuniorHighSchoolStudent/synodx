"""零复制会话索引与幂等外部导入服务测试（端到端 + 安全反例）。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from synodx.runtime.adapters.import_source_adapter import _IMPORT_SOURCE_ADAPTERS, get_import_source_adapter
from synodx.orchestration.projects.project_import_receipt import IMPORT_RECEIPT_SCHEMA, RESUME_PLAN_SCHEMA
from synodx.orchestration.projects.project_import_service import IMPORT_INDEX_SCHEMA, ImportIndexCorruptError, apply_external_source_import, default_import_index_path, resolve_imported_session_resume, scan_external_import_sources

SECRET_BODY = "TOP-SECRET-CONVERSATION-BODY"


def _jsonl(*records):
    """把记录序列编码为 JSONL 文本。"""
    return "".join(json.dumps(record) + "\n" for record in records)


class ProjectImportServiceTest(unittest.TestCase):
    """模拟 .claude/.codex 宿主目录与真实临时 git 项目，验证导入合同。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.now = time.time()
        self.home = self.root / "home"
        self.project = self.root / "repo"
        self.claude = self.home / ".claude"
        self.codex = self.home / ".codex"
        self.sessions = self.claude / "projects" / "encoded-repo-one"
        self.rollouts = self.codex / "sessions" / "2026" / "12" / "13"
        for directory in (self.project, self.sessions, self.rollouts):
            directory.mkdir(parents=True)
        self._init_project()
        self._write_claude_fixtures()
        self._write_codex_fixtures()
        self.registry_path = self.root / "state" / "registry.json"
        self.index_path = self.root / "state" / "index.json"

    def _iso(self, days_ago: float) -> str:
        moment = datetime.fromtimestamp(self.now - days_ago * 86400, tz=timezone.utc)
        return moment.isoformat().replace("+00:00", "Z")

    def _write(self, path: Path, text: str) -> Path:
        path.write_text(text, encoding="utf-8")
        return path

    def _init_project(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.project)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        self._write(self.project / "README.md", "# demo repo\n")

    def _write_claude_fixtures(self) -> None:
        self._write(self.sessions / "recent.jsonl", _jsonl(
            {"type": "summary", "sessionId": "sid-claude-recent", "cwd": str(self.project),
             "timestamp": self._iso(5), "version": "2.1.296", "gitBranch": "main",
             "slug": "demo", "message": {"content": SECRET_BODY}},
            {"type": "assistant", "message": {"content": SECRET_BODY}}))
        self._write(self.sessions / "old.jsonl", _jsonl(
            {"sessionId": "sid-claude-old", "cwd": str(self.project),
             "timestamp": self._iso(40), "version": "2.1.296"}))
        self._write(self.sessions / "missing.jsonl", _jsonl(
            {"sessionId": "sid-claude-missing", "cwd": str(self.root / "ghost-repo"),
             "timestamp": self._iso(1), "version": "2.1.296"}))
        self._write(self.sessions / "settings.json", json.dumps({"content": SECRET_BODY}))
        self._write(self.claude / ".credentials.json", json.dumps({"token": SECRET_BODY}))

    def _write_codex_fixtures(self) -> None:
        self._write(self.codex / "session_index.jsonl", _jsonl(
            {"id": "codex-recent", "thread_name": "demo", "updated_at": self._iso(2)}))
        self._write(self.rollouts / "rollout-recent.jsonl", _jsonl(
            {"type": "session_meta",
             "payload": {"session_id": "codex-recent", "id": "codex-recent",
                         "timestamp": self._iso(3), "cwd": str(self.project),
                         "cli_version": "0.177.3", "git": {"branch": "main"},
                         "instructions": SECRET_BODY}},
            {"type": "response_item", "payload": {"content": SECRET_BODY}}))
        self._write(self.rollouts / "auth.json", json.dumps({"token": SECRET_BODY}))
        self._write(self.codex / "config.toml", 'model = "' + SECRET_BODY + '"\n')
        self._write(self.codex / "state_5.sqlite", SECRET_BODY)
        self._write(self.codex / "auth.json", json.dumps({"content": SECRET_BODY}))

    def _apply(self, **overrides) -> dict:
        options = {
            "home_dir": self.home, "now_ts": self.now, "registry_path": self.registry_path,
            "index_path": self.index_path,
        }
        options.update(overrides)
        return apply_external_source_import(**options)

    def _proof(self, receipt: dict, source_id: str) -> dict:
        return next(proof for proof in receipt["zero_intrusion_proofs"]
                    if proof["source_id"] == source_id)

    def test_end_to_end_writes_registry_index_and_zero_intrusion_proofs(self) -> None:
        receipt = self._apply()
        self.assertEqual(receipt["schema"], IMPORT_RECEIPT_SCHEMA)
        self.assertEqual(receipt["added_sessions"], 3)
        self.assertEqual(receipt["total_sessions"], 3)
        index = json.loads(self.index_path.read_text(encoding="utf-8"))
        self.assertEqual(index["schema"], IMPORT_INDEX_SCHEMA)
        self.assertEqual(len(index["sessions"]), 3)
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(registry["schema"], "onboarded-projects-registry/1")
        self.assertEqual(registry["projects"]["repo"]["target_root"],
                         str(self.project.resolve()))
        self.assertEqual([item["project_id"] for item in receipt["onboarded_projects"]],
                         ["repo"])
        skipped = {item["project_root"] for item in receipt["skipped_missing_projects"]}
        self.assertIn(str(self.root / "ghost-repo"), skipped)
        for proof in receipt["zero_intrusion_proofs"]:
            self.assertTrue(proof["before_after_unchanged"])
            self.assertEqual(proof["host_writes_by_coop"], 0)
        self.assertIn("projects/encoded-repo-one/settings.json",
                      self._proof(receipt, "claude-code")["excluded_sensitive"])
        self.assertIn("sessions/2026/12/13/auth.json",
                      self._proof(receipt, "codex")["excluded_sensitive"])

    def test_repeated_import_is_idempotent(self) -> None:
        first = self._apply()
        second = self._apply()
        self.assertEqual(second["added_sessions"], 0)
        self.assertEqual(second["updated_sessions"], 0)
        self.assertEqual(second["total_sessions"], first["total_sessions"])
        self.assertEqual(second["onboarded_projects"], [])
        self.assertEqual([item["status"] for item in second["already_onboarded"]],
                         ["reused_existing"])
        self.assertEqual(second["onboarding_errors"], [])
        index = json.loads(self.index_path.read_text(encoding="utf-8"))
        self.assertEqual(len(index["sessions"]), 3)

    def test_index_never_contains_conversation_body(self) -> None:
        self._apply()
        text = self.index_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET_BODY, text)
        self.assertNotIn('"message"', text)
        self.assertNotIn('"content"', text)
        for pointer in json.loads(text)["sessions"].values():
            self.assertTrue({"session_id", "source_id", "resume_argv",
                             "transcript_path"} <= set(pointer))
            self.assertNotIn("message", pointer)
            self.assertNotIn("content", pointer)

    def test_resolve_resume_ready_then_pointer_missing(self) -> None:
        self._apply()
        plan = resolve_imported_session_resume(
            "sid-claude-recent", source_id="claude-code", index_path=self.index_path)
        self.assertEqual(plan["status"], "ready")
        self.assertTrue(plan["executable"])
        self.assertEqual(plan["argv"], ["claude", "-p", "--resume", "sid-claude-recent"])
        self.assertEqual(plan["cwd"], str(self.project))
        (self.sessions / "recent.jsonl").unlink()
        missing = resolve_imported_session_resume(
            "sid-claude-recent", source_id="claude-code", index_path=self.index_path)
        self.assertEqual(missing["status"], "pointer_missing")
        self.assertFalse(missing["executable"])
        self.assertEqual(missing["reason"], "transcript_missing")
        unknown = resolve_imported_session_resume("nope", index_path=self.index_path)
        self.assertEqual(unknown["schema"], RESUME_PLAN_SCHEMA)
        self.assertEqual(unknown["reason"], "session_not_indexed")

    def test_default_index_path_honours_override_and_home(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(default_import_index_path(self.home),
                             self.home / ".synodx" / "imported-sessions.json")
        override = self.root / "custom" / "index.json"
        with mock.patch.dict(os.environ, {"SYNODX_IMPORT_INDEX_PATH": str(override)}):
            self.assertEqual(default_import_index_path(self.home), override)

    def test_corrupt_index_fails_closed_and_resolve_reports(self) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_path.write_bytes(b"{broken")
        with self.assertRaises(ImportIndexCorruptError):
            self._apply(onboard_projects=False)
        self.assertEqual(self.index_path.read_bytes(), b"{broken")
        plan = resolve_imported_session_resume("sid-claude-recent", index_path=self.index_path)
        self.assertEqual((plan["status"], plan["reason"]), ("index_corrupt", "index_corrupt"))
        self.assertFalse(plan["executable"])

    def test_scan_mutation_breaks_zero_intrusion_proof(self) -> None:
        root = self.root / "mutator"
        root.mkdir()
        allow = root / "allow.jsonl"
        allow.write_text("original\n", encoding="utf-8")

        class Mutating:
            capability_state = "supported"
            source_root = str(root)
            allowlist_paths = ["allow.jsonl"]

            def scan(self, home_dir, recent_days=30, now_ts=None):
                allow.write_text("tampered\n", encoding="utf-8")
                return {"source_id": "mutator", "capability_state": "supported",
                        "source_root": str(root), "allowlist_paths": ["allow.jsonl"],
                        "projects": [], "sessions": []}

        with mock.patch.dict(_IMPORT_SOURCE_ADAPTERS, {"mutator": Mutating()}):
            receipt = self._apply(sources=("mutator",), onboard_projects=False)
        self.assertFalse(self._proof(receipt, "mutator")["before_after_unchanged"])

    def test_cross_source_session_id_is_ambiguous(self) -> None:
        self._write(self.codex / "session_index.jsonl", _jsonl(
            {"id": "codex-recent", "updated_at": self._iso(2)},
            {"id": "sid-claude-recent", "updated_at": self._iso(2)}))
        self._apply()
        plan = resolve_imported_session_resume("sid-claude-recent", index_path=self.index_path)
        self.assertEqual(plan["status"], "ambiguous_session_id")
        self.assertFalse(plan["executable"])
        self.assertEqual(plan["matching_sources"], ["claude-code", "codex"])

    def test_scan_preserves_custom_claude_adapter(self) -> None:
        class Custom:
            capability_state = "unknown"

            def scan(self, **kwargs):
                return {"source_id": "claude-code", "capability_state": "unknown",
                        "sessions": [], "projects": [], "source_root": None,
                        "allowlist_paths": []}

        custom = Custom()
        with mock.patch.dict(_IMPORT_SOURCE_ADAPTERS, {"claude-code": custom}):
            scan_external_import_sources(home_dir=self.home, sources=("claude-code",))
            self.assertIs(get_import_source_adapter("claude-code"), custom)

    def test_index_atomic_failure_preserves_old_and_cleans_tmp(self) -> None:
        self._apply(onboard_projects=False)
        original = self.index_path.read_bytes()
        with mock.patch("synodx.orchestration.projects.project_import_service.os.replace",
                        side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._apply(onboard_projects=False)
        self.assertEqual(self.index_path.read_bytes(), original)
        self.assertEqual(list(self.index_path.parent.glob(".import-index-*")), [])


if __name__ == "__main__":
    unittest.main()
