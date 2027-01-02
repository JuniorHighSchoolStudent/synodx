"""Layer 6: Closed-schema stdio MCP tool for 2-round cross-family plan review (`coop_review_plan`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.cli.dispatch_review_metadata import review_metadata_schema
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.orchestration.plan_review.plan_review_recovery import blocked_review, review_is_running
from synodx.orchestration.plan_review.plan_cross_review_engine_helpers import _derive_plan_id, _normalize_authors
from synodx.orchestration.plan_review.plan_review_primitives import _confine_project_output_path
from synodx.telemetry.watchdog.watchdog_runtime_telemetry_helpers import is_pid_alive
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path, run_automated_plan_cross_review
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none

_REVIEW_PLAN_KEYS = frozenset({
    "review_metadata", "task_id", "stage_id", "action", "wait_seconds",
    "project_root", "project_id", "author_family", "plan_markdown", "plan_file",
    "plan_id", "base_commit", "goal_digest", "acceptance_criteria", "non_goals",
    "write_set", "external_priors", "require_external_priors",
    "cross_review_mode", "review_scope", "supersedes", "audit_roles",
    "probe_budget", "refresh_stale", "receipt_output",
})


def build_coop_review_plan_schema(schema_builder) -> dict:
    text = {"type": "string"}
    strings = {"type": "array", "items": text}
    flag = {"type": "boolean"}
    return schema_builder(
        {
            "action": {"type": "string", "enum": ["run", "status", "resume"],
                       "description": "Poll by plan_id, or resume with the original request and plan_id."},
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 240,
                             "description": "Maximum foreground wait. Zero returns the plan_id immediately."},
            "review_metadata": review_metadata_schema(),
            "task_id": text,
            "stage_id": text,
            "author_family": {"type": ["string", "array"], "items": text},
            "plan_markdown": text,
            "plan_file": text,
            "plan_id": text,
            "base_commit": text,
            "goal_digest": text,
            "acceptance_criteria": strings,
            "non_goals": strings,
            "write_set": strings,
            "external_priors": {"type": ["object", "array"]},
            "require_external_priors": flag,
            "cross_review_mode": {"type": "string", "enum": ["always", "on_disagreement"]},
            "review_scope": {"type": "string", "enum": ["major", "milestone", "routine"]},
            "supersedes": text,
            "audit_roles": strings,
            "probe_budget": {"type": "integer"},
            "refresh_stale": flag,
            "receipt_output": text,
        },
        ("author_family",),
    )


def _execute(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    """Execute 2-round (Blind R1 + Cross-Review R2) cross-family plan dual-review via MCP."""
    unknown = sorted(str(k) for k in args.keys() if k not in _REVIEW_PLAN_KEYS)
    if unknown:
        raise PlanCrossReviewEngineError("unknown_mcp_argument", ",".join(unknown))
    req_priors = args.get("require_external_priors", True)
    if not isinstance(req_priors, bool):
        raise PlanCrossReviewEngineError("invalid_require_external_priors")
    refresh = args.get("refresh_stale", False)
    if not isinstance(refresh, bool):
        raise PlanCrossReviewEngineError("invalid_refresh_stale")
    raw_mode = args.get("cross_review_mode")
    mode = raw_mode.strip() if isinstance(raw_mode, str) and raw_mode.strip() else None
    root = Path(project_root).resolve()
    raw_scope = args.get("review_scope")
    if isinstance(raw_scope, str) and raw_scope.strip():
        review_scope = raw_scope.strip()
    elif args.get("review_metadata") is None:
        from synodx.policy.config.layered_config_manager import load_effective_config
        from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope
        eff = load_effective_config(root, global_config_path=global_path, project_config_path=project_path)["effective"]
        ws_arg = args.get("write_set")
        if isinstance(ws_arg, (list, tuple)) and ws_arg:
            review_scope = resolve_minimum_required_review_scope(
                eff, ws_arg, core_gate_files=CORE_GATE_FILES, project_root=root,
            )["effective_scope"]
        elif isinstance(args.get("supersedes"), str) and args["supersedes"].strip():
            led_p = default_plan_review_ledger_path(root)
            prior = load_plan_review_ledger(led_p)["plans"].get(args["supersedes"].strip()) if led_p.is_file() else None
            review_scope = str((prior or {}).get("review_scope") or "major")
        else:
            review_scope = "major"
    else:
        review_scope = "major"
    rec_out = None
    if args.get("receipt_output") is not None:
        if not isinstance(args["receipt_output"], str) or not args["receipt_output"].strip():
            raise PlanCrossReviewEngineError("invalid_receipt_path")
        raw_rec = Path(args["receipt_output"].strip())
        rec_out = raw_rec if raw_rec.is_absolute() else (root / raw_rec)
    return run_automated_plan_cross_review(
        root,
        author_family=args.get("author_family"),
        review_metadata=None if args.get("action") == "resume" else args.get("review_metadata"),
        task_id=args.get("task_id"),
        plan_markdown=args.get("plan_markdown"),
        plan_file=args.get("plan_file"),
        plan_id=args.get("plan_id"), resume=args.get("action") == "resume",
        base_commit=args.get("base_commit"),
        goal_digest=args.get("goal_digest"),
        acceptance_criteria=args.get("acceptance_criteria"),
        non_goals=args.get("non_goals"),
        write_set=args.get("write_set"),
        external_priors=args.get("external_priors"),
        require_external_priors=req_priors,
        cross_review_mode=mode,
        review_scope=review_scope,
        core_gate_files=CORE_GATE_FILES,
        supersedes=args.get("supersedes"),
        audit_roles=args.get("audit_roles"),
        probe_budget=args.get("probe_budget"),
        refresh_stale=refresh,
        receipt_output=rec_out,
        global_config_path=global_path,
        project_config_path=project_path,
    )


def _job_path(root, pid):
    folder = resolve_project_runtime_dir(root) / "plan-reviews" / pid
    return _confine_project_output_path(root, folder / "mcp-job.json", "invalid_plan_artifact_dir")


def _worker():
    payload = json.load(sys.stdin.buffer)
    root, args = Path(payload["root"]), payload["args"]
    path = _job_path(root, args["plan_id"])
    job = json.loads(path.read_bytes())
    if job["ticket"] != payload["ticket"]:
        return
    try:
        result = _execute(root, Path(payload["global"]) if payload["global"] else None,
                          Path(payload["project"]) if payload["project"] else None, args)
    except Exception as exc:
        result = {"plan_id": args["plan_id"], "state": "failed", "ok": False, "approved": False,
                  "_mcp_is_error": True, "code": getattr(exc, "code", type(exc).__name__), "error": str(exc)}
        if result["code"] in ("cross_review_seat_replacement_unavailable", "resume_roster_unavailable"):
            result = blocked_review(args["plan_id"], default_plan_review_ledger_path(root), result["code"])
        elif args.get("action") == "resume" and result["code"] == "insufficient_cross_family_plan_review_pool":
            ledger = default_plan_review_ledger_path(root)
            record = load_plan_review_ledger(ledger)["plans"].get(args["plan_id"])
            if record and sorted(record["tainted_families"]) == _normalize_authors(args.get("author_family")):
                result = blocked_review(args["plan_id"], ledger, result["code"])
    atomic_write_json(path, {**job, "result": result})


def _pinned_command(*args):
    """Keep detached children on this installation without relying on the cwd or PYTHONPATH."""
    bootstrap = (
        "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
        "runpy.run_module('synodx.interfaces.remote.mcp_plan_review_tools',run_name='__main__')"
    )
    return [sys.executable, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[3]), *args]


def _start(root, args, global_path, project_path, path, job):
    seam = require_replay_seam_or_none("io.worker.mcp_plan_review")
    if seam is not None:
        seam.deny_subprocess_worker("io.worker.mcp_plan_review._start")
    data = json.dumps({"root": str(root), "args": args, "ticket": job["ticket"],
                       "global": str(global_path) if global_path else None,
                       "project": str(project_path) if project_path else None}).encode()
    # Keep stdio independent of the server. The worker can outlive a disconnected client.
    proc = subprocess.Popen(
        _pinned_command(), cwd=Path(sys.executable).parent, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        atomic_write_json(path, {**job, "pid": proc.pid})
        with proc.stdin:
            proc.stdin.write(data)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc


def _status(root, path, pid, authors):
    job = json.loads(path.read_bytes()) if path.exists() else {}
    if job and job["authors"] != authors:
        raise PlanCrossReviewEngineError("plan_author_mismatch")
    if job.get("result"):
        return job["result"]
    ledger_path = default_plan_review_ledger_path(root)
    plan = load_plan_review_ledger(ledger_path)["plans"].get(pid) if ledger_path.exists() else None
    if not job and not plan:
        raise PlanCrossReviewEngineError("plan_not_found")
    status = {"plan_id": pid, "state": "running" if job else plan["state"], "approved": False, "ok": False}
    if job and not is_pid_alive(job["pid"]):
        latest = json.loads(path.read_bytes())
        if latest.get("result"):
            return latest["result"]
        status.update(state="failed", code="plan_review_worker_exited", recoverable=False)
    if plan:
        if sorted(plan["tainted_families"]) != authors:
            raise PlanCrossReviewEngineError("plan_author_mismatch")
        if (not job or status["state"] == "failed") and plan["state"] in ("r1_blind", "r2_cross"):
            if review_is_running(root, pid):
                status = {"plan_id": pid, "state": "running", "approved": False, "ok": False}
            else:
                status = blocked_review(pid, ledger_path, "plan_review_worker_exited")
        status.update(phase=plan["state"], r1_count=len(plan["r1_submissions"]),
                      r2_count=len(plan["r2_submissions"]), required_count=len(plan["required_seats"]))
    return status


def tool_review_plan(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    unknown = sorted(str(k) for k in args if k not in _REVIEW_PLAN_KEYS)
    if unknown:
        raise PlanCrossReviewEngineError("unknown_mcp_argument", ",".join(unknown))
    root = Path(project_root).resolve()
    authors = _normalize_authors(args.get("author_family"))
    action = args.get("action", "run")
    wait = args.get("wait_seconds", 180)
    if type(wait) is not int or not 0 <= wait <= 240 or action not in ("run", "status", "resume"):
        raise PlanCrossReviewEngineError("invalid_review_action_or_wait")
    raw_id = args.get("plan_id", "plan-" + uuid.uuid4().hex if action == "run" else None)
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise PlanCrossReviewEngineError("invalid_plan_id")
    pid = _derive_plan_id(raw_id, "", 0)
    path = _job_path(root, pid)
    if action == "status":
        return _status(root, path, pid, authors)
    if (action == "run" and "review_metadata" not in args and not args.get("supersedes")
            and args.get("review_scope") not in ("routine", "milestone")):
        from synodx.orchestration.plan_review.review_trigger import missing_review_metadata
        return missing_review_metadata()
    if "review_metadata" in args:
        meta = args["review_metadata"]
        if not isinstance(meta, Mapping):
            raise PlanCrossReviewEngineError("invalid_review_metadata")
        if action == "run" and meta.get("kind") != "architecture_change":
            return _execute(root, global_path, project_path, args)
    args = {**args, "plan_id": pid}
    identity = canonical_digest({k: v for k, v in args.items() if k not in ("action", "wait_seconds")})
    with locked_file(path, timeout_sec=2, lock_error_factory=lambda: PlanCrossReviewEngineError("plan_review_busy")):
        if path.exists():
            old = json.loads(path.read_bytes())
            if old["authors"] != authors or old["identity"] != identity:
                raise PlanCrossReviewEngineError("plan_request_mismatch")
            current = _status(root, path, pid, authors)
            if action == "run" or current["state"] == "running":
                return current
            if current.get("state") not in ("blocked", "failed"):
                raise PlanCrossReviewEngineError("resume_plan_not_pending")
        job = {"authors": authors, "ticket": uuid.uuid4().hex, "identity": identity}
        proc = _start(root, args, global_path, project_path, path, job)
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        from threading import Thread
        Thread(target=proc.wait, daemon=True).start()
    return _status(root, path, pid, authors)



def _feature_action(root, action, args):
    seam = require_replay_seam_or_none("io.worker.mcp_plan_review")
    if seam is not None:
        seam.deny_subprocess_worker("io.worker.mcp_plan_review._feature_action")
    # MCP tools temporarily own stdout. Give each concurrent call a separate process.
    command = _pinned_command("--package-action", action, str(root))
    proc = subprocess.run(command, cwd=Path(sys.executable).parent,
                          input=json.dumps(args).encode(), capture_output=True, check=True)
    return json.loads(proc.stdout)


def _feature_main():
    import argparse
    from synodx.interfaces.cli.feature_planning import feature_progress_path
    from synodx.runtime.paths import reject_reparse_chain

    parser = argparse.ArgumentParser(description="Run a confirmed feature using the local Scheduler")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--execute-approved", type=Path, required=True)
    parser.add_argument("--foreground", action="store_true")
    opts = parser.parse_args()
    root = opts.project.resolve(strict=True)
    plan = json.loads(opts.execute_approved.read_bytes())
    directory = feature_progress_path(root, plan).parent
    reject_reparse_chain(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if opts.foreground:
        return _run_confirmed(root, plan, wait_for_resume=False)

    # Pass immutable input by pipe. No live Desktop connection or mutable source path is needed.
    output = directory / ("worker-" + uuid.uuid4().hex + ".log")
    with output.open("xb") as log:
        proc = subprocess.Popen(
            _pinned_command("--feature-worker", str(root)),
            cwd=Path(sys.executable).parent, stdin=subprocess.PIPE, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with proc.stdin:
            proc.stdin.write(json.dumps(plan).encode())
    print(json.dumps(dict(status="submitted", pid=proc.pid, log=str(output),
                          progress=str(directory / "progress.json"))))
    return 0


def _package_hygiene(root, package):
    """Apply configured deterministic document gates only to this package's output."""
    from synodx.interfaces.governance.verification_helpers import (
        _hygiene_audit, discover_default_doc_governance_policy_path,
    )
    selected = set(package["declared_write_set"])
    if not any(name.lower().endswith(".md") for name in selected):
        return None
    path = discover_default_doc_governance_policy_path(root)
    if path is None:
        return None
    result, policy = _hygiene_audit(root, path)
    if policy is None:
        raise ValueError("feature_doc_policy_invalid")
    issues = [item for item in result["violations"] if item.get("path") in selected]
    if issues:
        return ("修复项目文档门禁失败。保持功能与必要约束，压缩重复文字，实测最终 UTF-8 字节数。"
                + json.dumps(issues[:8], ensure_ascii=False))
    return None


