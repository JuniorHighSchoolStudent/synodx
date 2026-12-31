"""End-to-end and contract tests for audit wave advisory seats and shortage handling."""

import hashlib
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import synodx.policy.allocator.capability_discovery_allocator as cda
import synodx.interfaces.cli.dispatch_audit_wave as daw
import synodx.interfaces.cli.dispatch_command as dc
import synodx.interfaces.governance.dispatch_governance_gate as gate
import synodx.orchestration.dispatch.dispatch_seats as ds
import synodx.policy.config.layered_config_manager as lcm
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed, is_protected_audit_seat, validate_selection_policy

_NOW = 12345


def _model(pool, mid, family, tier="tier_s1"):
    return {
        "pool": pool,
        "model_id": mid,
        "runtime": pool,
        "origin_family": family,
        "capability_tier": tier,
    }


def _executors(models, modes=("ask",)):
    rows = []
    for m in models:
        row = {
            "pool": m["pool"],
            "model_id": m["model_id"],
            "modes": list(modes),
            "declared_readonly": list(modes) == ["ask"],
        }
        if m.get("tool_access") == "readonly_repo":
            row["capability_boundary"] = {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            }
        rows.append(row)
    return rows


def _quota(models, costs=None):
    costs = costs or {}
    return {
        (m["pool"], m["model_id"]): {
            "quota_exhausted": False,
            "credit_multiplier": costs.get(m["model_id"], 0.0),
        }
        for m in models
    }


def _seed_evidence(root, models, *, tier="verified_readonly_invocation"):
    for m in models:
        kwargs = {}
        if m.get("tool_access") == "readonly_repo":
            kwargs["verified_tool_access"] = "readonly_repo"
            kwargs["verified_sensitive_read_isolation"] = "unverified_host_user"
            kwargs["executor_fingerprint"] = compute_executor_fingerprint(_executors([m])[0], mode="ask")
        record_evidence(
            root,
            pool=m["pool"],
            model=m["model_id"],
            evidence_tier=tier,
            now_ts=_NOW - 100,
            ttl_seconds=5000,
            **kwargs,
        )


def _author_receipt(root, wp_id, family, profile_id, *, role="EXEC-E1"):
    task_file = f"{wp_id.lower()}-01.md"
    payload = {
        "schema": "dispatch-receipt/1",
        "dispatch_id": f"dsp-{wp_id}-001",
        "status": "dispatched",
        "code_anchor": "a" * 40,
        "prompt": {"task_file": task_file, "sha256": "a" * 64},
        "seats": {"execution": [{"family": family, "profile_id": profile_id, "role": role}]},
        "execution": {"exit_code": 0, "semantic_state": "ok", "ran_seat_role": role},
    }
    path = Path(root) / "author-receipts" / f"{wp_id}-001.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _audit_request(root, wp_id, role, *, anchor, out_dir, slice_id="slice-1"):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    task = out / f"{wp_id.lower()}-01.md"
    if not task.exists():
        task.write_text(f"# {wp_id}\n", encoding="utf-8")
    inline = out / f"{wp_id.lower()}-{role.lower()}-inline.md"
    inline.write_text(f"inline {role}\n", encoding="utf-8")
    pol = Path(root) / "policy.json"
    if not pol.exists():
        pol.write_text("{}", encoding="utf-8")
    return SimpleNamespace(
        project_root=str(root),
        wp_id=wp_id,
        slice_id=slice_id,
        code_anchor=anchor,
        policy=str(pol),
        task_file=str(task),
        inline_file=str(inline),
        raw_output=str(out / f"{wp_id.lower()}-{role.lower()}-raw.txt"),
        receipt=str(out / f"{wp_id.lower()}-{role.lower()}-dispatch.json"),
        wp_audit_receipt=str(out / f"{wp_id.lower()}-{role.lower()}-wp.json"),
        audit_exec_seat=role,
        audit_seat_pool=None,
        audit_seat_model=None,
        json=True,
    )


def _author_binding(path):
    import hashlib
    raw = Path(path).read_bytes()
    payload = json.loads(raw)
    prompt_sha = payload.get("prompt", {}).get("sha256", "")
    explicit = payload.get("code_anchor") or payload.get("code_anchor_commit")
    if not (isinstance(explicit, str) and len(explicit.strip()) == 40):
        explicit = hashlib.sha1(raw).hexdigest()
    return {
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "prompt_sha256": str(prompt_sha or ""),
        "code_anchor": str(explicit).strip(),
    }


def _package(root, wp_id, *, authors, roles=("REVIEW-1", "REVIEW-2", "SUP-1"), anchor="a" * 40):
    out_dir = Path(root) / "audit-out" / wp_id
    requests = {
        role: _audit_request(root, wp_id, role, anchor=anchor, out_dir=out_dir)
        for role in roles
    }
    return {
        "authors": list(authors),
        "author_bindings": [_author_binding(a) for a in authors],
        "requests": requests,
        "extra_families": [],
    }


def _write_audit_receipt(args, seat, *, semantic="ok", exit_code=0, verdict="PASS",
                         profile_override=None):
    role = args.audit_exec_seat
    is_adv = role.startswith("ADVISORY")
    raw_text = f"{'ADVISORY_VERDICT' if is_adv else 'VERDICT'}: {verdict}\n"
    Path(args.raw_output).write_text(raw_text, encoding="utf-8")
    raw_sha = daw._sha256_file(Path(args.raw_output))
    task_bytes = Path(args.task_file).read_bytes()
    import hashlib
    task_sha = hashlib.sha256(task_bytes).hexdigest()
    seat_obj = {
        "role": role,
        "pool": seat["pool"],
        "model_id": seat["model_id"],
        "family": seat["origin_family"],
        "tier": seat.get("capability_tier", "tier_s1"),
        "profile_id": profile_override or seat["profile_id"],
        "voting_weight": 0 if is_adv else 1,
        "advisory_only": is_adv,
    }
    dispatch_payload = {
        "schema": "dispatch-receipt/1",
        "dispatch_kind": "audit",
        "mode": "ask",
        "status": "dispatched" if exit_code == 0 else "failed",
        "prompt": {"task_file": args.task_file, "sha256": task_sha, "bytes": len(task_bytes)},
        "execution": {"exit_code": exit_code, "semantic_state": semantic, "executed_seat": seat_obj},
        "output": {"file": args.raw_output, "bytes": len(raw_text.encode()), "sha256": raw_sha},
    }
    view = dc._config_view_for_args(Path(args.project_root).resolve(), args)
    wp_payload = {
        "schema": "wp-audit-receipt/1",
        "slice_id": args.slice_id,
        "wp_id": args.wp_id,
        "code_anchor_commit": args.code_anchor,
        "effective_policy_digest": daw._effective_policy_digest(view),
        "seat": seat_obj,
        "tier": seat_obj["tier"],
        "voting_weight": 0 if is_adv else 1,
        "advisory_only": is_adv,
        "verdict": verdict,
        "open_blockers": 0,
        "raw_receipt_path": args.raw_output,
        "raw_receipt_sha256": raw_sha,
        "audit_dispatch_receipt_path": args.receipt,
    }
    Path(args.wp_audit_receipt).write_text(json.dumps(wp_payload), encoding="utf-8")
    return dispatch_payload, (0 if exit_code == 0 and semantic == "ok" else 2)


