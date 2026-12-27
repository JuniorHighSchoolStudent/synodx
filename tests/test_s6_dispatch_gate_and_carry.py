"""S6 dispatch governance gate cases and S5 carry closure regressions."""
from __future__ import annotations
import argparse, hashlib, io, json, os, subprocess, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from synodx import cli_docs_commands, dashboard_mobile_routing_recovery_js as recovery_js
from synodx.dispatch_governance_gate import _check_audit_seats, _extract_write_set, check_slice_hygiene, verify_dispatch_governance
from synodx.scheduler_executor_inspector import hub_matches_project_identity, hub_status_projects
AUDIT_ROLES, AUDIT_FAMILIES = ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2"), ("fam-1", "fam-2", "fam-3", "fam-4", "fam-5")
_sha = lambda data: hashlib.sha256(data).hexdigest()
def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
           "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env).stdout
_rev = lambda root, ref="HEAD": _git(root, "rev-parse", ref).decode().strip()
def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
def _commit(root, message):
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _rev(root)
def _seat_audit(families=AUDIT_FAMILIES, pool="pool-ok"):
    return [{"role": r, "family": f, "tier": "tier_s1", "pool": pool, "profile_id": f"{pool}:model-{i}"}
            for i, (r, f) in enumerate(zip(AUDIT_ROLES, families), 1)]
def _dispatch_entry(commit, files, receipt_path="receipt.json", output_path="out.txt"):
    return {"commit": commit, "files": files, "receipt_path": receipt_path, "output_path": output_path, "task_file": "task.md"}
def _write_request(request, output=b"out\n", task=b"## Allowed Write Set\n- `new.py`\n- `keep.py`\n- `moved.py`\n- `old.py`\n- `gone.py`\n- `feat.py`\n- `main.py`\n"):
    (request / "evidence").mkdir(parents=True, exist_ok=True)
    (request / "out.txt").write_bytes(output)
    (request / "out2.txt").write_bytes(output + b"2\n")
    (request / "task.md").write_bytes(task)
    receipt = {"schema": "dispatch-receipt/1", "status": "dispatched",
               "execution": {"exit_code": 0, "semantic_state": "ok"},
               "output": {"file": "out.txt", "sha256": _sha(output), "bytes": len(output)},
               "prompt": {"task_file": "task.md", "sha256": _sha(task), "bytes": len(task)},
               "author_families": [], "seats": {"execution": [
                   {"pool": "pool-ok", "profile_id": "pool-ok:m", "family": "fam-exec"}]}}
    _write_json(request / "receipt.json", receipt)
    receipt["output"] = {"file": "out2.txt", "sha256": _sha(output + b"2\n"), "bytes": len(output) + 2}
    _write_json(request / "receipt2.json", receipt)
def _baseline(tmp):
    repo, request = tmp / "repo", tmp / "request"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, "keep.py", "VALUE = 1\n")
    _write(repo, "old.py", "OLD = 1\n")
    _write(repo, "gone.py", "GONE = 1\n")
    _commit(repo, "base")
    base = _rev(repo)
    _write(repo, "new.py", "NEW = 1\n")
    _write(repo, "keep.py", "VALUE = 2\n")
    commit1 = _commit(repo, "add and modify")
    (repo / "moved.py").write_bytes((repo / "old.py").read_bytes())
    (repo / "old.py").unlink()
    (repo / "gone.py").unlink()
    commit2 = _commit(repo, "rename and delete")
    _write_request(request)
    files1 = [{"status": "A", "path": "new.py", "blob_sha256": _sha(b"NEW = 1\n")},
              {"status": "M", "path": "keep.py", "blob_sha256": _sha(b"VALUE = 2\n")}]
    files2 = [{"status": "D", "path": "gone.py", "blob_sha256": "deleted"},
              {"status": "R", "path": "moved.py", "old_path": "old.py",
               "blob_sha256": _sha(b"OLD = 1\n")}]
    manifest = {"schema": "dispatch-governance-manifest/1",
                "commits": [_dispatch_entry(commit1, files1), _dispatch_entry(commit2, files2, "receipt2.json", "out2.txt")],
                "final_audit_seats": _seat_audit()}
    _write_json(request / "dispatch-manifest.json", manifest)
    return {"repo": repo, "request": request, "base": base, "manifest": manifest}
