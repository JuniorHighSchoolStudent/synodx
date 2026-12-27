"""R16 backend and governance regression tests."""
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from synodx.orchestration.sessions.cross_session_messenger import register_session_thread, submit_start_session_intent
from synodx.interfaces.dashboard.dashboard_control_center_routes import run_control_center_scan
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.governance.dispatch_governance_gate import _extract_write_set, verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.runtime.discovery.runtime_model_probe import load_probe_specs
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.orchestration.sessions.session_intent_consumer import consume_pending_session_intents
from tests.test_s6_dispatch_gate_and_carry import _commit, _git, _seat_audit


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def executor(pool, model):
    return {"pool": pool, "model_id": model, "resolved_model": model,
            "modes": ["work"], "argv_template": ["python", "-c", "pass"],
            "skip_which_check": True, "stdin_mode": "prompt", "output_mode": "text",
            "timeout_sec": 60, "idle_timeout_sec": 30, "liveness_mode": "wall_only",
            "graceful_stop_sec": 3}


def request(base, path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Synodx-Session-Token": "r16", "Content-Type": "application/json"}
    with urlopen(Request(base + path, data=data, headers=headers), timeout=20) as response:
        return response.status, json.loads(response.read())


def receipt(request_dir, name, size, family):
    output = ("x" * size).encode()
    task = b"## Allowed Write Set\n- `a.py`\n- `b.py`\n"
    (request_dir / (name + ".txt")).write_bytes(output)
    (request_dir / "task.md").write_bytes(task)
    digest = lambda data: hashlib.sha256(data).hexdigest()
    data = {"schema": "dispatch-receipt/1", "status": "dispatched",
            "execution": {"exit_code": 0, "semantic_state": "ok"},
            "output": {"file": name + ".txt", "bytes": size, "sha256": digest(output)},
            "prompt": {"task_file": "task.md", "bytes": len(task), "sha256": digest(task)},
            "seats": {"execution": [{"pool": "pool-ok", "family": family}]}}
    write_json(request_dir / (name + ".json"), data)
    return data


def commit_entry(repo, request_dir, names, number):
    files = []
    for name in names:
        content = ("VALUE = " + str(number) + "\n").encode()
        (repo / name).write_bytes(content)
        files.append({"status": "M", "path": name,
                      "blob_sha256": hashlib.sha256(content).hexdigest()})
    revision = _commit(repo, "change " + str(number))
    name = "signoff-SIGNOFF" if number == 1 else "direct-" + str(number)
    receipt(request_dir, name, 20 if number == 1 else 25, "valid-author")
    entry = {"commit": revision, "files": files, "receipt_path": name + ".json",
             "output_path": name + ".txt", "task_file": "task.md"}
    if number == 1:
        failed = receipt(request_dir, "failed-author", 0, "failed-author-family")
        failed["execution"] = {"exit_code": -1, "semantic_state": "failed"}
        write_json(request_dir / "failed-author.json", failed)
        entry["authoring_receipt_path"] = "failed-author.json"
    return entry


class BackendAndGateTests(unittest.TestCase):
    def test_r16_b03_disabled_pool_zero_command_probes_across_summary_manual_timer_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, sub = base / "root", base / "sub"
            (root / ".git").mkdir(parents=True)
            (sub / ".git").mkdir(parents=True)
            spec = {"pool": "pool-p", "source": {"kind": "command", "argv": ["probe-p-stub"]},
                    "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}
            probes = {"schema": "model-probes/1", "probes": [spec]}
            global_probes = base / "model-probes.json"
            write_json(global_probes, probes)
            write_json(root / ".git" / "synodx" / "model-probes.json", probes)
            self.assertEqual(load_probe_specs(root), [spec])
            self.assertEqual(load_probe_specs(sub, fallback_paths=(global_probes,)), [spec])
            config = {"enforce_pool_gates": True, "pool_gates": {"pool-p": False}}
            calls = []
            with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv",
                            side_effect=lambda argv, *a, **k: calls.append(argv) or ("", None)):
                self.exercise_http(base, root, config, calls)
                run_control_center_scan(root, effective_config=config, force_probe=True)
                self.assertEqual([c for c in calls if "probe-p-stub" in c], [])
                run_control_center_scan(sub, effective_config=config, force_probe=True,
                                        fallback_probe_paths=(global_probes,))
                self.assertEqual([c for c in calls if "probe-p-stub" in c], [])

    def exercise_http(self, base, root, config, calls):
        server, _token = make_dashboard_server(
            root, port=0, session_token="r16", global_config_path=base / "global.json",
            project_config_path=base / "project.json", registry_path=base / "registry.json")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:" + str(server.server_port)
        try:
            body = {"patch": config, "target_scope": "project"}
            status, preview = request(url, "/api/v1/config/preview", body)
            self.assertEqual(status, 200)
            body["expected_sha256"] = preview["base_sha256"]
            for path, payload in (("/api/v1/config/apply", body),
                                  ("/api/v1/control-center/summary", None),
                                  ("/api/v1/discover/scan", {})):
                status, _ = request(url, path, payload)
                self.assertEqual(status, 200, path)
                self.assertEqual([c for c in calls if "probe-p-stub" in c], [], path)
        finally:
            server.coop_state["task_bridge"].stop(timeout_sec=3)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def assert_consumers(self, root, global_path, primary, expected, models):
        paths = (global_path, primary / ".synodx" / "turn-executors.json")
        rows = load_turn_executors(root, fallback_paths=paths)
        self.assertEqual([(r["pool"], r["model_id"]) for r in rows], expected)
        inspector = inspect_project_executors(root, {}, fallback_executor_paths=paths)
        self.assertEqual(inspector["executor_count"], len(expected))
        self.assertEqual([(r["pool"], r["resolved_model"])
                          for r in inspector["executors"]], expected)
        self.assertEqual(inspector["available_pools"], list(dict.fromkeys(p for p, _ in expected)))
        matrix = sync_project_capability_matrix(
            root, effective_config={}, global_config_path=global_path.parent / "user-config.json",
            primary_root=primary, allow_live_probe=False)
        for pool, model in models:
            matched = (pool, model) in expected
            self.assertEqual(matrix["models"][pool + ":" + model]["executor_matched"], matched)
            self.assertEqual(matrix["pools"][pool]["executor_configured"],
                             any(p == pool for p, _ in expected))

    def test_r16_m01_unified_executor_fallback_across_matrix_inspector_and_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, primary = base / "sub", base / "primary"
            root.mkdir()
            primary.mkdir()
            global_path = base / "global" / "turn-executors.json"
            primary_path = primary / ".synodx" / "turn-executors.json"
            models = [("G", "G1"), ("G", "G2"), ("P", "P1"), ("L", "L1"), ("L", "L2")]
            write_json(root / ".synodx" / "discovered-models.json",
                       {"models": [{"pool": p, "model_id": m} for p, m in models]})
            write_json(global_path, [executor("G", "G1"), executor("G", "G2")])
            write_json(primary_path, [executor("P", "P1")])
            self.assert_consumers(root, global_path, primary, models[:2], models)
            primary_path.unlink()
            write_json(global_path, [executor("L", "L2"), executor("G", "G1"), executor("G", "G2")])
            write_json(root / ".synodx" / "turn-executors.json", [executor("L", "L1")])
            self.assert_consumers(root, global_path, primary,
                                  [("L", "L1"), ("G", "G1"), ("G", "G2")], models)
            self.assert_intent_fallback(base, global_path)

    def assert_intent_fallback(self, base, global_path):
        sub = base / "intent-sub"
        sub.mkdir()
        write_json(global_path, [executor("G", "G1")])
        ledger, revision = base / "sessions.json", "a" * 40
        register_session_thread(ledger, session_id="s", project_id="sub", pool="G", model="G1",
                                context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
                                permission_set="full_write", revision=revision, now_ts=1)
        submit_start_session_intent(ledger, requester_session_id="s", project_id="sub",
                                    target_role="worker", permission_set="workspace_write",
                                    prompt_summary="work", revision=revision, now_ts=100)
        hub = mock.Mock()
        hub.matches_project_identity.return_value = True
        result = consume_pending_session_intents(
            ledger, project_resolver=lambda _: {"project_root": sub, "effective_config": {},
                                                "fallback_executor_paths": (global_path,)},
            live_revision_fn=lambda _: revision, hub=hub, now_ts=105)
        self.assertEqual(result["enqueued"][0]["initial_status"], "awaiting_approval", result)

    def test_r16_g01_dispatch_gate_rejects_unremediated_authoring_timeout_and_accepts_superseded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, evidence = root / "repo", root / "request"
            repo.mkdir()
            evidence.mkdir()
            _git(repo, "init", "-q")
            for name in ("a.py", "b.py"):
                (repo / name).write_text("VALUE = 0\n", encoding="utf-8")
            base = _commit(repo, "base")
            manifest = {"schema": "dispatch-governance-manifest/1", "commits": [],
                        "final_audit_seats": _seat_audit()}
            for number, names, pending in ((1, ("a.py", "b.py"), {"a.py", "b.py"}),
                                           (2, ("a.py",), {"b.py"}), (3, ("b.py",), set())):
                manifest["commits"].append(commit_entry(repo, evidence, names, number))
                write_json(evidence / "dispatch-manifest.json", manifest)
                result = verify_dispatch_governance(repo, base_commit=base, request_dir=evidence)
                violations = result["violations"]
                paths = {v["path"] for v in violations if v["code"] == "unremediated_authoring_timeout"}
                self.assertEqual(paths, pending, violations)
                self.assertEqual(result["ok"], not pending, violations)
                self.assertIn("failed-author-family", result["reconstructed_tainted_families"])
                if not pending:
                    self.assertEqual(violations, [])

    def test_r22_g01_g02_negated_headers_continuation_readonly_and_independent_authoring_checks(self):
        self.assertEqual(_extract_write_set("## Allowed Write Set (只读)\n- `a.py`\n"), set())
        self.assertEqual(_extract_write_set("## Not Allowed Write Set\n- `new.py`\n"), set())
        self.assertEqual(_extract_write_set("## Allowed Write Set\n- `a.py`\n  只读，不可修改\n"), set())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, evidence = root / "repo", root / "request"
            repo.mkdir()
            evidence.mkdir()
            _git(repo, "init", "-q")
            (repo / "a.py").write_text("VALUE = 0\n", encoding="utf-8")
            base = _commit(repo, "base")
            entry = commit_entry(repo, evidence, ["a.py"], 1)
            good = receipt(evidence, "good-author", 10, "author-family")
            good["seats"]["execution"][0]["profile_id"] = "pool-ok:m"
            entry["authoring_exec_profile"] = "pool-ok:m"
            manifest = {"schema": "dispatch-governance-manifest/1", "commits": [entry],
                        "final_audit_seats": _seat_audit()}
            write_json(evidence / "dispatch-manifest.json", manifest)
            def verify(mutate):
                data = json.loads(json.dumps(good))
                extra = mutate(data)
                write_json(evidence / "failed-author.json", data)
                target = {**entry, **extra} if isinstance(extra, dict) else entry
                write_json(evidence / "dispatch-manifest.json", {**manifest, "commits": [target]})
                result = verify_dispatch_governance(repo, base_commit=base, request_dir=evidence)
                self.assertIs(result["ok"], False, result)
                return {item["code"] for item in result["violations"]}
            self.assertIn("authoring_receipt_not_dispatched", verify(lambda d: d.update(status="failed")))
            self.assertIn("authoring_task_file_missing", verify(lambda d: {"authoring_task_file": "absent.md"}))
            self.assertIn("authoring_task_digest_mismatch", verify(lambda d: d["prompt"].update(sha256="0" * 64)))
            self.assertIn("authoring_exec_profile_mismatch", verify(lambda d: d["seats"]["execution"][0].update(profile_id="other:m")))
