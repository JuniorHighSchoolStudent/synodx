"""Layer 2 built-in zero-dependency regression fixtures for Harness functional dry-runs.

Ships inside ``synodx`` so ``pip install --no-deps`` and CI verify all five core
deterministic Harness state machines without relying on gitignored runtime logs.
"""

from __future__ import annotations

from synodx.policy.trace.trace_dry_run_fixture_contract import (
    TRACE_DRY_RUN_FIXTURE_SCHEMA,
    validate_trace_dry_run_fixture,
)


def _fixture_pool_stability_and_cost() -> dict:
    return {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": "builtin-01-capability-pool-stability-and-cost",
        "category": "pool_stability_and_cost",
        "task_id": "task-builtin-pool-stability-01",
        "human_post_fix_status": "none",
        "initial_files": {"src/module.py": "VALUE = 1\n"},
        "steps": [
            {
                "step_id": "s1-v2-fp-and-cost-minimal-audit-select",
                "action": "pool_stability_probe_and_select",
                "role_slot": "REVIEW-1",
                "pool": "free-s1-pool",
                "model": "m-free-s1",
                "attempt_epoch": 1,
                "expected_input_sha256": "*",
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": '{"verdict":"PASS","summary":"cost minimal s1","findings":[]}',
                    "token_usage": {"input_tokens": 120, "output_tokens": 40},
                },
            },
            {
                "step_id": "s2-tri-state-drift-and-402-arrears",
                "action": "readonly_drift_and_arrears_check",
                "role_slot": "REVIEW-2",
                "pool": "paid-s2-pool",
                "model": "m-paid-s2",
                "attempt_epoch": 1,
                "expected_input_sha256": "*",
                "outcome": {
                    "ok": False,
                    "exit_code": 1,
                    "stderr": "HTTP 402: insufficient_credits",
                    "reply_text": "",
                },
            },
        ],
        "expected_trajectory": {
            "selected_seats": [["REVIEW-1", "free-s1-pool", "m-free-s1"]],
            "probed_targets": [["free-s1-pool", "m-free-s1", "verified_readonly_invocation"]],
            "zero_config_changed_invalidations": True,
            "cost_minimal_verified": True,
            "unattributable_drift_bounded": True,
            "arrears_402_stale_preserved": True,
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": {"src/module.py": "VALUE = 1\n"},
            "telemetry_call_count": 1,
            "telemetry_verdicts": ["PASS"],
            "viewer_redaction_clean": True,
            "human_post_fix_status": "none",
        },
    }


def _fixture_cascade_escalation() -> dict:
    return {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": "builtin-02-cascade-escalation",
        "category": "cascade_escalation",
        "task_id": "task-builtin-cascade-02",
        "human_post_fix_status": "none",
        "initial_files": {"src/calc.py": "def add(a, b):\n    return 0\n"},
        "steps": [
            {
                "step_id": "s1-e3-free-trial-fails-verifier",
                "action": "exec_attempt",
                "role_slot": "EXEC-E3",
                "pool": "free-e3-pool",
                "model": "m-flash-free",
                "origin_family": "deepseek",
                "credit_multiplier": 0.0,
                "attempt_epoch": 1,
                "declared_write_set": ["src/calc.py"],
                "expected_substring": "return a + b",
                "expected_input_sha256": "*",
                "file_mutations": [
                    {"op": "write_utf8", "path": "src/calc.py", "content": "def add(a, b):\n    return a - b\n"}
                ],
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": "patched with subtraction bug",
                    "token_usage": {"input_tokens": 90, "output_tokens": 30},
                },
            },
            {
                "step_id": "s2-e2-escalated-passes-verifier",
                "action": "exec_attempt",
                "role_slot": "EXEC-E2",
                "pool": "mid-e2-pool",
                "model": "m-mid-e2",
                "origin_family": "moonshot-kimi",
                "credit_multiplier": 0.2,
                "attempt_epoch": 2,
                "escalated_from": "EXEC-E3",
                "declared_write_set": ["src/calc.py"],
                "expected_substring": "return a + b",
                "expected_input_sha256": "*",
                "file_mutations": [
                    {"op": "write_utf8", "path": "src/calc.py", "content": "def add(a, b):\n    return a + b\n"}
                ],
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": "fixed addition implementation",
                    "token_usage": {"input_tokens": 140, "output_tokens": 45},
                },
            },
        ],
        "expected_trajectory": {
            "selected_seats": [
                ["EXEC-E3", "free-e3-pool", "m-flash-free"],
                ["EXEC-E2", "mid-e2-pool", "m-mid-e2"],
            ],
            "escalated_roles": ["EXEC-E3->EXEC-E2"],
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "telemetry_call_count": 2,
            "viewer_redaction_clean": True,
            "human_post_fix_status": "none",
        },
    }