def _run_confirmed(root, plan, *, wait_for_resume):
    from synodx.interfaces.cli.feature_planning import draft_frontier, project_observation
    from synodx.orchestration.dispatch.work_dispatch_registration import run_approved_feature
    from synodx.orchestration.plan_review.review_trigger import plan_owner_task_id
    from synodx.orchestration.scheduler.feature_lifecycle import read_feature
    from synodx.orchestration.scheduler.owner_intent_gateway import is_project_dispatch_paused

    tid = plan.get("task_id") or plan_owner_task_id(root, plan["plan_id"])
    while True:
        result = run_approved_feature(root, plan,
                                      lambda args: _feature_action(root, "execute", args),
                                      lambda args: _feature_action(root, "review", args),
                                      check=lambda package: _package_hygiene(root, package),
                                      observe=lambda request: project_observation(root, request),
                                      propose=lambda request: draft_frontier(root, request))
        print(json.dumps(result, ensure_ascii=True), flush=True)
        if result["status"] != "paused" or not wait_for_resume:
            return 0 if result["status"] == "accepted" else 1
        while True:
            current = read_feature(root, task_id=tid)
            state = (current.get("snapshot") or {}).get("state")
            if state == "plan_bound" and not is_project_dispatch_paused(root):
                break
            if state not in ("paused", "plan_bound"):
                return 1
            time.sleep(2)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--package-action"]:
        from synodx.interfaces.remote.mcp_orchestration_tools import tool_dispatch_wave, tool_review_working_tree
        handler = {"execute": tool_dispatch_wave, "review": tool_review_working_tree}[sys.argv[2]]
        print(json.dumps(handler(Path(sys.argv[3]), None, None, json.load(sys.stdin.buffer))))
    elif sys.argv[1:2] == ["--feature-worker"]:
        sys.exit(_run_confirmed(Path(sys.argv[2]), json.load(sys.stdin.buffer), wait_for_resume=True))
    elif len(sys.argv) > 1:
        sys.exit(_feature_main())
    else:
        _worker()
