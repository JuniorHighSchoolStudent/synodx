"""Layer 6: wave dispatch supervision session and read-only S3/S2 model adapters."""
from __future__ import annotations
import json
import math
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, effective_entry, match_executor_profile,
    resolve_entry_for_mode, validate_executor_model_identity, validate_readonly_tool_access)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.working_tree_diff import resolve_head_commit
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns, load_project_known_quota, load_project_pool_deficits
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.plan_review.automated_plan_review_seats import (
    _discover_models_for_plan_review, _load_executors_with_fallback)
from synodx.orchestration.scheduler.dispatch_supervision import supervise_event
from synodx.policy.config.model_selection_config_helper import build_selection_policy_from_effective_config
from synodx.policy.quorum import dispatch_supervision as rules
from synodx.policy.routing.selection_audit_and_roles import resolve_audit_capability_requirement
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy
from synodx.runtime.evidence.capability_evidence_tiers import (
    normalize_capability_tier, resolve_item_taxonomy_version)
from synodx.runtime.io_primitives import canonical_digest, canonical_json, sha256_text
_SCHEMA = "wave-dispatch-supervision/1"
_ACTIONS = frozenset({"clear", "pause", "escalate", "reselect"})
_TIERS = ("tier_s3", "tier_s2")
_KNOWN_REASONS = rules.HOLD_REASONS | rules.SUSPECT_REASONS | rules.UNKNOWN_REASONS | frozenset({"rule_suspect", "rule_hold", "rule_unknown"})
_DEFAULT_FACTS = {"dispatched": False, "dispatch_id": None, "expected_model": "unknown",
                  "actual_model": "unknown", "qualified_stop_proven": False, "execution_ok": False,
                  "verified": False, "duplicate": False, "budget_exhausted": False,
                  "free_skipped_unexplained": False}


def _row_tier(row) -> str | None:
    if not isinstance(row, Mapping):
        return None
    try:
        version = resolve_item_taxonomy_version(row, default=2)
        return normalize_capability_tier(row.get("capability_tier") or row.get("tier"), taxonomy_version=version)
    except (TypeError, ValueError):
        return None

def _no_tool_view(entry) -> dict | None:
    if not isinstance(entry, Mapping):
        return None
    try:
        view = resolve_entry_for_mode(entry, "ask")
        if not isinstance(view, Mapping) or view.get("declared_readonly") is not True:
            return None
        return view if validate_readonly_tool_access(view) == "none" else None
    except (DispatchProfileError, ValueError, TypeError):
        return None

def _assignment_from_selection(selection) -> dict | None:
    if not isinstance(selection, Mapping) or selection.get("ok") is not True:
        return None
    allocation = selection.get("allocation") if isinstance(selection.get("allocation"), Mapping) else {}
    assignments = allocation.get("audit_assignments") if isinstance(allocation.get("audit_assignments"), Mapping) else {}
    row = next((item for item in (selection.get("audit_seats") or ())
                if isinstance(item, Mapping) and item.get("role") == "MONITOR"), None)
    source = assignments.get("MONITOR") if isinstance(assignments.get("MONITOR"), Mapping) else row
    if not isinstance(source, Mapping):
        return None
    pool = source.get("backend_pool_id") or source.get("pool") or (row or {}).get("pool")
    model = source.get("model_id") or source.get("model") or (row or {}).get("model")
    if not (isinstance(pool, str) and pool.strip() and isinstance(model, str) and model.strip()):
        return None
    if isinstance(row, Mapping) and (
            row.get("backend_pool_id") not in (None, pool) or row.get("pool") not in (None, pool)
            or row.get("model_id") not in (None, model) or row.get("model") not in (None, model)):
        return None
    return {"pool": pool.strip(), "model": model.strip(),
            "credit_multiplier": source.get("credit_multiplier", (row or {}).get("credit_multiplier")),
            "tier": (source.get("tier") or source.get("capability_tier")
                     or (row or {}).get("tier") or (row or {}).get("capability_tier"))}