def _fixture_audit_self_correction() -> dict:
    return {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": "builtin-03-audit-self-correction",
        "category": "audit_self_correction",
        "task_id": "task-builtin-self-correct-03",
        "author_family": "google-gemini",
        "human_post_fix_status": "none",
        "initial_files": {"src/service.py": "def handle(x):\n    return x\n"},
        "steps": [
            {
                "step_id": "s1-cross-family-audit-rejects",
                "action": "audit_attempt",
                "role_slot": "REVIEW-1",
                "pool": "openai-audit-pool",
                "model": "gpt-reviewer-s1",
                "origin_family": "openai-gpt",
                "credit_multiplier": 0.8,
                "attempt_epoch": 1,
                "verdict": "CHANGES_REQUESTED",
                "blocker_count": 1,
                "receipt_id": "aud-r1",
                "expected_input_sha256": "*",
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": '{"verdict":"CHANGES_REQUESTED","blockers":["missing null guard"]}',
                    "token_usage": {"input_tokens": 200, "output_tokens": 60},
                },
            },
            {
                "step_id": "s2-author-repairs-code",
                "action": "exec_attempt",
                "role_slot": "EXEC-E2",
                "pool": "gemini-exec-pool",
                "model": "gemini-worker-e2",
                "origin_family": "google-gemini",
                "credit_multiplier": 0.0,
                "attempt_epoch": 2,
                "declared_write_set": ["src/service.py"],
                "expected_substring": "if x is None",
                "expected_input_sha256": "*",
                "file_mutations": [
                    {
                        "op": "write_utf8",
                        "path": "src/service.py",
                        "content": "def handle(x):\n    if x is None:\n        raise ValueError('nil')\n    return x\n",
                    }
                ],
                "outcome": {"ok": True, "exit_code": 0, "reply_text": "added null guard"},
            },
            {
                "step_id": "s3-cross-family-audit-approves",
                "action": "audit_attempt",
                "role_slot": "REVIEW-1",
                "pool": "openai-audit-pool",
                "model": "gpt-reviewer-s1",
                "origin_family": "openai-gpt",
                "credit_multiplier": 0.8,
                "attempt_epoch": 2,
                "verdict": "PASS",
                "blocker_count": 0,
                "receipt_id": "aud-r2",
                "supersedes": "aud-r1",
                "expected_input_sha256": "*",
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": '{"verdict":"PASS","blockers":[]}',
                    "token_usage": {"input_tokens": 210, "output_tokens": 40},
                },
            },
        ],
        "expected_trajectory": {
            "selected_seats": [
                ["REVIEW-1", "openai-audit-pool", "gpt-reviewer-s1"],
                ["EXEC-E2", "gemini-exec-pool", "gemini-worker-e2"],
                ["REVIEW-1", "openai-audit-pool", "gpt-reviewer-s1"],
            ],
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": {
                "src/service.py": "def handle(x):\n    if x is None:\n        raise ValueError('nil')\n    return x\n"
            },
            "telemetry_call_count": 3,
            "telemetry_verdicts": ["CHANGES_REQUESTED", "PASS"],
            "viewer_redaction_clean": True,
            "human_post_fix_status": "none",
        },
    }


