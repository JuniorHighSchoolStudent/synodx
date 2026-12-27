"""Tests for structured_writeset_metadata@1.0 across dispatch, wave, and governance gate."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli import dispatch_command as dc
from synodx.interfaces.governance import dispatch_governance_gate as dgg
from synodx.interfaces.cli import dispatch_wave as dw


class StructuredWritesetNormalizationTests(unittest.TestCase):
    def test_valid_paths_normalized_and_sorted(self) -> None:
        args = SimpleNamespace(write_set=["b/file.py,a/file.py", "a/file.py"])
        self.assertEqual(dc._parse_cli_write_set(args), ["a/file.py", "b/file.py"])

    def test_omitted_cli_write_set_returns_none(self) -> None:
        self.assertIsNone(dc._parse_cli_write_set(SimpleNamespace(write_set=None)))

    def test_empty_cli_write_set_fails_closed(self) -> None:
        for bad in ([""], [" , ", ""], []):
            with self.assertRaises(dc.DispatchProfileError) as ctx:
                dc._parse_cli_write_set(SimpleNamespace(write_set=bad))
            self.assertEqual(ctx.exception.code, "declared_write_set_empty")

    def test_invalid_paths_rejected_fail_closed(self) -> None:
        bad_paths = [
            "C:\\repo\\a.py",
            "\\\\server\\share\\a.py",
            "../secret.py",
            "a/../b.py",
            ".git/config",
            "sub/.GIT/HEAD",
            "a\x00b.py",
            "a\nb.py",
            "a\x7fb.py",
        ]
        for bad in bad_paths:
            with self.assertRaises(dc.DispatchProfileError) as ctx:
                dc._normalize_structured_writeset_path(bad)
            self.assertEqual(ctx.exception.code, "invalid_writeset_path")

    def test_non_list_or_non_str_writeset_rejected(self) -> None:
        for bad in (None, "a.py", [123], {"a.py"}):
            with self.assertRaises(dc.DispatchProfileError) as ctx:
                dc._normalize_structured_writeset_list(bad)
            self.assertEqual(ctx.exception.code, "declared_write_set_invalid")


class TrellisAndPackagedRunTests(unittest.TestCase):
    def test_trellis_explicit_empty_or_invalid_fails_before_snapshot(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = root / ".trellis" / "tasks" / "t1"
            tdir.mkdir(parents=True)
            manifest = tdir / "implement.jsonl"
            manifest.write_text(
                json.dumps({"wp_id": "WP-1", "task_trait": "domain_module", "write_set": []}) + "\n",
                encoding="utf-8",
            )
            args = SimpleNamespace(trellis_task="t1", wp_id="WP-1")
            with mock.patch("synodx.telemetry.bootstrap.trellis_dispatch_context.resolve_trellis_plugin_state", return_value="enabled"):
                with self.assertRaises(dc.DispatchProfileError) as ctx:
                    dc._precheck_trellis_manifest_write_set(root, args)
            self.assertEqual(ctx.exception.code, "declared_write_set_empty")

    def test_cli_vs_trellis_conflict_fails_closed(self) -> None:
        receipt = {}
        args = SimpleNamespace()
        with self.assertRaises(dc.DispatchProfileError) as ctx:
            dc._resolve_structured_write_set_for_dispatch(
                args, receipt, ["a.py"], ["b.py"]
            )
        self.assertEqual(ctx.exception.code, "write_set_metadata_conflict")
        self.assertNotIn("declared_write_set", receipt)

    def test_cli_and_trellis_match_writes_top_level_receipt(self) -> None:
        receipt = {}
        args = SimpleNamespace()
        resolved = dc._resolve_structured_write_set_for_dispatch(
            args, receipt, ["a.py", "b.py"], ["a.py", "b.py"]
        )
        self.assertEqual(resolved, ["a.py", "b.py"])
        self.assertEqual(receipt["declared_write_set"], ["a.py", "b.py"])
        self.assertEqual(receipt["declared_write_set_source"], "cli_and_trellis")

    def test_adapt_packaged_patch_runnable_uses_declared_write_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            runnable = {
                "capability_boundary": {"execution_style": "packaged_context_patch_apply"},
                "argv_template": ["python", "-m", "patch-apply-exec", "--", "run"],
            }
            prompt = "Free-form prompt without markdown write set.\n"
            _, want_commit, _ = dc._extract_packaged_verify_and_commit(
                prompt, None, True, None, declared_write_set=["src/app.py"]
            )
            self.assertTrue(want_commit)
            adapted, _ = dc._adapt_packaged_patch_runnable(
                runnable, prompt, root,
                args=SimpleNamespace(work_workspace=root, commit_work=True),
                declared_write_set=["src/app.py"],
            )
            argv = adapted["argv_template"]
            self.assertIn("--allow-path", argv)
            self.assertIn("src/app.py", argv)
            self.assertIn("--commit", argv)


class WaveStructuredWritesetTests(unittest.TestCase):
    def test_wave_rejects_explicit_empty_stage_write_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(write_set=None, trellis_task=None, wp_id=None)
            with self.assertRaises(dc.DispatchProfileError) as ctx:
                dw._resolve_wave_stage_write_set(
                    "s1", {"write_set": []}, args, Path(tmp), "## Exclusive Write Set\n- `a.py`\n", dc
                )
            self.assertEqual(ctx.exception.code, "declared_write_set_empty")

    def test_wave_conflict_and_idempotent_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(write_set=["a.py"], trellis_task=None, wp_id=None)
            with self.assertRaises(ValueError) as ctx:
                dw._resolve_wave_stage_write_set(
                    "s1", {"write_set": ["b.py"]}, args, Path(tmp), "free form", dc
                )
            self.assertIn("write_set_metadata_conflict:s1", str(ctx.exception))

            args_ok = SimpleNamespace(write_set=None, trellis_task=None, wp_id=None)
            resolved = dw._resolve_wave_stage_write_set(
                "s1", {"write_set": ["b.py", "a.py"]}, args_ok, Path(tmp), "free form", dc
            )
            self.assertEqual(resolved, ["a.py", "b.py"])
            self.assertEqual(args_ok.write_set, ["a.py", "b.py"])
            self.assertEqual(dc._parse_cli_write_set(args_ok), ["a.py", "b.py"])

    def test_wave_rejects_malformed_trellis_manifest_even_with_valid_stage_write_set(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = root / ".trellis" / "tasks" / "t1"
            tdir.mkdir(parents=True)
            (tdir / "implement.jsonl").write_text("{bad json\n", encoding="utf-8")
            args = SimpleNamespace(write_set=None, trellis_task="t1", wp_id="WP-1")
            with mock.patch("synodx.telemetry.bootstrap.trellis_dispatch_context.resolve_trellis_plugin_state", return_value="enabled"):
                with self.assertRaises(dc.DispatchProfileError) as ctx:
                    dw._resolve_wave_stage_write_set(
                        "s1", {"write_set": ["a.py"]}, args, root, "## Exclusive Write Set\n- `a.py`\n", dc
                    )
            self.assertEqual(str(ctx.exception), "trellis_manifest_invalid")


class GovernanceGateStructuredWritesetTests(unittest.TestCase):
    def test_gate_prefers_declared_write_set_and_supports_dir_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_file = root / "task.md"
            task_file.write_text("Free form task without markdown write set.", encoding="utf-8")
            receipt = {"prompt": {"task_file": "task.md"}, "declared_write_set": ["synodx"]}
            entry = {
                "commit": "abc123",
                "files": [{"path": "synodx/sub/mod.py"}],
            }
            violations = []
            ok = dgg._check_task_scope(entry, receipt, [], False, root, root, violations)
            self.assertTrue(ok)
            self.assertEqual(violations, [])

    def test_gate_fails_closed_on_empty_or_invalid_declared_write_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_file = root / "task.md"
            task_file.write_text("## Exclusive Write Set\n- `a.py`\n", encoding="utf-8")
            for bad_ws, expected_code in (
                ([], "declared_write_set_empty"),
                (None, "declared_write_set_invalid"),
                ([".git/config"], "invalid_writeset_path"),
            ):
                receipt = {"prompt": {"task_file": "task.md"}, "declared_write_set": bad_ws}
                entry = {"commit": "abc123", "files": []}
                violations = []
                ok = dgg._check_task_scope(entry, receipt, [], False, root, root, violations)
                self.assertFalse(ok)
                self.assertEqual(violations[0]["code"], expected_code)

    def test_gate_legacy_receipt_without_key_falls_back_to_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_file = root / "task.md"
            task_file.write_text("## Exclusive Write Set\n- `a.py`\n", encoding="utf-8")
            receipt = {"prompt": {"task_file": "task.md"}}
            entry = {"commit": "abc123", "files": [{"path": "a.py"}]}
            violations = []
            ok = dgg._check_task_scope(entry, receipt, [], False, root, root, violations)
            self.assertTrue(ok)
            self.assertEqual(violations, [])

    def test_cli_write_set_rejects_empty_segments_and_edge_whitespace(self) -> None:
        for bad_raw, expected in (
            (["", "a.py"], "declared_write_set_empty"),
            (["a.py,"], "declared_write_set_empty"),
            ([" , "], "declared_write_set_empty"),
            (["\ta.py"], "invalid_writeset_path"),
            (["a.py\n"], "invalid_writeset_path"),
        ):
            args = SimpleNamespace(write_set=bad_raw)
            with self.assertRaises(dc.DispatchProfileError) as ctx:
                dc._parse_cli_write_set(args)
            self.assertEqual(str(ctx.exception), expected)

    def test_trellis_precheck_blocks_traversal_and_malformed_with_empty_ws(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args_trav = SimpleNamespace(trellis_task="../../outside", wp_id="WP-1")
            with mock.patch("synodx.telemetry.bootstrap.trellis_dispatch_context.resolve_trellis_plugin_state", return_value="enabled"):
                with self.assertRaises(dc.DispatchProfileError) as ctx:
                    dc._precheck_trellis_manifest_write_set(root, args_trav)
                self.assertEqual(str(ctx.exception), "invalid_trellis_task_id")

                tdir = root / ".trellis" / "tasks" / "t1"
                tdir.mkdir(parents=True)
                (tdir / "implement.jsonl").write_text('{"wp_id": "WP-1", "write_set": []}\n{bad json\n', encoding="utf-8")
                args_empty = SimpleNamespace(trellis_task="t1", wp_id="WP-1")
                with self.assertRaises(dc.DispatchProfileError) as ctx2:
                    dc._precheck_trellis_manifest_write_set(root, args_empty)
                self.assertEqual(str(ctx2.exception), "declared_write_set_empty")

    def test_dispatch_end_to_end_cli_vs_trellis_conflict_not_masked_by_hold(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = root / ".trellis" / "tasks" / "t1"
            tdir.mkdir(parents=True)
            (tdir / "implement.jsonl").write_text('{"wp_id": "WP-1", "write_set": ["a.py"]}\n', encoding="utf-8")
            task_file = root / "task.md"
            task_file.write_text("## Exclusive Write Set\n- `b.py`\n", encoding="utf-8")
            args = SimpleNamespace(
                project_root=str(root), sync_matrix=False, task_file=str(task_file),
                audit_roles=None, trellis_task="t1", wp_id="WP-1", write_set=["b.py"],
                evidence_ttl_seconds=None, exec_roles=None, complexity="auto", auto_escalate=None,
                now_ts=None, author_family=[],
            )
            with mock.patch("synodx.telemetry.bootstrap.trellis_dispatch_context.resolve_trellis_plugin_state", return_value="enabled"):
                with self.assertRaises(dc.DispatchProfileError) as ctx:
                    dc._dispatch(args)
            self.assertEqual(str(ctx.exception), "write_set_metadata_conflict")

    def test_gate_allowed_paths_and_trellis_conflict_and_proxy_dir_and_no_py(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".synodx.json").write_text('{"enabled_plugins": ["trellis"]}', encoding="utf-8")
            tdir = root / ".trellis" / "tasks" / "t1"
            tdir.mkdir(parents=True)
            (tdir / "implement.jsonl").write_text('{"wp_id": "WP-1", "write_set": ["a.py"]}\n', encoding="utf-8")
            task_file = root / "task.md"
            task_file.write_text("## Exclusive Write Set\n- `a.py`\n", encoding="utf-8")

            # 1. declared_write_set exceeds allowed_paths even when extra file not committed
            v1 = []
            ok1 = dgg._check_task_scope(
                {"commit": "c1", "allowed_paths": ["a.py"], "files": [{"path": "a.py"}]},
                {"prompt": {"task_file": "task.md"}, "declared_write_set": ["a.py", "b.py"]},
                [], False, root, root, v1,
            )
            self.assertFalse(ok1)
            self.assertTrue(any(x["code"] == "write_set_metadata_conflict" for x in v1))

            # 2. Trellis implement.jsonl conflict
            v2 = []
            ok2 = dgg._check_task_scope(
                {"commit": "c2", "files": [{"path": "b.py"}]},
                {"prompt": {"task_file": "task.md"}, "declared_write_set": ["b.py"],
                 "trellis_package": {"task_id": "t1", "wp_id": "WP-1"}},
                [], False, root, root, v2,
            )
            self.assertFalse(ok2)
            self.assertTrue(any(x["code"] == "write_set_metadata_conflict" for x in v2))

            # 3. Mixed proxy receipt inheriting author's structured directory ["src"]
            from unittest import mock
            proxy_task = root / "proxy_task.md"
            proxy_task.write_text("# Proxy task without markdown write set\n", encoding="utf-8")
            v3 = []
            with mock.patch("synodx.interfaces.governance.dispatch_governance_gate._prompt_digest_ok", return_value=True):
                ok3 = dgg._check_task_scope(
                    {"commit": "c3", "files": [{"path": "src/a.py"}]},
                    {"prompt": {"task_file": "proxy_task.md"}},
                    [{"prompt": {"task_file": "proxy_task.md"}, "declared_write_set": ["src"]}],
                    False, root, root, v3,
                )
            self.assertTrue(ok3)
            self.assertEqual(v3, [])

            # 4. No .py files committed, but authoring receipt has empty declared_write_set
            v4 = []
            ok4 = dgg._check_task_scope(
                {"commit": "c4", "files": [{"path": "README.md"}]},
                {"prompt": {"task_file": "task.md"}, "declared_write_set": ["README.md"]},
                [{"prompt": {"task_file": "task.md"}, "declared_write_set": []}],
                False, root, root, v4,
            )
            self.assertFalse(ok4)
            self.assertTrue(any(x["code"] == "declared_write_set_empty" for x in v4))

    def test_no_mock_real_config_trellis_precheck_and_dispatch(self) -> None:
        from types import SimpleNamespace
        from synodx.interfaces.cli import cli, dispatch_command as dc

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "coordination").mkdir(parents=True, exist_ok=True)
            (root / "coordination" / "project-config.json").write_text(
                json.dumps({"schema": "project-coop-config/1", "enabled_plugins": ["project_spec.trellis"]}),
                encoding="utf-8",
            )
            task_dir = root / ".trellis" / "tasks" / "t1"
            task_dir.mkdir(parents=True, exist_ok=True)
            (task_dir / "implement.jsonl").write_text(
                json.dumps({"wp_id": "WP-1", "write_set": ["a.py"]}) + "\n"
                + json.dumps({"wp_id": "WP-EMPTY", "write_set": []}) + "\n",
                encoding="utf-8",
            )
            prompt_file = root / "task.md"
            prompt_file.write_text("# Task\n", encoding="utf-8")

            # (a) Normal Trellis package resolves declared_write_set without mock
            args_a = SimpleNamespace(trellis_task="t1", wp_id="WP-1", write_set=None)
            trellis_ws = dc._precheck_trellis_manifest_write_set(root, args_a)
            self.assertEqual(trellis_ws, ["a.py"])
            receipt_a: dict = {}
            dc._resolve_structured_write_set_for_dispatch(args_a, receipt_a, None, trellis_ws)
            self.assertEqual(receipt_a["declared_write_set"], ["a.py"])
            self.assertEqual(receipt_a["declared_write_set_source"], "trellis_manifest")

            # (b) Explicit empty write_set: [] in implement.jsonl is rejected without mock
            args_b = SimpleNamespace(trellis_task="t1", wp_id="WP-EMPTY", write_set=None)
            with self.assertRaises(dc.DispatchProfileError) as ctx_b:
                dc._precheck_trellis_manifest_write_set(root, args_b)
            self.assertEqual(str(ctx_b.exception), "declared_write_set_empty")

            # (c) CLI --write-set b.py vs Trellis ["a.py"] in real _dispatch returns rc=2
            rc_c = cli.main([
                "dispatch",
                "--project-root", str(root),
                "--task-file", str(prompt_file),
                "--trellis-task", "t1",
                "--wp-id", "WP-1",
                "--write-set", "b.py",
            ])
            self.assertEqual(rc_c, 2)

            # (d) Missing implement.jsonl in _dispatch returns hold (rc=1), not rc=2
            rc_d = cli.main([
                "dispatch",
                "--project-root", str(root),
                "--task-file", str(prompt_file),
                "--trellis-task", "t-missing",
                "--wp-id", "WP-1",
            ])
            self.assertEqual(rc_d, 1)

    def test_gate_empty_allowed_paths_and_proxy_inheritance_conflict(self) -> None:
        from unittest import mock
        from synodx.interfaces.governance import dispatch_governance_gate as dgg

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task.md").write_text("# Task\n", encoding="utf-8")

            # (e) Explicit allowed_paths=[] rejects any declared_write_set and committed file
            v_e: list[dict] = []
            ok_e = dgg._check_task_scope(
                {"commit": "ce", "allowed_paths": [], "files": [{"path": "a.py"}]},
                {"prompt": {"task_file": "task.md"}, "declared_write_set": ["a.py"]},
                [], False, root, root, v_e,
            )
            self.assertFalse(ok_e)
            codes_e = {x["code"] for x in v_e}
            self.assertIn("write_set_metadata_conflict", codes_e)
            self.assertIn("commit_file_not_in_task_scope", codes_e)

            # (f) Legacy proxy receipt inheriting author's ["a.py", "b.py"] with allowed_paths=["a.py"]
            v_f: list[dict] = []
            with mock.patch("synodx.interfaces.governance.dispatch_governance_gate._prompt_digest_ok", return_value=True):
                ok_f = dgg._check_task_scope(
                    {"commit": "cf", "allowed_paths": ["a.py"], "files": [{"path": "a.py"}]},
                    {"prompt": {"task_file": "task.md"}},
                    [{"prompt": {"task_file": "task.md"}, "declared_write_set": ["a.py", "b.py"]}],
                    False, root, root, v_f,
                )
            self.assertFalse(ok_f)
            self.assertTrue(any(x["code"] == "write_set_metadata_conflict" for x in v_f))


if __name__ == "__main__":
    unittest.main()