def _resolve_tier_seat(root, effective, policy, *, tier: str, now_ts: int, global_config_path):
    try:
        scanned = _discover_models_for_plan_review(root, effective, global_config_path=global_config_path)
        tier_models = [row for row in (scanned or ()) if _row_tier(row) == tier]
        executors = [dict(entry) for entry in (_load_executors_with_fallback(
            root, global_config_path=global_config_path) or ()) if _no_tool_view(entry) is not None]
        if not tier_models or not executors:
            return None
        evidence_policy = resolve_evidence_policy(effective)
        requirements = {"MONITOR": resolve_audit_capability_requirement(
            "MONITOR", audit_purpose="general", audit_policy=effective.get("audit_capability_policy"))}
        sel_policy = {
            **build_selection_policy_from_effective_config(dict(effective)),
            "cost_balance_mode": "cost_first", "ranking_preference": "cost_first"}
        selection = select_seats(
            root, models=tier_models, selection_policy=sel_policy,
            executors=executors, exec_roles=(), audit_roles=("MONITOR",), author_families=(),
            now_ts=now_ts, refresh_stale=False, evidence_policy=evidence_policy,
            active_cooldowns=load_project_active_cooldowns(root, now_ts=now_ts),
            quota_evidence=load_project_known_quota(root, include_credit_metadata=True, include_quota_origin=True),
            model_credit_multipliers=effective.get("model_credit_multipliers"),
            max_credit_multiplier=policy["max_credit_multiplier"],
            pool_concurrency_limits=effective.get("pool_concurrency_limits") or None,
            prior_audit_deficits=load_project_pool_deficits(root, kind="audit"),
            online_calibration_policy=effective.get("online_calibration_policy"),
            pool_coverage_probe=False, ondemand_probe=False, eager_background_probe=False,
            probe_budget=0, advisory_seats_enabled=False, audit_role_requirements=requirements,
            required_tool_access="any", advisory_required_tool_access="any", audit_purpose="general")
    except Exception:
        return None
    selected = _assignment_from_selection(selection)
    if selected is None:
        return None
    matching = next((row for row in tier_models if (
        str(row.get("pool") or row.get("backend_pool_id") or "").strip(),
        str(row.get("model_id") or row.get("model") or "").strip()) == (
        selected["pool"], selected["model"])), None)
    if matching is None or (selected["tier"] is not None
                            and _row_tier({"capability_tier": selected["tier"]}) not in (None, tier)):
        return None
    cost_row = selected if selected.get("credit_multiplier") is not None else matching
    raw_cost = cost_row.get("credit_multiplier") if isinstance(cost_row, Mapping) else None
    if (type(raw_cost) not in (int, float) or not math.isfinite(raw_cost) or raw_cost < 0
            or (not policy["allow_paid"] and float(raw_cost) != 0.0)
            or float(raw_cost) > float(policy["max_credit_multiplier"])):
        return None
    view = _no_tool_view(match_executor_profile(executors, selected["pool"], selected["model"], mode="ask"))
    if view is None:
        return None
    try:
        validate_executor_model_identity(view, selected["model"])
        runnable, capability = effective_entry(view)
    except (DispatchProfileError, ValueError):
        return None
    if capability.get("status") == "unsupported":
        return None
    runnable = {**runnable, "mode": "ask", "resolved_model": selected["model"], "model_id": selected["model"]}
    return {"runnable": runnable, "pool": selected["pool"], "model": selected["model"],
            "tier": tier, "credit_multiplier": float(raw_cost),
            "cost_balance_mode": sel_policy.get("cost_balance_mode"), "evidence_policy": evidence_policy}

def _render_supervision_prompt(payload) -> str:
    safe = {}
    if isinstance(payload, Mapping):
        if payload.get("tier") in _TIERS:
            safe["tier"] = payload["tier"]
        if payload.get("kind") in ("ready", "result"):
            safe["kind"] = payload["kind"]
        raw_reasons = payload.get("reasons")
        if isinstance(raw_reasons, (list, tuple)):
            safe["reasons"] = [r for r in raw_reasons if isinstance(r, str) and r in _KNOWN_REASONS][:16]
    return ("SYNODX_DISPATCH_SUPERVISION\n"
            "Return only one JSON object with action clear|pause|escalate|reselect.\n"
            "Use no tools and do not read files.\n"
            "payload=" + canonical_json(safe))

