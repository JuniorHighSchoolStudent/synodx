"""Backend contract and security unit tests for Slice F-4 timeline closure."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.telemetry.trace import trace_lane_registry as trace_registry
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.dashboard.dashboard_session_routes import _project_plan
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate, finalize_plan_review, freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_r1_review
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks
from synodx.policy.trace.trace_timeline_contract import export_chrome_trace_from_task_graph
from synodx.policy.trace.trace_unified_dto import project_unified_trace_tasks, project_unified_trace_timeline

_PROJECT_ID = "proj-a"
_POLICY = "p" * 64
_PLAN_SHA = "a" * 64
_BASE_COMMIT = "b" * 40
_REQUIRED_SEATS = ("REVIEW-1", "REVIEW-2", "SUP-1")

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_SESSION_TOKEN = "f4-timeline-e2e-token"
_PROJECT_A, _PROJECT_B = "proj-alpha", "proj-beta"
_ENV_KEYS = (
    "SYNODX_NO_BROWSER",
    "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH",
    "SYNODX_DASHBOARD_UI",
)
_IDLE_AUDIT_DID = "d-audit-idle"
_IDLE_TASK_TITLE = "统一时间线 · 长空闲审监归因验收"
_IDLE_EVIDENCE = {
    "acceptance_receipt": "acceptance-receipt-secret",
    "local_merge_commit": "local-merge-commit-secret",
    "published_ref": "published-ref-secret",
    "archive_receipt": "archive-receipt-secret",
}
_EVIDENCE_LABELS = {
    "acceptance_receipt": "验收回执",
    "local_merge_commit": "本地合入提交",
    "published_ref": "发布引用",
    "archive_receipt": "归档回执",
}
_IDLE_SECRETS = (
    _IDLE_AUDIT_DID, "d-exec", "slice-audit", "run-audit", "req-audit",
    "WP-A", "a" * 40, "pool-a", "model-a", "family-b", "tier_s1",
    "四态成本与单次任务用量契约", "审计回执任务",
    *_IDLE_EVIDENCE.values(),
)
_PLAN_V11_ID, _PLAN_V12_ID = "plan-f4-v1.1", "plan-f4-v1.2"
_PLAN_BLIND_ID = "plan-blind-live-v1.0"
_PLAN_SHA_V11, _PLAN_SHA_V12, _PLAN_SHA_BLIND = "1" * 64, "2" * 64, "3" * 64
_BLIND_FINDINGS = [{
    "finding_id": "F-BLIND-SECRET-ID", "severity": "Blocker", "category": "contract",
    "claim": "SECRET_BLIND_CLAIM", "evidence": "SECRET_BLIND_EVIDENCE",
    "suggested_fix": "SECRET_BLIND_FIX",
}]
_BLIND_SECRETS = (
    "F-BLIND-SECRET-ID", "SECRET_BLIND_CLAIM", "SECRET_BLIND_EVIDENCE",
    "SECRET_BLIND_FIX", "finding_id", "suggested_fix",
)
_F2_POOL_ID, _F2_MODEL_ID = "pool-seed", "model-seed"
_RAW_PROTOCOL_ENUMS = (
    "free_first_weighted", "complete_excluding_protected",
    "observe_audit", "probe_failed",
)


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _fresh_root(base: Path, name: str) -> Path:
    root = base / name
    (root / ".git").mkdir(parents=True, exist_ok=True)
    resolve_project_runtime_dir(root).mkdir(parents=True, exist_ok=True)
    return root


def _write_telemetry(root: Path, records: list[dict]) -> None:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    (runtime / "dispatch-telemetry.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _telemetry_record(dispatch_id: str, *, wp_id: str, role: str = "EXEC-E2",
                      ok: bool = True, **extra) -> dict:
    record = {
        "dispatch_id": dispatch_id, "attempt_index": 1, "pool": "pool-a",
        "model": "model-a", "role": role, "ok": ok,
        "project_id": _PROJECT_ID, "wp_id": wp_id,
    }
    record.update(extra)
    return record


def _query_timeline(root: Path, task_key: str, run_id: str, *,
                    role: str = "owner", limit: int = 100) -> dict:
    return query_trace_tasks(
        root, project_id=_PROJECT_ID,
        actor={"role": role, "actor_id": "actor-1"},
        mode="timeline", task_key=task_key, run_version=run_id, limit=limit)


def _make_dir_link(link: Path, target: Path) -> bool:
    target.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        if os.name != "nt":
            return False
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, check=False,
    )
    return result.returncode == 0


def _remove_dir_link(link: Path) -> None:
    try:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
    except OSError:
        pass


def _audit_receipt(slice_id: str, wp_id: str, anchor: str, *,
                   dispatch_id: str | None = None) -> dict:
    receipt = {
        "schema": "wp-audit-receipt/1", "slice_id": slice_id, "wp_id": wp_id,
        "effective_policy_digest": _POLICY, "code_anchor_commit": anchor,
        "verdict": "PASS",
        "seat": {"role": "REVIEW-1", "pool": "pool-a", "model_id": "model-a"},
    }
    if dispatch_id is not None:
        receipt["dispatch_id"] = dispatch_id
    return receipt


def _dispatch_receipt(dispatch_id: str = "d-audit") -> dict:
    return {
        "schema": "dispatch-receipt/1",
        "dispatch_id": dispatch_id,
        "evidence_renewal": {"recorded_at": 1000},
        "execution": {
            "dispatch_id": dispatch_id,
            "duration_ms": 250,
            "executed_seat": {
                "pool": "pool-a", "model_id": "model-a",
                "origin_family": "family-b", "tier": "tier_s1",
            },
        },
        "token_usage": {
            "schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
            "input_tokens": 120, "cached_input_tokens": 0,
            "output_tokens": 30, "reasoning_tokens": 0, "total_tokens": 150,
        },
        "cost_estimate": {
            "schema": "cost-estimate/1", "usage_source": "runtime_reported",
            "cost_source": "pricing_table", "cost_usd": 0.05,
        },
    }


def _seed_audit_task(root: Path, req_name: str = "req-audit", *,
                     seat_path: str = "dispatch-a.json",
                     dispatch_rel: str = "dispatch-a.json",
                     dispatch_payload: dict | None = None,
                     audit_dispatch_id: str | None = None):
    slice_id = "slice-audit"
    run_id = "run-audit"
    req = root / "coordination" / "requests" / req_name
    req.mkdir(parents=True, exist_ok=True)
    (req / "plan-frozen-v1.0.md").write_text(
        "# 冻结实施计划（v1.0）：审计切片\n\n"
        "### WP-A：四态成本与单次任务用量契约（2 文件）\n",
        encoding="utf-8",
    )
    anchor = "a" * 40
    _write_json(req / "exec-receipt.json", {"dispatch_id": "d-exec"})
    _write_json(
        req / dispatch_rel,
        dispatch_payload if dispatch_payload is not None else _dispatch_receipt(),
    )
    _write_json(
        req / "audit-a.json",
        _audit_receipt(slice_id, "WP-A", anchor, dispatch_id=audit_dispatch_id),
    )
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "审计回执任务",
        "effective_policy_digest": _POLICY,
        "commits": [{
            "wp_id": "WP-A", "commit": anchor, "receipt_path": "exec-receipt.json"}],
        "work_packages": {"WP-A": {"audit_seats": [{
            "role": "REVIEW-1", "blind": False,
            "audit_receipt_path": "audit-a.json",
            "dispatch_receipt_path": seat_path,
        }]}},
    })
    _write_telemetry(root, [_telemetry_record(
        "d-exec", wp_id="WP-A", ts_ms=1000, duration_ms=100,
        slice_id=slice_id, run_id=run_id)])
    return req, f"{req_name}:{slice_id}", run_id


def _audit_span(detail: dict, role: str = "REVIEW-1") -> dict | None:
    for span in detail["spans"]:
        if span.get("receipt_role") == role and span.get("source_kind") == "cli_dispatch":
            return span
    return None


def _plan_submission(seat: str, family: str, sha: str, *,
                     verdict: str = "PASS", findings: list[dict] | None = None) -> dict:
    return {
        "seat": seat, "origin_family": family,
        "actor_id": f"actor-{seat.lower()}", "capability_tier": "tier_s1",
        "plan_sha256": sha, "verdict": verdict, "findings": findings or [],
    }


def _seed_real_plan(req_dir: Path, *, plan_id: str = "plan-v1",
                    plan_sha: str = _PLAN_SHA, base_commit: str = _BASE_COMMIT,
                    state: str = "approved", now_ts: int = 900):
    req_dir.mkdir(parents=True, exist_ok=True)
    ledger = req_dir / "plan-review-ledger.json"
    receipt = req_dir / "plan-approval-receipt.json"
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=plan_sha, base_commit=base_commit,
        goal_digest="d" * 64, acceptance_criteria=["all required gates pass"],
        required_seats=list(_REQUIRED_SEATS), tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement",
        now_ts=now_ts,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=now_ts + 1)
    if state == "blind":
        submit_r1_review(
            ledger, plan_id=plan_id, now_ts=now_ts + 2,
            submission=_plan_submission(
                "REVIEW-1", "family-a", plan_sha, verdict="CHANGES_REQUESTED",
                findings=[{
                    "finding_id": "F-BLIND-1", "severity": "Blocker",
                    "category": "contract", "claim": "SECRET_BLIND_CLAIM",
                    "evidence": "line 1", "suggested_fix": "fix",
                }],
            ),
        )
        return ledger, receipt
    for index, seat in enumerate(_REQUIRED_SEATS):
        submit_r1_review(
            ledger, plan_id=plan_id, now_ts=now_ts + 2 + index,
            submission=_plan_submission(
                seat, f"family-{index + 1}", plan_sha, verdict="PASS"),
        )
    seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=now_ts + 6)
    finalize_plan_review(
        ledger, plan_id=plan_id, receipt_path=receipt, now_ts=1000)
    return ledger, receipt


def _seed_plan_task(root: Path, *, req_name: str = "req-plan",
                    plan_id: str = "plan-v1"):
    slice_id = "slice-plan"
    run_id = "run-plan"
    req = root / "coordination" / "requests" / req_name
    ledger, receipt = _seed_real_plan(req, plan_id=plan_id)
    _write_json(req / "exec-receipt.json", {"dispatch_id": "d-exec"})
    manifest = {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "计划闭环任务",
        "plan_id": plan_id, "plan_sha256": _PLAN_SHA,
        "base_commit": _BASE_COMMIT,
        "plan_ledger_path": "plan-review-ledger.json",
        "plan_approval_receipt_path": "plan-approval-receipt.json",
        "effective_policy_digest": _POLICY,
        "commits": [{
            "wp_id": "WP-A", "commit": "1" * 40, "receipt_path": "exec-receipt.json"}],
        "work_packages": {"WP-A": {}},
    }
    _write_json(req / "dispatch-manifest.json", manifest)
    _write_telemetry(root, [_telemetry_record(
        "d-exec", wp_id="WP-A", ts_ms=1_100_000, duration_ms=100,
        slice_id=slice_id, run_id=run_id)])
    return {
        "req_dir": req, "ledger": ledger, "receipt": receipt,
        "manifest": manifest, "task_key": f"{req_name}:{slice_id}",
        "run_id": run_id, "plan_id": plan_id,
    }


def _plan_gate_case(root: Path, case: str) -> tuple[dict, dict]:
    info = _seed_plan_task(root, req_name=f"req-{case}")
    req, ledger, receipt = info["req_dir"], info["ledger"], info["receipt"]
    manifest = json.loads(
        (req / "dispatch-manifest.json").read_text(encoding="utf-8"))
    expected_sha, expected_base = _PLAN_SHA, _BASE_COMMIT
    if case == "sha_mismatch":
        manifest["plan_sha256"] = "c" * 64
        expected_sha = "c" * 64
    elif case == "base_mismatch":
        manifest["base_commit"] = "c" * 40
        expected_base = "c" * 40
    elif case == "missing_receipt":
        receipt.unlink()
        ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
        ledger_data.get("receipts", {}).pop(info["plan_id"], None)
        ledger.write_text(json.dumps(ledger_data), encoding="utf-8")
    elif case == "missing_ledger":
        ledger.unlink()
    elif case == "superseded":
        ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
        ledger_data["plans"][info["plan_id"]]["superseded_by"] = "plan-next"
        ledger.write_text(json.dumps(ledger_data), encoding="utf-8")
    elif case == "open_blockers":
        receipt_data = json.loads(receipt.read_text(encoding="utf-8"))
        receipt_data["open_blocker_ids"] = ["F4-BLOCK-1"]
        body = {k: v for k, v in receipt_data.items() if k != "receipt_digest"}
        receipt_data["receipt_digest"] = canonical_digest(body)
        receipt.write_text(json.dumps(receipt_data), encoding="utf-8")
    _write_json(req / "dispatch-manifest.json", manifest)
    detail = _query_timeline(root, info["task_key"], info["run_id"])
    gate = check_plan_approval_gate(
        receipt_path=receipt if receipt.exists() else None,
        ledger_path=ledger, plan_id=info["plan_id"],
        expected_plan_sha256=expected_sha, expected_base_commit=expected_base,
    )
    return detail, gate


def _seed_depends_on_task(root: Path, req_name: str = "req-deps"):
    slice_id = "slice-deps"
    run_id = "run-deps"
    req = root / "coordination" / "requests" / req_name
    req.mkdir(parents=True, exist_ok=True)
    impl_rel = ".trellis/tasks/deps/implement.jsonl"
    impl = root / impl_rel
    impl.parent.mkdir(parents=True, exist_ok=True)
    specs = (
        ("WP-A", []), ("WP-B", ["WP-A"]),
        ("WP-C", []), ("WP-D", ["WP-C"]),
        ("WP-E", []), ("WP-F", ["WP-E"]),
        ("WP-G", []), ("WP-H", ["WP-G"]),
    )
    impl.write_text(
        "\n".join(json.dumps({
            "wp_id": wp_id, "task_trait": "domain_module",
            "depends_on": deps, "write_set": [f"src/{wp_id.lower()}.py"],
        }) for wp_id, deps in specs) + "\n",
        encoding="utf-8",
    )
    material = {
        "path": impl_rel, "sha256": hashlib.sha256(impl.read_bytes()).hexdigest(),
        "bytes": impl.stat().st_size,
    }
    commits = []
    for index, (wp_id, _deps) in enumerate(specs):
        dispatch_id = f"d-{wp_id.lower()}"
        _write_json(req / f"exec-{wp_id.lower()}.json", {
            "dispatch_id": dispatch_id, "materials": [material]})
        commits.append({
            "wp_id": wp_id, "commit": f"{index + 1:040x}",
            "receipt_path": f"exec-{wp_id.lower()}.json",
        })
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "依赖状态任务",
        "commits": commits,
    })
    timing = {
        "WP-A": {"ts_ms": 1000, "duration_ms": 10, "ok": True},
        "WP-B": {"ts_ms": 1020, "duration_ms": 10, "ok": True},
        "WP-C": {"ts_ms": 1000, "duration_ms": 10, "ok": False},
        "WP-D": {"ts_ms": 2000, "duration_ms": 10, "ok": True},
        "WP-E": {"ts_ms": 1000, "duration_ms": 100, "ok": True},
        "WP-F": {"ts_ms": 1050, "duration_ms": 10, "ok": True},
        "WP-G": {"ok": True},
        "WP-H": {"ts_ms": 2500, "duration_ms": 10, "ok": True},
    }
    records = [
        _telemetry_record(
            f"d-{wp_id.lower()}", wp_id=wp_id, slice_id=slice_id,
            run_id=run_id, **fields)
        for wp_id, fields in timing.items()
    ]
    _write_telemetry(root, records)
    return req, f"{req_name}:{slice_id}", run_id


def _seed_produces_task(root: Path, req_name: str = "req-prod"):
    slice_id = "slice-prod"
    run_id = "run-prod"
    req = root / "coordination" / "requests" / req_name
    req.mkdir(parents=True, exist_ok=True)
    sha_a, sha_b, sha_int = "a" * 40, "b" * 40, "c" * 40
    for name, dispatch_id in (
        ("exec-a.json", "d-a"), ("exec-b.json", "d-b"), ("exec-int.json", "d-int"),
    ):
        _write_json(req / name, {"dispatch_id": dispatch_id})
    for wp_id, anchor, filename, dispatch_id in (
        ("WP-A", sha_a, "audit-a.json", "d-audit-a"),
        ("WP-B", sha_b, "audit-b.json", "d-audit-b"),
        ("__integration__", sha_int, "audit-int.json", "d-audit-int"),
    ):
        _write_json(req / filename, _audit_receipt(
            slice_id, wp_id, anchor, dispatch_id=dispatch_id))
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "并行审监反例",
        "effective_policy_digest": _POLICY, "code_anchor_commit": sha_int,
        "commits": [
            {"wp_id": "WP-A", "commit": sha_a, "receipt_path": "exec-a.json"},
            {"wp_id": "WP-B", "commit": sha_b, "receipt_path": "exec-b.json"},
            {"wp_id": "__integration__", "commit": sha_int,
             "receipt_path": "exec-int.json"},
        ],
        "work_packages": {
            "WP-A": {"audit_seats": [{
                "role": "REVIEW-1", "blind": False,
                "audit_receipt_path": "audit-a.json"}]},
            "WP-B": {"audit_seats": [{
                "role": "REVIEW-1", "blind": False,
                "audit_receipt_path": "audit-b.json"}]},
            "__integration__": {
                "audit_seats": [{
                    "role": "REVIEW-1", "blind": False,
                    "audit_receipt_path": "audit-int.json"}],
                "consumes_contracts": [
                    {"producer_wp": "WP-A", "contract_id": "c1", "contract_version": "1"},
                    {"producer_wp": "WP-B", "contract_id": "c2", "contract_version": "1"},
                ],
            },
        },
    })
    entries = (
        ("d-a", "WP-A", 1000), ("d-b", "WP-B", 1000),
        ("d-int", "__integration__", 1500),
        ("d-audit-a", "WP-A", 5000), ("d-audit-b", "WP-B", 1300),
        ("d-audit-int", "__integration__", 2000),
    )
    records = [
        _telemetry_record(
            dispatch_id, wp_id=wp_id,
            role="REVIEW-1" if "audit" in dispatch_id else "EXEC-E2",
            ts_ms=ts_ms, duration_ms=10, slice_id=slice_id, run_id=run_id)
        for dispatch_id, wp_id, ts_ms in entries
    ]
    _write_telemetry(root, records)
    return req, f"{req_name}:{slice_id}", run_id


def _seed_ordinary_wp_consumes_task(root: Path, req_name: str = "req-wp-consumes"):
    """WP-B consumes WP-A, but __integration__ declares no consumes_contracts."""
    slice_id = "slice-wp-consumes"
    run_id = "run-wp-consumes"
    req = root / "coordination" / "requests" / req_name
    req.mkdir(parents=True, exist_ok=True)
    anchors = {"WP-A": "a" * 40, "WP-B": "b" * 40, "__integration__": "c" * 40}
    exec_names = {
        "WP-A": "exec-a.json", "WP-B": "exec-b.json", "__integration__": "exec-int.json"}
    audit_names = {
        "WP-A": "audit-a.json", "WP-B": "audit-b.json",
        "__integration__": "audit-int.json"}
    for wp_id in ("WP-A", "WP-B", "__integration__"):
        short = wp_id.lower()
        _write_json(req / exec_names[wp_id], {"dispatch_id": f"d-{short}"})
        _write_json(req / audit_names[wp_id], _audit_receipt(
            slice_id, wp_id, anchors[wp_id], dispatch_id=f"d-audit-{short}"))
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "普通工作包消费反例",
        "effective_policy_digest": _POLICY, "code_anchor_commit": anchors["__integration__"],
        "commits": [
            {"wp_id": wp_id, "commit": anchors[wp_id],
             "receipt_path": exec_names[wp_id]}
            for wp_id in ("WP-A", "WP-B", "__integration__")
        ],
        "work_packages": {
            "WP-A": {
                "exports_contracts": [{"contract_id": "c1", "contract_version": "1"}],
                "audit_seats": [{"role": "REVIEW-1", "blind": False,
                                 "audit_receipt_path": audit_names["WP-A"]}],
            },
            "WP-B": {
                "consumes_contracts": [{
                    "producer_wp": "WP-A", "contract_id": "c1", "contract_version": "1"}],
                "audit_seats": [{"role": "REVIEW-1", "blind": False,
                                 "audit_receipt_path": audit_names["WP-B"]}],
            },
            "__integration__": {
                "audit_seats": [{"role": "REVIEW-1", "blind": False,
                                 "audit_receipt_path": audit_names["__integration__"]}],
            },
        },
    })
    entries = (
        ("d-wp-a", "WP-A", "EXEC-E2", 1000),
        ("d-wp-b", "WP-B", "EXEC-E2", 1000),
        ("d-__integration__", "__integration__", "EXEC-E2", 1500),
        ("d-audit-wp-a", "WP-A", "REVIEW-1", 1300),
        ("d-audit-wp-b", "WP-B", "REVIEW-1", 5000),
        ("d-audit-__integration__", "__integration__", "REVIEW-1", 2000),
    )
    _write_telemetry(root, [
        _telemetry_record(
            dispatch_id, wp_id=wp_id, role=role, ts_ms=ts_ms,
            duration_ms=10, slice_id=slice_id, run_id=run_id)
        for dispatch_id, wp_id, role, ts_ms in entries
    ])
    return req, f"{req_name}:{slice_id}", run_id


def _seed_plan_multi_wp_task(root: Path, *, req_name: str = "req-plan-multi"):
    """Approved plan plus root WP-A, dependent WP-B and audit/integration spans."""
    slice_id = "slice-plan-multi"
    run_id = "run-plan-multi"
    req = root / "coordination" / "requests" / req_name
    plan_id = "plan-multi"
    ledger, receipt = _seed_real_plan(req, plan_id=plan_id)
    impl_rel = f".trellis/tasks/{slice_id}/implement.jsonl"
    impl = root / impl_rel
    impl.parent.mkdir(parents=True, exist_ok=True)
    specs = (
        {"wp_id": "WP-A", "task_trait": "domain_module",
         "depends_on": [], "write_set": ["src/wp_a.py"]},
        {"wp_id": "WP-B", "task_trait": "domain_module",
         "depends_on": ["WP-A"], "write_set": ["src/wp_b.py"]},
    )
    impl.write_text(
        "\n".join(json.dumps(spec) for spec in specs) + "\n", encoding="utf-8")
    material = {
        "path": impl_rel, "sha256": hashlib.sha256(impl.read_bytes()).hexdigest(),
        "bytes": impl.stat().st_size,
    }
    anchors = {"WP-A": "a" * 40, "WP-B": "b" * 40, "__integration__": "c" * 40}
    parts = (("WP-A", "a"), ("WP-B", "b"), ("__integration__", "int"))
    for wp_id, short in parts:
        _write_json(req / f"exec-{short}.json", {
            "dispatch_id": f"d-exec-{short}", "materials": [material]})
        _write_json(req / f"audit-{short}.json", _audit_receipt(
            slice_id, wp_id, anchors[wp_id], dispatch_id=f"d-audit-{short}"))
    _write_json(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": _PROJECT_ID,
        "slice_id": slice_id, "run_id": run_id, "title": "多工作包拓扑任务",
        "plan_id": plan_id, "plan_sha256": _PLAN_SHA, "base_commit": _BASE_COMMIT,
        "plan_ledger_path": "plan-review-ledger.json",
        "plan_approval_receipt_path": "plan-approval-receipt.json",
        "effective_policy_digest": _POLICY,
        "code_anchor_commit": anchors["__integration__"],
        "commits": [
            {"wp_id": wp_id, "commit": anchors[wp_id],
             "receipt_path": f"exec-{short}.json"}
            for wp_id, short in parts
        ],
        "work_packages": {
            wp_id: {"audit_seats": [{
                "role": "REVIEW-1", "blind": False,
                "audit_receipt_path": f"audit-{short}.json"}]}
            for wp_id, short in parts
        },
    })
    entries = (
        ("d-exec-a", "WP-A", "EXEC-E2", 1_050_000, 100),
        ("d-exec-b", "WP-B", "EXEC-E2", 1_300_000, 100),
        ("d-exec-int", "__integration__", "EXEC-E2", 1_500_000, 100),
        ("d-audit-a", "WP-A", "REVIEW-1", 2_000_000, 10),
        ("d-audit-b", "WP-B", "REVIEW-1", 2_100_000, 10),
        ("d-audit-int", "__integration__", "REVIEW-1", 2_200_000, 10),
    )
    _write_telemetry(root, [
        _telemetry_record(
            dispatch_id, wp_id=wp_id, role=role, ts_ms=ts_ms,
            duration_ms=duration, slice_id=slice_id, run_id=run_id)
        for dispatch_id, wp_id, role, ts_ms, duration in entries
    ])
    return {
        "req": req, "task_key": f"{req_name}:{slice_id}", "run_id": run_id,
        "plan_id": plan_id, "ledger": ledger, "receipt": receipt,
    }


class FrontendF4BackendClosureContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        trace_registry._SEMANTIC_CATALOG_CACHE.clear()
        trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE.clear)
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear)

    def test_audit_dispatch_receipt_timestamp_attribution_and_rejections(self):
        root = _fresh_root(self.root, "audit-ok")
        _req, task_key, run_id = _seed_audit_task(root)
        span = _audit_span(_query_timeline(root, task_key, run_id))
        self.assertIsNotNone(span)
        self.assertEqual(span["ts_ms"], 999750)
        self.assertEqual(span["duration_ms"], 250)
        self.assertEqual(span["origin_family"], "family-b")
        self.assertEqual(span["tier"], "tier_s1")
        self.assertEqual(span["token_usage"]["total_tokens"], 150)
        self.assertEqual(span["cost_estimate"]["cost_source"], "pricing_table")
        self.assertEqual(span["cost_estimate"]["cost_usd"], 0.05)
        self.assertEqual(
            span["display_title"], "代码评审 · 四态成本与单次任务用量契约")
        self.assertEqual(span["status"], "ok")

        traverse_root = _fresh_root(self.root, "audit-traversal")
        _r, traverse_key, traverse_run = _seed_audit_task(
            traverse_root, seat_path="../outside-dispatch.json",
            dispatch_rel="../outside-dispatch.json")
        mismatch_root = _fresh_root(self.root, "audit-dispatch-id")
        _r, mismatch_key, mismatch_run = _seed_audit_task(
            mismatch_root, audit_dispatch_id="audit-one",
            dispatch_payload=_dispatch_receipt("dispatch-two"))
        for name, case_root, key, run in (
            ("traversal", traverse_root, traverse_key, traverse_run),
            ("dispatch_id", mismatch_root, mismatch_key, mismatch_run),
        ):
            with self.subTest(rejection=name):
                rejected = _audit_span(_query_timeline(case_root, key, run))
                self.assertIsNotNone(rejected, name)
                self.assertIsNone(rejected.get("ts_ms"), name)

        link_root = _fresh_root(self.root, "audit-symlink")
        link_req, link_key, link_run = _seed_audit_task(
            link_root, seat_path="linked/dispatch-a.json",
            dispatch_rel="real/dispatch-a.json")
        link = link_req / "linked"
        if not _make_dir_link(link, link_req / "real"):
            self.skipTest("cannot create symlink or junction on this platform")
        self.addCleanup(_remove_dir_link, link)
        rejected = _audit_span(_query_timeline(link_root, link_key, link_run))
        self.assertIsNotNone(rejected)
        self.assertIsNone(rejected.get("ts_ms"))

    def test_approved_plan_stage_stitches_satisfied_triggers_to_root_wp(self):
        root = _fresh_root(self.root, "plan-ok")
        info = _seed_plan_task(root)
        detail = _query_timeline(root, info["task_key"], info["run_id"])
        plan_roots = [
            span for span in detail["spans"]
            if span.get("source_kind") == "plan_review"
            and (span.get("raw_detail") or {}).get("is_plan_root")
        ]
        self.assertEqual(len(plan_roots), 1)
        root_span = plan_roots[0]
        self.assertEqual(root_span["stage_id"], "plan")
        self.assertEqual(root_span["stage_label"], "方案评审")
        self.assertEqual(root_span["status"], "ok")
        triggers = [
            edge for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "triggers"
        ]
        self.assertEqual(len(triggers), 1, triggers)
        edge = triggers[0]
        self.assertEqual(edge["from_endpoint_id"], root_span["span_id"])
        self.assertEqual(edge["state"], "satisfied")
        target = next(
            span for span in detail["spans"]
            if span["span_id"] == edge["to_endpoint_id"])
        self.assertEqual(target.get("wp_id"), "WP-A")
        self.assertEqual(target.get("source_kind"), "cli_dispatch")
        unified = project_unified_trace_timeline(detail, project_id=_PROJECT_ID)
        stage_tracks = {
            stage["stage_id"]: stage for stage in unified["stage_tracks"]}
        self.assertIn("plan", stage_tracks)
        self.assertEqual(stage_tracks["plan"]["stage_label"], "方案评审")

    def test_depends_on_states_chrome_export_and_unified_projection(self):
        root = _fresh_root(self.root, "depends-on")
        _req, task_key, run_id = _seed_depends_on_task(root)
        detail = _query_timeline(root, task_key, run_id)
        dep_states = {
            edge["flow_id"]: edge["state"]
            for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "depends_on"
        }
        self.assertEqual(dep_states, {
            "dep:WP-A->WP-B": "satisfied",
            "dep:WP-C->WP-D": "pending",
            "dep:WP-E->WP-F": "unknown",
            "dep:WP-G->WP-H": "unknown",
        })
        exported = export_chrome_trace_from_task_graph(
            detail, projection_revision=detail["projection_revision"])
        counts = exported["task_scope"]["counts"]
        self.assertEqual(counts["flows"], 1)
        self.assertEqual(counts["unexported_edges"], 3)
        flow_starts = [
            event["id"] for event in exported["traceEvents"]
            if event.get("ph") == "s" and event.get("id")
        ]
        self.assertEqual(flow_starts, ["dep:WP-A->WP-B"])
        unified = project_unified_trace_timeline(detail, project_id=_PROJECT_ID)
        unified_flows = {flow["flow_id"]: flow for flow in unified["flows"]}
        pending = unified_flows["dep:WP-C->WP-D"]
        self.assertEqual(pending["relation"], "depends_on")
        self.assertEqual(pending["state"], "pending")
        unknown = unified_flows["dep:WP-E->WP-F"]
        self.assertEqual(unknown["relation"], "depends_on")
        self.assertEqual(unknown["state"], "unknown")
        masquerading = [
            flow for flow in unified["flows"]
            if flow.get("relation") == "depends_on"
            and flow.get("state") == "satisfied"
        ]
        self.assertEqual(masquerading, [])

    def test_backward_time_wp_audit_emits_zero_satisfied_produces(self):
        root = _fresh_root(self.root, "produces")
        _req, task_key, run_id = _seed_produces_task(root)
        detail = _query_timeline(root, task_key, run_id)
        spans = detail["spans"]
        wp_a = next(
            span for span in spans
            if span.get("wp_id") == "WP-A" and span.get("receipt_role") == "REVIEW-1")
        wp_b = next(
            span for span in spans
            if span.get("wp_id") == "WP-B" and span.get("receipt_role") == "REVIEW-1")
        integration = next(
            span for span in spans
            if span.get("wp_id") == "__integration__"
            and span.get("receipt_role") == "REVIEW-1")
        self.assertGreater(wp_a.get("finished_ts_ms"), integration.get("ts_ms"))
        satisfied = [
            edge for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "produces"
            and edge.get("state") == "satisfied"
        ]
        from_wp_a = [
            edge for edge in satisfied
            if edge.get("from_endpoint_id") == wp_a["span_id"]
            and edge.get("to_endpoint_id") == integration["span_id"]
        ]
        self.assertEqual(from_wp_a, [])
        from_wp_b = [
            edge for edge in satisfied
            if edge.get("from_endpoint_id") == wp_b["span_id"]
            and edge.get("to_endpoint_id") == integration["span_id"]
        ]
        self.assertEqual(len(from_wp_b), 1)

    def test_plan_gate_all_failure_classes_keep_unknown_and_no_satisfied_triggers(self):
        cases = (
            "sha_mismatch", "base_mismatch", "missing_receipt",
            "missing_ledger", "superseded", "open_blockers",
        )
        for case in cases:
            with self.subTest(case=case):
                root = _fresh_root(self.root, f"gate-{case}")
                detail, gate = _plan_gate_case(root, case)
                self.assertFalse(gate.get("ok"), gate)
                self.assertEqual(gate.get("code"), "blocked_by_plan_review", gate)
                plan_roots = [
                    span for span in detail["spans"]
                    if span.get("source_kind") == "plan_review"
                    and (span.get("raw_detail") or {}).get("is_plan_root")
                ]
                if case != "missing_ledger":
                    self.assertEqual(len(plan_roots), 1, case)
                    self.assertEqual(plan_roots[0]["status"], "unknown", case)
                    self.assertEqual(plan_roots[0]["stage_id"], "plan", case)
                else:
                    self.assertTrue(
                        all(span.get("status") != "ok" for span in plan_roots), case)
                satisfied = [
                    edge for edge in detail["dag"]["edges"]
                    if edge.get("relation_type") == "triggers"
                    and edge.get("state") == "satisfied"
                ]
                self.assertEqual(satisfied, [], case)

    def test_missing_approval_receipt_keeps_unknown_with_embedded_ledger_receipt(self):
        root = _fresh_root(self.root, "receipt-missing")
        info = _seed_plan_task(root, req_name="req-receipt-missing")
        ledger_data = json.loads(info["ledger"].read_text(encoding="utf-8"))
        embedded = ledger_data.get("receipts", {}).get(info["plan_id"])
        self.assertIsInstance(embedded, dict)
        self.assertEqual(embedded.get("status"), "approved")
        manifest_path = info["req_dir"] / "dispatch-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("plan_sha256"), _PLAN_SHA)
        self.assertEqual(manifest.get("base_commit"), _BASE_COMMIT)
        manifest["plan_approval_receipt_path"] = "missing-receipt.json"
        _write_json(manifest_path, manifest)
        detail = _query_timeline(root, info["task_key"], info["run_id"])
        plan_roots = [
            span for span in detail["spans"]
            if span.get("source_kind") == "plan_review"
            and (span.get("raw_detail") or {}).get("is_plan_root")
        ]
        self.assertEqual(len(plan_roots), 1)
        self.assertEqual(plan_roots[0]["status"], "unknown")
        self.assertEqual(plan_roots[0]["stage_id"], "plan")
        satisfied = [
            edge for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "triggers"
            and edge.get("state") == "satisfied"
        ]
        self.assertEqual(satisfied, [])

    def test_ordinary_wp_consumes_without_integration_consumes_emits_no_produces(self):
        root = _fresh_root(self.root, "wp-consumes")
        _req, task_key, run_id = _seed_ordinary_wp_consumes_task(root)
        detail = _query_timeline(root, task_key, run_id)
        spans = detail["spans"]
        wp_a_audit = next(
            span for span in spans
            if span.get("wp_id") == "WP-A"
            and span.get("receipt_role") == "REVIEW-1")
        integration_audit = next(
            span for span in spans
            if span.get("wp_id") == "__integration__"
            and span.get("receipt_role") == "REVIEW-1")
        self.assertLessEqual(
            wp_a_audit.get("finished_ts_ms", float("inf")),
            integration_audit.get("ts_ms", float("-inf")))
        satisfied = [
            edge for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "produces"
            and edge.get("state") == "satisfied"
            and edge.get("to_endpoint_id") == integration_audit["span_id"]
        ]
        self.assertEqual(satisfied, [])
        self.assertEqual(
            [
                edge for edge in detail["dag"]["edges"]
                if edge.get("relation_type") == "produces"
                and edge.get("from_endpoint_id") == wp_a_audit["span_id"]
            ],
            [],
        )

    def test_multiwp_plan_triggers_point_only_to_root_execution_wp(self):
        root = _fresh_root(self.root, "plan-multi-wp")
        info = _seed_plan_multi_wp_task(root)
        detail = _query_timeline(root, info["task_key"], info["run_id"])
        plan_roots = [
            span for span in detail["spans"]
            if span.get("source_kind") == "plan_review"
            and (span.get("raw_detail") or {}).get("is_plan_root")
        ]
        self.assertEqual(len(plan_roots), 1)
        root_span = plan_roots[0]
        self.assertEqual(root_span["status"], "ok")
        spans_by_id = {span["span_id"]: span for span in detail["spans"]}
        self.assertTrue(any(
            span.get("receipt_role") == "REVIEW-1" for span in detail["spans"]))
        self.assertTrue(any(
            span.get("wp_id") == "__integration__" for span in detail["spans"]))
        triggers = [
            edge for edge in detail["dag"]["edges"]
            if edge.get("relation_type") == "triggers"
            and edge.get("state") == "satisfied"
        ]
        self.assertTrue(triggers)
        targets = set()
        for edge in triggers:
            self.assertEqual(edge["from_endpoint_id"], root_span["span_id"])
            target = spans_by_id[edge["to_endpoint_id"]]
            self.assertEqual(target.get("wp_id"), "WP-A")
            self.assertEqual(target.get("source_kind"), "cli_dispatch")
            self.assertIsNone(target.get("receipt_role"))
            self.assertNotIn(":audit:", target["span_id"])
            self.assertNotEqual(target.get("wp_id"), "__integration__")
            targets.add(target["span_id"])
        self.assertEqual(len(targets), 1)
        excluded = {
            span["span_id"] for span in detail["spans"]
            if span.get("receipt_role") == "REVIEW-1"
            or span.get("wp_id") == "__integration__"
        }
        self.assertTrue(targets.isdisjoint(excluded), (targets, excluded))

    def test_unified_task_projection_metrics_and_title_cleaning(self):
        raw = {
            "project_id": _PROJECT_ID, "projection_revision": "rev-tasks",
            "tasks": [
                {
                    "task_id": "task-1", "project_id": _PROJECT_ID,
                    "title": "冻结实施计划（v1.2）：跨家族闭环验证",
                    "status": "succeeded", "duration_ms": 1234,
                    "observed_duration_ms": 999, "span_count": 5,
                },
                {
                    "task_id": "task-2", "project_id": _PROJECT_ID,
                    "title": "冻结实施计划 v1.3：回退耗时",
                    "status": "succeeded", "observed_duration_ms": 4321,
                    "span_count": True,
                },
            ],
        }
        projected = project_unified_trace_tasks(raw)
        tasks = {task["task_id"]: task for task in projected["tasks"]}
        first, second = tasks["task-1"], tasks["task-2"]
        self.assertEqual(first["semantic_title"], "跨家族闭环验证")
        self.assertEqual(first["duration_ms"], 1234)
        self.assertEqual(first["span_count"], 5)
        self.assertIs(type(first["span_count"]), int)
        self.assertEqual(second["semantic_title"], "回退耗时")
        self.assertEqual(second["duration_ms"], 4321)
        self.assertNotIn("span_count", second)

    def test_plan_review_counts_and_blind_r1_projection(self):
        approved_root = _fresh_root(self.root, "plan-counts")
        ledger, _receipt = _seed_real_plan(
            approved_root / "req-approved", plan_id="plan-approved")
        record = load_plan_review_ledger(ledger)["plans"]["plan-approved"]
        for projection in (
            _project_plan(record, "plan-approved", "owner"),
            _project_plan(record, "plan-approved", "viewer"),
        ):
            for field, expected in (
                ("r1_count", 3), ("r2_count", 0), ("required_seat_count", 3),
            ):
                value = projection.get(field)
                self.assertIs(type(value), int, field)
                self.assertEqual(value, expected, field)

        blind_root = _fresh_root(self.root, "plan-blind")
        blind_ledger, _receipt = _seed_real_plan(
            blind_root / "req-blind", plan_id="plan-blind", state="blind")
        blind_record = load_plan_review_ledger(blind_ledger)["plans"]["plan-blind"]
        blind_owner = _project_plan(blind_record, "plan-blind", "operator")
        self.assertIs(blind_owner.get("blind_r1_redacted"), True)
        self.assertEqual(blind_owner.get("r1_reviews"), [])
        self.assertNotIn("r1_submissions", blind_owner)
        for field, expected in (
            ("r1_count", 1), ("r2_count", 0), ("required_seat_count", 3),
        ):
            value = blind_owner.get(field)
            self.assertIs(type(value), int, field)
            self.assertEqual(value, expected, field)
        blind_viewer = _project_plan(blind_record, "plan-blind", "viewer")
        self.assertIs(blind_viewer.get("blind_isolated"), True)
        self.assertIs(blind_viewer.get("redacted"), True)
        self.assertNotIn(
            "SECRET_BLIND_CLAIM",
            json.dumps([blind_owner, blind_viewer], ensure_ascii=False))

    def test_viewer_timeline_redacts_evidence_refs_and_ids(self):
        payload = {
            "project_id": _PROJECT_ID, "projection_revision": "rev-view",
            "tracks": [{"track_id": "track-raw", "label": "原始泳道"}],
            "spans": [{
                "span_id": "span-raw-1", "track_id": "track-raw",
                "source_kind": "cli_dispatch", "source_record_id": "rec-raw",
                "label": "执行片段", "status": "ok", "ts_ms": 100,
                "duration_ms": 50, "stage_id": "execute", "lane_id": "track-raw",
                "s5_evidence": {
                    "acceptance_receipt": "accept-secret",
                    "local_merge_commit": "merge-secret",
                    "published_ref": "pub-secret",
                    "archive_receipt": "archive-secret",
                },
            }],
            "flows": [{
                "flow_id": "flow-raw-1", "from_endpoint_id": "span-raw-1",
                "to_endpoint_id": "span-raw-1", "relation_type": "triggers",
                "state": "satisfied",
            }],
        }
        owner_view = project_unified_trace_timeline(payload, project_id=_PROJECT_ID)
        self.assertIsNotNone(owner_view["spans"][0]["evidence_refs"])
        redacted = project_unified_trace_timeline(
            payload, project_id=_PROJECT_ID, viewer=True)
        redacted_span = redacted["spans"][0]
        self.assertIsNone(redacted_span["evidence_refs"])
        self.assertTrue(redacted_span["span_id"].startswith("ep-v:"))
        self.assertTrue(redacted["flows"][0]["flow_id"].startswith("flow-v:"))
        raw_ids = [value for value in redacted_span["raw_ids"].values() if value]
        self.assertTrue(raw_ids)
        self.assertTrue(all(value.startswith("raw-v:") for value in raw_ids), raw_ids)
        dump = json.dumps(redacted, ensure_ascii=False)
        for secret in (
            "span-raw-1", "flow-raw-1", "rec-raw", "accept-secret",
            "merge-secret", "pub-secret", "archive-secret",
        ):
            self.assertNotIn(secret, dump)


def _opener():
    return build_opener(ProxyHandler({}))


def _prepare_e2e_root(root: Path) -> None:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    _write_json(root / "coordination" / "project-workflow.json", {
        "schema": "project-business-workflow/1", "swimlanes": [], "workflow_stages": [],
    })
    resolve_project_runtime_dir(root).mkdir(parents=True, exist_ok=True)


def _seed_idle_audit_task(root: Path) -> tuple[str, str]:
    req, task_key, run_id = _seed_audit_task(
        root, dispatch_payload=_dispatch_receipt(_IDLE_AUDIT_DID),
        audit_dispatch_id=_IDLE_AUDIT_DID)
    manifest_path = req / "dispatch-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["project_id"] = _PROJECT_A
    manifest["title"] = _IDLE_TASK_TITLE
    manifest["s5_evidence"] = dict(_IDLE_EVIDENCE)
    _write_json(manifest_path, manifest)
    telemetry_path = resolve_project_runtime_dir(root) / "dispatch-telemetry.jsonl"
    records = [
        json.loads(line) for line in
        telemetry_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    for record in records:
        record["project_id"] = _PROJECT_A
    _write_telemetry(root, records)
    return task_key, run_id


def _seed_long_idle_task(root: Path, *, req_name: str = "req-wheel-idle"):
    """60m task: 2m exec span, ~58m idle gap, then audit span at 60m."""
    payload = _dispatch_receipt("d-wheel-audit")
    payload["evidence_renewal"]["recorded_at"] = 4600
    req, task_key, run_id = _seed_audit_task(
        root, req_name=req_name, dispatch_payload=payload,
        audit_dispatch_id="d-wheel-audit")
    manifest_path = req / "dispatch-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["project_id"] = _PROJECT_A
    manifest["title"] = "长空闲缩放验收"
    _write_json(manifest_path, manifest)
    telemetry_path = resolve_project_runtime_dir(root) / "dispatch-telemetry.jsonl"
    records = [
        json.loads(line) for line in
        telemetry_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    for record in records:
        record["project_id"] = _PROJECT_A
        record["ts_ms"] = 1_000_000
        record["duration_ms"] = 120_000
    _write_telemetry(root, records)
    return task_key, run_id


def _approve_plan_ledger(ledger: Path, req_dir: Path, *, plan_id: str, sha: str,
                         receipt_name: str, now_ts: int,
                         supersedes: str | None = None) -> None:
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=sha, base_commit=_BASE_COMMIT,
        goal_digest="d" * 64, acceptance_criteria=["all required gates pass"],
        required_seats=list(_REQUIRED_SEATS), tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement",
        supersedes=supersedes, now_ts=now_ts,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=now_ts + 1)
    for index, seat in enumerate(_REQUIRED_SEATS):
        submit_r1_review(
            ledger, plan_id=plan_id, now_ts=now_ts + 2 + index,
            submission=_plan_submission(seat, f"family-{index + 1}", sha, verdict="PASS"),
        )
    seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=now_ts + 6)
    finalize_plan_review(
        ledger, plan_id=plan_id, receipt_path=req_dir / receipt_name, now_ts=now_ts + 7)


def _seed_blind_plan(req_dir: Path, *, plan_id: str, sha: str,
                     findings: list[dict], now_ts: int) -> None:
    req_dir.mkdir(parents=True, exist_ok=True)
    ledger = req_dir / "plan-review-ledger.json"
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=sha, base_commit=_BASE_COMMIT,
        goal_digest="d" * 64, acceptance_criteria=["all required gates pass"],
        required_seats=list(_REQUIRED_SEATS), tainted_families=["author-family"],
        non_goals=["unrelated refactor"], cross_review_mode="on_disagreement",
        now_ts=now_ts,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=now_ts + 1)
    submit_r1_review(
        ledger, plan_id=plan_id, now_ts=now_ts + 2,
        submission=_plan_submission(
            "REVIEW-1", "family-a", sha, verdict="CHANGES_REQUESTED",
            findings=findings),
    )


def _seed_plan_review_fixture(root: Path) -> None:
    family_dir = root / "coordination" / "requests" / "req-plan-family"
    family_dir.mkdir(parents=True, exist_ok=True)
    ledger = family_dir / "plan-review-ledger.json"
    _approve_plan_ledger(
        ledger, family_dir, plan_id=_PLAN_V11_ID, sha=_PLAN_SHA_V11,
        receipt_name="plan-approval-receipt-v1.1.json", now_ts=900,
    )
    _approve_plan_ledger(
        ledger, family_dir, plan_id=_PLAN_V12_ID, sha=_PLAN_SHA_V12,
        receipt_name="plan-approval-receipt.json", now_ts=1000,
        supersedes=_PLAN_V11_ID,
    )
    _seed_blind_plan(
        root / "coordination" / "requests" / "req-plan-blind",
        plan_id=_PLAN_BLIND_ID, sha=_PLAN_SHA_BLIND,
        findings=list(_BLIND_FINDINGS), now_ts=800,
    )


def _seed_localized_config(cfg_a: Path, root: Path) -> None:
    _write_json(cfg_a, {
        "schema": "project-coop-config/1", "project_id": _PROJECT_A,
        "mode": "observe", "cost_balance_mode": "free_first_weighted",
        "ranking_preference": "capability_first",
        "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
        "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
        "audit_quorum_shortage_strategy": "strict_hold",
        "plan_cross_review_mode": "on_disagreement", "require_plan_review": True,
        "advisory_seats_enabled": False, "advisory_seat_count": 0,
        "session_rotation_policy": {"enabled": False},
        "scheduler_routing": {
            "default_route": "direct_turn", "allow_auto_failover": False,
            "max_concurrent_projects": 1,
        },
        "tier_taxonomy_version": 2,
    })
    runtime = resolve_project_runtime_dir(root)
    _write_json(runtime / "discovered-models.json", {
        "tier_taxonomy_version": 2,
        "models": [{
            "pool": _F2_POOL_ID, "model_id": _F2_MODEL_ID,
            "origin_family": "family-seed", "capability_tier": "tier_e1",
            "model_source": "official", "available": True,
        }],
    })
    now = int(time.time())
    _write_json(runtime / "project-capability-matrix.json", {
        "schema": "project-capability-matrix/1", "tier_taxonomy_version": 2,
        "project_id": _PROJECT_A, "config_digest": "", "pools": {}, "models": {},
        "historical_dispatches": {}, "historical_quotas": {}, "historical_models": {},
        "recent_dispatches": [], "updated_at": now,
        "model_cooldowns": {
            f"{_F2_POOL_ID}:{_F2_MODEL_ID}": {
                "pool": _F2_POOL_ID, "model_id": _F2_MODEL_ID,
                "consecutive_failures": 2, "last_failure_at": now - 120,
                "cooldown_until": now + 3600, "cooldown_reason": "probe_failed",
                "quarantined": False,
            },
        },
    })


class _F4SandboxServerMixin:
    def _init_sandbox(self, *, register_two: bool = False) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        os.environ["SYNODX_NO_BROWSER"] = "1"
        os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"] = str(self.sandbox / "watchdog.json")
        os.environ["SYNODX_DASHBOARD_SERVICE_PATH"] = str(self.sandbox / "service.json")
        os.environ.pop("SYNODX_DASHBOARD_UI", None)
        self.global_path = self.sandbox / "global.json"
        _write_json(self.global_path, {"schema": "user-global-config/1"})
        self.root_a = self.sandbox / _PROJECT_A
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        _write_json(self.cfg_a, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_A, "mode": "active",
        })
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(
            _PROJECT_A, self.root_a, self.cfg_a, "active", 0,
            registry_path=self.registry_path)
        if register_two:
            self.root_b = self.sandbox / _PROJECT_B
            self.cfg_b = self.root_b / "coordination" / "project-config.json"
            _write_json(self.cfg_b, {
                "schema": "project-coop-config/1", "project_id": _PROJECT_B, "mode": "active",
            })
            register_onboarded_project(
                _PROJECT_B, self.root_b, self.cfg_b, "active", 0,
                registry_path=self.registry_path)
        self.server = None
        self.thread = None
        self.token = _SESSION_TOKEN

    def _start_server(self, **kwargs) -> str:
        self._stop_server()
        opts = {
            "global_config_path": self.global_path,
            "project_config_path": self.cfg_a,
            "registry_path": self.registry_path,
            "session_token": _SESSION_TOKEN,
            "device_ledger_path": self.sandbox / "devices.json",
        }
        opts.update(kwargs)
        self.server, self.token = make_dashboard_server(self.root_a, port=0, **opts)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self) -> None:
        server, self.server = self.server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None

    def _cleanup_sandbox(self) -> None:
        self._stop_server()
        self._tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _F4BrowserHelpersMixin:
    def _new_page(self, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.set_default_timeout(20000)
        self.addCleanup(ctx.close)
        return ctx, page

    def _http(self, path: str, body: dict | None = None, *,
              token: str | None = _SESSION_TOKEN):
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with _opener().open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _pair_device(self, role: str) -> str:
        status, challenge = self._http(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role + "-e2e",
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [],
               "requests": [], "responses": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: self._note_request(mon, r))
        page.on("response", lambda r: mon["responses"].append({
            "path": urlsplit(r.url).path, "status": r.status, "response": r,
        }) if "/api/v1/" in r.url else None)
        return mon

    def _note_request(self, mon: dict, request) -> None:
        mon["requests"].append({
            "path": urlsplit(request.url).path,
            "query": parse_qs(urlsplit(request.url).query),
            "method": request.method,
        })
        url = request.url
        if url.startswith(("http://", "https://")) and not url.startswith(self.base):
            mon["external"].append(url)

    def _assert_clean(self, mon: dict) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        self.assertEqual(mon["console"], [], f"console errors: {mon['console']}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")
        bad = [item for item in mon["responses"] if item["status"] >= 400]
        self.assertEqual(bad, [], f"http >= 400 responses: {bad}")

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _wait_count(page, selector: str, count: int, *,
                     exact: bool = False, timeout: int = 10000) -> None:
        page.wait_for_function(
            "(arg) => { const n = document.querySelectorAll(arg.selector).length;"
            " return arg.exact ? n === arg.count : n >= arg.count; }",
            arg={"selector": selector, "count": count, "exact": exact}, timeout=timeout)

    def _response_blob(self, mon: dict) -> str:
        chunks = []
        for item in mon["responses"]:
            if item["status"] != 200:
                continue
            if "/trace/" not in item["path"] and "plan-reviews" not in item["path"]:
                continue
            try:
                chunks.append(item["response"].text())
            except Exception as exc:  # pragma: no cover - diagnostic only
                chunks.append(f"__UNREADABLE__:{type(exc).__name__}:{exc}")
        return "\n".join(chunks)

    def _assert_no_leaks(self, mon: dict, page, secrets: tuple[str, ...],
                         *, require_api: bool = True) -> None:
        api_blob = self._response_blob(mon)
        if require_api:
            self.assertTrue(api_blob.strip(), "no captured API response body")
            self.assertNotIn("__UNREADABLE__", api_blob)
        blob = page.content() + "\n" + api_blob
        for secret in secrets:
            self.assertNotIn(secret, blob, f"viewer leaked {secret}")

    @staticmethod
    def _viewer_route(route, no_meta_html: str) -> None:
        if route.request.resource_type == "document":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=no_meta_html)
            return
        route.continue_()

    def _open_flow(self, page, *, role: str = "owner", project: str | None = None,
                   tab: str = "f1-tab-trace") -> None:
        if role != "owner":
            token = self._pair_device(role)
            page.add_init_script(
                "try { localStorage.setItem('synodx_device_token', "
                + json.dumps(token) + "); } catch (err) {}")
            page.context.add_cookies([{
                "name": "synodx_device_token", "value": token, "url": self.base,
            }])
            no_meta_html = re.sub(
                r'<meta name="coop-session-token"[^>]*>', "",
                _opener().open(self.base + "/", timeout=20).read().decode("utf-8"), count=1)
            page.route(self.base + "/**", lambda route: self._viewer_route(route, no_meta_html))
        target = self.base + "/" + (f"?project={project}" if project else "")
        page.goto(target, wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-flow"]')
        page.wait_for_selector('[data-testid="f1-tab-trace"]')
        if tab == "f1-tab-plan":
            page.click('[data-testid="f1-tab-plan"]')
            page.wait_for_selector('[data-testid="f1-plan-list"]')
        else:
            page.wait_for_selector('[data-testid="f1-trace-canvas"]')

    def _click_task(self, page, *, index: int = 0) -> dict:
        item = page.locator('[data-testid="f1-task-item"]').nth(index)
        data = {
            "task_key": item.get_attribute("data-task-key") or "",
            "run_version": item.get_attribute("data-run-version") or "",
        }
        with page.expect_response(
            lambda r: "/api/v1/trace/timeline" in r.url
            and "task_key=" in r.url and r.status == 200
        ):
            item.click()
        page.wait_for_function(
            "(arg) => new URLSearchParams(window.location.search).get('trace_task') === arg.key",
            arg={"key": data["task_key"]})
        return data

    def _select_audit_hit(self, page, *, owner: bool):
        hits = page.locator('[data-testid="f1-span-hit"]')
        target_index = hits.count() - 1
        for index in range(hits.count()):
            text = hits.nth(index).inner_text()
            if (owner and "代码评审" in text) or (not owner and "Item 2" in text):
                target_index = index
                break
        hit = hits.nth(target_index)
        hit.click()
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="visible")
        return hit

    def _metadata_text(self, page) -> str:
        return page.evaluate(
            "() => { const root = document.querySelector('[data-testid=\"f1-span-inspector\"]');"
            " if (!root) return ''; const section = Array.from(root.querySelectorAll('section'))"
            ".find((item) => item.textContent.includes('技术元数据'));"
            " return section ? section.textContent : ''; }")


class FrontendF4PlaywrightE2ETests(
    unittest.TestCase, _F4SandboxServerMixin, _F4BrowserHelpersMixin
):
    @classmethod
    def setUpClass(cls) -> None:
        if sync_playwright is None:
            message = f"playwright is not installed: {_PLAYWRIGHT_IMPORT_ERROR}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls._playwright = sync_playwright().start()
        executable = Path(cls._playwright.chromium.executable_path)
        if not executable.is_file():
            cls._playwright.stop()
            cls._playwright = None
            message = f"chromium browser binary missing: {executable}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls.browser = cls._playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        browser = getattr(cls, "browser", None)
        if browser is not None:
            browser.close()
        playwright = getattr(cls, "_playwright", None)
        if playwright is not None:
            playwright.stop()

    def setUp(self) -> None:
        self._init_sandbox(register_two=True)
        self.base = self._start_server(enable_device_pairing=True, secure_transport=False)

    def tearDown(self) -> None:
        self._cleanup_sandbox()

    def _owner_compact_and_inspector(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, project=_PROJECT_A)
        self._wait_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_count(page, '[data-testid="f1-span-hit"]', 2)
        toggle = page.locator('[data-testid="f4-timeline-compact-toggle"]')
        toggle.wait_for(state="visible")
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')"
            "?.getAttribute('aria-pressed') === 'true'")
        self.assertIn("紧凑时间轴", toggle.inner_text())
        self.assertNotIn("NaN", page.content())
        toggle.click()
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')"
            "?.getAttribute('aria-pressed') === 'false'")
        self.assertIn("线性时间轴", toggle.inner_text())
        self.assertNotIn("NaN", page.content())
        self.assertEqual(page.locator('[data-testid="f1-span-hit"]').count(), 2)
        toggle.click()
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')"
            "?.getAttribute('aria-pressed') === 'true'")
        self.assertIn("紧凑时间轴", toggle.inner_text())
        hit = self._select_audit_hit(page, owner=True)
        self.assertIn("代码评审", hit.inner_text())
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        inspector_box = inspector.bounding_box()
        hit_box = hit.bounding_box()
        self.assertIsNotNone(inspector_box)
        self.assertIsNotNone(hit_box)
        self.assertLess(inspector_box["y"], hit_box["y"])
        text = inspector.inner_text()
        compact = re.sub(r"\s+", "", text)
        self.assertNotIn("只读脱敏", text)
        self.assertIn("来源类型", text)
        self.assertIn("CLI 派发", text)
        self.assertNotIn("cli_dispatch", text)
        self.assertIn("选中池/档位", compact)
        self.assertIn("pool-a/S1旗舰", compact)
        self.assertNotIn("未知/未知", compact)
        meta = re.sub(r"\s+", "", self._metadata_text(page))
        self.assertNotIn("证据引用：只读脱敏", meta)
        self.assertIn("来源类型：CLI派发", meta)
        for key, value in _IDLE_EVIDENCE.items():
            self.assertIn(f"{_EVIDENCE_LABELS[key]}：{value}", meta)
        self._assert_clean(mon)

    def _viewer_redacted_inspector(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, role="viewer", project=_PROJECT_A)
        self._wait_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_count(page, '[data-testid="f1-span-hit"]', 2)
        self._select_audit_hit(page, owner=False)
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        text = inspector.inner_text()
        self.assertGreaterEqual(text.count("只读脱敏"), 2)
        meta = re.sub(r"\s+", "", self._metadata_text(page))
        self.assertIn("原始标识：只读脱敏", meta)
        self.assertIn("证据引用：只读脱敏", meta)
        self.assertNotIn("来源类型", meta)
        self._assert_no_leaks(mon, page, _IDLE_SECRETS)
        self._assert_clean(mon)

    def test_compact_timeline_default_toggle_and_honest_inspector_owner_vs_viewer(self) -> None:
        _prepare_e2e_root(self.root_a)
        _seed_idle_audit_task(self.root_a)
        self._owner_compact_and_inspector()
        self._viewer_redacted_inspector()

    def test_compact_mode_wheel_zoom_on_long_idle_gap_keeps_target_span_visible(self) -> None:
        _prepare_e2e_root(self.root_a)
        _seed_long_idle_task(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_flow(page, project=_PROJECT_A)
        self._wait_count(page, '[data-testid="f1-task-item"]', 1)
        self._click_task(page)
        self._wait_count(page, '[data-testid="f1-span-hit"]', 2)
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f4-timeline-compact-toggle\"]')"
            "?.getAttribute('aria-pressed') === 'true'")
        toggle = page.locator('[data-testid="f4-timeline-compact-toggle"]')
        self.assertIn("紧凑时间轴", toggle.inner_text())
        canvas = page.locator('[data-testid="f1-trace-canvas"]')
        canvas_box = canvas.bounding_box()
        lane = page.locator(
            '[data-testid="f1-track-tree"] [title="开发实现"]').first
        lane_box = lane.bounding_box()
        self.assertIsNotNone(canvas_box)
        self.assertIsNotNone(lane_box)
        target_x = canvas_box["x"] + canvas_box["width"] * 0.5
        target_y = lane_box["y"] + lane_box["height"] / 2
        page.mouse.click(target_x, target_y)
        inspector = page.locator('[data-testid="f1-span-inspector"]')
        inspector.wait_for(state="visible")
        self.assertIn("cli_dispatch:d-exec", inspector.inner_text())
        self.assertEqual(
            inspector.locator("h3").inner_text(), "四态成本与单次任务用量契约")
        page.click('[data-testid="f1-inspector-close"]')
        page.wait_for_selector('[data-testid="f1-span-inspector"]', state="detached")
        page.mouse.move(target_x, target_y)
        page.mouse.wheel(0, -120)
        page.wait_for_timeout(250)
        self.assertNotIn("NaN", page.content())
        page.mouse.click(target_x, target_y)
        inspector.wait_for(state="visible")
        self.assertIn("cli_dispatch:d-exec", inspector.inner_text())
        self.assertEqual(
            inspector.locator("h3").inner_text(), "四态成本与单次任务用量契约")
        self._assert_clean(mon)

    def test_diagnostics_mixed_watched_exec_and_model_labels(self) -> None:
        _prepare_e2e_root(self.root_a)
        now = int(time.time())
        _write_telemetry(self.root_a, [
            {
                "dispatch_id": "d-model", "attempt_index": 1,
                "pool": "pool-seed", "model": "model-seed", "role": "EXEC-E2",
                "ok": True, "project_id": _PROJECT_A, "wp_id": "WP-A",
                "ts": now - 120, "duration_ms": 120,
                "token_usage": {
                    "schema": "runtime-token-usage/1",
                    "usage_source": "runtime_reported",
                    "input_tokens": 100, "cached_input_tokens": 0,
                    "output_tokens": 20, "reasoning_tokens": 0,
                    "total_tokens": 120,
                },
                "cost_estimate": {
                    "schema": "cost-estimate/1",
                    "usage_source": "runtime_reported",
                    "cost_source": "pricing_table", "cost_usd": 0.01,
                },
            },
            {
                "dispatch_id": "w-watched", "attempt_index": 1,
                "source_kind": "watched_exec", "pool": "local-exec",
                "role": "EXEC-E2", "ok": True, "project_id": _PROJECT_A,
                "wp_id": "WP-A", "ts": now - 60, "duration_ms": 80,
            },
        ])
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        page.goto(
            self.base + "/?project=" + _PROJECT_A, wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-settings"]')
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-settings-nav"]')
        page.click('[data-testid="f2-nav-diagnostics"]')
        page.wait_for_selector('[data-testid="f2-diagnostics-panel"]', state="visible")
        kpi = page.locator('[data-testid="f2-diag-kpi-tasks"]')
        kpi.wait_for(state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f2-diag-kpi-tasks\"]')"
            "?.textContent || '').includes('执行成功')")
        kpi_text = kpi.inner_text()
        self.assertIn("任务数与执行状态", kpi_text)
        self.assertIn("执行成功 2 次", kpi_text)
        self.assertIn("模型调用 1 次", kpi_text)
        self.assertNotIn("模型调用成功", kpi_text)
        pool = page.locator('[data-testid="f2-diag-pool-table"]')
        pool.wait_for(state="visible")
        self.assertEqual(
            pool.locator("thead th").all_inner_texts(),
            ["源池", "执行次数", "成功", "失败", "成功率"])
        pool_text = pool.inner_text()
        self.assertIn("local-exec", pool_text)
        self.assertIn("pool-seed", pool_text)
        panel_text = page.locator('[data-testid="f2-diagnostics-panel"]').inner_text()
        self.assertNotIn("模型调用成功", panel_text)
        self._assert_clean(mon)

    def _open_plan_panel(self, page) -> None:
        self._open_flow(page, project=_PROJECT_A, tab="f1-tab-plan")
        page.wait_for_selector(
            f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_V12_ID}"]',
            state="visible")
        self.assertTrue(self._wait_until(
            page, lambda: page.locator('[data-testid="f1-plan-item"]').count() == 2))

    def _assert_plan_family_grouping(self, page) -> None:
        v12 = page.locator(f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_V12_ID}"]')
        blind = page.locator(f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_BLIND_ID}"]')
        v11 = page.locator(f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_V11_ID}"]')
        self.assertTrue(v12.is_visible())
        self.assertTrue(blind.is_visible())
        self.assertEqual(v11.count(), 0)
        toggle = page.locator('[data-testid="f4-plan-show-superseded"]')
        self.assertEqual(toggle.get_attribute("aria-pressed"), "false")
        self.assertIn("显示历史替代版本（1）", toggle.inner_text())
        toggle.click()
        v11.wait_for(state="visible")
        self.assertEqual(toggle.get_attribute("aria-pressed"), "true")
        self.assertIn("隐藏历史替代版本（1）", toggle.inner_text())
        self.assertEqual(page.locator('[data-testid="f1-plan-item"]').count(), 3)
        toggle.click()
        self.assertTrue(self._wait_until(
            page, lambda: page.locator('[data-testid="f1-plan-item"]').count() == 2))
        self.assertEqual(v11.count(), 0)

    def _assert_approved_plan_detail(self, page) -> None:
        page.click(f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_V12_ID}"]')
        detail = page.locator('[data-testid="f1-plan-detail"]')
        self.assertTrue(self._wait_until(
            page, lambda: detail.locator("dl dd").all_inner_texts() == ["3", "0", "3"]))
        self.assertIn(_PLAN_V12_ID, detail.locator("h3").inner_text())
        self.assertEqual(detail.locator("dl dd").all_inner_texts(), ["3", "0", "3"])
        text = detail.inner_text()
        self.assertNotIn("未知", text)
        self.assertNotIn("原始状态：approved", text)
        self.assertNotIn(
            "状态：approved", text.replace("协议状态：approved", ""))
        self.assertIn("状态：已批准", text)
        self.assertIn("R1 评审", text)
        self.assertIn("必需席位", text)
        self.assertEqual(detail.locator("dl dd").all_inner_texts(), ["3", "0", "3"])

    def _assert_blind_plan_isolation(self, page, mon: dict) -> None:
        page.click(f'[data-testid="f1-plan-item"][data-plan-id="{_PLAN_BLIND_ID}"]')
        detail = page.locator('[data-testid="f1-plan-detail"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f1-plan-detail\"]')?.textContent || '')"
            ".includes('盲审 R1 隔离中')")
        text = detail.inner_text()
        self.assertIn("盲审 R1 隔离中", text)
        self.assertIn("封轮前隐藏同轮评审原文", text)
        self.assertIn("当前状态：盲审中", text)
        self.assertIn("R1 进度 1 / 3", text)
        self._assert_no_leaks(mon, page, _BLIND_SECRETS)

    def test_plan_review_family_grouping_active_unsealed_preserved_and_real_counts(self) -> None:
        _prepare_e2e_root(self.root_a)
        _seed_plan_review_fixture(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_plan_panel(page)
        self._assert_plan_family_grouping(page)
        self._assert_approved_plan_detail(page)
        self._assert_blind_plan_isolation(page, mon)
        self._assert_clean(mon)

    def _assert_sidebar_active(self, page, view_id: str) -> dict:
        info = page.evaluate(
            "(id) => { const el = document.querySelector('[data-testid=\"f0-nav-' + id + '\"]');"
            " const buttons = Array.from(document.querySelectorAll('[data-testid^=\"f0-nav-\"]'))"
            ".filter((node) => node.tagName === 'BUTTON');"
            " const inactive = buttons.find((node) => node !== el);"
            " const bar = el ? el.querySelector('span[aria-hidden=\"true\"]') : null;"
            " return { active: el && el.getAttribute('data-nav-active'),"
            " current: el && el.getAttribute('aria-current'),"
            " cls: (el && el.className) || '',"
            " bg: el ? getComputedStyle(el).backgroundColor : '',"
            " otherBg: inactive ? getComputedStyle(inactive).backgroundColor : '',"
            " barWidth: bar ? bar.getBoundingClientRect().width : 0,"
            " barCount: el ? el.querySelectorAll('span[aria-hidden=\"true\"]').length : 0,"
            " currentIds: buttons.filter((node) => node.getAttribute('aria-current') === 'page')"
            ".map((node) => node.getAttribute('data-testid')) }; }",
            view_id)
        self.assertEqual(info["active"], "true")
        self.assertEqual(info["current"], "page")
        self.assertIn("bg-accent/10", info["cls"])
        self.assertIn("font-semibold", info["cls"])
        self.assertEqual(info["barCount"], 1)
        self.assertGreaterEqual(info["barWidth"], 2.5)
        self.assertLessEqual(info["barWidth"], 3.5)
        self.assertNotEqual(info["bg"], info["otherBg"])
        self.assertEqual(info["currentIds"], [f"f0-nav-{view_id}"])
        return info

    def _assert_settings_rail_active(self, page, active_id: str, inactive_id: str) -> dict:
        info = page.evaluate(
            "(arg) => { const read = (id) => document.querySelector('[data-testid=\"f2-nav-' + id + '\"]');"
            " const el = read(arg.active); const other = read(arg.inactive);"
            " const bar = el ? el.querySelector('span[aria-hidden=\"true\"]') : null;"
            " return { current: el && el.getAttribute('aria-current'),"
            " otherCurrent: other && other.getAttribute('aria-current'),"
            " cls: (el && el.className) || '', otherCls: (other && other.className) || '',"
            " bg: el ? getComputedStyle(el).backgroundColor : '',"
            " otherBg: other ? getComputedStyle(other).backgroundColor : '',"
            " barWidth: bar ? bar.getBoundingClientRect().width : 0,"
            " barCount: el ? el.querySelectorAll('span[aria-hidden=\"true\"]').length : 0 }; }",
            {"active": active_id, "inactive": inactive_id})
        self.assertEqual(info["current"], "page")
        self.assertIsNone(info["otherCurrent"])
        self.assertIn("border-accent/40", info["cls"])
        self.assertIn("bg-surface-muted", info["cls"])
        self.assertIn("border-transparent", info["otherCls"])
        self.assertEqual(info["barCount"], 1)
        self.assertGreaterEqual(info["barWidth"], 1.5)
        self.assertLessEqual(info["barWidth"], 2.5)
        self.assertNotEqual(info["bg"], info["otherBg"])
        return info

    def _assert_chip_tier(self, page, active_id: str, inactive_id: str) -> dict:
        info = page.evaluate(
            "(arg) => { const read = (id) => {"
            " const el = document.querySelector('[data-testid=\"' + id + '\"]');"
            " if (!el) return null; const style = getComputedStyle(el);"
            " return { pressed: el.getAttribute('aria-pressed'), cls: el.className || '',"
            " bg: style.backgroundColor, border: style.borderColor,"
            " indicator: el.querySelectorAll('span[aria-hidden=\"true\"]').length }; };"
            " return { active: read(arg.active), inactive: read(arg.inactive) }; }",
            {"active": active_id, "inactive": inactive_id})
        active, inactive = info["active"], info["inactive"]
        self.assertIsNotNone(active, active_id)
        self.assertIsNotNone(inactive, inactive_id)
        self.assertEqual(active["pressed"], "true")
        self.assertEqual(inactive["pressed"], "false")
        self.assertIn("border-foreground/35", active["cls"])
        self.assertIn("bg-surface-muted/80", active["cls"])
        self.assertIn("font-medium", active["cls"])
        self.assertEqual(active["indicator"], 0)
        self.assertEqual(inactive["indicator"], 0)
        self.assertNotEqual(active["bg"], inactive["bg"])
        return active

    def _assert_visible_text_clean(self, page) -> str:
        text = page.evaluate("() => document.body.innerText")
        for token in _RAW_PROTOCOL_ENUMS:
            self.assertNotIn(token, text, f"raw protocol enum leaked: {token}")
        return text

    def _exercise_workbench_view(self, page) -> dict:
        page.goto(self.base + "/?project=" + _PROJECT_A, wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-workbench"]')
        page.wait_for_selector('[data-testid="f3-workbench-kpis"]', state="visible")
        style = self._assert_sidebar_active(page, "workbench")
        text = self._assert_visible_text_clean(page)
        self.assertIn("免费优先 · 权重均衡", text)
        pill = page.locator('[data-testid="f0-scheduler-pill"]')
        self.assertTrue(pill.is_visible())
        self.assertIn("免费优先 · 权重均衡", pill.inner_text())
        return style

    def _exercise_flow_view(self, page) -> None:
        page.click('[data-testid="f0-nav-flow"]')
        page.wait_for_selector('[data-testid="f1-tab-trace"]', state="visible")
        page.wait_for_selector('[data-testid="f1-task-search"]', state="visible")
        self._assert_sidebar_active(page, "flow")
        self._assert_visible_text_clean(page)

    def _exercise_tasks_view(self, page) -> dict:
        page.click('[data-testid="f0-nav-tasks"]')
        page.wait_for_selector('[data-testid="f3-tasks-summary"]', state="visible")
        self._assert_sidebar_active(page, "tasks")
        self._assert_visible_text_clean(page)
        page.click('[data-testid="f3-tab-sessions"]')
        page.wait_for_selector('[data-testid="f3-sessions-panel"]', state="visible")
        page.wait_for_selector('[data-testid="f3-sessions-loaded-count"]', state="visible")
        active = self._assert_chip_tier(page, "f3-bucket-all", "f3-bucket-active")
        page.click('[data-testid="f3-bucket-active"]')
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f3-bucket-active\"]')"
            "?.getAttribute('aria-pressed') === 'true'")
        self._assert_chip_tier(page, "f3-bucket-active", "f3-bucket-all")
        page.click('[data-testid="f3-bucket-all"]')
        self._assert_visible_text_clean(page)
        return active

    def _exercise_settings_view(self, page) -> dict:
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-settings-nav"]', state="visible")
        page.wait_for_selector('[data-testid="f2-strategy-panel"]', state="visible")
        page.wait_for_selector('[data-testid="f2-preset-observe_audit"]', state="visible")
        self._assert_sidebar_active(page, "settings")
        self._assert_visible_text_clean(page)
        rail = self._assert_settings_rail_active(page, "strategy", "pools")
        panel_text = page.locator('[data-testid="f2-strategy-panel"]').inner_text()
        self.assertIn("观察审计预设", panel_text)
        select = page.locator('[data-testid="f2-cost-balance-mode"]')
        self.assertEqual(select.input_value(), "free_first_weighted")
        selected_label = select.evaluate("el => el.options[el.selectedIndex].textContent")
        self.assertEqual(selected_label, "免费优先并按权重均衡")
        page.click('[data-testid="f2-nav-pools"]')
        page.wait_for_selector('[data-testid="f2-pools-panel"]', state="visible")
        self._assert_settings_rail_active(page, "pools", "strategy")
        cooldowns = page.wait_for_selector('[data-testid="f2-cooldowns-bar"]', state="visible")
        self.assertIn("探测失败", cooldowns.inner_text())
        chip = self._assert_chip_tier(page, "f2-pool-filter-all", "f2-pool-filter-enabled")
        self._assert_visible_text_clean(page)
        page.wait_for_timeout(150)
        return {"rail": rail["bg"], "chip": chip["bg"]}

    def test_sitewide_chinese_enum_localization_and_three_tier_selected_states(self) -> None:
        _prepare_e2e_root(self.root_a)
        _seed_localized_config(self.cfg_a, self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        sidebar = self._exercise_workbench_view(page)
        self._exercise_flow_view(page)
        chip = self._exercise_tasks_view(page)
        settings = self._exercise_settings_view(page)
        tier_bgs = {sidebar["bg"], settings["rail"], chip["bg"]}
        self.assertEqual(len(tier_bgs), 3, tier_bgs)
        self._assert_clean(mon)


if __name__ == "__main__":
    unittest.main()
