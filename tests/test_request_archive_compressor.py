"""Tests for lossless deterministic historical request archive compression."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.interfaces.governance import doc_truth_auditor
from synodx.telemetry.gc import request_archive_compressor as rac
from synodx.telemetry.gc.request_archive_compressor import ARCHIVE_FILENAME, MANIFEST_FILENAME, MANIFEST_SCHEMA, PLAN_SCHEMA, RequestArchiveCompressionError, apply_request_archive_compression, plan_request_archive_compression, restore_request_archive, verify_request_archives


def payload(index, size=4096):
    seed = ("%d:" % index).encode("utf-8")
    return (seed * (size // len(seed) + 1))[:size]


def write_file(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    target.write_bytes(data)
    return target


def make_root(base):
    root = Path(base)
    (root / "coordination" / "requests").mkdir(parents=True, exist_ok=True)
    return root


def add_request(root, rid, files):
    req_dir = root / "coordination" / "requests" / rid
    req_dir.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        write_file(req_dir / rel, data)
    return req_dir


def make_project(base, requests):
    root = make_root(base)
    for rid, files in requests.items():
        add_request(root, rid, {"result.md": b"# result\n", **files})
    return root


def entry_by_id(plan, rid):
    return next(item for item in plan["entries"] if item["request_id"] == rid)


def candidate_paths(entry):
    return [item["rel_path"] for item in entry["candidates"]]


def run_cli(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


class ProtectionScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rac-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_full_repo_markup_governance_and_core_protection(self):
        root = make_root(self.tmp / "protect")
        rid = "req-20261201"
        req_dir = root / "coordination" / "requests" / rid
        add_request(root, rid, {
            "result.md": b"core", "request.md": b"core", "research.md": b"core",
            "audit-r1.md": b"core", "plan-frozen-v1.md": b"core",
            "governed-doc-code-bindings-1.json": b"{}",
            "product-collab-design-arch-roadmap-projection-1.json": b"{}",
            "linked.md": b"linked", "fenced.md": b"fenced", "comment.md": b"comment",
            "html-linked.bin": b"html", "img.bin": b"img",
            "html-comment.bin": b"hcomment", "bound.md": b"bound",
            "evidence/unlinked.bin": payload(1), "evidence/nested/blob.bin": payload(2),
        })
        rel_base = f"coordination/requests/{rid}"
        write_file(root / "README.md", (
            f"[keep]({rel_base}/linked.md)\n\n"
            f"```md\n[fake]({rel_base}/fenced.md)\n```\n\n"
            f"~~~\n[fake2]({rel_base}/fenced.md)\n~~~\n\n"
            f"<!-- [hidden]({rel_base}/comment.md) -->\n"))
        write_file(root / "page.html", (
            f'<!-- <a href="{rel_base}/html-comment.bin">x</a> -->\n'
            f'<a href="{rel_base}/html-linked.bin">x</a>\n'
            f'<img src="{rel_base}/img.bin">\n'))
        write_file(root / "coordination" / "doc-governance-policy.json", json.dumps({
            "schema": "doc-governance-policy/1",
            "bindings_path": "coordination/bindings.json",
        }))
        write_file(root / "coordination" / "bindings.json", json.dumps({
            "schema": "governed-doc-code-bindings/1",
            "documents": [{"path": f"{rel_base}/bound.md"}],
        }))
        plan = plan_request_archive_compression(root, keep_recent=0)
        self.assertEqual(plan["schema"], PLAN_SCHEMA)
        entry = entry_by_id(plan, rid)
        names = set(candidate_paths(entry))
        self.assertEqual(names, {
            "fenced.md", "comment.md", "html-comment.bin",
            "evidence/unlinked.bin", "evidence/nested/blob.bin",
        })
        for protected in (
            "result.md", "request.md", "research.md", "audit-r1.md",
            "plan-frozen-v1.md", "governed-doc-code-bindings-1.json",
            "product-collab-design-arch-roadmap-projection-1.json",
            "linked.md", "html-linked.bin", "img.bin", "bound.md",
        ):
            self.assertNotIn(protected, names)
        all_files = [item for item in req_dir.rglob("*") if item.is_file()]
        self.assertEqual(entry["protected_count"], len(all_files) - len(names))
        self.assertEqual(entry["skipped_reason"], None)

    def test_commonmark_fence_length_and_char_matching(self):
        root = make_root(self.tmp / "fence-commonmark")
        rid = "req-fence"
        add_request(root, rid, {
            "result.md": b"core", "real.md": b"real", "candidate.bin": payload(61),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "README.md", (
            "~~~~md\n"
            f"[fake-before]({rel}/candidate.bin)\n"
            "```\n"
            f"[fake-after]({rel}/candidate.bin)\n"
            "~~~~\n"
            f"[real]({rel}/real.md)\n"))
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertEqual(candidate_paths(entry), ["candidate.bin"])
        self.assertNotIn("real.md", candidate_paths(entry))

    def test_empty_html_href_does_not_raise_and_protects_src(self):
        root = make_root(self.tmp / "empty-href")
        rid = "req-html"
        add_request(root, rid, {
            "result.md": b"core", "asset.png": b"asset", "unlinked.bin": payload(62),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "page.html", (
            f'<a href="">empty</a>\n<img src="{rel}/asset.png">\n'))
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertEqual(candidate_paths(entry), ["unlinked.bin"])

    def test_html_href_with_spaces_protects_file_from_compression(self):
        root = make_root(self.tmp / "html-space-href")
        rid = "req-20250101"
        add_request(root, rid, {
            "result.md": b"core",
            "evidence/review notes.txt": b"review",
            "evidence/unlinked.bin": payload(63),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "page.html",
                   f'<a href="{rel}/evidence/review notes.txt">notes</a>\n')
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertNotIn("evidence/review notes.txt", candidate_paths(entry))
        self.assertEqual(candidate_paths(entry), ["evidence/unlinked.bin"])
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests" / rid
        self.assertEqual((req_dir / "evidence/review notes.txt").read_bytes(), b"review")
        self.assertFalse((req_dir / "evidence/unlinked.bin").exists())

    def test_markdown_bracketed_and_unbracketed_titles_protect_files(self):
        root = make_root(self.tmp / "md-space-targets")
        rid = "req-20250101"
        add_request(root, rid, {
            "result.md": b"core",
            "evidence/review notes.txt": b"review",
            "evidence/doc.txt": b"doc",
            "evidence/unlinked.bin": payload(64),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "README.md", (
            f'[Review](<{rel}/evidence/review notes.txt> "title")\n'
            f'[Doc]({rel}/evidence/doc.txt "optional title")\n'))
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertNotIn("evidence/review notes.txt", candidate_paths(entry))
        self.assertNotIn("evidence/doc.txt", candidate_paths(entry))
        self.assertEqual(candidate_paths(entry), ["evidence/unlinked.bin"])
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests" / rid
        self.assertEqual((req_dir / "evidence/review notes.txt").read_bytes(), b"review")
        self.assertEqual((req_dir / "evidence/doc.txt").read_bytes(), b"doc")
        self.assertFalse((req_dir / "evidence/unlinked.bin").exists())

    def test_inline_code_brackets_in_link_label_protect_target_and_audit_clean(self):
        root = make_root(self.tmp / "md-inline-code-label")
        rid = "req-20250101"
        add_request(root, rid, {
            "result.md": b"core",
            "evidence/target.txt": b"target",
            "evidence/unlinked.bin": payload(65),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "README.md",
                   f"[`items[0]`]({rel}/evidence/target.txt)\n")
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertNotIn("evidence/target.txt", candidate_paths(entry))
        self.assertEqual(candidate_paths(entry), ["evidence/unlinked.bin"])
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests" / rid
        self.assertEqual((req_dir / "evidence/target.txt").read_bytes(), b"target")
        self.assertFalse((req_dir / "evidence/unlinked.bin").exists())
        audit = doc_truth_auditor.audit_links_anchors_and_assets(root)
        self.assertTrue(audit["ok"], audit["failures"])
        self.assertEqual(audit["failures"], [])

    def test_four_backtick_inline_span_with_triple_backticks_is_not_fence(self):
        root = make_root(self.tmp / "md-inline-backtick-fence")
        rid = "req-20250101"
        add_request(root, rid, {
            "result.md": b"core",
            "evidence/target.txt": b"target",
            "evidence/unlinked.bin": payload(66),
        })
        rel = f"coordination/requests/{rid}"
        write_file(root / "README.md", (
            "````use ``` triple backticks inline````\n"
            f"[real]({rel}/evidence/target.txt)\n"))
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertNotIn("evidence/target.txt", candidate_paths(entry))
        self.assertEqual(candidate_paths(entry), ["evidence/unlinked.bin"])
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests" / rid
        self.assertEqual((req_dir / "evidence/target.txt").read_bytes(), b"target")
        self.assertFalse((req_dir / "evidence/unlinked.bin").exists())
        audit = doc_truth_auditor.audit_links_anchors_and_assets(root)
        self.assertTrue(audit["ok"], audit["failures"])
        self.assertEqual(audit["failures"], [])

    def test_hold_files_and_date_aware_keep_recent(self):
        root = make_root(self.tmp / "hold-recent")
        for rid in ("req-20261201", "req-20261202", "req-20261203",
                    "req-20261204-2", "req-hold"):
            add_request(root, rid, {"result.md": b"r", "blob.bin": payload(len(rid))})
        write_file(root / "coordination" / "requests" / "req-hold" / "archive-hold.json", "{}")
        plan = plan_request_archive_compression(root, keep_recent=2)
        self.assertEqual(entry_by_id(plan, "req-20261204-2")["skipped_reason"], "recent_kept")
        self.assertEqual(entry_by_id(plan, "req-20261203")["skipped_reason"], "recent_kept")
        self.assertEqual(candidate_paths(entry_by_id(plan, "req-20261204-2")), [])
        self.assertEqual(entry_by_id(plan, "req-20261202")["skipped_reason"], None)
        self.assertEqual(entry_by_id(plan, "req-20261201")["skipped_reason"], None)
        hold_entry = entry_by_id(plan, "req-hold")
        self.assertEqual(hold_entry["skipped_reason"], "hold_protected")
        self.assertEqual(hold_entry["candidates"], [])
        add_request(root, "req-dot-hold", {"result.md": b"r", "x.bin": payload(9),
                                           ".archive-hold": b""})
        plan2 = plan_request_archive_compression(root, keep_recent=0)
        self.assertEqual(entry_by_id(plan2, "req-dot-hold")["skipped_reason"], "hold_protected")

    def test_governance_policy_and_bindings_parse_errors_fail_closed(self):
        root = make_project(self.tmp / "policy-bad", {"req-old": {"big.bin": payload(3)}})
        write_file(root / "coordination" / "doc-governance-policy.json", "{broken")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            plan_request_archive_compression(root, keep_recent=0)
        self.assertEqual(caught.exception.code, "governance_policy_parse_error")
        write_file(root / "coordination" / "doc-governance-policy.json", json.dumps({
            "bindings_path": "coordination/bindings.json"}))
        write_file(root / "coordination" / "bindings.json", "{broken")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            plan_request_archive_compression(root, keep_recent=0)
        self.assertEqual(caught.exception.code, "governance_policy_parse_error")

    def test_reparse_point_files_are_skipped_and_counted(self):
        root = make_project(self.tmp / "reparse", {
            "req-old": {"big.bin": payload(4), "target.txt": b"target"},
        })
        req_dir = root / "coordination" / "requests" / "req-old"
        link = req_dir / "linked.txt"
        try:
            link.symlink_to(req_dir / "target.txt")
            skipped_name = "linked.txt"
        except (OSError, NotImplementedError):
            target = self.tmp / "junction-target"
            target.mkdir()
            write_file(target / "nested.txt", b"outside")
            link = req_dir / "linked-dir"
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True, errors="replace")
            if done.returncode != 0:
                self.skipTest("reparse point creation is unavailable in this environment")
            skipped_name = "linked-dir"
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, "req-old")
        self.assertEqual(entry["reparse_skipped"], 1)
        self.assertNotIn(skipped_name, candidate_paths(entry))
        self.assertNotIn("linked-dir/nested.txt", candidate_paths(entry))

    def test_transitive_json_evidence_closure(self):
        root = make_root(self.tmp / "closure")
        rid = "req-a"
        add_request(root, rid, {
            "result.md": b"core",
            "dispatch-manifest.json": json.dumps({
                "evidence": ["evidence/foo-dispatch.json"],
            }),
            "evidence/foo-dispatch.json": json.dumps({
                "prompt": {"task_file": "wp-task.md"},
                "materials": ["mat.txt", {"path": "nested/secondary.json"}],
                "raw_output_path": "raw.txt",
                "evidence_ref": "deep.bin",
            }),
            "evidence/wp-task.md": b"task",
            "evidence/mat.txt": b"mat",
            "evidence/raw.txt": b"raw",
            "evidence/deep.bin": b"deep",
            "evidence/nested/secondary.json": json.dumps({"extra": "../deep2.bin"}),
            "evidence/deep2.bin": b"deep2",
            "evidence/other/unlinked.bin": payload(5),
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        entry = entry_by_id(plan, rid)
        self.assertEqual(candidate_paths(entry), ["evidence/other/unlinked.bin"])
        self.assertGreaterEqual(entry["protected_count"], 8)

    def test_cross_request_corrupt_json_blocks_plan_and_apply_globally(self):
        root = make_root(self.tmp / "cross")
        add_request(root, "req-a", {"result.md": b"r", "a.bin": payload(6)})
        add_request(root, "req-b", {"result.md": b"r", "b.bin": payload(7)})
        add_request(root, "req-c", {"result.md": b"r", "c.bin": payload(8)})
        plan = plan_request_archive_compression(root, keep_recent=0)
        write_file(root / "coordination" / "requests" / "req-a" / "dispatch-manifest.json",
                   json.dumps({"ref": "../req-b/evidence/corrupt.json"}))
        write_file(root / "coordination" / "requests" / "req-b" / "evidence" / "corrupt.json",
                   "{not valid json")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            plan_request_archive_compression(root, keep_recent=0)
        self.assertEqual(caught.exception.code, "governance_json_parse_error")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, plan)
        self.assertEqual(caught.exception.code, "governance_json_parse_error")
        req_c = root / "coordination" / "requests" / "req-c"
        self.assertTrue((req_c / "c.bin").is_file())
        self.assertFalse((req_c / ARCHIVE_FILENAME).exists())


class ApplyAndVerifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rac-apply-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_deterministic_archive_bytes_across_identical_roots(self):
        reqs = {"req-old": {
            "evidence/b.bin": payload(11), "evidence/a.txt": b"hello",
            "evidence/nested/c.bin": payload(12),
        }}
        root1 = make_project(self.tmp / "det-1", reqs)
        root2 = make_project(self.tmp / "det-2", reqs)
        plan1 = plan_request_archive_compression(root1, keep_recent=0)
        plan2 = plan_request_archive_compression(root2, keep_recent=0)
        receipt1 = apply_request_archive_compression(root1, plan1, expected_plan_digest=plan1["plan_digest"])
        receipt2 = apply_request_archive_compression(root2, plan2, expected_plan_digest=plan2["plan_digest"])
        self.assertEqual(receipt1["schema"], "request-archive-apply-receipt/1")
        self.assertEqual(receipt1["applied_requests"], 1)
        self.assertEqual(receipt1["total_original_bytes"], receipt2["total_original_bytes"])
        archive1 = root1 / "coordination/requests/req-old" / ARCHIVE_FILENAME
        archive2 = root2 / "coordination/requests/req-old" / ARCHIVE_FILENAME
        self.assertEqual(archive1.read_bytes(), archive2.read_bytes())
        self.assertEqual(receipt1["results"][0]["archive_sha256"],
                         receipt2["results"][0]["archive_sha256"])
        self.assertEqual(receipt1["results"][0]["archive_sha256"],
                         hashlib.sha256(archive1.read_bytes()).hexdigest())

    def test_isolated_restore_failure_aborts_deletion_and_cleans_tmp(self):
        root = make_project(self.tmp / "tmp-clean", {
            "req-old": {"evidence/big.bin": payload(13), "result.md": b"keep"},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        req_dir = root / "coordination/requests/req-old"
        with mock.patch.object(rac, "_verify_archive_contents",
                               side_effect=RuntimeError("injected mismatch")):
            with self.assertRaises(RequestArchiveCompressionError) as caught:
                apply_request_archive_compression(root, plan)
        self.assertEqual(caught.exception.code, "restore_verification_failed")
        self.assertEqual((req_dir / "evidence/big.bin").read_bytes(), payload(13))
        self.assertFalse((req_dir / ARCHIVE_FILENAME).exists())
        self.assertFalse((req_dir / MANIFEST_FILENAME).exists())
        self.assertFalse((req_dir / (ARCHIVE_FILENAME + ".tmp")).exists())

    def test_preexisting_fixed_tmp_file_is_archived_intact(self):
        root = make_project(self.tmp / "fixed-tmp", {
            "req-old": {
                "unlinked-archive.tar.gz.tmp": payload(71),
                "evidence/big.bin": payload(72),
            },
        })
        req_dir = root / "coordination/requests/req-old"
        original_tmp = (req_dir / "unlinked-archive.tar.gz.tmp").read_bytes()
        plan = plan_request_archive_compression(root, keep_recent=0)
        self.assertIn("unlinked-archive.tar.gz.tmp",
                      candidate_paths(entry_by_id(plan, "req-old")))
        apply_request_archive_compression(root, plan)
        self.assertFalse(list(req_dir.glob(".synodx-archive-*.tmp")))
        target = self.tmp / "fixed-tmp-restore"
        restore_request_archive(root, "req-old", target_dir=target)
        self.assertEqual((target / "unlinked-archive.tar.gz.tmp").read_bytes(),
                         original_tmp)

    def test_manifest_contract_fields_fresh_and_orphan_recovery(self):
        root = make_project(self.tmp / "manifest-fields", {
            "req-old": {"evidence/big.bin": payload(73), "small.txt": b"small"},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        manifest_path = req_dir / MANIFEST_FILENAME
        fresh = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertIs(fresh["verified_restore"], True)
        self.assertEqual(fresh["saved_bytes"],
                         fresh["original_bytes"] - fresh["archive_bytes"])
        manifest_path.unlink()
        write_file(req_dir / "small.txt", b"small")
        receipt = apply_request_archive_compression(root, plan)
        self.assertEqual(receipt["results"][0]["status"], "recovered")
        recovered = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertIs(recovered["verified_restore"], True)
        self.assertEqual(recovered["saved_bytes"],
                         recovered["original_bytes"] - recovered["archive_bytes"])
        self.assertEqual(recovered["saved_bytes"], fresh["saved_bytes"])

    def test_protected_set_drift_between_plan_and_apply_rejected(self):
        root = make_project(self.tmp / "drift-protect", {
            "req-old": {"evidence/candidate.bin": payload(14)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        write_file(root / "README.md",
                   "[now-protected](coordination/requests/req-old/evidence/candidate.bin)\n")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, plan)
        self.assertEqual(caught.exception.code, "protected_set_drifted")
        req_dir = root / "coordination/requests/req-old"
        self.assertTrue((req_dir / "evidence/candidate.bin").is_file())
        self.assertFalse((req_dir / ARCHIVE_FILENAME).exists())

    def test_plan_digest_mismatch_and_schema_rejection(self):
        root = make_project(self.tmp / "digest", {
            "req-old": {"big.bin": payload(15)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, plan, expected_plan_digest="0" * 64)
        self.assertEqual(caught.exception.code, "plan_digest_mismatch")
        tampered = json.loads(json.dumps(plan))
        tampered["entries"][0]["candidate_bytes"] = 1
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, tampered)
        self.assertEqual(caught.exception.code, "plan_digest_mismatch")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, {"schema": "other/1"})
        self.assertEqual(caught.exception.code, "invalid_plan_schema")

    def test_source_file_drifted_before_fresh_archive(self):
        root = make_project(self.tmp / "source-drift", {
            "req-old": {"big.bin": payload(16)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        write_file(root / "coordination/requests/req-old/big.bin", payload(99))
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, plan)
        self.assertEqual(caught.exception.code, "source_file_drifted")
        self.assertTrue((root / "coordination/requests/req-old/big.bin").is_file())

    def test_pre_delete_file_drift_is_skipped_and_raw_preserved(self):
        root = make_project(self.tmp / "file-drift", {
            "req-old": {"one.bin": payload(17), "two.bin": payload(18)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        write_file(req_dir / "one.bin", payload(17))
        write_file(req_dir / "two.bin", b"mutated-after-plan")
        receipt = apply_request_archive_compression(root, plan)
        result = receipt["results"][0]
        self.assertEqual(result["status"], "resumed")
        statuses = {item["rel_path"]: item["status"] for item in result["deletion_results"]}
        self.assertEqual(statuses["one.bin"], "deleted")
        self.assertEqual(statuses["two.bin"], "skipped_drifted")
        self.assertFalse((req_dir / "one.bin").exists())
        self.assertEqual((req_dir / "two.bin").read_bytes(), b"mutated-after-plan")

    def test_resumable_partial_delete_and_empty_directory_cleanup(self):
        root = make_project(self.tmp / "resume", {
            "req-old": {"evidence/nested/one.bin": payload(19), "two.bin": payload(20)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        first = apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        self.assertFalse((req_dir / "evidence/nested").exists())
        self.assertTrue((req_dir / "result.md").is_file())
        write_file(req_dir / "evidence/nested/one.bin", payload(19))
        second = apply_request_archive_compression(root, plan)
        result = second["results"][0]
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["archive_sha256"], first["results"][0]["archive_sha256"])
        statuses = {item["rel_path"]: item["status"] for item in result["deletion_results"]}
        self.assertEqual(statuses["evidence/nested/one.bin"], "deleted")
        self.assertEqual(statuses["two.bin"], "already_removed")
        self.assertFalse((req_dir / "evidence/nested/one.bin").exists())
        self.assertTrue((req_dir / "result.md").is_file())

    def test_orphan_archive_recovery_and_corrupt_orphan_conflict(self):
        root = make_project(self.tmp / "orphan", {
            "req-old": {"evidence/one.bin": payload(21), "two.bin": payload(22)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        first = apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        manifest_path = req_dir / MANIFEST_FILENAME
        manifest_path.unlink()
        write_file(req_dir / "evidence/one.bin", payload(21))
        recovered = apply_request_archive_compression(root, plan)
        result = recovered["results"][0]
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(result["archive_sha256"], first["results"][0]["archive_sha256"])
        self.assertTrue(manifest_path.is_file())
        self.assertFalse((req_dir / "evidence/one.bin").exists())
        manifest_path.unlink()
        archive_path = req_dir / ARCHIVE_FILENAME
        archive_path.write_bytes(b"not-a-valid-archive")
        write_file(req_dir / "two.bin", payload(22))
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            apply_request_archive_compression(root, plan)
        self.assertEqual(caught.exception.code, "existing_archive_conflict")
        self.assertTrue((req_dir / "two.bin").is_file())
        self.assertFalse(manifest_path.exists())

    def test_verify_clean_tampered_and_missing_manifest(self):
        root = make_project(self.tmp / "verify", {
            "req-old": {"evidence/one.bin": payload(23), "two.bin": payload(24)},
            "req-other": {"three.bin": payload(25)},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        apply_request_archive_compression(root, plan)
        clean = verify_request_archives(root)
        self.assertTrue(clean["ok"])
        self.assertEqual(clean["checked_archives"], 2)
        self.assertEqual(clean["verified_files"], 3)
        self.assertEqual(clean["failures"], [])
        req_dir = root / "coordination/requests/req-old"
        archive_path = req_dir / ARCHIVE_FILENAME
        original = archive_path.read_bytes()
        archive_path.write_bytes(original + b"tampered")
        tampered = verify_request_archives(root)
        self.assertFalse(tampered["ok"])
        self.assertEqual(tampered["failures"][0]["code"], "archive_digest_mismatch")
        archive_path.write_bytes(original)
        (req_dir / MANIFEST_FILENAME).unlink()
        missing = verify_request_archives(root)
        self.assertFalse(missing["ok"])
        codes = {item["code"] for item in missing["failures"]}
        self.assertIn("missing_archive_manifest", codes)


class MaliciousArchiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rac-mal-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _write_malicious(self, req_dir, name, member_type):
        archive_path = req_dir / ARCHIVE_FILENAME
        with tarfile.open(archive_path, "w:gz") as archive:
            info = tarfile.TarInfo(name=name)
            if member_type == "file":
                data = b"evil-bytes"
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                info.type = member_type
                info.linkname = "target.txt"
                archive.addfile(info)
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "request_id": req_dir.name,
            "archive_filename": ARCHIVE_FILENAME,
            "archive_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            "archive_bytes": archive_path.stat().st_size,
            "original_bytes": 0,
            "file_count": 0,
            "files": [],
        }
        write_file(req_dir / MANIFEST_FILENAME, json.dumps(manifest))

    def test_malicious_tar_members_rejected_by_verify_and_restore(self):
        cases = [
            ("../escape.txt", "file", "unsafe_tar_member_path"),
            ("/abs.txt", "file", "unsafe_tar_member_path"),
            ("C:drive.txt", "file", "unsafe_tar_member_path"),
            ("link.txt", tarfile.SYMTYPE, "unsafe_tar_member_type"),
            ("hard.txt", tarfile.LNKTYPE, "unsafe_tar_member_type"),
        ]
        for index, (name, member_type, expected_code) in enumerate(cases):
            with self.subTest(name=name, member_type=member_type):
                root = make_root(self.tmp / f"mal-{index}")
                req_dir = add_request(root, "req-old", {"result.md": b"r"})
                self._write_malicious(req_dir, name, member_type)
                verify = verify_request_archives(root)
                self.assertFalse(verify["ok"])
                self.assertEqual(verify["failures"][0]["code"], expected_code)
                target = self.tmp / f"restore-{index}"
                with self.assertRaises(RequestArchiveCompressionError) as caught:
                    restore_request_archive(root, "req-old", target_dir=target)
                self.assertEqual(caught.exception.code, expected_code)
                self.assertFalse((self.tmp / "escape.txt").exists())
                self.assertFalse((target / "escape.txt").exists())


class RestoreAndCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rac-restore-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_round_trip_restore_default_target_conflict_and_overwrite(self):
        root = make_project(self.tmp / "restore", {
            "req-old": {"evidence/one.bin": payload(31), "two.txt": b"two"},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        self.assertFalse((req_dir / "evidence/one.bin").exists())
        restored = restore_request_archive(root, "req-old")
        self.assertTrue(restored["ok"])
        self.assertEqual(restored["restored_count"], 2)
        self.assertEqual((req_dir / "evidence/one.bin").read_bytes(), payload(31))
        self.assertEqual((req_dir / "two.txt").read_bytes(), b"two")
        write_file(req_dir / "two.txt", b"conflict")
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            restore_request_archive(root, "req-old")
        self.assertEqual(caught.exception.code, "restore_target_exists")
        self.assertEqual((req_dir / "two.txt").read_bytes(), b"conflict")
        overwritten = restore_request_archive(root, "req-old", overwrite=True)
        self.assertTrue(overwritten["ok"])
        self.assertEqual((req_dir / "two.txt").read_bytes(), b"two")
        target = self.tmp / "restore-target"
        alt = restore_request_archive(root, "req-old", target_dir=target)
        self.assertTrue(alt["ok"])
        self.assertEqual((target / "evidence/one.bin").read_bytes(), payload(31))
        self.assertEqual((target / "two.txt").read_bytes(), b"two")

    def test_staged_restore_failure_leaves_destination_clean(self):
        root = make_project(self.tmp / "staged-restore", {
            "req-old": {"a.txt": b"alpha", "b.txt": b"bravo"},
        })
        plan = plan_request_archive_compression(root, keep_recent=0)
        apply_request_archive_compression(root, plan)
        req_dir = root / "coordination/requests/req-old"
        archive_path = req_dir / ARCHIVE_FILENAME
        members = {}
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                stream = archive.extractfile(member)
                members[member.name] = stream.read()
        members["b.txt"] = b"BRAVO"
        with tarfile.open(archive_path, "w:gz") as archive:
            for name in sorted(members):
                info = tarfile.TarInfo(name=name)
                data = members[name]
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        manifest_path = req_dir / MANIFEST_FILENAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["archive_sha256"] = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        manifest["archive_bytes"] = archive_path.stat().st_size
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        target = self.tmp / "staged-restore-target"
        with self.assertRaises(RequestArchiveCompressionError) as caught:
            restore_request_archive(root, "req-old", target_dir=target)
        self.assertEqual(caught.exception.code, "archive_content_mismatch")
        written = list(target.rglob("*")) if target.exists() else []
        self.assertEqual(written, [])

    def test_restore_rejects_unsafe_request_id(self):
        root = make_root(self.tmp / "bad-id")
        for bad in ("", "../x", "a/b", "a\\b", "C:drive", "."):
            with self.subTest(request_id=bad):
                with self.assertRaises(RequestArchiveCompressionError) as caught:
                    restore_request_archive(root, bad)
                self.assertEqual(caught.exception.code, "invalid_request_id")

    def test_cli_end_to_end_plan_apply_verify_restore_and_tamper_exit(self):
        root = make_project(self.tmp / "cli", {
            "req-old": {"evidence/one.bin": payload(41), "two.txt": b"two"},
        })
        plan_path = self.tmp / "plan.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "plan", str(root),
            "--keep-recent", "0", "--output", str(plan_path),
        ])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(plan_path.is_file())
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["schema"], PLAN_SCHEMA)
        digest = plan["plan_digest"]
        receipt_path = self.tmp / "receipt.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "apply", str(root),
            "--plan", str(plan_path), "--expected-digest", digest,
            "--output", str(receipt_path),
        ])
        self.assertEqual(code, 0, stderr)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["applied_requests"], 1)
        req_dir = root / "coordination/requests/req-old"
        self.assertFalse((req_dir / "evidence/one.bin").exists())
        verify_path = self.tmp / "verify.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "verify", str(root),
            "--output", str(verify_path),
        ])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(json.loads(verify_path.read_text(encoding="utf-8"))["ok"])
        target = self.tmp / "cli-restore"
        restore_path = self.tmp / "restore.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "restore", str(root),
            "--request-id", "req-old", "--target-dir", str(target),
            "--output", str(restore_path),
        ])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(json.loads(restore_path.read_text(encoding="utf-8"))["ok"])
        self.assertEqual((target / "evidence/one.bin").read_bytes(), payload(41))
        archive_path = req_dir / ARCHIVE_FILENAME
        archive_path.write_bytes(archive_path.read_bytes() + b"tamper")
        bad_verify = self.tmp / "verify-bad.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "verify", str(root),
            "--output", str(bad_verify),
        ])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(bad_verify.read_text(encoding="utf-8"))["ok"])

    def test_cli_error_exit_code_and_existing_gc_action_intact(self):
        root = make_root(self.tmp / "cli-err")
        missing = self.tmp / "missing-plan.json"
        code, stdout, stderr = run_cli([
            "gc", "compress-requests", "apply", str(root), "--plan", str(missing),
        ])
        self.assertEqual(code, 2)
        out = stdout.strip()
        self.assertTrue(out)
        self.assertTrue(json.loads(out).get("code"))
        with self.assertRaises(RequestArchiveCompressionError):
            plan_request_archive_compression(
                root, keep_recent=0, request_ids=["../escape"])
        parser = cli.parser()
        args = parser.parse_args(["gc", "plan", str(root)])
        self.assertEqual(args.gc_action, "plan")


if __name__ == "__main__":
    unittest.main()
