"""Exercise the `import-sources` product subcommand end to end."""

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.cli.cli_commands import PRODUCT_COMMANDS, execute_product_subcommand, register_product_subcommands

CLAUDE_SESSION = "claude-session-001"
CODEX_SESSION = "codex-session-001"


class ImportSourcesCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.project.mkdir(parents=True)
        self.index = self.root / "imported-sessions.json"
        self.registry = self.root / "onboarded-projects.json"
        self.transcript = self.write_fixtures()
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser = parser

    def write_jsonl(self, path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    def write_fixtures(self):
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        transcript = (self.home / ".claude" / "projects" / "-tmp-project"
                      / f"{CLAUDE_SESSION}.jsonl")
        self.write_jsonl(transcript, [
            {"sessionId": CLAUDE_SESSION, "cwd": str(self.project), "timestamp": now,
             "version": "2.1.296", "gitBranch": "main", "slug": "demo"},
            {"message": {"content": "SECRET-BODY"}},
        ])
        (self.home / ".claude" / ".credentials.json").write_text(
            '{"token": "SECRET-BODY"}', encoding="utf-8")
        self.write_jsonl(self.home / ".codex" / "session_index.jsonl",
                         [{"id": CODEX_SESSION, "thread_name": "demo", "updated_at": now}])
        rollout = self.home / ".codex" / "sessions" / "2026" / "12" / "13" / "rollout-1.jsonl"
        self.write_jsonl(rollout, [{"type": "session_meta", "payload": {
            "session_id": CODEX_SESSION, "cwd": str(self.project), "timestamp": now,
            "cli_version": "0.177.3", "git": {}}}])
        return transcript

    def run_cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def apply(self):
        return self.run_cli(
            "import-sources", "apply", "--home-dir", str(self.home),
            "--sources", "claude-code,codex", "--index-path", str(self.index),
            "--registry-path", str(self.registry), "--no-onboard")

    def test_import_sources_is_registered_product_command(self):
        self.assertIn("import-sources", PRODUCT_COMMANDS)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["import-sources"])

    def test_scan_returns_metadata_only_json(self):
        code, scan = self.run_cli(
            "import-sources", "scan", "--home-dir", str(self.home),
            "--sources", "claude-code", "--recent-days", "30")
        self.assertEqual(code, 0)
        self.assertEqual(scan["schema"], "import-source-scan/1")
        source = scan["sources"][0]
        self.assertEqual(source["capability_state"], "supported")
        self.assertEqual([item["session_id"] for item in source["sessions"]],
                         [CLAUDE_SESSION])
        self.assertEqual(source["sessions"][0]["resume_argv"],
                         ["claude", "-p", "--resume", CLAUDE_SESSION])
        self.assertIn({"path": ".credentials.json", "status": "excluded_sensitive"},
                      source["excluded_entries"])
        self.assertNotIn("SECRET-BODY", json.dumps(scan))

    def test_scan_supports_output_file(self):
        output_path = self.root / "scan.json"
        code, body = self.run_cli(
            "import-sources", "scan", "--home-dir", str(self.home),
            "--sources", "codex", "--output", str(output_path))
        self.assertEqual((code, body), (0, None))
        written = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(written["sources"][0]["sessions"][0]["session_id"], CODEX_SESSION)

    def test_apply_is_idempotent_and_zero_intrusion(self):
        code, receipt = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(receipt["schema"], "external-import-receipt/1")
        self.assertEqual((receipt["added_sessions"], receipt["total_sessions"]), (2, 2))
        self.assertTrue(receipt["zero_intrusion_proofs"])
        for proof in receipt["zero_intrusion_proofs"]:
            self.assertTrue(proof["before_after_unchanged"])
            self.assertEqual(proof["host_writes_by_coop"], 0)
        document = json.loads(self.index.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "imported-sessions-index/1")
        self.assertEqual(len(document["sessions"]), 2)
        self.assertNotIn("SECRET-BODY", self.index.read_text(encoding="utf-8"))
        code, replay = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual((replay["added_sessions"], replay["updated_sessions"]), (0, 0))

    def test_resume_plan_ready_then_pointer_missing(self):
        self.assertEqual(self.apply()[0], 0)
        code, plan = self.run_cli(
            "import-sources", "resume-plan", "--session-id", CLAUDE_SESSION,
            "--index-path", str(self.index))
        self.assertEqual(code, 0)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["argv"], ["claude", "-p", "--resume", CLAUDE_SESSION])
        self.assertEqual(Path(plan["cwd"]), self.project.resolve())
        self.transcript.unlink()
        code, missing = self.run_cli(
            "import-sources", "resume-plan", "--session-id", CLAUDE_SESSION,
            "--index-path", str(self.index))
        self.assertEqual(code, 1)
        self.assertEqual(missing["status"], "pointer_missing")
        self.assertFalse(missing["executable"])

    def test_resume_plan_unknown_session_is_pointer_missing(self):
        self.assertEqual(self.apply()[0], 0)
        code, missing = self.run_cli(
            "import-sources", "resume-plan", "--session-id", "not-indexed",
            "--index-path", str(self.index))
        self.assertEqual(code, 1)
        self.assertEqual(missing["reason"], "session_not_indexed")

    def test_apply_rejects_removed_mode_flag(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args([
                    "import-sources", "apply", "--home-dir", str(self.home),
                    "--mode", "active"])

    def test_resume_plan_ambiguous_session_returns_nonzero(self):
        pointer = {"resume_argv": ["claude", "-p", "--resume", "shared"],
                   "transcript_path": str(self.transcript),
                   "project_root": str(self.project),
                   "canonical_root": str(self.project.resolve())}
        document = {"schema": "imported-sessions-index/1", "sessions": {
            "claude-code::shared": {**pointer, "session_id": "shared",
                                    "source_id": "claude-code"},
            "codex::shared": {**pointer, "session_id": "shared",
                              "source_id": "codex"}}}
        self.index.write_text(json.dumps(document), encoding="utf-8")
        code, plan = self.run_cli(
            "import-sources", "resume-plan", "--session-id", "shared",
            "--index-path", str(self.index))
        self.assertNotEqual(code, 0)
        self.assertEqual(plan["status"], "ambiguous_session_id")

    def test_apply_corrupt_index_exits_two(self):
        self.index.write_bytes(b"{broken")
        code, error = self.run_cli(
            "import-sources", "apply", "--home-dir", str(self.home),
            "--sources", "claude-code", "--index-path", str(self.index),
            "--no-onboard")
        self.assertEqual(code, 2)
        self.assertEqual(error["status"], "index_corrupt")

    def test_architecture_catalog_stays_aligned(self):
        root = Path(__file__).resolve().parents[1]
        result = audit_architecture_catalog_and_imports(root)
        self.assertTrue(result["aligned"],
                        result["unmapped_modules"] + result["dependency_violations"])


if __name__ == "__main__":
    unittest.main()