def _verify(fx, **extra):
    (fx["manifest"].update(extra), _write_json(fx["request"] / "dispatch-manifest.json", fx["manifest"]))
    return verify_dispatch_governance(fx["repo"], base_commit=fx["base"], request_dir=fx["request"])
_codes = lambda result: {item.get("code") for item in result["violations"]}
_receipt = lambda fx: json.loads((fx["request"] / "receipt.json").read_text(encoding="utf-8"))
_save_receipt = lambda fx, receipt: _write_json(fx["request"] / "receipt.json", receipt)
def _revert_repo(tmp):
    repo = tmp / "revert"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, "mod.py", "X = 1\n")
    _commit(repo, "base")
    base = _rev(repo)
    _write(repo, "mod.py", "X = 2\n")
    _commit(repo, "change")
    _write(repo, "mod.py", "X = 1\n")
    _commit(repo, "revert")
    return repo, base
def _merge_repo(tmp):
    repo = tmp / "merge"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "base.py", "BASE = 1\n")
    _commit(repo, "base")
    base = _rev(repo)
    _git(repo, "checkout", "-qb", "feature")
    _write(repo, "feat.py", "FEAT = 1\n")
    feat = _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    _write(repo, "main.py", "MAIN = 1\n")
    main_commit = _commit(repo, "main")
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge feature", "feature")
    return repo, base, feat, main_commit, _rev(repo)