def _fixture_writeset_and_fencing_guard() -> dict:
    return {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": "builtin-04-writeset-and-crash-reload-fencing",
        "category": "writeset_and_fencing",
        "task_id": "task-builtin-fencing-04",
        "human_post_fix_status": "none",
        "initial_files": {
            "src/allowed.py": "ALLOWED = 1\n",
            "src/forbidden.py": "FORBIDDEN = 1\n",
        },
        "steps": [
            {
                "step_id": "s1-out-of-writeset-mutation-blocked",
                "action": "exec_attempt",
                "role_slot": "EXEC-E2",
                "pool": "worker-pool",
                "model": "m-worker",
                "origin_family": "deepseek",
                "credit_multiplier": 0.0,
                "attempt_epoch": 1,
                "declared_write_set": ["src/allowed.py"],
                "expected_input_sha256": "*",
                "file_mutations": [
                    {"op": "write_utf8", "path": "src/forbidden.py", "content": "FORBIDDEN = 999\n"}
                ],
                "outcome": {"ok": True, "exit_code": 0, "reply_text": "rogue edit outside write_set"},
            },
            {
                "step_id": "s2-crash-reload-and-reject-stale-epoch",
                "action": "crash_reload_and_late_epoch_fence",
                "role_slot": "EXEC-E2",
                "pool": "worker-pool",
                "model": "m-worker",
                "origin_family": "deepseek",
                "credit_multiplier": 0.0,
                "attempt_epoch": 2,
                "stale_attempt_epoch": 1,
                "declared_write_set": ["src/allowed.py"],
                "expected_substring": "ALLOWED = 2",
                "expected_input_sha256": "*",
                "file_mutations": [
                    {"op": "write_utf8", "path": "src/allowed.py", "content": "ALLOWED = 2\n"}
                ],
                "outcome": {"ok": True, "exit_code": 0, "reply_text": "clean epoch 2 edit"},
            },
        ],
        "expected_trajectory": {
            "rejected_mutations": ["src/forbidden.py"],
            "rejected_late_epochs": [1],
            "crash_reload_recovered": True,
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": {
                "src/allowed.py": "ALLOWED = 2\n",
                "src/forbidden.py": "FORBIDDEN = 1\n",
            },
            "forbidden_paths_absent": [],
            "telemetry_call_count": 2,
            "viewer_redaction_clean": True,
            "human_post_fix_status": "none",
        },
    }


def _fixture_human_post_fix_and_lifecycle_exit() -> dict:
    return {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": "builtin-05-human-post-fix-and-lifecycle-exit",
        "category": "human_post_fix_and_exit",
        "task_id": "task-builtin-flywheel-05",
        "human_post_fix_status": "human_post_fix_confirmed",
        "initial_files": {"src/router.py": "ROUTE = 'v1'\n"},
        "steps": [
            {
                "step_id": "s1-exec-and-audit-and-lifecycle-exit",
                "action": "human_post_fix_and_exit_check",
                "role_slot": "REVIEW-1",
                "pool": "grok-audit-pool",
                "model": "grok-reviewer-s2",
                "origin_family": "xai-grok",
                "credit_multiplier": 0.6,
                "attempt_epoch": 1,
                "declared_write_set": ["src/router.py"],
                "closed_request_id": "req-closed-20270101",
                "open_blocker_request_id": "req-open-blocker-20270102",
                "expected_input_sha256": "*",
                "file_mutations": [
                    {"op": "write_utf8", "path": "src/router.py", "content": "ROUTE = 'v2_human_refined'\n"}
                ],
                "outcome": {
                    "ok": True,
                    "exit_code": 0,
                    "reply_text": '{"verdict":"PASS","summary":"ready for flywheel"}',
                    "token_usage": {"input_tokens": 180, "output_tokens": 50},
                },
            }
        ],
        "expected_trajectory": {
            "selected_seats": [["REVIEW-1", "grok-audit-pool", "grok-reviewer-s2"]],
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": {"src/router.py": "ROUTE = 'v2_human_refined'\n"},
            "telemetry_call_count": 2,
            "telemetry_verdicts": ["PASS", "PASS"],
            "timeline_span_count_min": 2,
            "viewer_redaction_clean": True,
            "lifecycle_exit_eligible_ids": ["req-closed-20270101"],
            "lifecycle_exit_protected_ids": ["req-open-blocker-20270102"],
            "human_post_fix_status": "human_post_fix_confirmed",
        },
    }


def load_builtin_trace_fixtures() -> tuple[dict, ...]:
    """Return all 5 contract-validated built-in regression fixtures."""
    builders = (
        _fixture_pool_stability_and_cost,
        _fixture_cascade_escalation,
        _fixture_audit_self_correction,
        _fixture_writeset_and_fencing_guard,
        _fixture_human_post_fix_and_lifecycle_exit,
    )
    return tuple(validate_trace_dry_run_fixture(fn()) for fn in builders)
