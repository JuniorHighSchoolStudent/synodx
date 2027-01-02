"""S2 tests: L1 Replay Seam, ContextPropagatingPool, L3 Trace/Bundle stores, L2 Event & Context Compiler."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from synodx.interfaces.cli.dispatch_cmd_attempt_prep import _run_explicit_verify
from synodx.interfaces.remote.e2ee_blind_relay import HostOutboundRelayBridge
from synodx.interfaces.remote.mcp_plan_review_tools import _feature_action
from synodx.orchestration.dispatch.dispatch_prompt import compile_dispatch_prompt
from synodx.orchestration.dispatch.working_tree_diff import resolve_head_commit
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.pipeline.reconciliation_records import _valid_observation
from synodx.policy.context.context_compiler import (
    COMPILED_CONTEXT_SCHEMA,
    ContextCompilerError,
    compile_context,
    verify_deterministic_dual_compile,
)
from synodx.policy.trace.trace_event_contract import (
    TRACE_EVENT_KEYS,
    TRACE_EVENT_KINDS,
    TRACE_EVENT_SCHEMA,
    TraceEventContractError,
    build_trace_event,
    validate_trace_event,
    validate_trace_stream,
)
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient
from synodx.runtime.discovery.runtime_model_probe import probe_pool
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from synodx.runtime.execution.replay_seam import (
    ReplaySeamSession,
    activate_replay_seam,
    require_replay_seam_or_none,
)
from synodx.runtime.execution.replay_seam_handles import (
    AcpFrameStreamExchange,
    BoundedSubprocessRawExchange,
    CliLaunchRawExchange,
    LocalGitRawExchange,
    ProbeSourceRawExchange,
    ReplayClockPort,
    ReplaySeamError,
    ReplaySubprocessHandle,
    VerifierRawExchange,
    check_verifier_reentrancy,
)
from synodx.runtime.execution.runtime_capture import terminate_tree
from synodx.runtime.execution.runtime_execution_helpers import run_bounded
from synodx.runtime.paths import MARKER
from synodx.runtime.process_observation import observe_original
from synodx.storage.ledgers.store_replay_bundles import (
    ReplayBundleStoreError,
    append_staging_exchange,
    cleanup_expired_staging,
    create_replay_staging,
    load_replay_bundle,
    promote_staging_to_bundle,
    sanitize_bundle_to_public_fixture,
)
from synodx.storage.ledgers.store_trace_events import (
    append_trace_event,
    list_trace_runs,
    mark_trace_write_error,
    read_trace_events,
)
from synodx.telemetry.watchdog.notification_dedup_router import _post_bytes


class TestS2L1ReplaySeamAndPropagation(unittest.TestCase):
    def test_context_propagating_pool_preserves_replay_seam_across_threads(self) -> None:
        session = ReplaySeamSession(run_id_scope="run-prop-1")
        with activate_replay_seam(session):
            with ContextPropagatingPool(max_workers=3) as pool:
                futs = [pool.submit(lambda i: (i, require_replay_seam_or_none("test").session_id), idx) for idx in range(6)]
                got = [f.result() for f in futs]
        self.assertEqual([sid for _, sid in got], [session.session_id] * 6)

    def test_unpropagated_raw_thread_fails_closed_with_replay_context_missing(self) -> None:
        session = ReplaySeamSession(run_id_scope="run-barrier-1")
        errors: list[str] = []

        def _worker():
            try:
                require_replay_seam_or_none("raw_thread_exit")
            except ReplaySeamError as exc:
                errors.append(exc.code)

        with activate_replay_seam(session):
            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=5)
        self.assertEqual(errors, ["replay_context_missing"])

    def test_mobile_cli_launch_feeds_real_outcome_parser_and_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            session = ReplaySeamSession(run_id_scope="run-cli-1")
            session.add_exchange(
                "cli_launch",
                CliLaunchRawExchange(
                    stdout_text='{"type":"result","result":"hello replay","model":"real-model-x"}',
                    file_mutations=({"path": "out/generated.txt", "text": "ok"},),
                ),
            )
            executor = {
                "pool": "p1", "model_id": "real-model-x", "mode": "ask",
                "command": "nonexistent-cli-bin", "argv_template": ["nonexistent-cli-bin", "--ask"],
                "output_mode": "json_response",
            }
            with activate_replay_seam(session):
                outcome = run_declarative_executor(executor, "hi", root)
            self.assertTrue(outcome["ok"])
            self.assertEqual(outcome["reply_text"], "hello replay")
            self.assertEqual(outcome["observed_model_id"], "real-model-x")
            self.assertEqual((root / "out" / "generated.txt").read_text(encoding="utf-8"), "ok")

    def test_run_bounded_replay_handle_and_prod_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / MARKER).write_text("ok", encoding="utf-8")
            log_dir = root / ".runtime" / "run1"
            session = ReplaySeamSession(run_id_scope="run-bounded-1")
            ex = BoundedSubprocessRawExchange(pid=777123, out_bytes=b"hello\n", err_bytes=b"", returncode=0)
            session.add_exchange("bounded_subprocess", ex)
            with activate_replay_seam(session):
                res = run_bounded(["fake-cmd", "--arg"], root, log_dir, 5.0, 4096)
                self.assertEqual(res["stdout"], "hello\n")
                self.assertEqual(res["exit_code"], 0)
                # Bound handle works with observe_original & terminate_tree without OS kill
                handle = session.bind_handle(ReplaySubprocessHandle(["fake-cmd"], ex, session_id=session.session_id))
                obs = observe_original(handle).payload()
                self.assertEqual(obs["source_kind"], "replay_process_handle")
                self.assertEqual(obs["creation_time_status"], "observed")
                self.assertTrue(_valid_observation(obs))
                terminate_tree(handle)
                self.assertTrue(handle.terminated_in_replay)
            # Outside replay seam: production rejects replay_process_handle!
            self.assertFalse(_valid_observation(obs))
            outside_obs = observe_original(handle).payload()
            self.assertEqual(outside_obs["creation_time_status"], "observation_failed")
            self.assertIn(outside_obs["identity_error"], ("process_invalid", "runtime_unsupported", "platform_unsupported"))

    def test_probe_source_acp_verifier_network_worker_and_git_seams(self) -> None:
        session = ReplaySeamSession(run_id_scope="run-seams-1", clock=ReplayClockPort())
        session.add_exchange("probe_source", ProbeSourceRawExchange(raw_text="model-a\nmodel-b\n"))

        def _acp_responder(msg, emit):
            req_id = msg.get("id")
            if msg.get("method") == "initialize":
                emit({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentCapabilities": {}}})

        session.add_exchange("acp_transport", AcpFrameStreamExchange(responder=_acp_responder))
        session.add_exchange("verifier_cmd", VerifierRawExchange(exit_code=0, stdout_text="ALL PASS"))
        session.add_exchange("local_git", LocalGitRawExchange(head_commit="a" * 40))

        with activate_replay_seam(session):
            probed = probe_pool({
                "pool": "demo-pool",
                "source": {"kind": "command", "argv": ["fake-probe", "list"]},
                "parse": {"kind": "lines_regex", "pattern": r"^(model-[a-z]+)$"},
            })
            self.assertEqual(probed["status"], "ok")
            self.assertEqual([m["model_id"] for m in probed["models"]], ["model-a", "model-b"])

            client = AcpStdioClient(["fake-acp-agent"])
            client.start()
            try:
                init = client.request("initialize", {"protocolVersion": 1}, timeout_sec=5.0)
                self.assertEqual(init["protocolVersion"], 1)
            finally:
                client.close()

            rc, _s, _f, excerpt, timed_out, stop_proven = _run_explicit_verify("pytest tests/x.py", Path("."))
            self.assertEqual(rc, 0)
            self.assertIn("ALL PASS", excerpt)
            self.assertFalse(timed_out)
            self.assertTrue(stop_proven)

            self.assertEqual(resolve_head_commit(Path(".")), "a" * 40)

            with self.assertRaises(ReplaySeamError) as ctx_net:
                _post_bytes("https://example.invalid/hook", b"{}", {}, 1.0)
            self.assertEqual(ctx_net.exception.code, "replay_network_egress_denied")

            with self.assertRaises(ReplaySeamError) as ctx_worker:
                _feature_action(Path("."), "execute", {})
            self.assertEqual(ctx_worker.exception.code, "replay_subprocess_worker_denied")

            with self.assertRaises(ReplaySeamError) as ctx_reent:
                check_verifier_reentrancy("python -m synodx verify --full")
            self.assertEqual(ctx_reent.exception.code, "verifier_reentrancy_denied")

            class _FakeSession:
                role = "host"
                channel_id = "ch1"
            bridge = HostOutboundRelayBridge("https://relay.invalid", _FakeSession(), lambda m: m)
            with self.assertRaises(ReplaySeamError) as ctx_relay:
                bridge.pump_once()
            self.assertEqual(ctx_relay.exception.code, "replay_network_egress_denied")


class TestS2L3StoresAndL2Contracts(unittest.TestCase):
    def test_trace_event_22_field_contract_and_append_only_store(self) -> None:
        self.assertEqual(len(TRACE_EVENT_KEYS), 22)
        self.assertEqual(len(TRACE_EVENT_KINDS), 10)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev1 = build_trace_event(
                seq=1, project_id="proj-a", trace_id="tr-1", run_id="run-001",
                logical_operation_id="op.plan", kind="task.lifecycle", source_kind="harness",
                policy_digest="a" * 64, payload={"phase": "start"}, ts_ms=1700000000000, monotonic_ns=100,
            )
            self.assertEqual(ev1["schema"], TRACE_EVENT_SCHEMA)
            append_trace_event(root, "run-001", ev1)

            # Unknown top-level key fails closed
            bad = {**ev1, "extra_field": 1}
            with self.assertRaises(TraceEventContractError) as exc:
                validate_trace_event(bad)
            self.assertEqual(exc.exception.code, "unknown_trace_event_fields")

            # Gap in seq marks complete=False honestly
            ev3 = build_trace_event(
                seq=3, project_id="proj-a", trace_id="tr-1", run_id="run-001",
                logical_operation_id="op.plan", kind="routing.decision", source_kind="harness",
                policy_digest="a" * 64, payload={"selected": "m1"}, ts_ms=1700000001000, monotonic_ns=200,
            )
            append_trace_event(root, "run-001", ev3)
            loaded = read_trace_events(root, "run-001")
            self.assertFalse(loaded["meta"]["complete"])
            self.assertEqual(loaded["meta"]["missing_ranges"], [[2, 2]])
            self.assertEqual(list_trace_runs(root), ["run-001"])

            mark_trace_write_error(root, "run-001", "disk_full")
            loaded2 = read_trace_events(root, "run-001")
            self.assertEqual(loaded2["meta"]["dropped_count"], 1)
            self.assertFalse(loaded2["meta"]["complete"])
            self.assertFalse(validate_trace_stream(loaded2["events"])["ok"])

    def test_replay_bundle_three_tier_lifecycle_and_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            create_replay_staging(root, "run-b1", ttl_sec=60, config_snapshot={"home": "C:\\Users\\alice\\repo"}, now_ts=1000.0)
            append_staging_exchange(root, "run-b1", {"seam": "cli_launch", "stdout": "secret sk-1234567890abcdef <think>raw</think>"})
            promoted = promote_staging_to_bundle(root, "run-b1", trigger_reason="escalation", now_ts=1010.0)
            loaded = load_replay_bundle(promoted["path"])
            self.assertEqual(loaded["capture_tier"], "replay_complete")
            self.assertEqual(loaded["replay_fidelity"], "exact")

            # Public sanitized fixture redacts secrets/paths/<think> and sets sanitized_adapted + dual digests
            pub_path = root / "public" / "bundle-pub.json"
            san = sanitize_bundle_to_public_fixture(loaded, pub_path)
            self.assertEqual(san["replay_fidelity"], "sanitized_adapted")
            pub_text = pub_path.read_text(encoding="utf-8")
            self.assertNotIn("sk-1234567890abcdef", pub_text)
            self.assertNotIn("C:\\\\Users\\\\alice", pub_text)
            self.assertNotIn("<think>raw</think>", pub_text)
            self.assertIsNotNone(san["bundle"]["sanitized_input_sha256"])
            self.assertNotEqual(san["bundle"]["raw_input_sha256"], san["bundle"]["sanitized_input_sha256"])

            # Writing inside .git/ is denied
            with self.assertRaises(ReplayBundleStoreError) as git_err:
                sanitize_bundle_to_public_fixture(loaded, root / ".git" / "bad.json")
            self.assertEqual(git_err.exception.code, "git_interior_write_denied")

            # Expired staging cleanup
            create_replay_staging(root, "run-old", ttl_sec=10, now_ts=1000.0)
            cleaned = cleanup_expired_staging(root, now_ts=1050.0)
            self.assertEqual(cleaned, ["run-old"])

    def test_context_compiler_determinism_provenance_and_budget(self) -> None:
        # Legitimate dates, UUIDs, paths, and Chinese text in frozen plan markdown MUST NOT be falsely flagged
        plan_md = "计划日期 2027-01-02T10:00:00，参考 UUID 123e4567-e89b-12d3-a456-426614174000，路径 /tmp/example 与中文内容。"
        kwargs = dict(
            seg0_static_rules="System static rubric.",
            seg1_frozen_blocks={"plan": plan_md},
            seg1_controlled_metadata={"project_id": "proj-1", "plan_id": "plan-1"},
            seg2_working_items=[
                {"ref_id": "b.py", "priority": 2, "content": "中文内容" * 40},
                {"ref_id": "a.py", "priority": 1, "content": "high priority code"},
            ],
            seg3_recent_turns=[{"role": "user", "content": f"turn {i}"} for i in range(10)],
            required_turn_envelope="Respond in JSON.",
            authoritative_binding_digests={"plan_sha256": "b" * 64},
            max_bytes=520,
            seg3_max_turns=3,
        )
        dual = verify_deterministic_dual_compile(kwargs)
        self.assertTrue(dual["deterministic"])
        res = dual["first"]
        self.assertEqual(res["schema"], COMPILED_CONTEXT_SCHEMA)
        self.assertTrue(res["provenance_audit"]["ok"])
        self.assertTrue(res["truncated"])
        self.assertTrue(len(res["omitted_refs"]) >= 1)
        self.assertLessEqual(res["total_bytes"], 520)
        self.assertEqual(res["authoritative_binding_digests"], {"plan_sha256": "b" * 64})
        self.assertIsNone(res["transport_prefix_sha256"])
        self.assertIsNone(res["provider_cache_read_tokens"])

        # Controlled slot contamination fails closed
        with self.assertRaises(ContextCompilerError) as contam:
            compile_context(
                seg0_static_rules="rules",
                seg1_controlled_metadata={"project_id": "proj", "attempt_id": "123e4567-e89b-12d3-a456-426614174000"},
            )
        self.assertEqual(contam.exception.code, "dynamic_slot_contamination")

        # Protected overflow fails closed
        with self.assertRaises(ContextCompilerError) as over:
            compile_context(seg0_static_rules="A" * 200, max_bytes=50)
        self.assertEqual(over.exception.code, "protected_context_over_budget")

        # Dispatch prompt compiler helper
        dispatched = compile_dispatch_prompt(
            seg0_static_rules="Rules",
            frozen_blocks={"task": "Implement feature"},
            controlled_metadata={"project_id": "p1"},
            policy_max_bytes=2000,
        )
        self.assertEqual(dispatched["schema"], COMPILED_CONTEXT_SCHEMA)


if __name__ == "__main__":
    unittest.main()
