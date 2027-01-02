"""Evidence-driven continuation of approved features, above the existing package executor."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.dispatch.wave_outcome_barrier import FeatureWaveBarrier, resolve_head_commit
from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
from synodx.orchestration.plan_review import module_authorization as scope
from synodx.orchestration.dispatch import business_dag_helpers as dag
from synodx.orchestration.dispatch.business_dag_helpers import compile_frontier
from synodx.orchestration.pipeline.stage_state import run_feature_steps
from synodx.orchestration.plan_review.review_trigger import (
    inherits_children, parent_anchor, plan_owner_task_id, route_work,
)
from synodx.orchestration.scheduler.feature_lifecycle import ensure_plan_bound_feature, read_feature
from synodx.orchestration.scheduler.owner_intent_gateway import is_project_dispatch_paused
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest, load_effective_config,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file


ROLLING_SCHEMA = "feature-execution/2"


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _text(value):
    return type(value) is str and 0 < len(value.strip()) <= 8192


def _validate_plan(plan):
    fields = {"schema", "plan_id", "plan_sha256", "author_family", "max_workers",
              "max_repairs", "max_rounds", "acceptance_verifier_id"}
    _require(fields <= set(plan) <= (fields | {"task_id"}) and plan["schema"] == ROLLING_SCHEMA, "invalid_rolling_feature")
    for ident in (plan["plan_id"], plan.get("task_id", plan["plan_id"])):
        _require(_text(ident) and len(ident) <= 64 and ident.isascii()
                 and all(c.isalnum() or c in "-_" for c in ident), "invalid_feature_identity")
    authors = plan["author_family"]
    _require(isinstance(authors, list) and authors and all(_text(a) for a in authors),
             "invalid_feature_author")
    _require(_text(plan["acceptance_verifier_id"]), "feature_observer_required")
    for key, lower, upper in (("max_workers", 1, 16), ("max_repairs", 0, 3), ("max_rounds", 1, 64)):
        _require(type(plan[key]) is int and lower <= plan[key] <= upper, "invalid_feature_budget")


def validate_observation(report):
    """Only the project evaluator can assert satisfaction. Unknown evidence cannot open a stage."""
    _require(type(report) is dict and set(report) == {"schema", "satisfied", "facts", "gaps", "blocked"}
             and report["schema"] == "feature-observation/1", "invalid_feature_observation")
    for key in ("facts", "gaps", "blocked"):
        items = report[key]
        _require(isinstance(items, list) and len(items) <= 256 and all(_text(s) for s in items)
                 and len(set(items)) == len(items), "invalid_feature_evidence")
    _require(report["facts"] and report["satisfied"] is (not report["gaps"] and not report["blocked"]),
             "feature_acceptance_unproven")
    return report


def _eligible_paths(root, anchor):
    """Advisory shortlist. Never replaces per-package lineage checks or write claims."""
    if anchor.get("module_grant"):
        return scope.available(root, anchor["module_grant"])
    changed = set()
    for args in (["log", "--format=", "--name-only", "-z", "--no-renames", anchor["base_commit"] + "..HEAD"],
                 ["diff", "--name-only", "-z", "--no-renames", "HEAD"],
                 ["ls-files", "-o", "--exclude-standard", "-z"]):
        raw = subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=runtime_timeout("GIT_WORKTREE"))
        changed.update(item.casefold() for item in raw.decode("utf8").split("\0") if item)
    return sorted(p for p in anchor["write_set"] if p.casefold() not in changed)


class RollingFeature:
    """Persist the observation and one admitted frontier before any write. No speculative tail."""

    def __init__(self, root, plan, dispatch, audit, *, check, observe, propose, assess_rejection=None,
                 resolve_isolation=None):
        _validate_plan(plan)
        self.root, self.plan = Path(root).resolve(), copy.deepcopy(plan)
        self.pid, self.observe, self.propose = plan["plan_id"], observe, propose
        owner_tid = plan_owner_task_id(self.root, self.pid)
        _require(plan.get("task_id", owner_tid) == owner_tid, "task_plan_mismatch")
        self.tid = self.plan["task_id"] = owner_tid
        self.assess_rejection = assess_rejection
        self.resolve_isolation = resolve_isolation
        self.anchor = parent_anchor(self.root, self.pid)
        _require(inherits_children(self.anchor) and self.anchor.get("plan_sha256") == plan["plan_sha256"],
                 "feature_parent_mismatch")
        runtime = resolve_project_runtime_dir(self.root)
        frozen = runtime / "plan-reviews" / self.pid / "frozen-plan.md"
        reject_reparse_chain(frozen)
        data = frozen.read_bytes()
        _require(hashlib.sha256(data).hexdigest() == plan["plan_sha256"], "feature_frozen_plan_drift")
        self.objective = data.decode("utf-8")
        self.base = runtime / "feature-runs" / canonical_digest(self.pid)
        self.grant = self.anchor.get("module_grant")
        self.directory = scope.progress_directory(self.base, self.grant)
        reject_reparse_chain(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "progress.json"
        self.cfg = load_effective_config(self.root)["effective"]
        self.policy = compute_effective_governance_policy_digest(self.cfg)
        self.barrier = FeatureWaveBarrier(self.root, self.directory, plan, self.anchor, dispatch, audit, check)
        self.identity = canonical_digest(dict(plan=plan, project=self.cfg["project_id"],
                                              head=self.grant or self.barrier.head, policy=self.policy))
        self.binding = dict(plan_id=self.pid, plan_sha256=plan["plan_sha256"])

    def _validate_parent(self):
        meta = dict(kind="milestone", task_id=self.tid, stage_id="observation", wp_id="observation",
                    parent_plan_id=self.pid, parent_plan_sha256=self.plan["plan_sha256"],
                    base_commit=self.anchor["base_commit"])
        if self.grant:
            scope.verify_active(self.root, self.cfg, meta, self.grant, self.barrier.head)
            return
        route = route_work(self.root, self.cfg, meta, self.anchor["write_set"])
        _require(route.get("ok") and route["execution_head"] == self.barrier.head,
                 route.get("reason") or route.get("code") or "feature_authorization_missing")

    def _active(self):
        view = read_feature(self.root, task_id=self.tid)
        snap = view.get("snapshot") or {}
        _require(view.get("ok") and snap.get("plan") == self.binding, "feature_binding_changed")
        cfg = load_effective_config(self.root)["effective"]
        _require(cfg.get("mode") == "active" and compute_effective_governance_policy_digest(cfg) == self.policy,
                 "feature_policy_changed")
        _require(resolve_head_commit(self.root) == self.barrier.head, "feature_head_changed")
        if self.grant:
            _require(parent_anchor(self.root, self.pid).get("module_grant") == self.grant, "module_grant_changed")
        return snap.get("state") == "plan_bound" and not is_project_dispatch_paused(self.root)

    def _save(self, status, code):
        self.state.update(status=status, code=code)
        atomic_write_json(self.path, self.state)
        return self.state

    def _load(self):
        if not self.path.exists():
            return dict(schema="rolling-progress/1", identity=self.identity, plan_id=self.pid,
                        status="observing", rounds=[], business_accepted=False)
        state = json.loads(self.path.read_bytes())
        _require(state["identity"] == self.identity and state["schema"] == "rolling-progress/1",
                 "feature_state_identity_mismatch")
        _require(state.get("plan_id") == self.pid and state.get("business_accepted") is False
                 and type(state["rounds"]) is list and len(state["rounds"]) <= self.plan["max_rounds"],
                 "feature_rounds_invalid")
        _require(state["status"] in ("planning", "observing", "executing", "accepted", "paused", "hold"),
                 "feature_state_corrupt")
        if state["status"] == "accepted":
            observation = validate_observation(state["observation"])
            _require(observation["satisfied"] and all(r.get("accepted") is True for r in state["rounds"]),
                     "feature_state_corrupt")
        for number, row in enumerate(state["rounds"], 1):
            _require(row["round"] == number and row["digest"] == canonical_digest(row["packages"]),
                     "feature_frontier_drift")
        return state

    def _accepted(self):
        if self.grant:
            return dag.valid_packages(self)
        accepted = [wp for row in self.state["rounds"] if row.get("accepted") for wp in row["packages"]]
        self.barrier.verify_inputs(accepted)
        for row in self.state["rounds"]:
            if row.get("accepted") and "checkpoints" in row:
                for wp in row["packages"]:
                    proof = self.barrier._load(wp, "accepted")
                    _require(dag.checkpoint_evidence(self.barrier, wp, proof) == row["checkpoints"][wp["wp_id"]],
                             "feature_checkpoint_evidence_changed")
        return [dict(id=wp["wp_id"], paths=wp["declared_write_set"],
                     snapshot=self.barrier._load(wp, "accepted")["anchor"]["working_tree_sha256"])
                for wp in accepted]

    def _snapshot(self):
        if self.grant:
            return canonical_digest([self._accepted(), self.state["invalidated"]])
        return compute_working_tree_anchor(self.root, self.anchor["write_set"])["working_tree_sha256"]

    def _next(self):
        done = self._accepted()
        number = len(self.state["rounds"]) + 1
        context = dict(plan_id=self.pid, plan_sha256=self.plan["plan_sha256"], round=number, accepted=done,
                       verifier_id=self.plan["acceptance_verifier_id"], head=self.barrier.head)
        if self.grant:
            context["invalidated"] = copy.deepcopy(self.state["invalidated"])
        snapshot = self._snapshot()
        report = validate_observation(self.observe(copy.deepcopy(context)))
        _require(snapshot == self._snapshot(), "feature_observation_drift")
        self.state.update(observation=report, observed_snapshot=snapshot)
        if not self._active():
            return self._save("paused", "feature_paused")
        if report["satisfied"]:
            return self._save("accepted", "feature_goal_verified")
        if not report["gaps"]:
            return self._save("hold", "feature_external_blockers")
        if number > self.plan["max_rounds"]:
            return self._save("hold", "feature_round_limit")
        key = canonical_digest({k: sorted(report[k]) for k in ("gaps", "facts", "blocked")})
        if self.state.get("invalidated"):
            key = canonical_digest([key, self.state["invalidated"]])
        if any(row["input"] == key for row in self.state["rounds"]):
            return self._save("hold", "feature_no_progress")
        paths = _eligible_paths(self.root, self.anchor)
        owned = {p for item in done for p in item["paths"]}
        paths = [path for path in paths if path not in owned]
        if not paths and not self.grant:
            return self._save("hold", "feature_no_writable_scope")
        request = dict(context, objective=self.objective, observation=report, slots=self.plan["max_workers"],
                       eligible_paths=paths, verifiers=sorted(self.cfg.get("approved_verifiers", {})))
        if self.grant:
            request.update(modules=self.grant["modules"], grant=canonical_digest(self.grant),
                           reserved_paths=sorted(owned | scope.dirty_paths(self.root)), version=self.grant["version"])
        initial = dag.planning_inputs(self)
        self._save("planning", "feature_planning")
        proposal = self.propose(copy.deepcopy(request))
        _require(snapshot == self._snapshot(), "feature_proposal_stale")
        packages, rejected = compile_frontier(proposal, request, root=self.root, initial=initial)
        self.state["rejected"] = rejected
        if not packages:
            if self.grant and "module_scope_exceeded" in rejected:
                self.state["needs_authorization"] = True
                return self._save("hold", "module_scope_exceeded")
            return self._save("hold", "feature_no_admissible_work")
        self.barrier.preflight(packages, self.cfg)
        self.state["rounds"].append(dict(round=number, input=key, evidence=report, packages=packages,
                                         snapshot=snapshot, digest=canonical_digest(packages), accepted=False))
        self._save("executing", "feature_frontier_bound")
        return None

    def _confirm_isolation(self, wp, revision):
        """Require independent adjudication before a fresh attempt. Never publish quarantined files."""
        if self.resolve_isolation is None or not self._active():
            return False
        record = self.barrier._load(wp, f"execution-{revision}")
        paths = wp["declared_write_set"]
        if (record.get("status") != "worktree_isolated" or record.get("applied") is not False
                or record.get("ok") is not False or record.get("code") != "wave_wp_stop_unproven"
                or record.get("head_commit") != self.barrier.head or not record.get("isolated_lease_id")
                or record.get("applied_paths") != [] or record.get("deleted_paths") != []
                or len(record.get("work_packages", [])) != 1):
            return False
        summary = record["work_packages"][0]
        if (summary.get("wp_id") != wp["wp_id"] or summary.get("ok") is not False
                or summary.get("stop_unproven") is not True or not summary.get("preserved_sandbox_path")
                or sorted(summary["write_set"]) != sorted(paths) or summary.get("applied_paths") != []
                or summary.get("deleted_paths") != []
                or not scope.clean_repair(self.root, self.anchor, paths, _eligible_paths)):
            return False
        anchor = self.barrier._anchor(wp)
        proof = self.resolve_isolation(copy.deepcopy(record), self.barrier._metadata(wp, revision))
        if (not isinstance(proof, dict) or proof.get("qualified_stop_proven") is not True
                or proof.get("released_lease_id") != record["isolated_lease_id"]
                or proof.get("receipt") != canonical_digest(record)
                or proof.get("worktree_path") != summary["preserved_sandbox_path"]
                or not proof.get("attempt_id") or self.barrier._anchor(wp) != anchor):
            return False
        self.barrier._save(wp, f"rejected-{revision}", dict(anchor=anchor, revision=revision,
                           authors=self.plan["author_family"], adjudication=proof))
        self.barrier._save(wp, "feedback", dict(text="前次候选已隔离并独立确认停止。仅从当前基线修订，不读取隔离产物。"))
        return True

    def _repair_rejection(self, wp, revision, code):
        """A trusted project adapter may diagnose a stopped, unpublished attempt. Never import its output."""
        if code == "wave_wp_stop_unproven":
            return self._confirm_isolation(wp, revision)
        if code not in ("ephemeral_worktree_verification_failed", "ephemeral_worktree_writeset_violation",
                        "wave_wp_dispatch_failed"):
            return False
        if self.assess_rejection is None or not self._active():
            return False
        receipt = self.barrier._load(wp, f"execution-{revision}")
        if (receipt.get("status") != "failed" or receipt.get("applied") is not False
                or receipt.get("ok") is not False or receipt.get("code") != code
                or receipt.get("head_commit") != self.barrier.head or receipt.get("applied_paths") != []
                or receipt.get("deleted_paths") != [] or len(receipt.get("work_packages", [])) != 1):
            return False
        summary = receipt["work_packages"][0]
        if code == "wave_wp_dispatch_failed" and (
                summary.get("execution_error") != "timeout" or not summary.get("dispatch_id")
                or summary.get("dispatch_status") != "dispatched"):
            return False
        if (summary.get("qualified_stop_proven") is not True or summary.get("ok") is not False
                or summary.get("stop_unproven") or summary.get("code") != code
                or summary.get("wp_id") != wp["wp_id"] or summary.get("applied_paths") != []
                or summary.get("deleted_paths") != [] or sorted(summary["write_set"]) != sorted(wp["declared_write_set"])
                or summary["review_route"]["review_metadata"] != self.barrier._metadata(wp, revision)):
            return False
        if not scope.clean_repair(self.root, self.anchor, wp["declared_write_set"], _eligible_paths):
            return False
        issue = self.assess_rejection(copy.deepcopy(summary))
        if not _text(issue):
            return False
        authors = self.barrier._authors(summary, self.plan["author_family"])
        proof = dict(anchor=self.barrier._anchor(wp), revision=revision, authors=authors,
                     receipt=canonical_digest(receipt), reason=code)
        self.barrier._save(wp, f"rejected-{revision}", proof)
        self.barrier._save(wp, "feedback", dict(text=issue))
        return True

    def _execute(self, row):
        packages = row["packages"]
        self._accepted()
        self.barrier.preflight(packages, self.cfg)
        path = self.directory / f"steps-{row['round']}.json"
        reject_reparse_chain(path)
        reject_reparse_chain(path.with_name(path.name + ".lock"))
        fresh = not path.exists() or (row.get("steps") and all(
            entry.get("status") == "pending" for entry in row["steps"].values()))
        if self.grant:
            dag.verify_pending_inputs(self, packages, check_before=fresh)
        elif fresh:
            _require(row.get("snapshot") == self._snapshot(), "feature_proposal_stale")
        if self.state["status"] != "executing":
            self._save("executing", "feature_frontier_resumed")
        from synodx.orchestration.pipeline.frontier_review import review_frontier
        from synodx.policy.plan_review.plan_shortage import COST_GUARDED_TIER_POLICIES
        policy = self.cfg.get("routine_package_review_policy") or {}
        guarded = (policy.get("prevent_routine_s1_spillover") is True
                   or policy.get("l1_tier_policy") in COST_GUARDED_TIER_POLICIES
                   or policy.get("l2_tier_policy") in COST_GUARDED_TIER_POLICIES)
        batch = policy.get("enabled") is True and policy.get("milestone_enabled") is True and guarded
        result = run_feature_steps(
            packages, path=path, identity=canonical_digest([self.identity, row["round"], row["digest"]]),
            max_workers=self.plan["max_workers"], max_repairs=self.plan["max_repairs"],
            invoke=self.barrier.invoke, can_start=self._active, can_recheck=self.barrier.can_recheck,
            repair_rejection=self._repair_rejection,
            review_batch=(lambda items: review_frontier(self, items)) if batch else None,
            resume_batch=lambda items: review_frontier(self, items, recovering=True),
            missing_review=self.barrier.missing_review,
            reviewed_repair=lambda wp, rev, code: scope.reconcile_reviewed_repair(self.barrier, wp, rev, code),
        )
        row["steps"] = result["steps"]
        if result["status"] != "accepted":
            return self._save(result["status"], "feature_frontier_" + result["status"])
        self.barrier.verify_inputs(packages)
        if self.grant:
            dag.verify_pending_inputs(self, packages)
        if self.grant or batch:
            dag.seal_checkpoints(self.barrier, row)
        row["accepted"] = True
        self._save("observing", "feature_frontier_accepted")
        return None

    def run(self):
        legacy = self.base / "progress.json"
        for path in (legacy, self.path):
            reject_reparse_chain(path)
            reject_reparse_chain(path.with_name(path.name + ".lock"))
        with locked_file(legacy, timeout_sec=2, lock_error_factory=lambda: TimeoutError("feature_busy")):
            if legacy.exists():
                _require(json.loads(legacy.read_bytes()).get("status") == "accepted", "feature_in_use")
            self._validate_parent()
            if self.grant:
                scope.require_predecessor_closed(self.directory)
            self.state = self._load()
            if self.state["status"] == "planning":
                return self._save("hold", "feature_planner_interrupted")
            if self.state["status"] == "hold" and (self.state.get("code") in (
                    "feature_external_blockers", "feature_frontier_hold")
                    or (not self.state["rounds"] and ("observation" not in self.state or
                        ((self.directory / "plan-1.receipt").is_file() and
                         self.state["code"] != "feature_planner_interrupted")))):
                self.state["status"] = "observing"
            if self.state["status"] == "hold":
                self._accepted()
                return self.state
            if self.state["status"] == "accepted":
                retained = self._accepted()
                matches = self.state.get("observed_snapshot") == self._snapshot()
                if not self.grant:
                    _require(matches, "feature_completion_drift")
                    return self.state
                if retained and matches:
                    return self.state
                self._save("observing", "feature_revalidate_goal")
            ensure_plan_bound_feature(self.root, self.tid, self.binding, allow_evolve=self.tid != self.pid)
            try:
                while self._active():
                    self._validate_parent()
                    rounds = self.state["rounds"]
                    if not rounds or rounds[-1]["accepted"]:
                        result = self._next()
                        if result is not None:
                            return result
                    result = self._execute(rounds[-1])
                    if result is not None:
                        return result
                return self._save("paused", "feature_paused")
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                return self._save("hold", str(exc)[:200] or type(exc).__name__)
