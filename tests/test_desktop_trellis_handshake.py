"""End-to-end and acceptance tests (A01-A17) for Desktop x Trellis x MCP handshakes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from synodx.interfaces.remote.mcp_orchestration_tools import strict_silence_stdout_and_fd1
from synodx.interfaces.remote.mcp_stdio_server import (
    handle_mcp_request,
    read_jsonrpc_message,
    serve_mcp_stdio,
    write_jsonrpc_message,
)
from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.orchestration.sessions.cross_session_messenger import register_session_thread
from synodx.orchestration.sessions.desktop_handshake_service import (
    default_session_ledger_path,
    offer_handshake,
    transition_handshake,
)
from synodx.policy.quorum.role_handshake_policy import (
    RoleHandshakePolicyError,
    validate_no_raw_cot_text,
)
from synodx.storage.ledgers.store_role_handshakes import (
    check_project_handshake_write_conflict,
    default_handshake_ledger_path,
    load_handshake_ledger,
    scheduler_write_claim_scope,
)


def setUpModule() -> None:
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule() -> None:
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)


def _register_demo_sessions(repo: Path, head: str) -> None:
    s_ledger = default_session_ledger_path(repo)
    fp = {"context_fingerprint": "a" * 64, "skill_bindings_digest": "b" * 64}
    specs = (
        ("sess-claude-lead", "claude-pool", "claude-opus-4-6", "workspace_write"),
        ("sess-agy-ui", "antigravity-pool", "gemini-4-carbon-high", "workspace_write"),
        ("sess-codex-other", "codex-pool", "gpt-6.3-astra", "workspace_write"),
        ("sess-codex-rev", "codex-pool", "gpt-6.3-astra", "readonly"),
        ("sess-codex-impostor", "codex-pool", "gpt-6.1-mini", "readonly"),
        ("sess-grok-sup", "grok-pool", "grok-4.7", "readonly"),
        ("sess-claude-rev-tainted", "claude-pool", "claude-sonnet-4-6", "readonly"),
    )
    for sid, pool, model, perm in specs:
        register_session_thread(
            s_ledger, session_id=sid, project_id="demo-proj",
            pool=pool, model=model, permission_set=perm, revision=head, **fp,
        )


def _init_git_repo_with_trellis(base: Path, *, mode: str = "active") -> tuple[Path, str]:
    repo = base / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "backend.py").write_bytes(b"v = 1\n")
    (repo / "src" / "ui.py").write_bytes(b"u = 1\n")
    (repo / ".trellis" / "spec").mkdir(parents=True)
    (repo / ".trellis" / "spec" / "common-rules.md").write_bytes(b"# Common Spec\n")
    task_dir = repo / ".trellis" / "tasks" / "feat-alpha"
    task_dir.mkdir(parents=True)
    (task_dir / "prd.md").write_bytes(b"# PRD\n")
    manifest_lines = (
        {"wp_id": "WP-01", "task_trait": "domain_module", "depends_on": [], "write_set": ["src/backend.py"]},
        {"wp_id": "WP-02", "task_trait": "adapter_integration", "depends_on": ["WP-01"], "write_set": ["src/ui.py"]},
    )
    (task_dir / "implement.jsonl").write_bytes(
        ("\n".join(json.dumps(item) for item in manifest_lines) + "\n").encode("utf-8")
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    rt_dir = repo / ".git" / "synodx"
    rt_dir.mkdir(parents=True, exist_ok=True)
    cfg_payload = {
        "schema": "project-coop-config/1", "project_id": "demo-proj", "mode": mode,
        "enabled_plugins": ["project_spec.trellis"],
        "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
    }
    if mode == "active":
        from tests._owner_auth_helper import write_active_test_config
        from synodx.policy.config.owner_elevation_guard import OWNER_KEY_ENV, ensure_owner_key
        env_key = os.environ.get(OWNER_KEY_ENV)
        if not env_key or not Path(env_key).is_file():
            key_path = base / "test-owner-elevation-key.json"
            ensure_owner_key(key_path=key_path)
            write_active_test_config(repo, cfg_payload, config_path=rt_dir / "project-config.json",
                                     project_id="demo-proj", key_path=key_path)
            # Only note: callers using TestCase should call bind_testcase_owner_key.
            os.environ[OWNER_KEY_ENV] = str(key_path)
        else:
            write_active_test_config(repo, cfg_payload, config_path=rt_dir / "project-config.json",
                                     project_id="demo-proj", key_path=Path(env_key))
    else:
        (rt_dir / "project-config.json").write_bytes(
            (json.dumps(cfg_payload) + "\n").encode("utf-8")
        )
    (rt_dir / "discovered-models.json").write_bytes(
        (json.dumps({"models": [
            {"pool": "claude-pool", "model_id": "claude-opus-4-6", "origin_family": "anthropic-claude"},
            {"pool": "claude-pool", "model_id": "claude-sonnet-4-6", "origin_family": "anthropic-claude"},
            {"pool": "antigravity-pool", "model_id": "gemini-4-carbon-high", "origin_family": "google-gemini"},
            {"pool": "codex-pool", "model_id": "gpt-6.3-astra", "origin_family": "openai-gpt"},
            {"pool": "codex-pool", "model_id": "gpt-6.1-mini", "origin_family": "openai-gpt"},
            {"pool": "grok-pool", "model_id": "grok-4.7", "origin_family": "xai-grok"},
        ]}) + "\n").encode("utf-8")
    )
    _register_demo_sessions(repo, head)
    return repo, head


def _write_authoritative_audit_chain(
    repo: Path, write_set: list[str], *,
    run_tag: str = "run-1",
    seats: tuple[tuple[str, str, str, str, str], ...] = (
        ("REVIEW-1", "codex-pool", "gpt-6.3-astra", "openai-gpt", "PASS"),
        ("SUP-1", "grok-pool", "grok-4.7", "xai-grok", "SUPPORT"),
    ),
) -> Path:
    anchor = compute_working_tree_anchor(repo, write_set)
    audit_dir = repo / ".git" / "synodx" / "self-host-audits" / "WT-TEST" / run_tag
    audit_dir.mkdir(parents=True, exist_ok=True)
    seat_rows, fams = [], []
    for role, pool, model, fam, verdict in seats:
        passed = verdict in ("PASS", "SUPPORT")
        raw_bytes = f"VERDICT: {verdict}\nVerified {role}.\n".encode("utf-8")
        raw_file = audit_dir / f"{role}-raw.md"
        raw_file.write_bytes(raw_bytes)
        wp_file = audit_dir / f"{role}-wp-receipt.json"
        wp_doc = {
            "schema": "wp-audit-receipt/1",
            "code_anchor_commit": anchor["code_anchor"],
            "verdict": verdict,
            "seat": {"role": role, "pool": pool, "model_id": model, "family": fam, "tier": "tier_s1"},
            "raw_receipt_path": str(raw_file),
            "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        wp_file.write_bytes(json.dumps(wp_doc).encode("utf-8"))
        seat_rows.append({
            "role": role, "ok": passed, "exit_code": 0, "advisory_only": False,
            "voting_weight": 1, "verdict": verdict, "pool": pool, "model_id": model,
            "family": fam, "wp_audit_receipt_path": str(wp_file),
        })
        fams.append(fam)
    rec_path = audit_dir / "wt-receipt.json"
    rec_path.write_bytes(json.dumps({
        "schema": "working-tree-audit-receipt/1",
        "all_passed": all(r["ok"] for r in seat_rows),
        "project_root": str(repo.resolve()),
        "family_collision": False,
        "working_tree_drifted": False,
        "distinct_formal_families": sorted(set(fams)),
        "working_tree_anchor": anchor,
        "seats": seat_rows,
    }).encode("utf-8"))
    return rec_path


class DesktopTrellisHandshakeAcceptanceTests(unittest.TestCase):
    def test_a15_raw_cot_filter_allows_inline_literals_and_rejects_raw_or_fenced_cot(self) -> None:
        ok_text = "请核对 `<think>` 与 `</think>` 字面量过滤契约。"
        self.assertEqual(validate_no_raw_cot_text(ok_text, "summary"), ok_text)
        for bad in (
            "<think>internal chain of thought</think>\nDone.",
            "Unclosed <think>reasoning leak",
            "```markdown\n<think>fenced raw CoT dump</think>\n```",
        ):
            with self.assertRaises(RoleHandshakePolicyError) as ctx:
                validate_no_raw_cot_text(bad, "summary")
            self.assertEqual(ctx.exception.code, "handshake_raw_cot_forbidden")

    def test_a01_a02_concurrent_scheduler_and_desktop_race_plus_disjoint_parallelism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            hs_ui = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="race-ui", summary="UI work",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=100,
            )
            barrier = threading.Barrier(2)
            outcomes: dict[str, str] = {}

            def _sched_worker() -> None:
                barrier.wait()
                with scheduler_write_claim_scope(repo, ["src/ui.py"]) as conflict:
                    outcomes["sched"] = "won" if conflict is None else conflict["code"]
                    if conflict is None:
                        threading.Event().wait(0.05)

            def _ack_worker() -> None:
                barrier.wait()
                try:
                    transition_handshake(
                        repo, handshake_id=hs_ui["handshake_id"], action="ack",
                        actor_session_id="sess-agy-ui", actor_role="ui-dev",
                        expected_revision=1, now_ts=101,
                    )
                    outcomes["ack"] = "won"
                except RoleHandshakePolicyError as err:
                    outcomes["ack"] = err.code

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1, f2 = pool.submit(_sched_worker), pool.submit(_ack_worker)
                f1.result()
                f2.result()
            self.assertEqual(list(outcomes.values()).count("won"), 1, outcomes)

            # Disjoint write_set proceeds concurrently even while a live scheduler lease holds src/backend.py
            hs_ui2 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="disjoint-ui", summary="Disjoint UI",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=200,
            )
            if outcomes.get("ack") == "won":
                transition_handshake(
                    repo, handshake_id=hs_ui["handshake_id"], action="cancel",
                    actor_session_id="sess-claude-lead", actor_is_owner=True,
                    writer_stopped_attested=True, expected_revision=2, now_ts=199,
                )
            with scheduler_write_claim_scope(repo, ["src/backend.py"]) as c_back:
                self.assertIsNone(c_back)
                acked_disjoint = transition_handshake(
                    repo, handshake_id=hs_ui2["handshake_id"], action="ack",
                    actor_session_id="sess-agy-ui", actor_role="ui-dev",
                    expected_revision=1, now_ts=201,
                )
                self.assertEqual(acked_disjoint["claim_occupancy"], "held")

    def test_a03_a08_expiry_priority_and_cancel_after_deliver_fences_until_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            hs1 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="exp-1", summary="UI 1",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=1000, ttl_seconds=60,
            )
            transition_handshake(
                repo, handshake_id=hs1["handshake_id"], action="ack",
                actor_session_id="sess-agy-ui", actor_role="ui-dev", expected_revision=1, now_ts=1010,
            )
            # B04 + A08: Overdue deliver with missing artifact STILL commits expired + fenced_stop_unproven first!
            with self.assertRaises(RoleHandshakePolicyError) as exp_ctx:
                transition_handshake(
                    repo, handshake_id=hs1["handshake_id"], action="deliver",
                    actor_session_id="sess-agy-ui",
                    artifact_refs=[{"path": "src/missing.py", "sha256": "0" * 64}],
                    expected_revision=2, now_ts=1100,
                )
            self.assertEqual(exp_ctx.exception.code, "handshake_expired")
            persisted = load_handshake_ledger(default_handshake_ledger_path(repo))["handshakes"][hs1["handshake_id"]]
            self.assertEqual((persisted["state"], persisted["claim_occupancy"]), ("expired", "fenced_stop_unproven"))
            transition_handshake(
                repo, handshake_id=hs1["handshake_id"], action="release_writer",
                actor_session_id="sess-agy-ui", expected_revision=3, now_ts=1101,
            )

            # SUP-1 #2: Receiver cannot cancel; offerer cancel on delivered MUST fence until release_writer!
            hs2 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="can-2", summary="UI 2",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=1200, ttl_seconds=600,
            )
            transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="ack",
                actor_session_id="sess-agy-ui", actor_role="ui-dev", expected_revision=1, now_ts=1201,
            )
            with self.assertRaises(RoleHandshakePolicyError) as rec_can:
                transition_handshake(
                    repo, handshake_id=hs2["handshake_id"], action="cancel",
                    actor_session_id="sess-agy-ui", writer_stopped_attested=True,
                    expected_revision=2, now_ts=1202,
                )
            self.assertEqual(rec_can.exception.code, "handshake_unauthorized_actor")
            transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="deliver",
                actor_session_id="sess-agy-ui", expected_revision=2, now_ts=1203,
            )
            cancelled = transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="cancel",
                actor_session_id="sess-claude-lead", expected_revision=3, now_ts=1204,
            )
            self.assertEqual(cancelled["claim_occupancy"], "fenced_stop_unproven")
            self.assertEqual(
                check_project_handshake_write_conflict(repo, ["src/ui.py"])["code"],
                "handshake_prior_writer_stop_unproven",
            )
            transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="release_writer",
                actor_session_id="sess-agy-ui", expected_revision=4, now_ts=1205,
            )
            self.assertIsNone(check_project_handshake_write_conflict(repo, ["src/ui.py"]))

    def test_a04_a05_a06_a07_actor_matrix_authoritative_receipt_and_three_way_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            rev_hs = offer_handshake(
                repo, kind="review_request", from_session_id="sess-agy-ui",
                to_role="reviewer", idempotency_key="rev-taint", summary="Review backend",
                input_baseline_revision=head, target_paths=["src/backend.py"],
                tainted_author_families=["anthropic-claude"], now_ts=100,
            )
            with self.assertRaises(RoleHandshakePolicyError) as t_ctx:
                transition_handshake(
                    repo, handshake_id=rev_hs["handshake_id"], action="ack",
                    actor_session_id="sess-claude-rev-tainted", actor_role="reviewer",
                    expected_revision=1, now_ts=101,
                )
            self.assertEqual(t_ctx.exception.code, "handshake_self_review_forbidden")

            hid = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="wp-auth", summary="Build UI",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=100,
            )["handshake_id"]
            transition_handshake(
                repo, handshake_id=hid, action="ack",
                actor_session_id="sess-agy-ui", actor_role="ui-dev", expected_revision=1, now_ts=101,
            )
            transition_handshake(
                repo, handshake_id=hid, action="request_input",
                actor_session_id="sess-agy-ui", question="Clarify prop?", expected_revision=2, now_ts=102,
            )
            with self.assertRaises(RoleHandshakePolicyError) as skip_ctx:
                transition_handshake(
                    repo, handshake_id=hid, action="deliver",
                    actor_session_id="sess-agy-ui", expected_revision=3, now_ts=103,
                )
            self.assertEqual(skip_ctx.exception.code, "invalid_handshake_transition")
            transition_handshake(
                repo, handshake_id=hid, action="supply_input",
                actor_session_id="sess-claude-lead", question_id="q-1",
                supplied_input="Use `badge`.", expected_revision=3, now_ts=104,
            )
            (repo / "src" / "ui.py").write_bytes(b"u = 2\n")
            transition_handshake(
                repo, handshake_id=hid, action="deliver",
                actor_session_id="sess-agy-ui",
                artifact_refs=[{"path": "src/ui.py", "sha256": hashlib.sha256(b"u = 2\n").hexdigest()}],
                expected_revision=4, now_ts=105,
            )

            # B02: Forged summary-only receipt (missing seats & wp-audit-receipt/1 chain) is rejected!
            forged = repo / ".git" / "synodx" / "forged.json"
            forged.write_bytes(json.dumps({
                "schema": "working-tree-audit-receipt/1", "all_passed": True,
                "project_root": str(repo.resolve()),
                "distinct_formal_families": ["openai-gpt", "xai-grok"],
                "working_tree_anchor": compute_working_tree_anchor(repo, ["src/ui.py"]),
            }).encode("utf-8"))
            with self.assertRaises(RoleHandshakePolicyError) as fg_ctx:
                transition_handshake(
                    repo, handshake_id=hid, action="respond",
                    actor_session_id="sess-claude-lead", verdict="accepted",
                    review_receipt_path=str(forged), expected_revision=5, now_ts=106,
                )
            self.assertEqual(fg_ctx.exception.code, "review_receipt_quorum_incomplete")

            rec_file = _write_authoritative_audit_chain(repo, ["src/ui.py"])
            # Same-family impostor model (gpt-6.1-mini != gpt-6.3-astra seat) cannot respond!
            with self.assertRaises(RoleHandshakePolicyError) as imp_ctx:
                transition_handshake(
                    repo, handshake_id=hid, action="respond",
                    actor_session_id="sess-codex-impostor", verdict="accepted",
                    review_receipt_path=str(rec_file), expected_revision=5, now_ts=107,
                )
            self.assertEqual(imp_ctx.exception.code, "handshake_unauthorized_actor")

            # Actual verified formal seat (sess-codex-rev == codex-pool:gpt-6.3-astra) CAN accept when 3-way snapshot matches!
            (repo / "src" / "ui.py").write_bytes(b"u = 999\n")
            with self.assertRaises(RoleHandshakePolicyError) as drift_ctx:
                transition_handshake(
                    repo, handshake_id=hid, action="respond",
                    actor_session_id="sess-codex-rev", verdict="accepted",
                    review_receipt_path=str(rec_file), expected_revision=5, now_ts=108,
                )
            self.assertEqual(drift_ctx.exception.code, "handshake_deliverable_drifted")
            (repo / "src" / "ui.py").write_bytes(b"u = 2\n")
            accepted = transition_handshake(
                repo, handshake_id=hid, action="respond",
                actor_session_id="sess-codex-rev", verdict="accepted",
                review_receipt_path=str(rec_file), expected_revision=5, now_ts=109,
            )
            self.assertEqual((accepted["state"], accepted["claim_occupancy"]), ("accepted", "released"))

    def test_a09_b03_trellis_readonly_review_never_unlocks_and_manifest_drift_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            # B03: Accepted read-only review_request bound to WP-01 MUST NOT unlock WP-02!
            ro = handle_mcp_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "review_request", "from_session_id": "sess-claude-lead",
                    "to_role": "reviewer", "idempotency_key": "ro-wp1",
                    "summary": "Pre-review WP-01", "input_baseline_revision": head,
                    "trellis_task": "feat-alpha", "wp_id": "WP-01",
                }},
            }, project_root=repo)["result"]["structuredContent"]
            transition_handshake(
                repo, handshake_id=ro["handshake_id"], action="ack",
                actor_session_id="sess-codex-rev", actor_role="reviewer", expected_revision=1, now_ts=10,
            )
            transition_handshake(
                repo, handshake_id=ro["handshake_id"], action="respond",
                actor_session_id="sess-codex-rev", verdict="accepted",
                verified_input_revision=head, expected_revision=2, now_ts=11,
            )
            prog_ro = handle_mcp_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "coop_trellis_status", "arguments": {"trellis_task": "feat-alpha"}},
            }, project_root=repo)["result"]["structuredContent"]["task_progress"]
            by_wp_ro = {r["wp_id"]: r for r in prog_ro["work_packages"]}
            self.assertNotEqual(by_wp_ro["WP-01"]["status"], "accepted")
            self.assertFalse(by_wp_ro["WP-02"]["dependencies_satisfied"])

            # Writable wp_delegation accepted unlocks WP-02; manifest drift re-locks WP-02!
            wp1 = handle_mcp_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "wp_delegation", "from_session_id": "sess-claude-lead",
                    "to_role": "backend-dev", "idempotency_key": "rw-wp1",
                    "summary": "Implement WP-01", "input_baseline_revision": head,
                    "trellis_task": "feat-alpha", "wp_id": "WP-01",
                }},
            }, project_root=repo)["result"]["structuredContent"]
            transition_handshake(
                repo, handshake_id=wp1["handshake_id"], action="ack",
                actor_session_id="sess-agy-ui", actor_role="backend-dev", expected_revision=1, now_ts=20,
            )
            transition_handshake(
                repo, handshake_id=wp1["handshake_id"], action="deliver",
                actor_session_id="sess-agy-ui", expected_revision=2, now_ts=21,
            )
            rec_file = _write_authoritative_audit_chain(repo, ["src/backend.py"])
            transition_handshake(
                repo, handshake_id=wp1["handshake_id"], action="respond",
                actor_session_id="sess-claude-lead", verdict="accepted",
                review_receipt_path=str(rec_file), expected_revision=3, now_ts=22,
            )
            prog_ok = handle_mcp_request({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "coop_trellis_status", "arguments": {"trellis_task": "feat-alpha"}},
            }, project_root=repo)["result"]["structuredContent"]["task_progress"]
            self.assertTrue({r["wp_id"]: r for r in prog_ok["work_packages"]}["WP-02"]["dependencies_satisfied"])

            manifest = repo / ".trellis" / "tasks" / "feat-alpha" / "implement.jsonl"
            manifest.write_bytes(manifest.read_bytes().replace(b"domain_module", b"core_architecture"))
            prog_drift = handle_mcp_request({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "coop_trellis_status", "arguments": {"trellis_task": "feat-alpha"}},
            }, project_root=repo)["result"]["structuredContent"]["task_progress"]
            self.assertFalse({r["wp_id"]: r for r in prog_drift["work_packages"]}["WP-02"]["dependencies_satisfied"])

    def test_a11_a12_a13_a14_a17_idempotency_ttl_cas_framing_noise_and_reparse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            obs_repo, obs_head = _init_git_repo_with_trellis(Path(tmp) / "obs", mode="observe")
            obs_resp = handle_mcp_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "wp_delegation", "from_session_id": "sess-claude-lead",
                    "to_role": "dev", "idempotency_key": "k1", "summary": "Write",
                    "input_baseline_revision": obs_head, "write_set": ["src/ui.py"],
                }},
            }, project_root=obs_repo)
            self.assertIn("project_observe_only", obs_resp["result"]["content"][0]["text"])

            repo, head = _init_git_repo_with_trellis(Path(tmp) / "act", mode="active")
            # B05 + A17: Idempotent replay with same TTL succeeds; different TTL fails!
            h1 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="dev", idempotency_key="ttl-key", summary="S",
                input_baseline_revision=head, write_set=["src/ui.py"], ttl_seconds=60, now_ts=100,
            )
            h1_replay = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="dev", idempotency_key="ttl-key", summary="S",
                input_baseline_revision=head, write_set=["src/ui.py"], ttl_seconds=60, now_ts=105,
            )
            self.assertEqual(h1["handshake_id"], h1_replay["handshake_id"])
            with self.assertRaises(RoleHandshakePolicyError) as ttl_err:
                offer_handshake(
                    repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                    to_role="dev", idempotency_key="ttl-key", summary="S",
                    input_baseline_revision=head, write_set=["src/ui.py"], ttl_seconds=600, now_ts=106,
                )
            self.assertEqual(ttl_err.exception.code, "handshake_idempotency_conflict")

            # Universal closed MCP schema check (even on coop_review_working_tree!)
            unk = handle_mcp_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "coop_review_working_tree", "arguments": {
                    "author_family": "google-gemini", "write_set": ["src/ui.py"],
                    "unexpected_extra_flag": True,
                }},
            }, project_root=repo)
            self.assertIn("unknown_mcp_argument", unk["result"]["content"][0]["text"])

            # A13: Subprocess/handler stdout noise does not corrupt line or Content-Length framing
            for use_cl in (False, True):
                in_b, out_b = io.BytesIO(), io.BytesIO()
                write_jsonrpc_message(in_b, {
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": "coop_handshake_inbox", "arguments": {}},
                }, use_content_length=use_cl)
                in_b.seek(0)
                with strict_silence_stdout_and_fd1():
                    print("NOISY PYTHON STDOUT")
                    os.write(1, b"NOISY FD1 BYTES\n")
                serve_mcp_stdio(repo, instream=in_b, outstream=out_b)
                out_b.seek(0)
                msg, seen = read_jsonrpc_message(out_b)
                self.assertEqual(seen, "content-length" if use_cl else "line")
                self.assertFalse(msg["result"]["isError"])

            # A14: Windows Junction / reparse-point project_root rejected
            if sys.platform == "win32":
                junc = Path(tmp) / "junction-repo"
                subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(repo)], check=True, capture_output=True)
                j_resp = handle_mcp_request({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "coop_handshake_inbox", "arguments": {"project_root": str(junc)}},
                }, project_root=repo)
                self.assertTrue(j_resp["result"]["isError"])
                self.assertIn("invalid_project_root", j_resp["result"]["content"][0]["text"])

    def test_b07_formal_seat_rework_verdict_and_stale_receipt_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            stale_pass_rec = _write_authoritative_audit_chain(repo, ["src/ui.py"], run_tag="stale-pass")
            hid = offer_handshake(
                repo, kind="wp_delegation", from_session_id="sess-claude-lead",
                to_role="ui-dev", idempotency_key="b07-1", summary="UI v1",
                input_baseline_revision=head, write_set=["src/ui.py"], now_ts=10,
            )["handshake_id"]
            transition_handshake(
                repo, handshake_id=hid, action="ack",
                actor_session_id="sess-agy-ui", actor_role="ui-dev", expected_revision=1, now_ts=11,
            )
            (repo / "src" / "ui.py").write_bytes(b"u = 2\n")
            transition_handshake(
                repo, handshake_id=hid, action="deliver",
                actor_session_id="sess-agy-ui", expected_revision=2, now_ts=12,
            )
            # Stale passing receipt CANNOT be used by formal seat to force changes_requested on newer delivery!
            with self.assertRaises(RoleHandshakePolicyError) as stale_rework:
                transition_handshake(
                    repo, handshake_id=hid, action="respond",
                    actor_session_id="sess-codex-rev", verdict="changes_requested",
                    review_receipt_path=str(stale_pass_rec), expected_revision=3, now_ts=13,
                )
            self.assertEqual(stale_rework.exception.code, "handshake_deliverable_drifted")

            # Current-snapshot CHANGES_REQUESTED receipt allows the rejecting formal seat to submit changes_requested!
            rework_rec = _write_authoritative_audit_chain(
                repo, ["src/ui.py"], run_tag="curr-rework",
                seats=(
                    ("REVIEW-1", "codex-pool", "gpt-6.3-astra", "openai-gpt", "CHANGES_REQUESTED"),
                    ("SUP-1", "grok-pool", "grok-4.7", "xai-grok", "SUPPORT"),
                ),
            )
            with self.assertRaises(RoleHandshakePolicyError) as bad_acc:
                transition_handshake(
                    repo, handshake_id=hid, action="respond",
                    actor_session_id="sess-codex-rev", verdict="accepted",
                    review_receipt_path=str(rework_rec), expected_revision=3, now_ts=14,
                )
            self.assertEqual(bad_acc.exception.code, "handshake_independent_review_required")
            reworked = transition_handshake(
                repo, handshake_id=hid, action="respond",
                actor_session_id="sess-codex-rev", verdict="changes_requested",
                review_receipt_path=str(rework_rec), response_notes="Fix B07",
                expected_revision=3, now_ts=15,
            )
            self.assertEqual((reworked["state"], reworked["claim_occupancy"]), ("changes_requested", "released"))

    def test_b08_trellis_successor_rework_revokes_downstream_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            cfg_path = repo / ".git" / "synodx" / "project-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["session_rotation_policy"] = {"enabled": False}
            cfg_path.write_text(json.dumps(cfg) + "\n", encoding="utf-8")
            wp1_v1 = handle_mcp_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "wp_delegation", "from_session_id": "sess-claude-lead",
                    "to_role": "backend-dev", "idempotency_key": "b08-v1",
                    "summary": "WP-01 v1", "input_baseline_revision": head,
                    "trellis_task": "feat-alpha", "wp_id": "WP-01",
                }},
            }, project_root=repo)["result"]["structuredContent"]["handshake_id"]
            transition_handshake(
                repo, handshake_id=wp1_v1, action="ack",
                actor_session_id="sess-agy-ui", actor_role="backend-dev", expected_revision=1, now_ts=20,
            )
            transition_handshake(
                repo, handshake_id=wp1_v1, action="deliver",
                actor_session_id="sess-agy-ui", expected_revision=2, now_ts=21,
            )
            rec_v1 = _write_authoritative_audit_chain(repo, ["src/backend.py"], run_tag="b08-r1")
            transition_handshake(
                repo, handshake_id=wp1_v1, action="respond",
                actor_session_id="sess-claude-lead", verdict="accepted",
                review_receipt_path=str(rec_v1), expected_revision=3, now_ts=22,
            )

            # Opening successor v2 on WP-01 immediately revokes WP-02 unlock while v2 is pending/reworking!
            wp1_v2 = handle_mcp_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "wp_delegation", "from_session_id": "sess-claude-lead",
                    "to_role": "backend-dev", "idempotency_key": "b08-v2",
                    "summary": "WP-01 v2", "input_baseline_revision": head,
                    "trellis_task": "feat-alpha", "wp_id": "WP-01",
                    "supersedes_handshake_id": wp1_v1,
                }},
            }, project_root=repo)["result"]["structuredContent"]["handshake_id"]
            transition_handshake(
                repo, handshake_id=wp1_v2, action="ack",
                actor_session_id="sess-agy-ui", actor_role="backend-dev", expected_revision=1, now_ts=30,
            )
            (repo / "src" / "backend.py").write_bytes(b"v = 2\n")
            transition_handshake(
                repo, handshake_id=wp1_v2, action="deliver",
                actor_session_id="sess-agy-ui", expected_revision=2, now_ts=31,
            )
            prog_pending = handle_mcp_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "coop_trellis_status", "arguments": {"trellis_task": "feat-alpha"}},
            }, project_root=repo)["result"]["structuredContent"]["task_progress"]
            by_wp_p = {r["wp_id"]: r for r in prog_pending["work_packages"]}
            self.assertEqual(by_wp_p["WP-01"]["status"], "delivered_pending_review")
            self.assertFalse(by_wp_p["WP-02"]["dependencies_satisfied"])

            transition_handshake(
                repo, handshake_id=wp1_v2, action="respond",
                actor_session_id="sess-claude-lead", verdict="changes_requested",
                response_notes="Need fix", expected_revision=3, now_ts=32,
            )
            prog_rework = handle_mcp_request({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "coop_trellis_status", "arguments": {"trellis_task": "feat-alpha"}},
            }, project_root=repo)["result"]["structuredContent"]["task_progress"]
            by_wp_rw = {r["wp_id"]: r for r in prog_rework["work_packages"]}
            self.assertEqual(by_wp_rw["WP-01"]["status"], "changes_requested")
            self.assertFalse(by_wp_rw["WP-02"]["dependencies_satisfied"])

    def test_multi_mode_codex_chatgpt_discuss_and_antigravity_ui_verify_relay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _init_git_repo_with_trellis(Path(tmp))
            # 1. discuss mode enforces readonly; escalation to workspace_write is rejected
            bad_reg = handle_mcp_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "coop_session_register", "arguments": {
                    "session_id": "codex-bad", "pool": "codex-pool", "model": "gpt-6.3-astra",
                    "interaction_mode": "discuss", "permission_set": "workspace_write",
                }},
            }, project_root=repo)
            self.assertTrue(bad_reg["result"]["isError"])
            self.assertIn("interaction_mode_permission_mismatch", bad_reg["result"]["content"][0]["text"])

            # 2. Minimal registration defaults to readonly + idempotent declared_family consistency
            min_r = handle_mcp_request({
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {"name": "coop_session_register", "arguments": {
                    "session_id": "agy-min", "pool": "local-ide-pool", "model": "custom-ide-m1",
                    "declared_family": "google-gemini",
                }},
            }, project_root=repo)["result"]["structuredContent"]
            self.assertEqual((min_r["permission_set"], min_r["origin_family"]), ("readonly", "google-gemini"))
            replay_r = handle_mcp_request({
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "coop_session_register", "arguments": {
                    "session_id": "agy-min", "pool": "local-ide-pool", "model": "custom-ide-m1",
                }},
            }, project_root=repo)["result"]["structuredContent"]
            self.assertEqual(replay_r["origin_family"], "google-gemini")

            # 3. Zero-CLI MCP registration: Codex in ChatGPT discuss mode + Antigravity in code & ui_verify modes
            for req_id, reg_args in (
                (2, {"session_id": "codex-chatgpt-discuss", "pool": "codex-pool", "model": "gpt-6.3-astra", "interaction_mode": "discuss"}),
                (3, {"session_id": "agy-code", "pool": "antigravity-pool", "model": "gemini-4-carbon-high", "interaction_mode": "code"}),
                (4, {"session_id": "agy-browser-ui", "pool": "antigravity-pool", "model": "gemini-4-carbon-high", "interaction_mode": "ui_verify"}),
            ):
                r = handle_mcp_request({
                    "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                    "params": {"name": "coop_session_register", "arguments": reg_args},
                }, project_root=repo)
                self.assertFalse(r["result"]["isError"], r)
            # 4. Codex ChatGPT discuss session offers UI delegation targeted specifically at ui_verify mode
            hs = handle_mcp_request({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "coop_handshake_offer", "arguments": {
                    "kind": "wp_delegation", "from_session_id": "codex-chatgpt-discuss",
                    "to_role": "frontend-verifier", "target_interaction_mode": "ui_verify",
                    "idempotency_key": "mode-relay-1", "summary": "Implement & verify UI flow",
                    "input_baseline_revision": head, "write_set": ["src/ui.py"],
                }},
            }, project_root=repo)["result"]["structuredContent"]
            self.assertEqual((hs["from_interaction_mode"], hs["target_interaction_mode"]), ("discuss", "ui_verify"))
            # Filtered inbox by target_interaction_mode finds it; code-mode Antigravity hits exact mode mismatch
            inbox = handle_mcp_request({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "coop_handshake_inbox", "arguments": {"target_interaction_mode": "ui_verify"}},
            }, project_root=repo)["result"]["structuredContent"]
            self.assertEqual(inbox["count"], 1)
            with self.assertRaises(RoleHandshakePolicyError) as mm_ctx:
                transition_handshake(
                    repo, handshake_id=hs["handshake_id"], action="ack",
                    actor_session_id="agy-code", actor_role="frontend-verifier", expected_revision=1,
                )
            self.assertEqual(mm_ctx.exception.code, "handshake_interaction_mode_mismatch")
            # Antigravity ui_verify session acks, escalates a UX question back to Codex ChatGPT discuss mode, and delivers!
            acked = transition_handshake(
                repo, handshake_id=hs["handshake_id"], action="ack",
                actor_session_id="agy-browser-ui", actor_role="frontend-verifier", expected_revision=1,
            )
            self.assertEqual(acked["bound_receiver"]["interaction_mode"], "ui_verify")
            transition_handshake(
                repo, handshake_id=hs["handshake_id"], action="request_input",
                actor_session_id="agy-browser-ui", question="Drawer or modal on mobile?", expected_revision=2,
            )
            resumed = transition_handshake(
                repo, handshake_id=hs["handshake_id"], action="supply_input",
                actor_session_id="codex-chatgpt-discuss", question_id="q-1",
                supplied_input="Use bottom drawer on mobile viewport.", expected_revision=3,
            )
            self.assertEqual(resumed["state"], "acknowledged")


if __name__ == "__main__":
    unittest.main()