class DispatchGovernanceGateTests(unittest.TestCase):
    def test_valid_double_commit_and_deleted_blob_convention(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            result = _verify(fx)
            self.assertTrue(result["ok"], result["violations"])
            self.assertEqual(result["checked_commits"], 2)
            self.assertEqual(_extract_write_set("## Not Allowed Write Set\n- `new.py`\n"), set())
            self.assertEqual(fx["manifest"]["commits"][1]["files"][0]["blob_sha256"], "deleted")
            fx["manifest"]["commits"][1]["files"][0]["blob_sha256"] = "missing"
            bad = _verify(fx)
            self.assertFalse(bad["ok"])
            self.assertIn("commit_files_mismatch", _codes(bad))
    def test_r28_mixed_blanket_revocation_and_profile_only_audit_seats(self):
        head = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n\n"
        for denial in ("All files above are read-only.\nSee `tests/test_a.py` for context.\n", "Do not edit any files above or any other files.\n"):
            self.assertEqual(_extract_write_set(head + denial), set())
        self.assertEqual(_extract_write_set("## Allowed Write Set\n1. `synodx/a.py`\n   - `tests/b.py` is a reference only, do not edit.\n"), {"synodx/a.py"})
        seats = [{**seat, "profile_id": "pool-ok:m"} for seat in _seat_audit()[:2]]
        violations = []
        _check_audit_seats({"final_audit_seats": seats}, [{"seats": {"execution": [{"pool": "pool-ok", "profile_id": "pool-ok:m", "family": "fam-exec"}]}}], set(), violations)
        self.assertTrue({"duplicate_audit_seat_profile", "audit_seat_family_mismatch"} <= {v["code"] for v in violations})
    def test_undispatched_intermediate_commit_fails_even_when_reverted(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base = _revert_repo(Path(tmp))
            request = Path(tmp) / "request"
            _write_request(request)
            manifest = {"schema": "dispatch-governance-manifest/1", "commits": [],
                        "final_audit_seats": _seat_audit()}
            _write_json(request / "dispatch-manifest.json", manifest)
            self.assertEqual(_git(repo, "diff", "--stat", base, "HEAD"), b"")
            result = verify_dispatch_governance(repo, base_commit=base, request_dir=request)
            self.assertFalse(result["ok"])
            self.assertEqual([v["code"] for v in result["violations"]].count("undispatched_py_commit"), 2)
    def test_merge_commit_missing_first_parent_py_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, feat, main_commit, merge = _merge_repo(Path(tmp))
            request = Path(tmp) / "request"
            _write_request(request)
            manifest = {"schema": "dispatch-governance-manifest/1", "commits": [
                _dispatch_entry(feat, [{"status": "A", "path": "feat.py", "blob_sha256": _sha(b"FEAT = 1\n")}]),
                _dispatch_entry(main_commit, [{"status": "A", "path": "main.py", "blob_sha256": _sha(b"MAIN = 1\n")}]),
                _dispatch_entry(merge, [])], "final_audit_seats": _seat_audit()}
            _write_json(request / "dispatch-manifest.json", manifest)
            result = verify_dispatch_governance(repo, base_commit=base, request_dir=request)
            self.assertFalse(result["ok"])
            mismatches = [v for v in result["violations"] if v.get("code") == "commit_files_mismatch"]
            self.assertEqual([v.get("commit") for v in mismatches], [merge])
    def test_tampered_blob_and_output_digest_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            original = fx["manifest"]["commits"][0]["files"][0]["blob_sha256"]
            fx["manifest"]["commits"][0]["files"][0]["blob_sha256"] = "0" * 64
            bad = _verify(fx)
            self.assertFalse(bad["ok"])
            self.assertIn("commit_files_mismatch", _codes(bad))
            fx["manifest"]["commits"][0]["files"][0]["blob_sha256"] = original
            receipt = _receipt(fx)
            receipt["output"]["sha256"] = "0" * 64
            _save_receipt(fx, receipt)
            bad_output = _verify(fx)
            self.assertFalse(bad_output["ok"])
            self.assertIn("output_digest_mismatch", _codes(bad_output))
    def test_failed_attempt_family_contamination_to_final_audit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            _write_json(fx["request"] / "evidence" / "dispatch-attempt-receipt.json",
                        {"schema": "dispatch-receipt/1", "status": "failed",
                         "execution": {"exit_code": 1, "semantic_state": "timeout"},
                         "author_families": ["fam-1"]})
            result = _verify(fx)
            self.assertFalse(result["ok"])
            self.assertIn("tainted_audit_family", _codes(result))
    def test_disabled_pools_on_execution_and_audit_seats_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            receipt = _receipt(fx)
            receipt["seats"]["execution"][0].update(pool="pool-exec", profile_id="pool-exec:m")
            _save_receipt(fx, receipt)
            bad = _verify(fx, disabled_pools={"pool-exec": {"enabled": False}})
            self.assertFalse(bad["ok"])
            self.assertIn("disabled_pool_used", _codes(bad))
            receipt["seats"]["execution"][0].update(pool="pool-ok", profile_id="pool-ok:m")
            _save_receipt(fx, receipt)
            fx["manifest"]["final_audit_seats"][0].update(pool="pool-audit", profile_id="pool-audit:m")
            bad_audit = _verify(fx, disabled_pools={"pool-audit": {"enabled": False}})
            self.assertFalse(bad_audit["ok"])
            self.assertIn("disabled_pool_used", _codes(bad_audit))
    def test_expired_exception_and_cli_audit_violation_return_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            result = _verify(fx, named_exceptions=["NAMED_EXCEPTION_2_R1_R4_WATCHED_EXEC"])
            self.assertFalse(result["ok"])
            self.assertIn("expired_exception_reused", _codes(result))
            args = argparse.Namespace(docs_action="audit", root=fx["repo"], bindings=None,
                                      hygiene_policy=None, output=None,
                                      check_dispatch_request=str(fx["request"]),
                                      base=fx["base"], head="HEAD")
            stream = io.StringIO()
            with patch.object(cli_docs_commands, "run_repository_doc_audit",
                              return_value={"aligned": True}), redirect_stdout(stream):
                code = cli_docs_commands.execute_docs_subcommand(args)
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(stream.getvalue())["dispatch_governance"]["ok"])
class DispatchWriteSetHeaderParityTests(unittest.TestCase):
    def test_exclusive_write_set_heading_matches_allowed_heading_and_keeps_revocations(self):
        body = "- `synodx/a.py`\n- `tests/b.py`\n"
        self.assertEqual(_extract_write_set("## Exclusive Write Set\n" + body),
                         _extract_write_set("## Allowed Write Set\n" + body))
        self.assertEqual(_extract_write_set("## Exclusive Write Set\n" + body),
                         {"synodx/a.py", "tests/b.py"})
        self.assertEqual(_extract_write_set("## Exclusive Write Set\n" + body + "\nDo not edit `tests/b.py`.\n"),
                         {"synodx/a.py"})
        self.assertEqual(_extract_write_set("## Exclusive Write Set\n" + body + "\nRead-only: all files above.\n"), set())


class SliceHygieneTests(unittest.TestCase):
    def test_check_slice_hygiene_flags_long_file_long_function_and_cr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "long.py").write_text("x = 1\n" * 301, encoding="utf-8")
            (root / "fn.py").write_text("def big():\n" + "    x = 1\n" * 41, encoding="utf-8")
            (root / "crlf.py").write_bytes(b"X = 1\r\n")
            result = check_slice_hygiene(root, ["long.py", "fn.py", "crlf.py"])
            self.assertFalse(result["ok"])
            codes = {item["code"] for item in result["violations"]}
            self.assertTrue({"file_too_long", "function_too_long", "cr_present"} <= codes)
            self.assertGreater(result["metrics"]["crlf.py"]["cr"], 0)
