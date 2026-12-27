"""Regression tests for inline/task/raw-output path normalization and fail-closed gate."""

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import dispatch_command as dc
from synodx.interfaces.governance import dispatch_governance_gate as gate
from synodx.orchestration.dispatch.dispatch_prompt import DispatchPromptError, compose_prompt, prompt_record


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_audit_args(root: Path, *, task_file, inline_file=None, raw_output=None,
                     wp_receipt=None):
    return SimpleNamespace(
        project_root=root,
        task_file=task_file,
        inline_file=list(inline_file or []),
        raw_output=raw_output if raw_output is not None else root / "evidence" / "raw.txt",
        wp_audit_receipt=wp_receipt if wp_receipt is not None else root / "evidence" / "wp.json",
        audit_exec_seat="REVIEW-1",
        audit_seat_pool="test-pool",
        audit_seat_model="test-model",
        wp_id="WP-1",
        slice_id="slice-1",
        code_anchor="a" * 40,
        now_ts=1700000000,
        evidence_ttl_seconds=None,
        no_record_usage=True,
        receipt=None,
    )


def _audit_patches(captured_prompts=None, reply_text="VERDICT: PASS\n"):
    def _fake_exec(runnable, prompt, root, **options):
        if captured_prompts is not None:
            captured_prompts.append(prompt)
        return {"ok": True, "exit_code": 0, "reply_text": reply_text, "duration_ms": 5}

    return mock.patch.multiple(
        dc,
        _audit_config_view=mock.MagicMock(return_value={"effective": {}}),
        compute_effective_governance_policy_digest=mock.MagicMock(return_value="0" * 64),
        _audit_seat_and_profile=mock.MagicMock(
            return_value=("openai-gpt", {"modes": ["ask"], "declared_readonly": True})
        ),
        effective_entry=mock.MagicMock(return_value=({"kind": "fake"}, {})),
        semantic_failure_patterns=mock.MagicMock(return_value=()),
        compute_executor_fingerprint=mock.MagicMock(return_value="fp-test"),
        _load_public_prior=mock.MagicMock(return_value={}),
        _audit_pricing_bundle=mock.MagicMock(return_value={}),
        _resolve_approved_plan_binding=mock.MagicMock(return_value=(None, None)),
        _audit_emit_telemetry=mock.MagicMock(),
        _post_invocation_evidence=mock.MagicMock(return_value=(None, None)),
        run_declarative_executor=mock.MagicMock(side_effect=_fake_exec),
    )


def _try_symlink(link_path: Path, target: Path, *, target_is_directory: bool = False) -> bool:
    try:
        os.symlink(str(target), str(link_path), target_is_directory=target_is_directory)
        return True
    except (OSError, NotImplementedError):
        return False


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