def _parse_supervision_reply(reply) -> dict | None:
    if not isinstance(reply, str) or not reply.strip():
        return None
    text = reply.strip()
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return None
    action = doc.get("action") if isinstance(doc, dict) and set(doc) == {"action"} else None
    return {"action": action} if isinstance(action, str) and action in _ACTIONS else None

def _build_invoke(root, adapters: Mapping, *, wave_id=None, project_id=None, task_id=None):
    def invoke(tier: str, sanitized):
        seat = adapters.get(tier) if isinstance(adapters, Mapping) else None
        if not isinstance(seat, Mapping):
            return None
        started_ms = int(time.time() * 1000)
        outcome = run_declarative_executor(
            seat["runnable"], _render_supervision_prompt(sanitized), root,
            evidence_policy=seat.get("evidence_policy"))
        from synodx.storage.analytics.analytics_task_cost import record_supervision_call_telemetry
        record_supervision_call_telemetry(
            root, seat=seat, tier=tier, outcome=outcome, started_ms=started_ms,
            finished_ms=int(time.time() * 1000), wave_id=wave_id,
            project_id=project_id, task_id=task_id)
        if (not isinstance(outcome, Mapping) or outcome.get("error_code")
                or outcome.get("timed_out") or outcome.get("killed_tree")):
            return None
        if outcome.get("ok") is False or outcome.get("exit_code") not in (None, 0):
            return None
        observed = outcome.get("observed_model_id")
        if not isinstance(observed, str) or observed.strip() != seat["model"]:
            return None
        return _parse_supervision_reply(outcome.get("reply_text"))
    return invoke