class _MockOrch:
    def __init__(self, root, *, models, policy_dict=None, pool_limits=None,
                 in_flight=None, costs=None):
        self.root = Path(root)
        self.models = list(models)
        self.policy_dict = policy_dict or {}
        self.pool_limits = dict(pool_limits or {})
        self.in_flight = dict(in_flight or {})
        self.costs = dict(costs or {})
        self.lock = threading.Lock()
        self.pool_tracker = SimpleNamespace(
            effective_limits=lambda pool_ids, **kw: {
                p: max(
                    0,
                    int(self.pool_limits.get(p, 3))
                    - int((kw.get("active_in_flight") or {}).get(p, 0)),
                )
                for p in pool_ids
            }
        )
        self.claim_manager = SimpleNamespace(global_max_parallel=4)
        _seed_evidence(self.root, self.models)

    def _merged_in_flight(self):
        with self.lock:
            counts = {}
            for item in self.in_flight.values():
                p = item.get("pool")
                if p:
                    counts[p] = counts.get(p, 0) + 1
            return set(self.in_flight.keys()), counts

    def stage_status(self, _sid):
        return {"in_flight": self._merged_in_flight()}


def _policy_file_payload(pol):
    payload = dict(pol)
    raw_acl = payload.get("pool_allowed_roles")
    if isinstance(raw_acl, dict):
        sanitized = {}
        for pool, rules in raw_acl.items():
            if isinstance(rules, list):
                sanitized[pool] = [
                    "REVIEW-__advisory_acl__"
                    if isinstance(rule, str) and rule.startswith("ADVISORY-")
                    else rule
                    for rule in rules
                ]
            else:
                sanitized[pool] = rules
        payload["pool_allowed_roles"] = sanitized
    return payload


def _run_with_orch(orch, packages, dispatch_fn, *, select_wrapper=None):
    pol = {
        "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
        "advisory_paid_cost_cap_ratio": 1.0, **orch.policy_dict,
    }
    pol_path = orch.root / "policy.json"
    pol_path.write_text(json.dumps(_policy_file_payload(pol)), encoding="utf-8")
    raw_acl = orch.policy_dict.get("pool_allowed_roles")
    sel_policy = validate_selection_policy({
        "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
        "advisory_paid_cost_cap_ratio": 1.0,
    })
    if raw_acl is not None:
        sel_policy = {**sel_policy, "pool_allowed_roles": raw_acl}
    strat = orch.policy_dict.get("audit_quorum_shortage_strategy", "strict_hold")
    adv_en = orch.policy_dict.get("advisory_seats_enabled", True)
    adv_cnt = orch.policy_dict.get("advisory_seat_count", 1)
    fallback = orch.policy_dict.get("degraded_audit_fallback_tiers", ("tier_s",))
    original_view = dc._config_view_for_args

    def _view(root_arg, req):
        view = original_view(root_arg, req)
        if raw_acl is not None or orch.pool_limits:
            view = dict(view)
        if raw_acl is not None:
            selection = dict(view.get("selection_policy") or {})
            selection["pool_allowed_roles"] = raw_acl
            view["selection_policy"] = selection
        if orch.pool_limits:
            effective = dict(view.get("effective") or {})
            effective["pool_concurrency_limits"] = dict(orch.pool_limits)
            view["effective"] = effective
        return view

    def _select(_req, roles, excluded, busy, limits):
        remaining_limits = dict(limits) if isinstance(limits, dict) else None
        token = ds.AUDIT_OCCUPANCY.set((frozenset(busy or ()), remaining_limits))
        strategy = "strict_hold" if daw._FORCE_STRICT_HOLD_CTX.get() else strat
        try:
            res = ds.select_seats(
                orch.root,
                models=orch.models,
                selection_policy=sel_policy,
                executors=_executors(orch.models),
                exec_roles=(),
                audit_roles=tuple(roles),
                author_families=tuple(excluded),
                now_ts=_NOW,
                quota_evidence=_quota(orch.models, orch.costs),
                model_credit_multipliers=orch.costs,
                prober=lambda _items, **_kw: [],
                pool_concurrency_limits=orch.pool_limits or None,
                pool_coverage_probe=False,
                audit_quorum_shortage_strategy=strategy,
                advisory_seats_enabled=adv_en,
                advisory_seat_count=adv_cnt,
                degraded_audit_fallback_tiers=tuple(fallback),
                formal_audit_families=frozenset(daw._FORMAL_AUDIT_FAMILIES_CTX.get() or ()),
                exclude_profiles=frozenset(daw._EXCLUDE_PROFILES_CTX.get() or ()),
                **daw._capability_select_kwargs(roles, daw._ROLE_REQUIREMENTS_CTX.get()),
            )
        finally:
            ds.AUDIT_OCCUPANCY.reset(token)
        if select_wrapper:
            return select_wrapper(res, roles, excluded, busy, limits)
        return res

    with (
        mock.patch.object(daw, "_select_remaining", side_effect=_select),
        mock.patch.object(dc, "_dispatch_audit", side_effect=dispatch_fn),
        mock.patch.object(dc, "_config_view_for_args", side_effect=_view),
    ):
        return daw.run_audit_wave(orch, packages)


def _build_gate_records_for_wp(wp):
    audit_records = []
    advisory_records = []
    for role, entry in wp["seats"].items():
        seat_obj = {
            "role": role,
            "pool": entry["pool"],
            "model_id": entry["model_id"],
            "family": entry["origin_family"],
            "tier": entry.get("tier", "tier_s1"),
            "profile_id": entry["profile_id"],
        }
        if cda.ADVISORY_ROLE_RE.fullmatch(role):
            advisory_records.append({
                "valid": True,
                "role": role,
                "seat": seat_obj,
                "profile_id": entry["profile_id"],
                "voting_weight": 0,
                "execution_channel": "synodx_cli",
                "shortage_eligible": True,
            })
        else:
            audit_records.append({
                "valid": True,
                "role": role,
                "seat": seat_obj,
                "profile_id": entry["profile_id"],
            })
    return audit_records, advisory_records


def _verify_shortage_with_gate(root, wp_id, strategy, pol, wp, dec):
    snap_path = root / "capability_snapshot.json"
    snap_path.write_text(json.dumps(dec["capability_snapshot"]), encoding="utf-8")
    audit_records, advisory_records = _build_gate_records_for_wp(wp)
    att = {
        "wp_id": wp_id,
        "strategy": strategy,
        "effective_policy_digest": dec["effective_policy_digest"],
        "capability_snapshot_ref": "capability_snapshot.json",
        "capability_snapshot_digest": dec["capability_snapshot"]["capability_snapshot_digest"],
        "allocation_decision_id": dec["allocation_decision_id"],
        "effective_quorum": dec["effective_quorum"],
        "shortage_floor_quorum": dec["shortage_floor_quorum"],
        "degraded_fallback_tiers": dec.get("degraded_fallback_tiers"),
        "degraded_seats": dec.get("degraded_seats"),
        "tier_taxonomy_version": dec.get("tier_taxonomy_version"),
    }
    policy_ctx = {
        "effective": {
            "quorum_min_reviewers": 2,
            "quorum_min_supervisors": 1,
            **pol,
        }
    }
    ctx = {
        "request_dir": root,
        "repo_root": root,
        "effective_digest": dec["effective_policy_digest"],
        "ref_ts": _NOW,
        "disabled_pools": frozenset(),
    }
    violations = []
    eff_q = gate._verify_quorum_shortage_attestation(
        att, wp_id, (2, 1), audit_records, advisory_records,
        policy_ctx, {"fam-exec"}, ctx, violations,
    )
    return eff_q, violations, snap_path