class DispatchInlineMaterialNormalizationTests(unittest.TestCase):
    def test_merged_materials_normalizes_intrarepo_abs_without_trellis_dedups_and_rejects_unc(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            outside = base / "outside.md"
            inside = repo / "docs" / "spec.md"
            inside.parent.mkdir(parents=True, exist_ok=True)
            inside.write_text("spec body\n", encoding="utf-8")
            outside.write_text("outside body\n", encoding="utf-8")

            abs_inside = str(inside.resolve())
            dup_inside = (
                abs_inside[0].swapcase() + abs_inside[1:]
                if os.name == "nt" and len(abs_inside) >= 2 and abs_inside[1] == ":"
                else abs_inside
            )
            merged = dc._merged_dispatch_materials(
                [abs_inside, dup_inside, str(outside.resolve())], repo, ()
            )
            self.assertEqual(len(merged), 2)
            self.assertIsInstance(merged[0], dc._RepoRelativeMaterial)
            self.assertEqual(str(merged[0]), "docs/spec.md")
            self.assertEqual(Path(os.fspath(merged[0])).resolve(), inside.resolve())
            self.assertEqual(str(merged[1]), str(outside.resolve()))

            forbidden = (
                r"\\server\share\a.md",
                "//server/share/a.md",
                r"\/server/share/a.md",
                r"/\server/share/a.md",
                "///server/share/a.md",
                r"\\\server\share\a.md",
                "docs/a\x00.md",
            )
            with mock.patch.object(Path, "is_file", side_effect=AssertionError("is_file called")):
                for bad in forbidden:
                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._merged_dispatch_materials([bad], repo, ())
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")

    def test_dispatch_audit_normalizes_paths_and_rejects_unc_task_file_before_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            task = repo / "coordination" / "task.md"
            mat = repo / "docs" / "mat.md"
            raw_out = repo / "coordination" / "evidence" / "raw.txt"
            task.parent.mkdir(parents=True, exist_ok=True)
            mat.parent.mkdir(parents=True, exist_ok=True)
            task.write_text("# Task\ncheck me\n", encoding="utf-8")
            mat.write_text("material content\n", encoding="utf-8")

            args = _make_audit_args(
                repo,
                task_file=str(task.resolve()),
                inline_file=[str(mat.resolve())],
                raw_output=str(raw_out.resolve()),
            )
            with _audit_patches():
                receipt, code = dc._dispatch_audit(args)

            self.assertEqual(code, 0)
            self.assertEqual(receipt["prompt"]["task_file"], "coordination/task.md")
            self.assertEqual(receipt["materials"][0]["path"], "docs/mat.md")
            self.assertEqual(receipt["output"]["file"], "coordination/evidence/raw.txt")
            self.assertTrue(gate._prompt_digest_ok(task, receipt, repo, commit=None))

            unc_tasks = (
                r"\\server\share\task.md",
                "//server/share/task.md",
                r"\/server/share/task.md",
                r"/\server/share/task.md",
                "///server/share/task.md",
            )
            for bad_task in unc_tasks:
                bad_args = _make_audit_args(
                    repo, task_file=bad_task, raw_output=str(raw_out.resolve())
                )
                with _audit_patches(), mock.patch.object(dc, "load_task_prompt") as mocked_load:
                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._dispatch_audit(bad_args)
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")
                    mocked_load.assert_not_called()

    def test_local_symlink_targeting_unc_and_raw_prefix_normalization_rejected_read_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            task = repo / "task.md"
            mat = repo / "mat.md"
            link_file = repo / "local_link.md"
            out_link = repo / "out_link.txt"
            repo.mkdir(parents=True, exist_ok=True)
            task.write_text("task\n", encoding="utf-8")
            mat.write_text("mat\n", encoding="utf-8")
            link_file.write_text("placeholder\n", encoding="utf-8")

            for bad_raw in ("///server/share/out.txt", r"\\\server\share\out.txt",
                            r"/\server/share/out.txt"):
                args = _make_audit_args(repo, task_file=str(task), raw_output=bad_raw)
                with (
                    _audit_patches(),
                    mock.patch.object(dc, "write_reply") as mock_write,
                    mock.patch.object(Path, "mkdir") as mock_mkdir,
                ):
                    with self.assertRaises(OSError):
                        dc._dispatch_audit(args)
                    dc._audit_emit_telemetry.assert_called_once()
                    tkw = dc._audit_emit_telemetry.call_args.kwargs
                    self.assertFalse(tkw["ok"])
                    self.assertEqual(tkw["semantic_state"], "io_error")
                    self.assertEqual(tkw["error_code"], "audit_raw_output_write_failed")
                    self.assertFalse(tkw["timed_out"])
                    self.assertEqual(tkw["duration_ms"], 0)
                    self.assertIsNone(tkw["audit_verdict"])
                    dc.run_declarative_executor.assert_not_called()
                    with self.assertRaises(OSError):
                        dc._save_audit_raw_output(args, "VERDICT: PASS\n")
                    mock_mkdir.assert_not_called()
                    mock_write.assert_not_called()

            orig_resolve = Path.resolve

            def _fake_resolve(self, strict=False):
                if self.name in ("local_link.md", "out_link.txt"):
                    return Path(r"\\server\share\file.txt")
                return orig_resolve(self, strict=strict)

            with mock.patch.object(Path, "resolve", _fake_resolve):
                with mock.patch.object(dc, "load_task_prompt") as mock_load, _audit_patches():
                    t_args = _make_audit_args(
                        repo, task_file=str(link_file), raw_output=str(repo / "ok.txt")
                    )
                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._dispatch_audit(t_args)
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")
                    mock_load.assert_not_called()

                with self.assertRaises(DispatchPromptError) as ctx:
                    dc._merged_dispatch_materials([str(link_file)], repo, ())
                self.assertEqual(ctx.exception.code, "inline_file_unreadable")

                w_args = _make_audit_args(repo, task_file=str(task), raw_output=str(out_link))
                with (
                    _audit_patches(),
                    mock.patch.object(dc, "write_reply") as mock_write,
                    mock.patch.object(Path, "mkdir") as mock_mkdir,
                ):
                    with self.assertRaises(OSError):
                        dc._dispatch_audit(w_args)
                    dc._audit_emit_telemetry.assert_called_once()
                    tkw = dc._audit_emit_telemetry.call_args.kwargs
                    self.assertFalse(tkw["ok"])
                    self.assertEqual(tkw["semantic_state"], "io_error")
                    self.assertEqual(tkw["error_code"], "audit_raw_output_write_failed")
                    dc.run_declarative_executor.assert_not_called()
                    with self.assertRaises(OSError):
                        dc._save_audit_raw_output(w_args, "VERDICT: PASS\n")
                    mock_mkdir.assert_not_called()
                    mock_write.assert_not_called()
                self.assertFalse(out_link.exists())

    def test_subdir_cwd_with_same_filename_reads_and_records_same_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            sub = repo / "sub"
            sub.mkdir(parents=True, exist_ok=True)
            (repo / "task.md").write_text("ROOT TASK CONTENT\n", encoding="utf-8")
            (sub / "task.md").write_text("SUB TASK CONTENT\n", encoding="utf-8")
            (repo / "mat.md").write_text("ROOT MAT CONTENT\n", encoding="utf-8")
            (sub / "mat.md").write_text("SUB MAT CONTENT\n", encoding="utf-8")

            captured = []
            old_cwd = os.getcwd()
            try:
                os.chdir(sub)
                args = _make_audit_args(
                    repo,
                    task_file="task.md",
                    inline_file=["mat.md"],
                    raw_output="out.txt",
                )
                with _audit_patches(captured_prompts=captured):
                    receipt, code = dc._dispatch_audit(args)
            finally:
                os.chdir(old_cwd)

            self.assertEqual(code, 0)
            self.assertEqual(len(captured), 1)
            self.assertIn("SUB TASK CONTENT", captured[0])
            self.assertIn("SUB MAT CONTENT", captured[0])
            self.assertNotIn("ROOT TASK CONTENT", captured[0])
            self.assertNotIn("ROOT MAT CONTENT", captured[0])
            self.assertEqual(receipt["prompt"]["task_file"], "sub/task.md")
            self.assertEqual(receipt["materials"][0]["path"], "sub/mat.md")
            self.assertEqual(receipt["output"]["file"], "sub/out.txt")
            self.assertTrue(gate._prompt_digest_ok(sub / "task.md", receipt, repo, commit=None))

    def test_raw_output_preserves_os_write_semantics_with_symlink_parent_dotdot(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            real_inner = repo / "deep" / "nested"
            outside_nested = base / "outside" / "nested"
            real_inner.mkdir(parents=True, exist_ok=True)
            outside_nested.mkdir(parents=True, exist_ok=True)

            sym_in = repo / "sym_in"
            sym_out = repo / "sym_out"
            in_target = sym_in / ".." / "out_in.txt"
            out_target = sym_out / ".." / "out_ext.txt"

            has_sym = _try_symlink(sym_in, real_inner, target_is_directory=True) and _try_symlink(
                sym_out, outside_nested, target_is_directory=True
            )
            if has_sym:
                seen_paths = []
                real_write = dc.write_reply

                def _spy_write(target, text):
                    seen_paths.append(target)
                    return real_write(target, text)

                repo_resolved = repo.resolve()
                args = _make_audit_args(repo, task_file=repo / "t.md", raw_output=str(in_target))
                with mock.patch.object(dc, "write_reply", side_effect=_spy_write):
                    raw_path, _, _ = dc._save_audit_raw_output(args, "hello\n")
                expected_in = in_target.resolve(strict=False)
                self.assertEqual(seen_paths, [Path(str(in_target))])
                self.assertEqual(raw_path, Path(str(in_target)))
                self.assertTrue(expected_in.is_file())
                self.assertEqual(
                    dc._repo_rel_if_confined(raw_path, repo),
                    expected_in.relative_to(repo_resolved).as_posix(),
                )

                args_ext = _make_audit_args(
                    repo, task_file=repo / "t.md", raw_output=str(out_target)
                )
                raw_ext, _, _ = dc._save_audit_raw_output(args_ext, "outside\n")
                expected_out = out_target.resolve(strict=False)
                self.assertTrue(expected_out.is_file())
                if expected_out != repo_resolved and repo_resolved in expected_out.parents:
                    self.assertEqual(
                        dc._repo_rel_if_confined(raw_ext, repo),
                        expected_out.relative_to(repo_resolved).as_posix(),
                    )
                else:
                    self.assertEqual(dc._repo_rel_if_confined(raw_ext, repo), str(raw_ext))
                if os.name != "nt":
                    self.assertEqual(dc._repo_rel_if_confined(raw_path, repo), "deep/out_in.txt")
                    self.assertEqual(dc._repo_rel_if_confined(raw_ext, repo), str(raw_ext))

            orig_resolve = Path.resolve

            def _fake_resolve(self, strict=False):
                if self == in_target:
                    return (repo / "deep" / "out_in.txt").resolve(strict=False)
                if self == out_target:
                    return (base / "outside" / "out_ext.txt").resolve(strict=False)
                return orig_resolve(self, strict=strict)

            mock_seen = []
            with (
                mock.patch.object(Path, "resolve", _fake_resolve),
                mock.patch.object(Path, "mkdir"),
                mock.patch.object(
                    dc, "write_reply", side_effect=lambda p, t: mock_seen.append(p)
                ),
                mock.patch.object(Path, "read_bytes", return_value=b"hello\n"),
            ):
                args = _make_audit_args(
                    repo, task_file=repo / "t.md", raw_output=str(in_target)
                )
                raw_path, _, _ = dc._save_audit_raw_output(args, "hello\n")
                self.assertEqual(mock_seen, [Path(str(in_target))])
                self.assertEqual(dc._repo_rel_if_confined(raw_path, repo), "deep/out_in.txt")
                self.assertEqual(dc._repo_rel_if_confined(out_target, repo), str(out_target))

    def test_historical_receipt_intrarepo_abs_and_working_tree_symlink_to_other_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            _git(repo, "init")
            _git(repo, "config", "core.autocrlf", "false")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")
            task = repo / "task.md"
            file_a = repo / "docs" / "a.md"
            file_b = repo / "docs" / "b.md"
            task.write_bytes(b"# Historical Task\n")
            file_a.write_bytes(b"ORIGINAL A CONTENT\n")
            file_b.write_bytes(b"OTHER B CONTENT\n")

            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial")
            commit = _git(repo, "rev-parse", "HEAD")

            abs_task = str(task.resolve())
            abs_a = str(file_a.resolve())
            prompt_text, materials = compose_prompt(task.read_text(encoding="utf-8"), [abs_a])
            receipt = {
                "prompt": prompt_record(prompt_text, abs_task),
                "materials": materials,
            }
            self.assertEqual(materials[0]["path"], abs_a)
            self.assertTrue(gate._prompt_digest_ok(task, receipt, repo, commit))

            file_a.unlink()
            if not _try_symlink(file_a, file_b):
                file_a.write_text("OTHER B CONTENT\n", encoding="utf-8")
                orig_resolve = Path.resolve

                def _symlink_like_resolve(self, strict=False):
                    if self.name == "a.md":
                        return orig_resolve(file_b, strict=strict)
                    return orig_resolve(self, strict=strict)

                with mock.patch.object(Path, "resolve", _symlink_like_resolve):
                    resolved = gate._resolve_material_bytes(repo, commit, materials[0])
                    self.assertEqual(resolved, b"ORIGINAL A CONTENT\n")
                    self.assertTrue(gate._prompt_digest_ok(task, receipt, repo, commit))
            else:
                resolved = gate._resolve_material_bytes(repo, commit, materials[0])
                self.assertEqual(resolved, b"ORIGINAL A CONTENT\n")
                self.assertTrue(gate._prompt_digest_ok(task, receipt, repo, commit))

    def test_fail_closed_rejects_outside_abs_unc_traversal_nul_symlink_and_resolve_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir(parents=True, exist_ok=True)
            outside = base / "secret.md"
            outside.write_text("secret\n", encoding="utf-8")
            inside = repo / "docs" / "ok.md"
            inside.parent.mkdir(parents=True, exist_ok=True)
            inside.write_text("ok\n", encoding="utf-8")
            raw_secret = outside.read_bytes()
            raw_ok = inside.read_bytes()

            bad_paths = (
                str(outside.resolve()),
                r"\\server\share\secret.md",
                "//server/share/secret.md",
                r"\/server/share/secret.md",
                r"/\server/share/secret.md",
                "///server/share/secret.md",
                "../secret.md",
                str(repo / "docs" / ".." / ".." / "secret.md"),
                "docs/ok\x00.md",
                str(repo.resolve()),
            )
            for bad in bad_paths:
                self.assertIsNone(gate._resolve_material_git_rel(repo, bad))
                item = {"path": bad, "sha256": _sha(raw_secret), "bytes": len(raw_secret)}
                self.assertIsNone(gate._resolve_material_bytes(repo, None, item))

            esc_link = repo / "docs" / "escape.md"
            item_rel = {"path": "docs/escape.md", "sha256": _sha(raw_secret), "bytes": len(raw_secret)}
            item_abs = {
                "path": str(esc_link),
                "sha256": _sha(raw_secret),
                "bytes": len(raw_secret),
            }
            if _try_symlink(esc_link, outside):
                self.assertIsNone(gate._resolve_material_bytes(repo, None, item_rel))
                self.assertIsNone(gate._resolve_material_bytes(repo, None, item_abs))
            else:
                orig_resolve = Path.resolve

                def _escape_resolve(self, strict=False):
                    if self.name == "escape.md":
                        return orig_resolve(outside, strict=strict)
                    return orig_resolve(self, strict=strict)

                with mock.patch.object(Path, "resolve", _escape_resolve):
                    self.assertIsNone(gate._resolve_material_bytes(repo, None, item_rel))
                    self.assertIsNone(gate._resolve_material_bytes(repo, None, item_abs))

            inside_abs = str(inside.resolve())
            ok_abs_item = {"path": inside_abs, "sha256": _sha(raw_ok), "bytes": len(raw_ok)}
            ok_rel_item = {"path": "docs/ok.md", "sha256": _sha(raw_ok), "bytes": len(raw_ok)}
            for exc_cls in (OSError, ValueError, RuntimeError):
                with mock.patch.object(Path, "resolve", side_effect=exc_cls("boom")):
                    self.assertIsNone(gate._resolve_material_git_rel(repo, inside_abs))
                    self.assertIsNone(gate._resolve_material_bytes(repo, None, ok_abs_item))
                    self.assertIsNone(gate._resolve_material_bytes(repo, None, ok_rel_item))

    def test_fail_closed_rejects_header_path_confusion_and_sha_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            task = repo / "task.md"
            mat = repo / "docs" / "mat.md"
            mat.parent.mkdir(parents=True, exist_ok=True)
            task.write_text("# Task\n", encoding="utf-8")
            mat.write_text("immutable material\n", encoding="utf-8")

            abs_mat = str(mat.resolve())
            prompt_text, materials = compose_prompt(task.read_text(encoding="utf-8"), [abs_mat])
            receipt = {
                "prompt": prompt_record(prompt_text, "task.md"),
                "materials": materials,
            }
            self.assertTrue(gate._prompt_digest_ok(task, receipt, repo, commit=None))

            confused = {
                "prompt": dict(receipt["prompt"]),
                "materials": [{**materials[0], "path": "docs/mat.md"}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, confused, repo, commit=None))

            tampered_sha = {
                "prompt": dict(receipt["prompt"]),
                "materials": [{**materials[0], "sha256": "0" * 64}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, tampered_sha, repo, commit=None))

            tampered_bytes = {
                "prompt": dict(receipt["prompt"]),
                "materials": [{**materials[0], "bytes": materials[0]["bytes"] + 1}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, tampered_bytes, repo, commit=None))

    def test_read_path_strict_resolve_rejects_missing_parent_dotdot_folding(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir(parents=True, exist_ok=True)
            task = repo / "task.md"
            mat = repo / "mat.md"
            task.write_text("# Real Task\n", encoding="utf-8")
            mat.write_text("real material\n", encoding="utf-8")
            self.assertFalse((repo / "missing_dir").exists())

            cases = (
                ("missing_dir/../task.md", "missing_dir/../mat.md"),
                (str(repo / "missing_dir" / ".." / "task.md"),
                 str(repo / "missing_dir" / ".." / "mat.md")),
            )
            old_cwd = os.getcwd()
            try:
                os.chdir(repo)
                for bad_task, bad_mat in cases:
                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._resolve_actual_read_path(bad_task, repo)
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")

                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._resolve_actual_read_path(bad_mat, repo)
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")

                    with self.assertRaises(DispatchPromptError) as ctx:
                        dc._merged_dispatch_materials([bad_mat], repo, ())
                    self.assertEqual(ctx.exception.code, "inline_file_unreadable")

                    bad_task_args = _make_audit_args(repo, task_file=bad_task)
                    with _audit_patches(), mock.patch.object(dc, "load_task_prompt") as mock_load:
                        with self.assertRaises(DispatchPromptError) as ctx:
                            dc._dispatch_audit(bad_task_args)
                        self.assertEqual(ctx.exception.code, "inline_file_unreadable")
                        mock_load.assert_not_called()

                    bad_mat_args = _make_audit_args(
                        repo, task_file=str(task), inline_file=[bad_mat]
                    )
                    with _audit_patches():
                        with self.assertRaises(DispatchPromptError) as ctx:
                            dc._dispatch_audit(bad_mat_args)
                        self.assertEqual(ctx.exception.code, "inline_file_unreadable")
                        dc.run_declarative_executor.assert_not_called()
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