class WaveDispatchSupervision:

    def __init__(self, root, effective, work_packages, *, approval=None, global_config_path=None, now_ts=None, task_id=None):
        self.root = Path(root).resolve()
        self.effective = dict(effective) if isinstance(effective, Mapping) else {}
        self.policy = rules.resolve_supervision_policy(self.effective)
        self.task_id = task_id if isinstance(task_id, str) and task_id.strip() else None
        self.expected = [
            {"wp_id": str(wp.get("wp_id")),
             "write_set": sorted(str(p) for p in (wp.get("declared_write_set") or ()))}
            for wp in (work_packages or ()) if isinstance(wp, Mapping)]
        self.started_at = int(time.time() if now_ts is None else now_ts)
        self.global_config_path = global_config_path
        self.wave_id = canonical_digest({
            "project": self.effective.get("project_id"), "base": resolve_head_commit(self.root),
            "approval": approval, "packages": sorted(self.expected, key=lambda wp: wp["wp_id"]),
        })
        self.evidence = None
        self._facts, self._lock = {}, threading.Lock()
        self._invoke, self._adapter_failed = None, False

    def record_receipt(self, wp_id: str, receipt, code: int) -> None:
        facts = rules.receipt_facts(receipt, code)
        with self._lock:
            if wp_id in self._facts:
                facts["duplicate"] = True
            self._facts[wp_id] = facts

    def pre_harvest_check(self, summaries) -> dict:
        result = self._check(summaries)
        self.evidence = result["evidence"]
        return result


    def _check(self, summaries) -> dict:
        found, _seen = self._reconcile(summaries)
        finished = int(time.time())
        reasons = _reconciliation_reasons(found)
        if reasons:
            return self._hold(found, reasons, finished)
        if self.policy is None:
            return self._hold(found, ["policy_invalid"], finished)
        work = self._evaluate_packages(found)
        statuses = {entry["status"] for entry in work}
        status = "hold" if "hold" in statuses else ("uncovered" if "uncovered" in statuses else "clear")
        reasons = list(dict.fromkeys(reason for entry in work for reason in entry["reasons"]))
        evidence = self._evidence(status, found, work, finished)
        code = "ok" if status == "clear" else f"wave_supervision_{status}"
        decision = status if self.policy["enabled"] else "clear"
        return {**evidence, "status": decision, "code": code, "reasons": reasons, "evidence": evidence}

    def _hold(self, found, reasons, finished) -> dict:
        work = [self._entry(item["wp_id"], "hold", reasons) for item in self.expected]
        evidence = self._evidence("hold", found, work, finished)
        return {**evidence, "status": "hold", "code": "wave_supervision_hold",
                "reasons": list(reasons), "evidence": evidence}

    def _reconcile(self, summaries):
        rows = summaries if isinstance(summaries, (list, tuple)) else []
        expected_map = {item["wp_id"]: item for item in self.expected}
        seen, unexpected, duplicate, mismatch, received = {}, [], [], [], 0
        for row in rows:
            if not isinstance(row, Mapping):
                mismatch.append("invalid_summary")
                continue
            received += 1
            wp_id = row.get("wp_id")
            if not isinstance(wp_id, str) or wp_id not in expected_map:
                unexpected.append(wp_id if isinstance(wp_id, str) and wp_id else "invalid_wp_id")
            elif wp_id in seen:
                if wp_id not in duplicate:
                    duplicate.append(wp_id)
            else:
                seen[wp_id] = row
                raw_ws = row.get("write_set")
                expected_ws = expected_map[wp_id]["write_set"]
                if (not isinstance(raw_ws, (list, tuple))
                        or sorted(str(p) for p in raw_ws) != expected_ws):
                    mismatch.append(wp_id)
        missing = [item["wp_id"] for item in self.expected if item["wp_id"] not in seen]
        found = {"expected_wp_ids": [item["wp_id"] for item in self.expected],
                 "received": received, "missing": missing, "unexpected": unexpected,
                 "duplicate": duplicate, "write_set_mismatch": mismatch}
        return found, seen

    def _evaluate_packages(self, found) -> list[dict]:
        policy = self.policy
        ids = [facts["dispatch_id"] for facts in self._facts.values()
               if isinstance(facts.get("dispatch_id"), str) and facts["dispatch_id"]]
        duplicate_ids = {did for did in ids if ids.count(did) > 1}
        duplicate_wps = set(found.get("duplicate") or ())
        entries = []
        for item in self.expected:
            wp_id = item["wp_id"]
            facts = dict(self._facts.get(wp_id) or _DEFAULT_FACTS)
            if wp_id in duplicate_wps or facts.get("dispatch_id") in duplicate_ids:
                facts["duplicate"] = True
            event = self._event_for(wp_id, facts)
            result = supervise_event(self.root, event, policy=policy,
                                     invoke=self._invoke_for(event, policy))
            entry = self._entry(wp_id, result.get("status"), list(result.get("reasons") or ()))
            entry["tiers"] = list(result.get("tiers") or ())
            if isinstance(result.get("suggested_action"), str):
                entry["suggested_action"] = result["suggested_action"]
            entries.append(entry)
        return entries

    def _invoke_for(self, event, policy):
        if not policy["enabled"] or policy["mode"] == "rules_only" or policy["max_calls"] <= 0:
            return None
        try:
            verdict = rules.evaluate_dispatch(event)
        except Exception:
            return None
        if not isinstance(verdict, Mapping) or verdict.get("status") != "suspect":
            return None
        if self._invoke is None and not self._adapter_failed:
            tiers = (("tier_s3", "tier_s2") if policy["max_calls"] >= 2 else ("tier_s3",)) \
                if policy["mode"] == "s3_then_s2" else ("tier_s2",)
            adapters = {}
            for tier in tiers:
                seat = _resolve_tier_seat(self.root, self.effective, policy, tier=tier,
                                          now_ts=self.started_at, global_config_path=self.global_config_path)
                if seat is None:
                    adapters = None
                    break
                adapters[tier] = seat
            if adapters:
                self._invoke = _build_invoke(self.root, adapters, wave_id=self.wave_id, project_id=self.effective.get("project_id"), task_id=self.task_id)
            else:
                self._adapter_failed = True
        return self._invoke

    def _event_for(self, wp_id: str, facts: Mapping) -> dict:
        return {
            "kind": "result", "event_id": sha256_text(f"{self.wave_id}:{wp_id}:result"),
            "wave_id": self.wave_id, "wp_id": sha256_text(wp_id), "now": self.started_at,
            "dispatched": bool(facts.get("dispatched")),
            "expected_model": str(facts.get("expected_model") or "unknown"),
            "actual_model": str(facts.get("actual_model") or "unknown"),
            "qualified_stop_proven": bool(facts.get("qualified_stop_proven")),
            "execution_ok": bool(facts.get("execution_ok")),
            "verified": bool(facts.get("verified")), "duplicate": bool(facts.get("duplicate")),
            "budget_exhausted": bool(facts.get("budget_exhausted")),
            "free_skipped_unexplained": bool(facts.get("free_skipped_unexplained"))}

    def _entry(self, wp_id: str, status, reasons) -> dict:
        return {"wp_id": wp_id, "status": status if isinstance(status, str) else "hold",
                "reasons": [reason for reason in reasons if isinstance(reason, str)], "tiers": []}

    def _evidence(self, inner_status, found, work, finished) -> dict:
        policy = self.policy if isinstance(self.policy, Mapping) else {}
        return {"schema": _SCHEMA, "status": inner_status,
                "enabled": policy.get("enabled") is True, "mode": policy.get("mode"),
                "started_at": self.started_at, "finished_at": finished,
                "expected_wp_ids": [item["wp_id"] for item in self.expected],
                "received_count": found.get("received", 0),
                "reconciliation": {key: list(found.get(key) or ())
                                   for key in ("missing", "unexpected", "duplicate", "write_set_mismatch")},
                "work_packages": work}

