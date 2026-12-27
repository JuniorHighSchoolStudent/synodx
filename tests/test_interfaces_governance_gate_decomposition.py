"""WP-P3S3-2-GATE-PARSERS-AND-VERIFIERS: 5 物理子包模块拆解契约测试。"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog, code_size_and_bloat_gate as bloat
from synodx import dispatch_governance_gate as gate
from synodx.interfaces import (
    gate_advisory_verifier as av,
    gate_host_bridge_verifier as hb,
    gate_shortage_records as sr,
    gate_shortage_snapshot as ss,
)
from synodx.policy import gate_writeset_parser as wp

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "synodx/dispatch_governance_gate.py"
SOURCE_BASELINE_LINES = 3777
SOURCE_CAP = 2820
MODULE_CAP = 380
FUNC_CAP = 100
NET_REDUCTION_MIN = 957

NEW_MODULES = {
    "synodx/policy/gate_writeset_parser.py": wp,
    "synodx/interfaces/gate_shortage_snapshot.py": ss,
    "synodx/interfaces/gate_shortage_records.py": sr,
    "synodx/interfaces/gate_host_bridge_verifier.py": hb,
    "synodx/interfaces/gate_advisory_verifier.py": av,
}

WRITEPARSER_CONSTANTS = (
    "_EN_NEG", "_EN_WRITE_ACTIVE", "_EN_WRITE_PASSIVE", "_ZH_NEG", "_ZH_WRITE",
    "_NEG", "_WRITE", "_ALLOWED_OBJ", "_PY_TOKEN_PAT", "_py_ref", "_DENY_RE",
    "_POS_HDR_RE", "_SECT_DENY_RE", "_STANDALONE_OUTSIDE_DENY_RE",
    "_PY_TOKEN_RE", "_PY_REF_SCAN_RE", "_NON_PY_REF_RE", "_BULLET_LINE_RE",
    "_RESTR_HDR_RE", "_PURE_HDR_RE", "_PLACEHOLDER_RE", "_ALL_DENY_RE",
    "_OTHER_ONLY_RE", "_CTX_PY_RE", "_STANDALONE_OTHER_DENY_RE",
)

SIX_WRAPPERS = (
    "_shortage_decision_id_matches",
    "_verify_shortage_attestation_scope",
    "_verify_quorum_shortage_attestation",
    "_check_host_advisory_bridge_receipt",
    "_validate_one_advisory_seat",
    "_validate_advisory_seats",
)

EXPECTED_SIGNATURES = {
    "_shortage_decision_id_matches":
        "(att, snapshot, ctx, scope_id, violations)",
    "_verify_shortage_attestation_scope":
        "(att, scope_id, configured_quorum, policy_ctx, tainted, ctx, violations)",
    "_verify_quorum_shortage_attestation":
        "(att, scope_id, configured_quorum, audit_records, advisory_records, "
        "policy_ctx, tainted, ctx, violations)",
    "_check_host_advisory_bridge_receipt":
        "(receipt, seat, raw_sha, request_dir, repo_root, violations, "
        "scope_label, anchor=None)",
    "_validate_one_advisory_seat":
        "(item, expected_ids, scope_label, ctx, formal_receipt_keys, seen_adv, "
        "tainted, violations, *, verified_formal_audit_families=None)",
    "_validate_advisory_seats":
        "(entries_value, expected_ids, scope_label, ctx, formal_receipt_keys, "
        "violations, *, tainted_families=None, verified_formal_audit_families=None)",
}


def _lines(rel: str) -> list[str]:
    return (ROOT / rel).read_text(encoding="utf-8").splitlines()


def _func_spans(rel: str) -> list[tuple[str, int]]:
    tree = ast.parse("\n".join(_lines(rel)), filename=rel)
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source: str, rel: str) -> set[str]:
    package_parts = Path(rel).with_suffix("").parts[:-1]
    targets: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_name = tuple(p for p in (node.module or "").split(".") if p)
            if node.level:
                base = package_parts[:len(package_parts) - (node.level - 1)]
                module_parts = base + module_name
            else:
                module_parts = module_name
            if module_parts and all(module_parts):
                targets.add(".".join(module_parts))
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(".".join(module_parts + (alias.name,)))
    return targets


def _same_layer_acyclic(subpackage: str) -> bool:
    rels = tuple(sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "synodx" / subpackage).glob("*.py")
        if path.name != "__init__.py"
    ))
    fqn_to_rel = {Path(rel).with_suffix("").as_posix().replace("/", "."): rel
                  for rel in rels}
    edges = {
        rel: [fqn_to_rel[t] for t in sorted(_import_targets(
            (ROOT / rel).read_text(encoding="utf-8"), rel)) if t in fqn_to_rel]
        for rel in rels
    }
    state: dict[str, int] = {}

    def visit(rel: str) -> bool:
        if state.get(rel) == 1:
            return False
        if state.get(rel) == 2:
            return True
        state[rel] = 1
        if not all(visit(target) for target in edges[rel]):
            return False
        state[rel] = 2
        return True

    return all(visit(rel) for rel in rels)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bridge_fixture(root: Path) -> tuple[dict, dict, str]:
    raw, proof, task = b"ADVISORY_VERDICT: PASS\n", b'{"trace":"b"}\n', b"Task\n"
    (root / "raw.txt").write_bytes(raw)
    (root / "proof.json").write_bytes(proof)
    (root / "task.md").write_bytes(task)
    seat = {
        "role": "ADVISORY-1", "pool": "pool-host", "model_id": "model-host",
        "family": "fam-host", "tier": "tier_s1",
        "profile_id": "pool-host:model-host", "voting_weight": 0,
        "advisory_only": True,
    }
    common = {
        "wp_id": "WP-1", "slice_id": "slice-1",
        "effective_policy_digest": "d" * 64,
        "execution_channel": "host_native_subagent",
        "status": "host_attested_advisory", "declared_readonly": True,
        "attestation_mode": "host_observational",
        "host_attestation_ref": "host-trace:1",
        "host_attestation_proof_path": "proof.json",
        "host_attestation_proof_sha256": _sha(proof),
    }
    dispatch = dict(common, **{
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit", "mode": "ask",
        "prompt": {"task_file": "task.md", "sha256": _sha(task), "bytes": len(task)},
        "materials": [{"path": "task.md"}],
        "execution": {"executed_seat": seat},
        "output": {"file": "raw.txt", "bytes": len(raw), "sha256": _sha(raw)},
    })
    (root / "dispatch.json").write_text(json.dumps(dispatch), encoding="utf-8")
    receipt = dict(common, **{
        "schema": "wp-audit-receipt/1", "code_anchor_commit": "a" * 40,
        "seat": seat, "verdict": "PASS", "open_blockers": 0,
        "raw_receipt_path": "raw.txt", "raw_receipt_sha256": _sha(raw),
        "audit_dispatch_receipt_path": "dispatch.json",
        "tier": "tier_s1", "voting_weight": 0, "advisory_only": True,
    })
    (root / "wp-audit.json").write_text(json.dumps(receipt), encoding="utf-8")
    return receipt, seat, _sha(raw)


def _ctx(root: Path) -> dict:
    return {
        "request_dir": root, "repo_root": root, "ref_ts": 100,
        "manifest": {"slice_id": "slice-1"}, "expected_anchor": "a" * 40,
        "effective_digest": "d" * 64, "disabled_pools": frozenset(),
        "all_rec": [], "allow_manual": False,
    }


class SizeArchitectureAndAstTests(unittest.TestCase):
    def test_module_and_function_limits_and_net_reduction(self) -> None:
        for rel in NEW_MODULES:
            self.assertLessEqual(len(_lines(rel)), MODULE_CAP, rel)
            for name, size in _func_spans(rel):
                self.assertLessEqual(size, FUNC_CAP, f"{rel}:{name}")
        one = dict(_func_spans("synodx/interfaces/gate_advisory_verifier.py"))
        self.assertLessEqual(one["_validate_one_advisory_seat"], 100)
        source_lines = len(_lines(SOURCE))
        self.assertLessEqual(source_lines, SOURCE_CAP)
        self.assertGreaterEqual(
            SOURCE_BASELINE_LINES - source_lines, NET_REDUCTION_MIN)
        for name, size in _func_spans(SOURCE):
            self.assertLessEqual(size, FUNC_CAP, f"{SOURCE}:{name}")

    def test_architecture_aligned_and_size_gate_green(self) -> None:
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(report["aligned"])
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layers = {layer["layer_id"]: layer["modules"] for layer in report["layers"]}
        self.assertIn(
            "synodx/policy/gate_writeset_parser.py",
            layers["2_scheduler_quorum_and_config"])
        for rel in NEW_MODULES:
            if rel.startswith("synodx/interfaces/"):
                self.assertIn(rel, layers["6_doc_governance_and_interfaces"])
        size = bloat.audit_python_size_and_bloat(ROOT)
        self.assertTrue(size["ok"])
        self.assertEqual(size["function_violations"], [])
        self.assertEqual(size["legacy_growth_violations"], [])
        self.assertEqual(size["file_hard_violations"], [])

    def test_ast_zero_source_backreference_and_same_layer_acyclic(self) -> None:
        for rel in NEW_MODULES:
            targets = _import_targets(
                (ROOT / rel).read_text(encoding="utf-8"), rel)
            for target in targets:
                self.assertNotIn("dispatch_governance_gate", target, rel)
        self.assertTrue(_same_layer_acyclic("interfaces"))
        self.assertTrue(_same_layer_acyclic("policy"))


class IdentityAndImportOrderTests(unittest.TestCase):
    def test_bidirectional_independent_subprocess_imports(self) -> None:
        modules = list(NEW_MODULES)
        first = "import " + "\nimport ".join(
            Path(rel).with_suffix("").as_posix().replace("/", ".") for rel in modules)
        check = (
            "import synodx.dispatch_governance_gate as g\n"
            "from synodx.interfaces import gate_shortage_snapshot as ss\n"
            "from synodx.interfaces import gate_shortage_records as sr\n"
            "from synodx.interfaces import gate_host_bridge_verifier as hb\n"
            "from synodx.interfaces import gate_advisory_verifier as av\n"
            "from synodx.policy import gate_writeset_parser as wp\n"
            "for n in ('_flag', '_sha256', '_resolve_ref', '_norm_gate_tier',\n"
            "          '_ALLOWED_DEGRADED_TIERS', '_ADVISORY_SHORTAGE_STRATEGIES'):\n"
            "    assert getattr(g, n) is getattr(ss, n), n\n"
            "assert g._ADVISORY_VERDICTS is av._ADVISORY_VERDICTS\n"
            "assert g._extract_write_set is wp._extract_write_set\n"
            "assert g._verify_shortage_attestation_records is sr._verify_shortage_attestation_records\n"
            "assert g._check_host_advisory_bridge_receipt is not hb._check_host_advisory_bridge_receipt\n"
            "assert g._result(True, 'b', 'h', ['c'], set(), [], 'r')['ok'] is True\n"
            "assert g._canonical_files([{'status': 'A', 'path': 'a.py', 'blob_sha256': 'x'}])\n"
            "print('OK')\n"
        )
        for order in (first + "\n" + check,
                      "import synodx.dispatch_governance_gate\n" + first + "\n" + check):
            with self.subTest(subpkg_first=order.startswith("import synodx.policy")):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order],
                    cwd=str(ROOT), capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "OK")

    def test_writeset_parser_constants_uniquely_owned(self) -> None:
        for name in WRITEPARSER_CONSTANTS:
            self.assertTrue(hasattr(wp, name), name)
            self.assertIs(getattr(gate, name), getattr(wp, name), name)
        self.assertEqual(len(WRITEPARSER_CONSTANTS), 25)


class WrapperSignatureAndCallbackTests(unittest.TestCase):
    def test_six_wrappers_keep_exact_old_signatures(self) -> None:
        for name in SIX_WRAPPERS:
            self.assertEqual(
                str(inspect.signature(getattr(gate, name))),
                EXPECTED_SIGNATURES[name], name)

    def test_six_wrappers_real_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _ctx(root)
            att = {"allocation_decision_id": "dec-1"}
            snap = {"allocation_decision_id": "dec-1"}
            v: list[dict] = []
            self.assertTrue(gate._shortage_decision_id_matches(att, snap, ctx, "WP-1", v))
            bad = {"wp_id": "WP-1", "effective_policy_digest": "d" * 64}
            self.assertIsNone(
                gate._verify_shortage_attestation_scope(bad, "WP-1", (2, 1), {}, [], ctx, v))
            self.assertIsNone(
                gate._verify_quorum_shortage_attestation(None, "WP-1", (2, 1),
                                                         [], [], {}, [], ctx, v))
            receipt, seat, raw_sha = _bridge_fixture(root)
            with mock.patch("synodx.dispatch_governance_gate._prompt_digest_ok",
                            return_value=True):
                ok, key, data = gate._check_host_advisory_bridge_receipt(
                    receipt, seat, raw_sha, root, root, [], "WP-1",
                    anchor="a" * 40)
            self.assertTrue(ok)
            self.assertIsNotNone(key)
            self.assertEqual(data["schema"], "dispatch-receipt/1")
            self.assertIn("quorum_shortage_forged_or_unverifiable",
                          [item["code"] for item in v])

    def test_dynamic_sentinel_callbacks_inject_at_call_time(self) -> None:
        class Sentinel(Exception):
            pass

        def boom(*args, **kwargs):
            raise Sentinel("sentinel")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _ctx(root)
            receipt, seat, raw_sha = _bridge_fixture(root)
            att = {"allocation_decision_id": "dec-1",
                   "allocation_receipt_ref": "dispatch.json"}
            with mock.patch("synodx.dispatch_governance_gate._load_json",
                            side_effect=boom):
                with self.assertRaises(Sentinel):
                    gate._shortage_decision_id_matches(
                        att, {}, ctx, "WP-1", [])
                with self.assertRaises(Sentinel):
                    gate._check_host_advisory_bridge_receipt(
                        receipt, seat, raw_sha, root, root, [], "WP-1")
                with self.assertRaises(Sentinel):
                    gate._validate_one_advisory_seat(
                        {"seat": "ADVISORY-1", "audit_receipt_path": "wp-audit.json"},
                        {"WP-1"}, "WP-1", ctx, set(), set(), set(), [])
            policy_ctx = {"effective": {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": True, "advisory_seat_count": 1,
            }}
            with mock.patch("synodx.dispatch_governance_gate._resolve_confined_ref",
                            side_effect=boom):
                with self.assertRaises(Sentinel):
                    gate._verify_quorum_shortage_attestation(
                        {"wp_id": "WP-1", "effective_policy_digest": "d" * 64,
                         "strategy": "advisory_plus_1r1s",
                         "capability_snapshot_ref": "snap.json"},
                        "WP-1", (2, 1), [], [], policy_ctx, [], ctx, [])
            with mock.patch("synodx.dispatch_governance_gate._load_wp_audit_receipt",
                            side_effect=boom):
                with self.assertRaises(Sentinel):
                    gate._validate_advisory_seats(
                        [{"seat": "ADVISORY-1"}], {"WP-1"}, "WP-1", ctx,
                        set(), [])

    def test_submodule_default_callbacks_fail_closed(self) -> None:
        ctx = _ctx(Path("."))
        cases = (
            (ss._shortage_decision_id_matches, ({"allocation_decision_id": "x"},
                                                {}, ctx, "WP-1", [])),
            (ss._verify_shortage_attestation_scope,
             ({"wp_id": "WP-1"}, "WP-1", (2, 1), {}, [], ctx, [])),
            (sr._verify_quorum_shortage_attestation,
             (None, "WP-1", (2, 1), [], [], {}, [], ctx, [])),
            (hb._check_host_advisory_bridge_receipt,
             ({"audit_dispatch_receipt_path": "x"}, {}, "0" * 64,
              Path("."), Path("."), [], "WP-1")),
            (av._validate_one_advisory_seat,
             ({}, {"WP-1"}, "WP-1", ctx, set(), set(), set(), [])),
            (av._validate_advisory_seats,
             ([], {"WP-1"}, "WP-1", ctx, set(), [])),
        )
        for fn, args in cases:
            with self.subTest(fn=fn.__name__), self.assertRaises(ValueError):
                fn(*args)


class PromptDigestPenetrationTests(unittest.TestCase):
    def test_patch_prompt_digest_ok_penetrates_bridge_and_advisory_seat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt, seat, raw_sha = _bridge_fixture(root)
            ctx = _ctx(root)
            with mock.patch(
                "synodx.dispatch_governance_gate._prompt_digest_ok",
                return_value=True,
            ) as patched:
                ok, _, _ = gate._check_host_advisory_bridge_receipt(
                    receipt, seat, raw_sha, root, root, [], "WP-1",
                    anchor="a" * 40)
                self.assertTrue(ok)
                self.assertEqual(patched.call_count, 1)
                records, keys = gate._validate_advisory_seats(
                    [{"seat": "ADVISORY-1", "audit_receipt_path": "wp-audit.json"}],
                    {"WP-1"}, "WP-1", ctx, set(), [])
                self.assertEqual(patched.call_count, 2)
                self.assertEqual(len(records), 1)
                self.assertTrue(records[0]["valid"])
                self.assertEqual(len(keys), 1)


if __name__ == "__main__":
    unittest.main()