def _make_acl_reselect_hook(orch, sel_pol, rejected_pid):
    def _select_real(_req, roles, excluded, busy, limits):
        remaining_limits = dict(limits) if isinstance(limits, dict) else None
        token = ds.AUDIT_OCCUPANCY.set((frozenset(busy or ()), remaining_limits))
        strategy = "strict_hold" if daw._FORCE_STRICT_HOLD_CTX.get() else "advisory_plus_1r1s"
        # First shortage call omits pool_allowed_roles so rejected_pid is returned
        # and rejected by static ACL; reselection then runs with busy={rejected_pid}.
        active_sel_pol = (
            {**sel_pol, "pool_allowed_roles": {}}
            if strategy != "strict_hold" and rejected_pid not in (busy or ())
            else sel_pol
        )
        try:
            return ds.select_seats(
                orch.root,
                models=orch.models,
                selection_policy=active_sel_pol,
                executors=_executors(orch.models),
                exec_roles=(),
                audit_roles=tuple(roles),
                author_families=tuple(excluded),
                now_ts=_NOW,
                quota_evidence=_quota(orch.models, orch.costs),
                model_credit_multipliers=orch.costs,
                prober=lambda _items, **_kw: [],
                pool_coverage_probe=False,
                audit_quorum_shortage_strategy=strategy,
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )
        finally:
            ds.AUDIT_OCCUPANCY.reset(token)

    return _select_real


def _seat_for(models, args):
    m = next(x for x in models if x["pool"] == args.audit_seat_pool)
    return {
        "pool": args.audit_seat_pool,
        "model_id": args.audit_seat_model,
        "origin_family": m["origin_family"],
        "capability_tier": m.get("capability_tier", "tier_s1"),
        "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
    }