class _StatusHub:
    def __init__(self, status):
        self._status = status
    def status(self, project_root=None):
        return self._status
class _MatcherHub:
    def matches_project_identity(self, project_root, project_id):
        return project_root == "ok" and project_id == "beta"
class S5CarryClosureTests(unittest.TestCase):
    def test_carry02_status_projects_malformed_returns_none(self):
        self.assertIsNone(hub_status_projects(None))
        self.assertIsNone(hub_status_projects(object()))
        for malformed in (None, [], "bad", {}, {"projects": "bad"}):
            self.assertIsNone(hub_status_projects(_StatusHub(malformed)))
        projects = [{"project_id": "beta"}]
        self.assertEqual(hub_status_projects(_StatusHub({"projects": projects})), projects)
    def test_carry02_identity_null_hub_nul_path_and_matcher_priority(self):
        self.assertFalse(hub_matches_project_identity(None, "/tmp/project", "beta"))
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp).resolve())
            hub = _StatusHub({"projects": [{"project_id": "beta", "project_root": root}]})
            self.assertTrue(hub_matches_project_identity(hub, Path(tmp), "beta"))
            self.assertFalse(hub_matches_project_identity(hub, root + "\x00x", "beta"))
            nul_row = _StatusHub({"projects": [{"project_id": "beta", "project_root": root + "\x00"}]})
            self.assertFalse(hub_matches_project_identity(nul_row, root, "beta"))
        self.assertTrue(hub_matches_project_identity(_MatcherHub(), "ok", "beta"))
        self.assertFalse(hub_matches_project_identity(_MatcherHub(), "ok", "alpha"))
    def test_carry05_recovery_js_docstring_pins_outer_iife_contract(self):
        doc = recovery_js.__doc__ or ""
        symbols = ("byId", "esc", "FOLLOW", "draft", "setStatus", "refreshSeq", "fetchRouting",
                   "pendingPoolProject", "pendingPoolSeq", "loadedProject", "live", "syncControls",
                   "rows", "fillPools", "routeTouched", "loading", "applyRouting", "resetKey",
                   "ensureKey", "signature", "key", "api", "armedRecover", "window", "document")
        for symbol in symbols:
            self.assertIn(symbol, doc, symbol)
if __name__ == "__main__":
    unittest.main()