def _reconciliation_reasons(found: Mapping) -> list[str]:
    pairs = (("missing", "expected_summary_missing"), ("unexpected", "unexpected_summary"),
             ("duplicate", "duplicate_summary"), ("write_set_mismatch", "write_set_mismatch"))
    return [code for key, code in pairs if found.get(key)]

def build_wave_supervision_session(root, effective, spec, *, global_config_path=None, now_ts=None):
    tid = spec.get("task_id") if isinstance(spec, Mapping) else None
    return WaveDispatchSupervision(root, effective, spec.get("work_packages") or (), approval=spec.get("plan_anchor_digest") or spec.get("plan_id"), global_config_path=global_config_path, now_ts=now_ts, task_id=tid)

def _make_runner(wp_spec: dict, *, root, args, dispatch_fn, lease_box, meta_lock,
                 dispatch_meta, admissible_check, build_args, supervision=None):

    def _run(sandbox_root: Path, wp_id: str, _ws: list[str]) -> dict:
        with tempfile.TemporaryDirectory(prefix="synodx-wave-task-") as td:
            tf = wp_spec["task_file"]
            if tf is None:
                tf = Path(td) / f"{wp_id}.md"
                tf.write_text(wp_spec["task_markdown"], encoding="utf-8", newline="\n")
            wp_args = build_args(root, args, wp_spec, sandbox_root, tf, lease_box["lease_id"])
            receipt, code = dispatch_fn(wp_args)
            err_code = admissible_check(receipt, code, wp_args)
            rec_meta = {
                "dispatch_status": receipt.get("status") if isinstance(receipt, Mapping) else None,
                "dispatch_exit_code": code,
                "dispatch_id": receipt.get("dispatch_id") if isinstance(receipt, Mapping) else None}
            if err_code is not None:
                rec_meta["dispatch_error_code"] = err_code
            if isinstance(receipt, Mapping) and isinstance(receipt.get("hold"), Mapping):
                rec_meta["hold_code"] = receipt["hold"].get("code")
                rec_meta["hold_reason"] = receipt["hold"].get("reason")
            if isinstance(receipt, Mapping):
                execution = receipt.get("execution") or {}
                correction = (receipt.get("selection_diagnostics") or {}).get("selection_correction")
                if isinstance(correction, Mapping):
                    rec_meta["selection_correction"] = dict(correction)
                rec_meta["execution_error"] = execution.get("error_code")
                rec_meta["qualified_stop_proven"] = execution.get("qualified_stop_proven")
                rec_meta["profiles"] = [s.get("profile_id") for s in
                                        (receipt.get("seats") or {}).get("execution", [])]
            with meta_lock:
                dispatch_meta[wp_id] = rec_meta
            if err_code is not None:
                raise DispatchProfileError(err_code)
            if supervision is not None:
                supervision.record_receipt(wp_id, receipt, code)
            return rec_meta
    return _run