class TestAuditWaveAdvisorySeats(unittest.TestCase):
    def test_1_same_family_advisory_concurrent_and_concerns_non_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-a2", "m-a2", "fam-a"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={"advisory_seats_enabled": True, "advisory_seat_count": 1},
            )
            author = _author_receipt(root, "WP-1", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-1": _package(root, "WP-1", authors=[str(author)])}

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                verdict = "CONCERNS" if args.audit_exec_seat == "ADVISORY-1" else "PASS"
                return _write_audit_receipt(args, seat, verdict=verdict)

            res = _run_with_orch(orch, pkgs, _disp)
            wp = res["packages"]["WP-1"]
            self.assertEqual(wp["status"], "completed")
            self.assertFalse(wp.get("shortage_triggered", False))
            adv = wp.get("advisory_seats", [])
            self.assertEqual(len(adv), 1)
            self.assertEqual(adv[0]["role"], "ADVISORY-1")
            self.assertEqual(adv[0]["verdict"], "CONCERNS")
            formal_fams = {s["origin_family"] for s in wp["seats"].values()}
            self.assertEqual(len(formal_fams), 3)

    def test_2_non_shortage_advisory_failure_and_disabled_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
            ]
            orch_disabled = _MockOrch(
                root,
                models=models,
                policy_dict={"advisory_seats_enabled": False},
            )
            author_dis = _author_receipt(root, "WP-2D", "fam-exec", "p-exec:m-exec")
            pkgs_dis = {
                "WP-2D": _package(
                    root,
                    "WP-2D",
                    authors=[str(author_dis)],
                    roles=("REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1"),
                )
            }
            with self.assertRaisesRegex(ValueError, "advisory_seats_disabled"):
                _run_with_orch(orch_disabled, pkgs_dis, lambda _a: {})
            models_with_adv = models + [_model("p-a2", "m-a2", "fam-a")]
            orch = _MockOrch(
                root,
                models=models_with_adv,
                policy_dict={"advisory_seats_enabled": True, "advisory_seat_count": 1},
            )
            author = _author_receipt(root, "WP-2", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-2": _package(root, "WP-2", authors=[str(author)])}

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models_with_adv if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                if args.audit_exec_seat == "ADVISORY-1":
                    return _write_audit_receipt(args, seat, semantic="error", exit_code=1, verdict="FAIL")
                return _write_audit_receipt(args, seat)

            res = _run_with_orch(orch, pkgs, _disp)
            self.assertEqual(res["packages"]["WP-2"]["status"], "completed")

    def test_3_three_families_busy_third_waits_and_recovers_strict_2_plus_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={
                    "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                    "advisory_seats_enabled": True,
                },
                in_flight={"t-busy": {"pool": "p-c", "model_id": "m-c"}},
            )
            author = _author_receipt(root, "WP-3", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-3": _package(root, "WP-3", authors=[str(author)])}
            calls = {"n": 0}
            strict_flags = []

            def _wrap(res, _roles, _excluded, _busy, _limits):
                strict_flags.append(daw._FORCE_STRICT_HOLD_CTX.get())
                calls["n"] += 1
                if calls["n"] == 1:
                    with orch.lock:
                        orch.in_flight.clear()
                return res

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                return _write_audit_receipt(args, seat)

            res = _run_with_orch(orch, pkgs, _disp, select_wrapper=_wrap)
            wp = res["packages"]["WP-3"]
            self.assertEqual(wp["status"], "completed")
            self.assertFalse(wp.get("shortage_triggered", False))
            self.assertEqual(set(wp["seats"].keys()), {"REVIEW-1", "REVIEW-2", "SUP-1"})
            self.assertTrue(any(strict_flags))

    def test_4_shared_pool_concurrency_and_cross_round_advisory_no_starvation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-shared", "m-a1", "fam-a"),
                _model("p-shared", "m-a2", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={"advisory_seats_enabled": True, "advisory_seat_count": 2},
                pool_limits={"p-shared": 1},
            )
            a1 = _author_receipt(root, "WP-4A", "fam-exec", "p-exec:m-exec")
            a2 = _author_receipt(root, "WP-4B", "fam-exec", "p-exec:m-exec")
            pkgs = {
                "WP-4A": _package(root, "WP-4A", authors=[str(a1)]),
                "WP-4B": _package(root, "WP-4B", authors=[str(a2)]),
            }

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                return _write_audit_receipt(args, seat)

            res = _run_with_orch(orch, pkgs, _disp)
            self.assertEqual(res["packages"]["WP-4A"]["status"], "completed")
            self.assertEqual(res["packages"]["WP-4B"]["status"], "completed")
            adv_roles = {
                s["role"]
                for wp in res["packages"].values()
                for s in wp.get("advisory_seats", [])
            }
            self.assertTrue("ADVISORY-1" in adv_roles)

    def test_5_two_pool_acl_bounded_reselection_binds_decision_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("pT1", "m-t1", "fam-a"),
                _model("pT1", "m-t1b", "fam-b"),
                _model("pT2", "m-t2", "fam-b"),
            ]
            pol = {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
                "pool_allowed_roles": {
                    "pT1": ["AUDIT"],
                    "pT2": ["ADVISORY-1"],
                },
            }
            orch = _MockOrch(root, models=models, policy_dict=pol)
            author = _author_receipt(root, "WP-5", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-5": _package(root, "WP-5", authors=[str(author)])}

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models
                        if m["model_id"] == args.audit_seat_model
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                return _write_audit_receipt(args, seat)

            res = _run_with_orch(orch, pkgs, _disp)
            wp = res["packages"]["WP-5"]
            self.assertEqual(wp["status"], "completed")
            self.assertTrue(wp.get("shortage_triggered"))
            dec = res["shortage_decisions"]["WP-5"]
            self.assertTrue(dec["decision_id"])
            self.assertIsInstance(dec["capability_snapshot"], dict)
            adv = wp["advisory_seats"][0]
            self.assertEqual(adv["pool"], "pT2")

    def test_6_shortage_profile_drift_and_advisory_failure_defer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-a2", "m-a2", "fam-a"),
            ]
            pol = {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
            }
            orch = _MockOrch(root, models=models, policy_dict=pol)
            a1 = _author_receipt(root, "WP-6A", "fam-exec", "p-exec:m-exec")
            pkgs_fail = {"WP-6A": _package(root, "WP-6A", authors=[str(a1)])}

            def _disp_fail(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                if args.audit_exec_seat == "ADVISORY-1":
                    return _write_audit_receipt(args, seat, semantic="error", exit_code=1, verdict="FAIL")
                return _write_audit_receipt(args, seat)

            res_fail = _run_with_orch(orch, pkgs_fail, _disp_fail)
            self.assertEqual(res_fail["packages"]["WP-6A"]["status"], "deferred")
            self.assertEqual(
                res_fail["packages"]["WP-6A"].get("defer_reason"),
                "shortage_advisory_required_failed",
            )

            a2 = _author_receipt(root, "WP-6B", "fam-exec", "p-exec:m-exec")
            pkgs_drift = {"WP-6B": _package(root, "WP-6B", authors=[str(a2)])}

            def _disp_drift(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                override = "p-drift:m-drift" if args.audit_exec_seat == "REVIEW-1" else None
                return _write_audit_receipt(args, seat, profile_override=override)

            res_drift = _run_with_orch(orch, pkgs_drift, _disp_drift)
            self.assertEqual(res_drift["packages"]["WP-6B"]["status"], "deferred")
            self.assertIn(
                res_drift["packages"]["WP-6B"].get("defer_reason"),
                ("shortage_decision_id_mismatch", "receipt_seat_mismatch"),
            )

    def test_7_e2e_shortage_strategies_pass_governance_gate_with_real_snapshot(self):
        for strategy, tier_c in (
            ("advisory_plus_1r1s", "tier_s1"),
            ("advisory_plus_2r1s_degraded", "tier_s"),
        ):
            with self.subTest(strategy=strategy), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [
                    _model("p-a1", "m-a1", "fam-a", "tier_s1"),
                    _model("p-a2", "m-a2", "fam-a", "tier_s1"),
                    _model("p-b1", "m-b1", "fam-b", "tier_s1"),
                ]
                if strategy == "advisory_plus_2r1s_degraded":
                    models.append(_model("p-c1", "m-c1", "fam-c", tier_c))
                pol = {
                    "audit_quorum_shortage_strategy": strategy,
                    "advisory_seats_enabled": True,
                    "advisory_seat_count": 1,
                    "degraded_audit_fallback_tiers": ["tier_s"],
                }
                orch = _MockOrch(root, models=models, policy_dict=pol)
                author = _author_receipt(root, "WP-7", "fam-exec", "p-exec:m-exec")
                pkgs = {"WP-7": _package(root, "WP-7", authors=[str(author)])}

                def _disp(args):
                    m = next(x for x in models if x["pool"] == args.audit_seat_pool)
                    seat = {
                        "pool": args.audit_seat_pool,
                        "model_id": args.audit_seat_model,
                        "origin_family": m["origin_family"],
                        "capability_tier": m["capability_tier"],
                        "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                    }
                    return _write_audit_receipt(args, seat)

                res = _run_with_orch(orch, pkgs, _disp)
                wp = res["packages"]["WP-7"]
                self.assertEqual(wp["status"], "completed")
                dec = res["shortage_decisions"]["WP-7"]
                eff_q, violations, snap_path = _verify_shortage_with_gate(
                    root, "WP-7", strategy, pol, wp, dec
                )
                self.assertTrue(snap_path.exists())
                self.assertGreaterEqual(len(dec["capability_snapshot"].get("candidates", [])), 2)
                self.assertEqual(violations, [])
                self.assertEqual(eff_q, tuple(dec["effective_quorum"]))

    def test_8_real_layered_config_advisory_acl_and_reselection_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("pT1", "m-t1a", "fam-a"),
                _model("pT1", "m-t1b", "fam-b"),
                _model("pT1", "m-t1c", "fam-a"),
                _model("pT2", "m-t2", "fam-b"),
            ]
            pol = {
                "quorum_min_reviewers": 2,
                "quorum_min_supervisors": 1,
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
                "advisory_paid_cost_cap_ratio": 1.0,
                "pool_allowed_roles": {
                    "pT1": ["AUDIT"],
                    "pT2": ["ADVISORY-1"],
                },
            }
            proj_cfg_path = root / "coop-project.json"
            proj_cfg_path.write_text(
                json.dumps({"schema": lcm.PROJECT_COOP_CONFIG_SCHEMA, **pol}),
                encoding="utf-8",
            )
            view = lcm.load_effective_config(root, project_config_path=proj_cfg_path)
            sel_pol = view["selection_policy"]
            self.assertFalse(evaluate_pool_role_allowed("pT1", "ADVISORY-1", sel_pol))
            self.assertTrue(evaluate_pool_role_allowed("pT2", "ADVISORY-1", sel_pol))
            self.assertTrue(evaluate_pool_role_allowed(
                "pT2", "ADVISORY-2", {"pool_allowed_roles": {"pT2": ["ADVISORY"]}}
            ))
            self.assertFalse(is_protected_audit_seat("ADVISORY-1"))

            (root / "policy.json").write_text(json.dumps(pol), encoding="utf-8")
            orch = _MockOrch(root, models=models, policy_dict=pol)
            author = _author_receipt(root, "WP-8", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-8": _package(root, "WP-8", authors=[str(author)])}
            rejected_pid = "pT1:m-t1c"

            def _disp(args):
                m = next(x for x in models if x["model_id"] == args.audit_seat_model)
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": m["origin_family"],
                    "capability_tier": m["capability_tier"],
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                return _write_audit_receipt(args, seat)

            with (
                mock.patch.object(
                    daw, "_select_remaining",
                    side_effect=_make_acl_reselect_hook(orch, sel_pol, rejected_pid),
                ),
                mock.patch.object(dc, "_dispatch_audit", side_effect=_disp),
            ):
                res = daw.run_audit_wave(orch, pkgs)

            wp = res["packages"]["WP-8"]
            self.assertEqual(wp["status"], "completed")
            self.assertTrue(wp["shortage_triggered"])
            self.assertEqual(wp["advisory_seats"][0]["pool"], "pT2")
            dec = res["shortage_decisions"]["WP-8"]
            snap = dec["capability_snapshot"]
            cand_pids = {c["profile_id"] for c in snap["candidates"]}
            self.assertNotIn(rejected_pid, cand_pids)
            self.assertIn("pT2:m-t2", cand_pids)
            digest_kwargs = {}
            if snap.get("schema_version") == 2:
                digest_kwargs["audit_role_requirements"] = snap.get(
                    "audit_role_requirements"
                )
            self.assertEqual(
                cda._snapshot_digest(
                    snap["candidates"], snap["tainted_families"], **digest_kwargs
                ),
                snap["capability_snapshot_digest"],
            )
            eff_q, violations, _ = _verify_shortage_with_gate(
                root, "WP-8", "advisory_plus_1r1s", pol, wp, dec
            )
            self.assertEqual(violations, [])
            self.assertEqual(eff_q, tuple(dec["effective_quorum"]))

    def test_9_non_shortage_formal_seat_failure_defers_wp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-a2", "m-a2", "fam-a"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={"advisory_seats_enabled": True, "advisory_seat_count": 1},
            )
            author = _author_receipt(root, "WP-9", "fam-exec", "p-exec:m-exec")
            pkgs = {"WP-9": _package(root, "WP-9", authors=[str(author)])}

            def _disp(args):
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                if args.audit_exec_seat == "REVIEW-2":
                    return _write_audit_receipt(args, seat, semantic="error", exit_code=1, verdict="FAIL")
                return _write_audit_receipt(args, seat)

            res = _run_with_orch(orch, pkgs, _disp)
            wp = res["packages"]["WP-9"]
            self.assertEqual(wp["status"], "deferred")
            self.assertFalse(wp["shortage_triggered"])
            self.assertIn("WP-9", res["deferred"])
            self.assertEqual(wp["seats"]["REVIEW-2"]["status"], "failed")

    def test_10_auto_advisory_task_file_uses_advisory_verdict_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-a2", "m-a2", "fam-a"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={"advisory_seats_enabled": True, "advisory_seat_count": 1},
            )
            author = _author_receipt(root, "WP-10", "fam-exec", "p-exec:m-exec")
            pkg = _package(root, "WP-10", authors=[str(author)])
            formal_task = Path(pkg["requests"]["REVIEW-1"].task_file)
            formal_task.write_text("# WP-10 Formal\nLine 1 must be VERDICT: PASS\n", encoding="utf-8")
            seen_tasks = {}

            def _disp(args):
                seen_tasks[args.audit_exec_seat] = args.task_file
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"] for m in models if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                verdict = "CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS"
                return _write_audit_receipt(args, seat, verdict=verdict)

            res = _run_with_orch(orch, {"WP-10": pkg}, _disp)
            wp = res["packages"]["WP-10"]
            self.assertEqual(wp["status"], "completed")
            adv_task_path = Path(seen_tasks["ADVISORY-1"])
            self.assertNotEqual(adv_task_path.resolve(), formal_task.resolve())
            self.assertTrue(adv_task_path.name.endswith("-advisory-1-advisory-task.md"))
            content = adv_task_path.read_text(encoding="utf-8")
            self.assertIn("voting_weight", content)
            self.assertIn("advisory_only", content)
            self.assertIn("ADVISORY_VERDICT: PASS|CLEAR|CONCERNS", content)
            adv_receipt = json.loads(
                Path(wp["advisory_seats"][0]["receipt"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                adv_receipt["prompt"]["sha256"],
                hashlib.sha256(adv_task_path.read_bytes()).hexdigest(),
            )
            raw_text = Path(adv_receipt["output"]["file"]).read_text(encoding="utf-8")
            self.assertEqual(dc._parse_audit_verdict(raw_text, "ADVISORY_PASS"), "CLEAR")

    def test_11_snapshot_digest_mismatch_and_strict_probe_shortage_rejected(self):
        bad_alloc = {
            "quorum_shortage_resolution": {
                "triggered": True,
                "tainted_families": ["fam-exec"],
                "capability_snapshot_digest": "0" * 64,
                "allocation_decision_id": "dec-bad",
            }
        }
        with self.assertRaisesRegex(ValueError, "shortage_capability_snapshot_digest_mismatch"):
            ds._build_shortage_capability_snapshot(
                bad_alloc, [], {"now_ts": _NOW, "max_credit_multiplier": 0.85}, {}
            )

        state = {
            "sample_req": SimpleNamespace(),
            "strict_feasible_confirmed": False,
            "shortage_triggered": False,
            "used_profiles": set(),
            "reasons": [],
        }
        leaked_sel = {
            "ok": True,
            "audit_seats": [
                {"role": "REVIEW-1", "profile_id": "p-a:m-a", "pool": "p-a", "family": "fam-a"}
            ],
            "allocation": {"quorum_shortage_resolution": {"triggered": True}},
        }
        with mock.patch.object(daw, "_select_remaining", return_value=leaked_sel):
            picks, full_perm = daw._plan_package_subset(
                state, ["REVIEW-1", "SUP-1"], {"fam-exec"}, set(), {}, set()
            )
        self.assertEqual(picks, [])
        self.assertFalse(full_perm)
        self.assertIn("unexpected_shortage_in_strict_probe", state["reasons"])

    def test_12_concurrent_two_track_wave_sibling_readonly_snapshot_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-adv", "m-adv", "fam-exec"),
            ]
            orch = _MockOrch(
                root,
                models=models,
                policy_dict={
                    "advisory_seats_enabled": True,
                    "advisory_seat_count": 1,
                    "audit_capability_policy": {"advisory_seat_tool_access": "any"},
                },
            )
            author = _author_receipt(root, "WP-12", "fam-exec", "p-exec:m-exec")
            pkg = _package(root, "WP-12", authors=[str(author)])
            seen_siblings = {}

            def _disp(args):
                seen_siblings[args.audit_exec_seat] = set(
                    getattr(args, "sibling_outputs", ()) or ()
                )
                seat = {
                    "pool": args.audit_seat_pool,
                    "model_id": args.audit_seat_model,
                    "origin_family": next(
                        m["origin_family"]
                        for m in models
                        if m["pool"] == args.audit_seat_pool
                    ),
                    "capability_tier": "tier_s1",
                    "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
                }
                verdict = "CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS"
                return _write_audit_receipt(args, seat, verdict=verdict)

            res = _run_with_orch(orch, {"WP-12": pkg}, _disp)
            wp = res["packages"]["WP-12"]
            self.assertEqual(wp["status"], "completed")
            r1_siblings = seen_siblings["REVIEW-1"]
            adv_rec = json.loads(
                Path(wp["advisory_seats"][0]["receipt"]).read_text(encoding="utf-8")
            )
            adv_raw = Path(adv_rec["output"]["file"]).relative_to(root).as_posix()
            self.assertIn(adv_raw, r1_siblings)
            excl = dc._audit_exclude_rel_paths(
                SimpleNamespace(
                    raw_output=pkg["requests"]["REVIEW-1"].raw_output,
                    receipt=pkg["requests"]["REVIEW-1"].receipt,
                    wp_audit_receipt=pkg["requests"]["REVIEW-1"].wp_audit_receipt,
                    sibling_outputs=tuple(r1_siblings),
                ),
                root,
            )
            self.assertIn(adv_raw, excl)
            self.assertNotIn("unrelated-file.py", excl)

    def test_13_real_wave_transient_timeout_failover_and_terminal_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-d", "m-d", "fam-d"),
                _model("p-adv", "m-adv", "fam-exec"),
            ]
            orch = _MockOrch(root, models=models, policy_dict={
                "advisory_seats_enabled": True, "advisory_seat_count": 1,
                "audit_capability_policy": {"advisory_seat_tool_access": "any"},
            })
            author = _author_receipt(root, "WP-13", "fam-exec", "p-exec:m-exec")
            pkg = _package(root, "WP-13", authors=[str(author)])
            orig_r1 = pkg["requests"]["REVIEW-1"]
            orig_paths = (orig_r1.raw_output, orig_r1.receipt, orig_r1.wp_audit_receipt)
            calls = []

            def _disp(args):
                calls.append((args.audit_exec_seat, args.audit_seat_pool))
                seat = _seat_for(models, args)
                if args.audit_exec_seat == "REVIEW-1" and len([c for c in calls if c[0] == "REVIEW-1"]) == 1:
                    rec, _ = _write_audit_receipt(args, seat, semantic="timeout", exit_code=124, verdict="FAIL")
                    rec["status"] = "dispatched"
                    rec["execution"]["error_code"] = "executor_idle_timeout"
                    rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                    rec["execution"]["qualified_stop_proven"] = True
                    return rec, 124
                verdict = "CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS"
                return _write_audit_receipt(args, seat, verdict=verdict)

            res = _run_with_orch(orch, {"WP-13": pkg}, _disp)
            wp = res["packages"]["WP-13"]
            self.assertEqual(wp["status"], "completed")
            self.assertEqual((orig_r1.raw_output, orig_r1.receipt, orig_r1.wp_audit_receipt), orig_paths)
            for p in orig_paths:
                self.assertTrue(Path(p).exists())
            rec = json.loads(Path(orig_paths[1]).read_text(encoding="utf-8"))
            wp_rec = json.loads(Path(orig_paths[2]).read_text(encoding="utf-8"))
            raw_sha = daw._sha256_file(Path(orig_paths[0]))
            self.assertEqual(rec["output"]["file"], orig_paths[0])
            self.assertEqual(rec["output"]["sha256"], raw_sha)
            self.assertEqual(wp_rec["raw_receipt_path"], orig_paths[0])
            self.assertEqual(wp_rec["audit_dispatch_receipt_path"], orig_paths[1])
            self.assertEqual(wp_rec["raw_receipt_sha256"], raw_sha)
            self.assertEqual(len(rec.get("failover_attempts") or []), 1)
            self.assertEqual(list(root.rglob("*.attempt-*")), [])

    def test_14_real_wave_failover_disabled_exhausted_and_unproven_stop(self):
        for case_name, pol_extra, stop_proven in [
            ("disabled", {"audit_auto_failover_enabled": False}, True),
            ("exhausted", {"audit_max_failover_attempts": 0}, True),
            ("unproven_stop", {"audit_auto_failover_enabled": True}, False),
        ]:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [
                    dict(_model("p-a", "m-a", "fam-a"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-b", "m-b", "fam-b"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-c", "m-c", "fam-c"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-d", "m-d", "fam-d"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                ]
                orch = _MockOrch(root, models=models, policy_dict={
                    "advisory_seats_enabled": False,
                    "audit_capability_policy": pol_extra,
                })
                author = _author_receipt(root, "WP-14", "fam-exec", "p-exec:m-exec")
                pkg = _package(root, "WP-14", authors=[str(author)])
                r1_calls = []

                def _disp(args):
                    seat = _seat_for(models, args)
                    if args.audit_exec_seat == "REVIEW-1":
                        r1_calls.append(args.audit_seat_pool)
                        rec, _ = _write_audit_receipt(args, seat, semantic="timeout", exit_code=124, verdict="FAIL")
                        rec["status"] = "failed"
                        rec["execution"]["error_code"] = "executor_idle_timeout"
                        rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                        rec["execution"]["qualified_stop_proven"] = stop_proven
                        return rec, 124
                    return _write_audit_receipt(args, seat, verdict="PASS")

                res = _run_with_orch(orch, {"WP-14": pkg}, _disp)
                self.assertEqual(len(r1_calls), 1)
                self.assertEqual(res["packages"]["WP-14"]["status"], "deferred")

    def test_15_real_wave_packaged_overflow_escalation_failover(self):
        for mode, expect_status, expect_modes in [
            ("auto", "completed", ["packaged_repo", "readonly_repo"]),
            ("packaged_repo", "deferred", ["packaged_repo"]),
        ]:
            with self.subTest(context_mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [
                    dict(_model("p-a", "m-a", "fam-a"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-b", "m-b", "fam-b"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-c", "m-c", "fam-c"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                    dict(_model("p-d", "m-d", "fam-d"), tool_access="readonly_repo", capability_boundary={"supports_readonly_repo": True}),
                ]
                orch = _MockOrch(root, models=models, policy_dict={
                    "advisory_seats_enabled": False,
                    "audit_capability_policy": {"allow_unmediated_readonly_overflow": True},
                })
                author = _author_receipt(root, "WP-15", "fam-exec", "p-exec:m-exec")
                pkg = _package(root, "WP-15", authors=[str(author)])
                orig_r1 = pkg["requests"]["REVIEW-1"]
                orig_r1.audit_purpose = "diff_review"
                orig_r1.context_mode = mode
                orig_paths = (orig_r1.raw_output, orig_r1.receipt, orig_r1.wp_audit_receipt)
                r1_modes = []

                def _disp(args):
                    seat = _seat_for(models, args)
                    if args.audit_exec_seat == "REVIEW-1":
                        r1_modes.append((getattr(args, "seat_requirement", None) or {}).get("effective_context_mode"))
                        if len(r1_modes) == 1:
                            rec, _ = _write_audit_receipt(args, seat, semantic="failed", exit_code=2, verdict="FAIL")
                            rec["status"] = "dispatched"
                            rec["error_code"] = "audit_packaged_context_overflow"
                            rec["execution"]["error_code"] = "audit_packaged_context_overflow"
                            rec["execution"]["qualified_stop_proven"] = True
                            return rec, 2
                    return _write_audit_receipt(args, seat, verdict="PASS")

                res = _run_with_orch(orch, {"WP-15": pkg}, _disp)
                wp = res["packages"]["WP-15"]
                self.assertEqual(wp["status"], expect_status, wp)
                self.assertEqual(r1_modes, expect_modes)
                for p in orig_paths:
                    self.assertTrue(Path(p).exists())
                if expect_status == "completed":
                    self.assertEqual(list(root.rglob("*.attempt-*")), [])
                else:
                    self.assertEqual(wp["defer_reason"], "REVIEW-1:dispatch_failed:code=2")

    def test_16_real_wave_shortage_recovery_relock_and_drift_rejection(self):
        cases = [
            ("advisory_plus_1r1s", True, False, "completed"),
            ("advisory_plus_2r1s_degraded", True, True, "completed"),
            ("advisory_plus_1r1s", False, False, "deferred"),
        ]
        for strategy, with_pz, with_pc, expect_status in cases:
            with self.subTest(strategy=strategy, with_pz=with_pz, with_pc=with_pc), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [_model("p-a", "m-a", "fam-a"), _model("p-b", "m-b", "fam-b"), _model("p-adv", "m-adv", "fam-exec")]
                if with_pz:
                    models.append(_model("p-z", "m-z", "fam-a"))
                if with_pc:
                    models.append(_model("p-c", "m-c", "fam-c", tier="tier_s"))
                orch = _MockOrch(root, models=models, policy_dict={
                    "advisory_seats_enabled": True, "advisory_seat_count": 1,
                    "audit_quorum_shortage_strategy": strategy,
                    "audit_capability_policy": {"advisory_seat_tool_access": "any"},
                })
                pkg = _package(root, "WP-16", authors=[str(_author_receipt(root, "WP-16", "fam-exec", "p-exec:m-exec"))])
                r1_pools = []

                def _disp(args):
                    seat = _seat_for(models, args)
                    if args.audit_exec_seat == "REVIEW-1":
                        r1_pools.append(args.audit_seat_pool)
                        if len(r1_pools) == 1:
                            rec, _ = _write_audit_receipt(args, seat, semantic="timeout", exit_code=124, verdict="FAIL")
                            rec["status"] = "dispatched"
                            rec["execution"]["error_code"] = "executor_idle_timeout"
                            rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                            rec["execution"]["qualified_stop_proven"] = True
                            return rec, 124
                    return _write_audit_receipt(args, seat, verdict="CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS")

                res = _run_with_orch(orch, {"WP-16": pkg}, _disp)
                wp = res["packages"]["WP-16"]
                self.assertEqual(wp["status"], expect_status, wp)
                if expect_status == "completed":
                    self.assertEqual(wp["seats"]["REVIEW-1"]["profile_id"], "p-z:m-z")
                    self.assertEqual(wp["seats"]["SUP-1"]["profile_id"], "p-b:m-b")
                    sr = res["shortage_decisions"]["WP-16"]
                    self.assertEqual(sr["decision_id"], sr["capability_snapshot"]["allocation_decision_id"])

        for ret_pid, expect_ok in [("p-a:m-a", True), ("p-drifted:m-drifted", False)]:
            drift_state = {
                "expected_formal_roles": ["REVIEW-1"],
                "expected_advisory_roles": [],
                "remaining_roles": ["REVIEW-1"],
                "remaining_advisory_roles": [],
                "locked_formal_profiles": {"REVIEW-1": "p-a:m-a"},
                "locked_advisory_profiles": {},
                "selection_policy": {},
                "author_families": ["fam-exec"],
                "shortage_acl_rejected": [],
                "shortage_resolution": {"allocation_decision_id": "dec-1", "locked_seats": {"REVIEW-1": "p-a:m-a"}},
                "shortage_capability_snapshot": {"allocation_decision_id": "dec-1"},
                "reasons": [],
            }
            fake_sel = {"ok": True, "audit_seats": [{"role": "REVIEW-1", "profile_id": ret_pid}], "advisory_seats": []}
            with mock.patch.object(daw, "_select_for_state", return_value=fake_sel):
                self.assertEqual(daw._verify_shortage_lock_stability(drift_state), expect_ok)
            if not expect_ok:
                self.assertIn("shortage_decision_id_mismatch", drift_state["reasons"])

    def test_17_real_wave_readonly_violation_forbids_failover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-d", "m-d", "fam-d"),
            ]
            orch = _MockOrch(root, models=models, policy_dict={"advisory_seats_enabled": False})
            author = _author_receipt(root, "WP-17", "fam-exec", "p-exec:m-exec")
            pkg = _package(root, "WP-17", authors=[str(author)])
            orig_r1 = pkg["requests"]["REVIEW-1"]
            r1_calls = []

            def _disp(args):
                seat = _seat_for(models, args)
                if args.audit_exec_seat == "REVIEW-1":
                    r1_calls.append(args.audit_seat_pool)
                    rec, _ = _write_audit_receipt(args, seat, semantic="failed", exit_code=2, verdict="FAIL")
                    rec["status"] = "readonly_violation"
                    rec["execution"]["error_code"] = "audit_workspace_mutated"
                    rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                    rec["execution"]["qualified_stop_proven"] = True
                    return rec, 2
                return _write_audit_receipt(args, seat, verdict="PASS")

            res = _run_with_orch(orch, {"WP-17": pkg}, _disp)
            self.assertEqual(len(r1_calls), 1)
            self.assertEqual(res["packages"]["WP-17"]["status"], "deferred")
            self.assertTrue(Path(orig_r1.wp_audit_receipt).exists())

    def test_18_real_git_concurrent_readonly_snapshot_and_staging_no_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "tracked.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.py"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c"),
                _model("p-d", "m-d", "fam-d"),
            ]
            orch = _MockOrch(root, models=models, policy_dict={"advisory_seats_enabled": False})
            author = _author_receipt(root, "WP-18", "fam-exec", "p-exec:m-exec")
            pkg = _package(root, "WP-18", authors=[str(author)])
            pkg["requests"]["REVIEW-1"].raw_output = str(root / "r3A.raw")
            pkg["requests"]["REVIEW-2"].raw_output = str(root / "r3A.raw.attempt-1")
            snap_results = {}

            def _disp(args):
                seat = _seat_for(models, args)
                excl = dc._audit_exclude_rel_paths(args, root)
                before = dc.capture_git_workspace_snapshot(root, exclude_rel_paths=excl)
                out = _write_audit_receipt(args, seat, verdict="PASS")
                after = dc.capture_git_workspace_snapshot(root, exclude_rel_paths=excl)
                snap_results[args.audit_exec_seat] = dc.snapshots_content_differ(before, after)
                return out

            res = _run_with_orch(orch, {"WP-18": pkg}, _disp)
            self.assertEqual(res["packages"]["WP-18"]["status"], "completed")
            self.assertFalse(any(snap_results.values()))

            excl = dc._audit_exclude_rel_paths(pkg["requests"]["REVIEW-1"], root)
            before = dc.capture_git_workspace_snapshot(root, exclude_rel_paths=excl)
            (root / "unregistered_mutation.py").write_text("bad = True\n", encoding="utf-8")
            post_rec, post_rc = dc._audit_readonly_post_gate(
                pkg["requests"]["REVIEW-1"], root,
                {"_req_ro": True, "_before_snap": before, "_audit_excludes": excl,
                 "pool": "p-a", "model": "m-a", "role": "REVIEW-1",
                 "slice_id": "SL-1", "wp_id": "WP-18", "profile_id": "p-a:m-a"},
                {"family": "fam-a", "digest": "d1", "now_ts": _NOW,
                 "token_usage": None, "cost_estimate": None, "credit_multiplier": None},
                "sha", {"mutating_tool_calls": 0, "tool_calls_count": 0},
                profile=None, exit_code=0, duration_ms=10, timed_out=False,
                credit_source="unknown", prompt_info={}, materials={},
                invoked_at=_NOW, evidence_policy={}, dispatch_policy={},
                policy_meta={}, ttl_seconds=60, ttl_source="default",
            )
            self.assertNotEqual(post_rc, 0)
            self.assertEqual(post_rec["status"], "readonly_violation")
            self.assertEqual(post_rec["execution"]["error_code"], "audit_workspace_mutated")

    def test_19_degraded_review2_recovery_wait_stability_and_dispatch_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = [
                _model("p-a", "m-a", "fam-a"),
                _model("p-b", "m-b", "fam-b"),
                _model("p-c", "m-c", "fam-c", tier="tier_s"),
                _model("p-z", "m-z", "fam-c", tier="tier_s"),
                _model("p-adv", "m-adv", "fam-exec"),
            ]
            orch = _MockOrch(root, models=models, policy_dict={
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
                "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                "degraded_audit_fallback_tiers": ["tier_s"],
                "audit_capability_policy": {"advisory_seat_tool_access": "any"},
            })
            pkg = _package(root, "WP-19", authors=[str(_author_receipt(root, "WP-19", "fam-exec", "p-exec:m-exec"))])
            r2_pools = []

            def _disp(args):
                seat = _seat_for(models, args)
                if args.audit_exec_seat == "REVIEW-2":
                    r2_pools.append(args.audit_seat_pool)
                    if len(r2_pools) == 1:
                        rec, _ = _write_audit_receipt(args, seat, semantic="timeout", exit_code=124, verdict="FAIL")
                        rec["status"] = "dispatched"
                        rec["execution"]["error_code"] = "executor_idle_timeout"
                        rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                        rec["execution"]["qualified_stop_proven"] = True
                        return rec, 124
                return _write_audit_receipt(args, seat, verdict="CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS")

            res = _run_with_orch(orch, {"WP-19": pkg}, _disp)
            wp = res["packages"]["WP-19"]
            self.assertEqual(wp["status"], "completed", wp)
            self.assertEqual(r2_pools, ["p-c", "p-z"])
            self.assertEqual(wp["seats"]["REVIEW-2"]["profile_id"], "p-z:m-z")
            sr = res["shortage_decisions"]["WP-19"]
            self.assertEqual(sr["decision_id"], sr["capability_snapshot"]["allocation_decision_id"])

            effective = {
                "advisory_seats_enabled": True,
                "advisory_seat_count": 1,
                "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                "degraded_audit_fallback_tiers": ["tier_s"],
            }
            self.assertTrue(dc._degraded_review_tier_allowed(effective, "REVIEW-2", "tier_s", shortage_decision=sr, profile_id="p-z:m-z"))
            self.assertFalse(dc._degraded_review_tier_allowed(effective, "REVIEW-2", "tier_s", shortage_decision=sr, profile_id="p-c:m-c"))

            wait_state = {
                "expected_formal_roles": ["REVIEW-1", "REVIEW-2", "SUP-1"],
                "expected_advisory_roles": ["ADVISORY-1"],
                "remaining_roles": ["REVIEW-2"],
                "remaining_advisory_roles": [],
                "locked_formal_profiles": {"REVIEW-1": "p-a:m-a", "REVIEW-2": "p-z:m-z", "SUP-1": "p-b:m-b"},
                "locked_advisory_profiles": {"ADVISORY-1": "p-adv:m-adv"},
                "selection_policy": {},
                "author_families": ["fam-exec"],
                "shortage_acl_rejected": [],
                "shortage_resolution": {"allocation_decision_id": sr["decision_id"], "locked_seats": {"REVIEW-1": "p-a:m-a", "REVIEW-2": "p-z:m-z", "SUP-1": "p-b:m-b"}},
                "shortage_capability_snapshot": {"allocation_decision_id": sr["decision_id"]},
                "reasons": [],
            }
            fake_sel = {
                "ok": True,
                "audit_seats": [
                    {"role": "REVIEW-1", "profile_id": "p-a:m-a"},
                    {"role": "REVIEW-2", "profile_id": "p-z:m-z"},
                    {"role": "SUP-1", "profile_id": "p-b:m-b"},
                ],
                "advisory_seats": [{"role": "ADVISORY-1", "profile_id": "p-adv:m-adv"}],
            }
            with mock.patch.object(daw, "_select_for_state", return_value=fake_sel):
                self.assertTrue(daw._verify_shortage_lock_stability(wait_state))

    def test_20_shortage_required_advisory_transient_failover_recovery(self):
        cases = [
            ("advisory_plus_1r1s", False, True, "completed"),
            ("advisory_plus_2r1s_degraded", True, True, "completed"),
            ("advisory_plus_1r1s", False, False, "deferred"),
            ("advisory_plus_2r1s_degraded", True, False, "deferred"),
        ]
        for strategy, with_pc, with_adv2, expect_status in cases:
            with self.subTest(strategy=strategy, with_pc=with_pc, with_adv2=with_adv2), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [
                    _model("p-a", "m-a", "fam-a"),
                    _model("p-b", "m-b", "fam-b"),
                    _model("p-adv1", "m-adv1", "fam-exec"),
                ]
                if with_pc:
                    models.append(_model("p-c", "m-c", "fam-c", tier="tier_s"))
                if with_adv2:
                    models.append(_model("p-adv2", "m-adv2", "fam-exec"))
                orch = _MockOrch(root, models=models, policy_dict={
                    "advisory_seats_enabled": True,
                    "advisory_seat_count": 1,
                    "audit_quorum_shortage_strategy": strategy,
                    "degraded_audit_fallback_tiers": ["tier_s"],
                    "audit_capability_policy": {"advisory_seat_tool_access": "any"},
                })
                pkg = _package(root, "WP-20", authors=[str(_author_receipt(root, "WP-20", "fam-exec", "p-exec:m-exec"))])
                adv_pools = []

                def _disp(args):
                    seat = _seat_for(models, args)
                    if args.audit_exec_seat == "ADVISORY-1":
                        adv_pools.append(args.audit_seat_pool)
                        if len(adv_pools) == 1:
                            rec, _ = _write_audit_receipt(args, seat, semantic="timeout", exit_code=124, verdict="FAIL")
                            rec["status"] = "dispatched"
                            rec["execution"]["error_code"] = "executor_idle_timeout"
                            rec["execution"]["executor_error_code"] = "executor_idle_timeout"
                            rec["execution"]["qualified_stop_proven"] = True
                            return rec, 124
                    return _write_audit_receipt(args, seat, verdict="CLEAR" if args.audit_exec_seat == "ADVISORY-1" else "PASS")

                res = _run_with_orch(orch, {"WP-20": pkg}, _disp)
                wp = res["packages"]["WP-20"]
                self.assertEqual(wp["status"], expect_status, wp)
                if expect_status == "completed":
                    self.assertEqual(adv_pools, ["p-adv1", "p-adv2"])
                    self.assertEqual(wp["seats"]["REVIEW-1"]["profile_id"], "p-a:m-a")
                    self.assertEqual(wp["seats"]["SUP-1"]["profile_id"], "p-b:m-b")
                    if with_pc:
                        self.assertEqual(wp["seats"]["REVIEW-2"]["profile_id"], "p-c:m-c")
                    adv_map = {s["role"]: s for s in wp["advisory_seats"]}
                    self.assertEqual(adv_map["ADVISORY-1"]["profile_id"], "p-adv2:m-adv2")
                    sr = res["shortage_decisions"]["WP-20"]
                    self.assertEqual(sr["decision_id"], sr["capability_snapshot"]["allocation_decision_id"])
                else:
                    self.assertEqual(wp.get("defer_reason"), "shortage_advisory_required_failed")



if __name__ == "__main__":
    unittest.main()
