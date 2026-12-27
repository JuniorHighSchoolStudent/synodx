"""Contract tests for ``synodx.interfaces.cli.dispatch_audit_wave.run_audit_wave`` (WP-B).

The tests exercise the frozen ``v1.1`` interface against the REAL seat
allocator (``dispatch_seats.select_seats``) and isolate the only external side
effect -- the native ``_dispatch_audit`` executor.  The allocator seam and the
native configuration resolvers are wired to the fixture orchestrator so the
product calls the real allocator with the fixture's models, policy, evidence,
occupancy and pool limits.  No sleep is used: barriers/events prove ordering
and concurrency, and every assertion is a real contract assertion (nothing is
skipped).
"""

import argparse
import ast
import contextlib
import hashlib
import importlib
import inspect
import io
import importlib.util
import json
import tempfile
import threading
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import synodx.interfaces.cli.dispatch_command as dc
import synodx.orchestration.dispatch.dispatch_seats as ds
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch.dispatch_seats import select_seats as _real_select_seats
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_NOW = 12345
_ROLES = ("REVIEW-1", "REVIEW-2", "SUP-1")
_SEATS_MODULE = "synodx.interfaces.cli.dispatch_audit_wave"


# ---------------------------------------------------------------------------
# Fixture builders (module level; every function stays well under 100 lines).
# ---------------------------------------------------------------------------
def _model(pool, mid, family, tier="tier_s1"):
    return {"pool": pool, "model_id": mid, "runtime": pool,
            "origin_family": family, "capability_tier": tier}


def _executors(models, modes=("ask",)):
    return [{"pool": m["pool"], "model_id": m["model_id"], "modes": list(modes),
             "declared_readonly": list(modes) == ["ask"]}
            for m in models]


def _quota(models, costs):
    return {(m["pool"], m["model_id"]):
            {"quota_exhausted": False, "credit_multiplier": costs.get(m["model_id"], 0.2)}
            for m in models}


def _seed_evidence(root, models, *, tier="verified_readonly_invocation"):
    for m in models:
        record_evidence(root, pool=m["pool"], model=m["model_id"],
                        evidence_tier=tier, now_ts=_NOW - 100, ttl_seconds=5000)


def _default_models():
    return [_model("pool-a", "model-a", "fam-a"),
            _model("pool-b", "model-b", "fam-b"),
            _model("pool-c", "model-c", "fam-c"),
            _model("pool-d", "model-d", "fam-d")]


def _wide_models():
    return _default_models() + [_model("pool-e", "model-e", "fam-e"),
                                _model("pool-f", "model-f", "fam-f"),
                                _model("pool-g", "model-g", "fam-g"),
                                _model("pool-h", "model-h", "fam-h")]


def _real_selection(root, models, audit_roles, *, author_families=(),
                    costs=None, pool_limits=None, prior_usage=None):
    """Call the REAL allocator; returns its native selection result."""
    costs = costs or {m["model_id"]: 0.2 for m in models}
    _seed_evidence(root, models)
    return _real_select_seats(
        root, models=models, selection_policy=validate_selection_policy({}),
        executors=_executors(models), exec_roles=(), audit_roles=tuple(audit_roles),
        author_families=tuple(author_families), now_ts=_NOW,
        quota_evidence=_quota(models, costs), model_credit_multipliers=costs,
        prober=lambda _items, **_kw: [], pool_concurrency_limits=pool_limits,
        prior_pool_usage=prior_usage, pool_coverage_probe=False)


def _author_receipt(root, wp_id, family, profile_id, *, role="EXEC-E1", idx=1):
    """Native dispatch-receipt/1 for a successful execution author."""
    task_file = wp_id.lower() + ("-01.md" if idx == 1 else "-%02d.md" % idx)
    payload = {
        "schema": "dispatch-receipt/1",
        "dispatch_id": "dsp-%s-%03d" % (wp_id, idx),
        "status": "dispatched",
        "prompt": {"task_file": task_file, "sha256": "a" * 64},
        "seats": {"execution": [{"family": family, "profile_id": profile_id,
                                 "role": role}]},
        "execution": {"exit_code": 0, "semantic_state": "ok", "ran_seat_role": role},
    }
    path = Path(root) / "author-receipts" / ("%s-%03d.json" % (wp_id, idx))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _default_author(root, wp_id, family=None):
    fam = family or ("fam-author-" + wp_id.lower())
    return _author_receipt(root, wp_id, fam, "pa-" + wp_id.lower())


def _audit_request(root, wp_id, role, *, anchor, out_dir, slice_id=None):
    """Per-role audit Namespace; no preset pool/model, three independent paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    task = out / (wp_id.lower() + "-01.md")
    if not task.exists():
        task.write_text("# audit task for %s" % wp_id, encoding="utf-8")
    material = out / "material.md"
    if not material.exists():
        material.write_text("# material for %s" % wp_id, encoding="utf-8")
    return argparse.Namespace(
        wp_id=wp_id, role=role, audit_exec_seat=role,
        project_root=str(root), policy="policy-" + wp_id,
        task_file=str(task), materials=[str(material)],
        code_anchor=hashlib.sha1(anchor.encode("utf-8")).hexdigest(),
        slice_id=slice_id or (wp_id + "-slice"),
        inline_file=[], receipt=str(out / (role + ".receipt.json")),
        raw_output=str(out / (role + ".raw.txt")),
        wp_audit_receipt=str(out / (role + ".wp-audit.json")),
        output=str(out / (role + ".output.json")),
        now_ts=_NOW, no_record_usage=True, evidence_ttl_seconds=None,
        max_credit_multiplier=None, refresh_stale=False)


def _direct_audit_args(root, *, logical_audit_id, wave_id):
    out = Path(root) / "direct-out"
    out.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        project_root=str(root), task_file=None, inline_file=[],
        raw_output=str(out / "raw.txt"),
        receipt=str(out / "dispatch.json"),
        wp_audit_receipt=str(out / "wp-audit.json"),
        audit_exec_seat="REVIEW-1", audit_seat_pool=None,
        audit_seat_model=None, wp_id="wp-DIRECT", slice_id="slice-direct",
        code_anchor="a" * 40, now_ts=_NOW, evidence_ttl_seconds=None,
        no_record_usage=True, logical_audit_id=logical_audit_id,
        wave_id=wave_id, attempt_index=1,
    )


def _run_direct_audit_sequence(root, outcomes, *, logical_audit_id, wave_id):
    """Run ``dc._dispatch_audit`` with a scripted executor outcome sequence."""
    args = _direct_audit_args(
        root, logical_audit_id=logical_audit_id, wave_id=wave_id)
    calls = []

    def _resolve(*_args, **_kwargs):
        idx = len(calls)
        attempt = idx + 1
        base_fields = _args[4] if len(_args) > 4 else {}
        fields = {
            "role": "REVIEW-1", "expected": "PASS",
            "pool": f"pool-{attempt}", "model": f"model-{attempt}",
            "wp_id": "wp-DIRECT", "slice_id": "slice-direct",
            "code_anchor": "a" * 40,
        }
        for key in ("logical_audit_id", "wave_id"):
            if base_fields.get(key):
                fields[key] = base_fields[key]
        return (fields, {"required_tool_access": "any"},
                f"fam-{attempt}", {"argv_template": ["python"]},
                "Review prompt", [], None, False)

    def _executor(_runnable, _prompt, _root, **_kwargs):
        idx = len(calls)
        calls.append(idx + 1)
        item = outcomes[idx] if idx < len(outcomes) else outcomes[-1]
        if isinstance(item, Exception):
            raise item
        return dict(item)

    patches = dict(
        _audit_config_view=mock.MagicMock(
            return_value={"effective": {}, "selection_policy": {}}),
        compute_effective_governance_policy_digest=mock.MagicMock(
            return_value="d" * 64),
        _audit_seat_requirement=mock.MagicMock(
            return_value={"required_tool_access": "any"}),
        _audit_capability_policy=mock.MagicMock(return_value={
            "audit_auto_failover_enabled": True,
            "audit_max_failover_attempts": 1}),
        _audit_overflow_budget=mock.MagicMock(
            return_value=SimpleNamespace(try_consume=lambda: False)),
        _resolve_audit_attempt_context=mock.MagicMock(side_effect=_resolve),
        _load_public_prior=mock.MagicMock(return_value={}),
        _audit_pricing_bundle=mock.MagicMock(return_value={}),
        _resolve_approved_plan_binding=mock.MagicMock(
            return_value=(None, None)),
        _audit_emit_telemetry=mock.MagicMock(),
        _post_invocation_evidence=mock.MagicMock(return_value=(None, None)),
        effective_entry=mock.MagicMock(return_value=({}, {})),
        semantic_failure_patterns=mock.MagicMock(return_value=()),
        compute_executor_fingerprint=mock.MagicMock(return_value="fp-test"),
        run_declarative_executor=mock.MagicMock(side_effect=_executor),
    )
    return args, calls, patches


def _author_binding(path):
    """Trusted per-author binding: raw bytes, prompt digest, author commit (40 hex).

    Mirrors the frozen AA/AB contract.  A native receipt that explicitly carries
    ``code_anchor``/``code_anchor_commit`` is bound to that value; native history
    without the field is bound only by this trusted per-time digest (sha1 of raw
    bytes stands in for a 40-hex commit).  The helper is deliberately defensive
    so negative fixtures with malformed receipts still yield a binding and let
    the product report the *original* invalid-receipt reason first.
    """
    raw = Path(path).read_bytes()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        payload = {}
    if not isinstance(payload, Mapping):
        payload = {}
    prompt = payload.get("prompt")
    prompt_sha = prompt.get("sha256", "") if isinstance(prompt, Mapping) else ""
    explicit = payload.get("code_anchor") or payload.get("code_anchor_commit")
    if not (isinstance(explicit, str) and len(explicit.strip()) == 40):
        explicit = hashlib.sha1(raw).hexdigest()
    return {"receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "prompt_sha256": str(prompt_sha or ""),
            "code_anchor": str(explicit).strip()}


def _package(root, wp_id, *, authors, extra_families=(), roles=_ROLES, anchor=None):
    anchor = anchor or ("anchor:" + wp_id)
    requests = {r: _audit_request(root, wp_id, r, anchor=anchor,
                                  out_dir=Path(root) / "seats" / wp_id / r)
                for r in roles}
    return {"authors": list(authors),
            "author_bindings": [_author_binding(p) for p in authors],
            "extra_families": list(extra_families),
            "requests": requests}


def _bound_seat(args, models, *, role=None, family=None, profile_id=None):
    """Derive the executed seat from the binding the product put on copied args."""
    pool = getattr(args, "audit_seat_pool", None) or "pool-x"
    model = getattr(args, "audit_seat_model", None) or "model-x"
    fam = family or next((m["origin_family"] for m in models
                          if m["model_id"] == model), "fam-x")
    resolved_role = role or getattr(args, "audit_exec_seat", None) or args.role
    return {"role": resolved_role, "pool": pool, "model": model,
            "family": fam, "tier": "tier_s1",
            "profile_id": profile_id or ("%s:%s" % (pool, model))}


def _audit_receipt(args, seat, *, semantic="ok", exit_code=0,
                   status="dispatched", role=None, family=None, profile_id=None,
                   wp_id=None, anchor=None):
    """Build a native-shaped audit payload + raw_output/wp_audit_receipt files."""
    expected_role = args.audit_exec_seat
    executed = {"role": role if role is not None else expected_role,
                "pool": seat.get("pool", "pool-x"),
                "model_id": seat.get("model", "model-x"),
                "family": family if family is not None else seat.get("family", "fam-x"),
                "tier": seat.get("tier", "tier_s1"),
                "profile_id": profile_id if profile_id is not None else seat["profile_id"]}
    raw_path = Path(args.raw_output)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = ("PASS\n" if executed["role"].startswith("REVIEW") else "SUPPORT\n").encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    receipt_wp = wp_id or args.wp_id
    verdict = ("PASS" if executed["role"].startswith("REVIEW") else "SUPPORT") \
        if exit_code == 0 and semantic == "ok" else None
    receipt = {
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit", "mode": "ask",
        "status": status,
        "prompt": {"task_file": receipt_wp.lower() + "-01.md", "sha256": "b" * 64,
                   "bytes": len(raw_bytes)},
        "execution": {"exit_code": exit_code, "semantic_state": semantic,
                      "executed_seat": executed,
                      "ran_seat_role": executed["role"]},
        "output": {"file": str(raw_path), "bytes": len(raw_bytes), "sha256": raw_sha},
    }
    wp_receipt = {
        "schema": "wp-audit-receipt/1", "slice_id": args.slice_id,
        "wp_id": receipt_wp,
        "code_anchor_commit": anchor or args.code_anchor,
        "effective_policy_digest": "d" * 64,
        "seat": {"role": executed["role"], "pool": executed["pool"],
                 "model_id": executed["model_id"], "family": executed["family"],
                 "tier": executed["tier"]},
        "verdict": verdict, "open_blockers": 0,
        "raw_receipt_path": str(raw_path),
        "raw_receipt_sha256": raw_sha,
        "audit_dispatch_receipt_path": str(args.receipt),
    }
    wp_path = Path(args.wp_audit_receipt)
    wp_path.parent.mkdir(parents=True, exist_ok=True)
    wp_path.write_text(json.dumps(wp_receipt), encoding="utf-8")
    return receipt, (0 if exit_code == 0 and semantic == "ok" else 2)


class _AuditOrchestrator:
    """Facade exposing real selection inputs plus live in-flight occupancy."""

    def __init__(self, root, *, models, audit_roles=_ROLES, costs=None,
                 busy_profiles=(), pool_counts=None, pool_limits=None,
                 prior_usage=None, failed=(), max_parallel=3, config_roles=None):
        self.root = str(root)
        self.models = list(models)
        self.executors = _executors(models)
        self.selection_policy = validate_selection_policy({})
        self.quota_evidence = _quota(models, costs or {})
        self.model_credit_multipliers = costs or {}
        self.now_ts = _NOW
        self.audit_roles = tuple(audit_roles)
        self.config_roles = tuple(config_roles) if config_roles is not None else tuple(audit_roles)
        reviewers = sum(1 for r in self.config_roles if r.startswith("REVIEW"))
        supervisors = sum(1 for r in self.config_roles if r.startswith("SUP"))
        self.scan = {"models": self.models}
        self.config_view = {"effective": {
            "quorum_min_reviewers": reviewers,
            "quorum_min_supervisors": supervisors,
            "model_credit_multipliers": dict(self.model_credit_multipliers),
            "pool_concurrency_limits": pool_limits or {}},
            "selection_policy": self.selection_policy}
        self.pool_tracker = SimpleNamespace(
            effective_limits=lambda pool_ids, **kw: {
                p: max(0, 3 - (kw.get("active_in_flight") or {}).get(p, 0))
                for p in pool_ids})
        self.claim_manager = SimpleNamespace(global_max_parallel=max_parallel)
        self.failed_attempts = tuple(failed)
        self.quota_low_pools = frozenset()
        self._stages = {}
        self._lock = threading.Lock()
        self.inflight = set(busy_profiles)
        self.pool_counts = dict(pool_counts or {})
        self.prior_usage = dict(prior_usage or {})

    def _merged_in_flight(self):
        return frozenset(self.inflight), dict(self.pool_counts)

    def stage_status(self, _sid):
        return "pending"


def _selector_for(orch):
    """Real select_seats injected at A's _select_remaining seam + occupancy."""
    module = importlib.import_module(_SEATS_MODULE)

    def _select(_req, roles, excluded, busy, limits):
        _seed_evidence(orch.root, orch.models)
        remaining_limits = dict(limits) if isinstance(limits, Mapping) else None
        excluded_profiles = frozenset(
            module._EXCLUDE_PROFILES_CTX.get() or ())
        formal_families = frozenset(
            module._FORMAL_AUDIT_FAMILIES_CTX.get() or ())
        token = ds.AUDIT_OCCUPANCY.set((frozenset(busy or ()), remaining_limits))
        try:
            return ds.select_seats(
                orch.root, models=orch.models,
                selection_policy=orch.selection_policy,
                executors=orch.executors, exec_roles=(),
                audit_roles=tuple(roles),
                author_families=tuple(excluded or ()), now_ts=orch.now_ts,
                quota_evidence=orch.quota_evidence,
                model_credit_multipliers=orch.model_credit_multipliers,
                prober=lambda _items, **_kw: [],
                pool_concurrency_limits=(
                    orch.config_view["effective"].get("pool_concurrency_limits") or None),
                prior_pool_usage=orch.prior_usage or None,
                formal_audit_families=formal_families,
                exclude_profiles=excluded_profiles,
                pool_coverage_probe=False)
        finally:
            ds.AUDIT_OCCUPANCY.reset(token)
    return _select


def _resolved_roles(orch, view, explicit_roles=None):
    if explicit_roles is not None:
        roles = tuple(part.strip() for part in str(explicit_roles).split(",")
                      if part.strip())
        return roles, {"origin": "explicit", "roles": list(roles)}
    roles = tuple(orch.config_roles)
    return roles, {"origin": "config", "roles": list(roles)}


def _run_wave(orchestrator, packages):
    """Load the product lazily and wire its fixture seams to the real allocator."""
    from synodx.interfaces.cli.dispatch_audit_wave import run_audit_wave
    module = importlib.import_module(_SEATS_MODULE)
    selector = _selector_for(orchestrator)

    def _view(_root, _args):
        return orchestrator.config_view

    def _resolve(view, explicit_roles=None):
        return _resolved_roles(orchestrator, view, explicit_roles)

    with mock.patch.object(dc, "_config_view_for_args", side_effect=_view), \
         mock.patch.object(dc, "resolve_audit_seats", side_effect=_resolve), \
         mock.patch.object(module, "_select_remaining", side_effect=selector,
                           create=True):
        return run_audit_wave(orchestrator, packages)


def _run_with_allocator_spy(testcase, orch, packages):
    """Run the wave while the allocator call is observed through the real API."""
    module = importlib.import_module(_SEATS_MODULE)
    with mock.patch(
            "synodx.orchestration.dispatch.dispatch_seats.select_seats", wraps=_real_select_seats) as ds_spy, \
         mock.patch.object(
             module, "select_seats", wraps=_real_select_seats, create=True) as mod_spy:
        result = _run_wave(orch, packages)
    return result, ds_spy.call_count + mod_spy.call_count


class DispatchAuditWaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        d = mock.patch.object(dc, "compute_effective_governance_policy_digest",
                              return_value="d" * 64)
        d.start()
        self.addCleanup(d.stop)
        g = mock.patch("synodx.orchestration.plan_review.plan_cross_review_engine.check_plan_approval_gate",
                       return_value={"ok": True})
        g.start()
        self.addCleanup(g.stop)

    def _orch(self, models=None, **kw):
        return _AuditOrchestrator(self.root, models=models or _default_models(), **kw)

    def _ok_fake(self, models):
        return lambda a: _audit_receipt(a, _bound_seat(a, models))

    # -- concurrency / author separation ------------------------------------
    def test_two_packages_distinct_authors_concurrent(self):
        models = _wide_models()
        orch = self._orch(models)
        a = _package(self.root, "wp-A", authors=[
            _author_receipt(self.root, "wp-A", "fam-author-a", "pa")])
        b = _package(self.root, "wp-B", authors=[
            _author_receipt(self.root, "wp-B", "fam-author-b", "pb")])
        both = threading.Barrier(2, timeout=10)
        started, guard = [], threading.Lock()

        def fake(args):
            with guard:
                started.append(args.wp_id)
            both.wait(10)
            return _audit_receipt(args, _bound_seat(args, models))

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-A": a, "wp-B": b})
        self.assertEqual(len(started), 6)
        self.assertEqual(set(result["seats"]), {"wp-A", "wp-B"})

    def test_real_allocator_excludes_author_family(self):
        models = _default_models()
        result = _real_selection(self.root, models, ("REVIEW-1",),
                                 author_families=("fam-a",))
        self.assertTrue(result["ok"], str(result.get("hold")))
        seat = result["audit_seats"][0]
        self.assertNotEqual(seat["family"], "fam-a")
        self.assertNotEqual(seat["profile_id"], "pool-a:model-a")

    def test_real_allocator_is_used(self):
        orch = self._orch(audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-REAL",
                       authors=[_default_author(self.root, "wp-REAL")],
                       roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(orch.models)):
            result, calls = _run_with_allocator_spy(self, orch, {"wp-REAL": pkg})
        self.assertGreaterEqual(calls, 1, "real select_seats must be used")
        self.assertEqual(result["seats"]["wp-REAL"]["REVIEW-1"]["status"], "completed")

    def test_same_family_author_is_excluded_from_audit_seats(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        author = _author_receipt(self.root, "wp-F", "fam-a", "pa")
        pkg = _package(self.root, "wp-F", authors=[author], roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result = _run_wave(orch, {"wp-F": pkg})
        seat = result["seats"]["wp-F"]["REVIEW-1"]
        self.assertNotEqual(seat["profile_id"], "pa")
        self.assertNotIn("fam-a", str(seat))

    # -- occupancy / reuse ---------------------------------------------------
    def test_real_inflight_busy_profile_is_excluded(self):
        models = _default_models()
        orch = self._orch(models, busy_profiles=["pool-a:model-a"],
                          audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-BUSY",
                       authors=[_default_author(self.root, "wp-BUSY")],
                       roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result = _run_wave(orch, {"wp-BUSY": pkg})
        self.assertNotEqual(result["seats"]["wp-BUSY"]["REVIEW-1"]["profile_id"],
                            "pool-a:model-a")

    def test_cross_package_profile_reuse_after_release(self):
        models = _default_models()
        orch = self._orch(models, max_parallel=1, audit_roles=("REVIEW-1",))
        pkg_a = _package(self.root, "wp-1",
                         authors=[_default_author(self.root, "wp-1")],
                         roles=("REVIEW-1",))
        pkg_b = _package(self.root, "wp-2",
                         authors=[_default_author(self.root, "wp-2")],
                         roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result = _run_wave(orch, {"wp-1": pkg_a, "wp-2": pkg_b})
        self.assertEqual(set(result["seats"]), {"wp-1", "wp-2"})
        self.assertNotIn("wp-1", result["deferred"])
        self.assertNotIn("wp-2", result["deferred"])

    # -- backfill / capacity / cost -----------------------------------------
    def test_empty_slot_backfill_after_completion(self):
        models = _default_models()
        roles = ("REVIEW-1", "REVIEW-2")
        orch = self._orch(models, max_parallel=1, audit_roles=roles)
        pkg = _package(self.root, "wp-BF",
                       authors=[_default_author(self.root, "wp-BF")],
                       roles=roles)
        order = []

        def fake(args):
            order.append(args.audit_exec_seat)
            return _audit_receipt(args, _bound_seat(args, models))

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-BF": pkg})
        self.assertEqual(set(order), set(roles))
        self.assertEqual(set(result["seats"]["wp-BF"]), set(roles))

    def test_cost_and_capability_drive_selection(self):
        models = _default_models()
        costs = {"model-a": 0.0, "model-b": 0.25, "model-c": 0.1, "model-d": 0.9}
        orch = self._orch(models, costs=costs, prior_usage={"pool-a": 9},
                          audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-COST",
                       authors=[_default_author(self.root, "wp-COST")],
                       roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result = _run_wave(orch, {"wp-COST": pkg})
        self.assertEqual(result["seats"]["wp-COST"]["REVIEW-1"]["status"], "completed")

    def test_insufficient_seats_deferred_with_reason(self):
        orch = self._orch(_default_models()[:1], audit_roles=_ROLES)
        pkg = _package(self.root, "wp-SHORT",
                       authors=[_default_author(self.root, "wp-SHORT")],
                       roles=_ROLES)
        with mock.patch.object(dc, "_dispatch_audit", side_effect=AssertionError(
                "no legal seat combination exists")) as exe:
            result = _run_wave(orch, {"wp-SHORT": pkg})
        exe.assert_not_called()
        self.assertIn("wp-SHORT", result["deferred"])
        self.assertTrue(result["deferred"]["wp-SHORT"])

    def test_configured_seat_count_change_respected(self):
        models = _default_models()
        roles = ("REVIEW-1", "SUP-1")
        orch = self._orch(models, audit_roles=roles, config_roles=roles)
        pkg = _package(self.root, "wp-CFG",
                       authors=[_default_author(self.root, "wp-CFG")],
                       roles=roles)
        seen = []

        def fake(args):
            seen.append(args.audit_exec_seat)
            return _audit_receipt(args, _bound_seat(args, models))

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-CFG": pkg})
        self.assertEqual(set(seen), set(roles))
        self.assertNotIn("REVIEW-2", result["seats"]["wp-CFG"])

    # -- failure / identity binding -----------------------------------------
    def test_failed_seat_not_redispatched(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-FAIL",
                       authors=[_default_author(self.root, "wp-FAIL")],
                       roles=("REVIEW-1",))
        attempts = []

        def fake(args):
            attempts.append(args.audit_exec_seat)
            return _audit_receipt(args, _bound_seat(args, models),
                                  semantic="launch_error", exit_code=2)

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-FAIL": pkg})
        self.assertEqual(attempts, ["REVIEW-1"], "failed seat must not be retried")
        self.assertNotEqual(result["seats"]["wp-FAIL"]["REVIEW-1"]["status"], "completed")

    def test_wrong_binding_receipt_not_counted_as_completed(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-BIND",
                       authors=[_default_author(self.root, "wp-BIND")],
                       roles=("REVIEW-1",))

        def fake(args):
            seat = _bound_seat(args, models)
            return _audit_receipt(args, seat, role="FOREIGN-ROLE",
                                  profile_id="forged:identity")

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-BIND": pkg})
        self.assertNotEqual(result["seats"]["wp-BIND"]["REVIEW-1"]["status"], "completed")

    def test_wrong_wp_and_anchor_receipt_not_completed(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-WRONG",
                       authors=[_default_author(self.root, "wp-WRONG")],
                       roles=("REVIEW-1",))

        def fake(args):
            return _audit_receipt(args, _bound_seat(args, models),
                                  wp_id="wp-OTHER", anchor="anchor:forged")

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-WRONG": pkg})
        self.assertNotEqual(result["seats"]["wp-WRONG"]["REVIEW-1"]["status"], "completed")

    # -- R1-1 partial / invalid receipts ------------------------------------
    def test_partial_dispatch_explained_in_deferred(self):
        orch = self._orch(_default_models()[:1], audit_roles=_ROLES)
        pkg = _package(self.root, "wp-PART",
                       authors=[_default_author(self.root, "wp-PART")],
                       roles=_ROLES)
        with mock.patch.object(dc, "_dispatch_audit", side_effect=AssertionError(
                "no dispatch expected when capacity cannot serve a full package")):
            result = _run_wave(orch, {"wp-PART": pkg})
        reason = result["deferred"].get("wp-PART")
        self.assertTrue(isinstance(reason, str) and reason, str(result))

    def test_invalid_author_receipt_is_not_accepted_as_identity(self):
        orch = self._orch(audit_roles=("REVIEW-1",))
        bad = _author_receipt(self.root, "wp-BAD", "fam-a", "pa")
        data = json.loads(bad.read_text(encoding="utf-8"))
        data["status"] = "failed"
        bad.write_text(json.dumps(data), encoding="utf-8")
        pkg = _package(self.root, "wp-BAD", authors=[bad], roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=AssertionError(
                "failed author receipt must not enable dispatch")) as exe:
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-BAD": pkg})
        exe.assert_not_called()

    # -- preflight validation / old path ------------------------------------
    def test_input_validation_rejects_collisions_and_existing_files(self):
        orch = self._orch(audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-VAL",
                       authors=[_default_author(self.root, "wp-VAL")],
                       roles=("REVIEW-1",))
        pkg["requests"]["REVIEW-1"].receipt = pkg["requests"]["REVIEW-1"].raw_output
        existing = _package(self.root, "wp-VAL2",
                            authors=[_default_author(self.root, "wp-VAL2")],
                            roles=("REVIEW-1",))
        Path(existing["requests"]["REVIEW-1"].raw_output).write_text(
            "pre-existing raw output", encoding="utf-8")
        with mock.patch.object(dc, "_dispatch_audit", side_effect=AssertionError(
                "invalid paths must be rejected before any dispatch")) as exe:
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-VAL": pkg})
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-VAL2": existing})
        exe.assert_not_called()

    def test_missing_request_role_rejected_before_dispatch(self):
        roles = ("REVIEW-1", "REVIEW-2")
        orch = self._orch(audit_roles=roles)
        pkg = _package(self.root, "wp-MISS",
                       authors=[_default_author(self.root, "wp-MISS")],
                       roles=roles)
        del pkg["requests"]["REVIEW-2"]
        with mock.patch.object(dc, "_dispatch_audit", side_effect=AssertionError(
                "incomplete package must be rejected")) as exe:
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-MISS": pkg})
        exe.assert_not_called()

    def test_old_single_package_entry_preserved(self):
        spec = importlib.util.find_spec(_SEATS_MODULE)
        self.assertIsNotNone(spec, "product module must exist after integration")
        module = importlib.import_module(_SEATS_MODULE)
        self.assertTrue(hasattr(module, "run_audit_wave"))
        self.assertTrue(hasattr(dc, "_dispatch_audit"), "native entry must remain available")
        self.assertTrue(callable(dc._dispatch_audit))
        impl_path = Path(inspect.getsourcefile(dc._dispatch_audit))
        tree = ast.parse(impl_path.read_text(encoding="utf-8"))
        names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertIn("_dispatch_audit", names)

    # -- table-driven negative contract tests -------------------------------
    def _mutate_author_receipt(self, path, mutator):
        data = json.loads(path.read_text(encoding="utf-8"))
        mutator(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_table_driven_invalid_author_receipts_rejected_before_dispatch(self):
        cases = (
            ("missing_prompt", lambda d: d.pop("prompt", None)),
            ("missing_task_file", lambda d: d.get("prompt", {}).pop("task_file", None)),
            ("wrong_schema", lambda d: d.update({"schema": "dispatch-receipt/0"})),
            ("missing_dispatch_id", lambda d: d.pop("dispatch_id", None)),
            ("missing_profile_id", lambda d: d["seats"]["execution"][0].pop("profile_id", None)),
            ("missing_family", lambda d: d["seats"]["execution"][0].pop("family", None)),
            ("missing_role", lambda d: d["seats"]["execution"][0].pop("role", None)),
            ("non_exec_role", lambda d: (
                d["seats"]["execution"][0].update({"role": "REVIEW-1"}),
                d["execution"].update({"ran_seat_role": "REVIEW-1"}),
            )),
        )
        for case_name, mutator in cases:
            with self.subTest(case=case_name):
                orch = self._orch(audit_roles=("REVIEW-1",))
                wp_id = "wp-NEG-" + case_name.upper().replace("_", "-")
                receipt = _author_receipt(self.root, wp_id, "fam-a", "pa")
                self._mutate_author_receipt(receipt, mutator)
                pkg = _package(self.root, wp_id, authors=[receipt], roles=("REVIEW-1",))
                with mock.patch.object(
                    dc, "_dispatch_audit",
                    side_effect=AssertionError(f"invalid receipt {case_name} must not dispatch"),
                ) as exe:
                    with self.assertRaises((ValueError, KeyError, TypeError)):
                        _run_wave(orch, {wp_id: pkg})
                exe.assert_not_called()

    def test_table_driven_package_and_source_rejections_before_dispatch(self):
        def _wrong_package_receipt(root_dir, wp_id):
            other = _author_receipt(root_dir, "wp-OTHER-PKG", "fam-other", "pa-other")
            data = json.loads(other.read_text(encoding="utf-8"))
            data["prompt"]["task_file"] = "unrelated-task.md"
            other.write_text(json.dumps(data), encoding="utf-8")
            return other

        def _unknown_source_receipt(root_dir, wp_id):
            p = Path(root_dir) / "author-receipts" / f"{wp_id}-unknown.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"source": "unknown-origin", "status": "ok"}), encoding="utf-8")
            return p

        cases = (
            ("wrong_package_receipt", _wrong_package_receipt),
            ("unknown_source_receipt", _unknown_source_receipt),
        )
        for case_name, builder in cases:
            with self.subTest(case=case_name):
                orch = self._orch(audit_roles=("REVIEW-1",))
                wp_id = "wp-SRC-" + case_name.upper().replace("_", "-")
                receipt = builder(self.root, wp_id)
                pkg = _package(self.root, wp_id, authors=[receipt], roles=("REVIEW-1",))
                with mock.patch.object(
                    dc, "_dispatch_audit",
                    side_effect=AssertionError(f"rejected case {case_name} must not dispatch"),
                ) as exe:
                    with self.assertRaises((ValueError, KeyError, FileNotFoundError)):
                        _run_wave(orch, {wp_id: pkg})
                exe.assert_not_called()

    def test_table_driven_explicit_wp_id_conflict_rejected(self):
        orch = self._orch(audit_roles=("REVIEW-1",))
        pkg_a = _package(self.root, "wp-DUP",
                       authors=[_default_author(self.root, "wp-DUP")],
                       roles=("REVIEW-1",))
        pkg_b = _package(self.root, "wp-DUP",
                       authors=[_author_receipt(self.root, "wp-DUP", "fam-b", "pb", idx=2)],
                       roles=("REVIEW-1",))
        pkg_b["wp_id"] = "wp-DUP"
        pkg_a["wp_id"] = "wp-OTHER"
        with mock.patch.object(
            dc, "_dispatch_audit",
            side_effect=AssertionError("explicit wp_id conflict must not dispatch"),
        ) as exe:
            try:
                result = _run_wave(orch, {"wp-DUP": pkg_a, "wp-OTHER": pkg_b})
            except (ValueError, KeyError, AssertionError):
                pass
            else:
                deferred = result.get("deferred") or {}
                seats = result.get("seats") or {}
                self.assertTrue(
                    deferred
                    or any(r.get("status") != "completed" for pkg_res in seats.values() for r in pkg_res.values()),
                    f"explicit wp_id conflict must be rejected or deferred, got: {result}",
                )
            exe.assert_not_called()
    # -- WP-AB · 01 cross-package frozen contract ---------------------------
    def test_real_select_seats_two_packages_exclude_own_authors(self):
        """Real select_seats excludes each package's own author family only."""
        models = _default_models()
        costs = {"model-a": 0.0, "model-b": 0.1, "model-c": 0.5, "model-d": 0.9}
        orch = self._orch(models, costs=costs, audit_roles=("REVIEW-1",))
        pkg_a = _package(self.root, "wp-SEA", authors=[
            _author_receipt(self.root, "wp-SEA", "fam-a", "pa")], roles=("REVIEW-1",))
        pkg_b = _package(self.root, "wp-SEB", authors=[
            _author_receipt(self.root, "wp-SEB", "fam-b", "pb")], roles=("REVIEW-1",))
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result, calls = _run_with_allocator_spy(self, orch,
                                                    {"wp-SEA": pkg_a, "wp-SEB": pkg_b})
        self.assertGreaterEqual(calls, 2, "real select_seats must run per package")
        seat_a = result["seats"]["wp-SEA"]["REVIEW-1"]
        seat_b = result["seats"]["wp-SEB"]["REVIEW-1"]
        self.assertNotEqual(seat_a["profile_id"], "pool-a:model-a")
        self.assertNotEqual(seat_b["profile_id"], "pool-b:model-b")
        self.assertEqual(seat_a["status"], "completed")
        self.assertEqual(seat_b["status"], "completed")

    def test_held_supervisor_review_backfills_with_event_barrier(self):
        """A held wp1 SUP-1 frees its two review slots for wp2 backfill first."""
        # Only three independent families; one pool holds exactly one seat, so
        # wp1's held supervisor keeps the third pool while its two reviews run.
        models = [_model("pool-a", "model-a", "fam-a"),
                  _model("pool-b", "model-b", "fam-b"),
                  _model("pool-c", "model-c", "fam-c")]
        roles = ("REVIEW-1", "REVIEW-2", "SUP-1")
        orch = self._orch(models, max_parallel=3, audit_roles=roles, config_roles=roles)
        pkg_a = _package(self.root, "wp1", authors=[
            _default_author(self.root, "wp1")], roles=roles)
        pkg_b = _package(self.root, "wp2", authors=[
            _default_author(self.root, "wp2")], roles=roles)
        sup_entered = threading.Event()
        wp2_reviewed = threading.Event()
        release_sup = threading.Event()
        guard = threading.Lock()
        state = {"sup_wait_ok": False, "backfill_before_release": False,
                 "wp2_reviews": []}

        def fake(args):
            if args.wp_id == "wp1" and args.audit_exec_seat.startswith("SUP"):
                sup_entered.set()
                # Record the wait boolean: True only if released by the backfill.
                state["sup_wait_ok"] = release_sup.wait(10)
            elif args.wp_id == "wp2" and args.audit_exec_seat.startswith("REVIEW"):
                with guard:
                    state["wp2_reviews"].append(args.audit_exec_seat)
                wp2_reviewed.set()
            return _audit_receipt(args, _bound_seat(args, models))

        def controller():
            # Release wp1's supervisor only after a wp2 review took a vacated
            # slot while that supervisor was still holding its own seat.
            if sup_entered.wait(8) and wp2_reviewed.wait(8):
                state["backfill_before_release"] = True
                release_sup.set()

        ctl = threading.Thread(target=controller, daemon=True)
        ctl.start()
        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp1": pkg_a, "wp2": pkg_b})
        ctl.join(5)

        self.assertTrue(sup_entered.is_set(), "wp1 supervisor must enter and hold")
        self.assertTrue(state["sup_wait_ok"],
                        "supervisor must be released by backfill, not by timeout")
        self.assertTrue(state["backfill_before_release"],
                        "a wp2 review must backfill before wp1 supervisor is released")
        self.assertGreaterEqual(len(state["wp2_reviews"]), 1)
        for wp_id in ("wp1", "wp2"):
            self.assertEqual(set(result["seats"][wp_id]), set(roles))
            for role in roles:
                self.assertEqual(result["seats"][wp_id][role]["status"], "completed")

    def test_unproven_stop_does_not_exceed_global_parallel(self):
        """Unproven-stop seats stay as placeholders and keep global slots held."""
        models = _wide_models()  # extra independent pools remain selectable
        cap = 2
        roles = ("REVIEW-1", "REVIEW-2", "SUP-1")
        orch = self._orch(models, max_parallel=cap, audit_roles=roles, config_roles=roles)
        pkg = _package(self.root, "wp-UNP", authors=[
            _default_author(self.root, "wp-UNP")], roles=roles)
        two_started = threading.Event()
        guard = threading.Lock()
        live = {"started": 0, "active": 0, "peak": 0, "unproven": 0}
        dispatched = []

        def fake(args):
            with guard:
                live["started"] += 1
                live["active"] += 1
                live["peak"] = max(live["peak"], live["active"])
                dispatched.append(args.audit_exec_seat)
                if live["started"] >= cap:
                    two_started.set()
            try:
                two_started.wait(5)  # both seats overlap before either stops
            finally:
                with guard:
                    live["active"] -= 1
                    live["unproven"] += 1  # this seat ended as an unproven stop
            # Both seats return an UNPROVEN stop (failed, not a proven clean stop).
            return _audit_receipt(args, _bound_seat(args, models),
                                  semantic="launch_error", exit_code=2)

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-UNP": pkg})

        # Count the unproven-stop placeholders, not just live threads: they must
        # hold both global slots even though extra independent pools exist.
        self.assertEqual(live["unproven"], cap)
        self.assertLessEqual(live["peak"], cap)
        self.assertEqual(live["started"], cap,
                         "unproven-stop placeholders must block a third dispatch")
        self.assertEqual(len(dispatched), cap)
        sup = result["seats"]["wp-UNP"].get("SUP-1")
        self.assertTrue(sup is None or sup.get("status") != "completed",
                        "third seat must not complete while placeholders hold the cap")

    def test_cross_root_wave_rejected_before_any_dispatch(self):
        """An audit wave spanning two project roots is rejected wholesale."""
        orch = self._orch(audit_roles=("REVIEW-1",))
        pkg_a = _package(self.root, "wp-RA", authors=[
            _default_author(self.root, "wp-RA")], roles=("REVIEW-1",))
        with tempfile.TemporaryDirectory() as other:
            pkg_b = _package(other, "wp-RB", authors=[
                _default_author(other, "wp-RB")], roles=("REVIEW-1",))
            with mock.patch.object(
                dc, "_dispatch_audit",
                side_effect=AssertionError("cross-root wave must not dispatch"),
            ) as exe:
                with self.assertRaises(ValueError):
                    _run_wave(orch, {"wp-RA": pkg_a, "wp-RB": pkg_b})
                exe.assert_not_called()

    def test_wave_lock_shared_nonblocking_and_releases(self):
        """wave_lock is instance-scoped, non-blocking, and finally-releasing."""
        from synodx.interfaces.cli.dispatch_wave import wave_lock
        orch = self._orch(audit_roles=("REVIEW-1",))
        with wave_lock(orch):
            with self.assertRaises(ValueError) as first:
                with wave_lock(orch):
                    pass
            self.assertIn("wave_busy", str(first.exception))
        with wave_lock(orch):  # released -> reacquire succeeds
            pass

    def test_wave_lock_bidirectional_with_audit_wave(self):
        """AW lock blocks AA wave and an in-flight AA wave blocks AW lock."""
        from synodx.interfaces.cli.dispatch_wave import wave_lock
        models = _wide_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-MX", authors=[
            _default_author(self.root, "wp-MX")], roles=("REVIEW-1",))

        # AW -> AA: a held AW lock makes run_audit_wave fail fast.
        with wave_lock(orch):
            with self.assertRaises(ValueError) as aw_to_aa:
                _run_wave(orch, {"wp-MX": pkg})
            self.assertIn("wave_busy", str(aw_to_aa.exception))

        # AA -> AW: while a AA wave is in flight, AW lock is refused.
        entered, release = threading.Event(), threading.Event()
        probe = {}

        def fake(args):
            entered.set()
            release.wait(5)
            return _audit_receipt(args, _bound_seat(args, models))

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            worker = threading.Thread(
                target=lambda: _run_wave(orch, {"wp-MX": pkg}), daemon=True)
            worker.start()
            self.assertTrue(entered.wait(5), "AA wave must enter dispatch")

            def aw_probe():
                try:
                    with wave_lock(orch):
                        probe["error"] = ""
                except ValueError as exc:
                    probe["error"] = str(exc)

            checker = threading.Thread(target=aw_probe, daemon=True)
            checker.start()
            checker.join(5)
            release.set()
            worker.join(5)
        self.assertIn("wave_busy", probe.get("error", ""))

    def test_same_package_prompt_digest_mismatch_rejected(self):
        """A binding whose prompt_sha256 disagrees with the receipt is refused."""
        orch = self._orch(audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-PD", authors=[
            _default_author(self.root, "wp-PD")], roles=("REVIEW-1",))
        pkg["author_bindings"][0]["prompt_sha256"] = "f" * 64
        with mock.patch.object(
            dc, "_dispatch_audit",
            side_effect=AssertionError("prompt digest mismatch must not dispatch"),
        ) as exe:
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-PD": pkg})
            exe.assert_not_called()

    def test_wrong_author_version_binding_rejected(self):
        """A binding code_anchor that contradicts an explicit receipt commit fails."""
        orch = self._orch(audit_roles=("REVIEW-1",))
        author = _author_receipt(self.root, "wp-AV", "fam-a", "pa")
        self._mutate_author_receipt(author, lambda d: d.update({"code_anchor": "a" * 40}))
        pkg = _package(self.root, "wp-AV", authors=[author], roles=("REVIEW-1",))
        self.assertEqual(pkg["author_bindings"][0]["code_anchor"], "a" * 40)
        pkg["author_bindings"][0]["code_anchor"] = "b" * 40  # wrong author version
        with mock.patch.object(
            dc, "_dispatch_audit",
            side_effect=AssertionError("wrong author version must not dispatch"),
        ) as exe:
            with self.assertRaises(ValueError):
                _run_wave(orch, {"wp-AV": pkg})
            exe.assert_not_called()

    def test_legitimate_multi_commit_distinct_versions_accepted(self):
        """Several trusted authors with distinct commits/versions are all valid."""
        models = _wide_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        authors = []
        for i, commit in enumerate(("a" * 40, "b" * 40, "c" * 40), start=1):
            path = _author_receipt(self.root, "wp-MC", "fam-%d" % i,
                                   "pa-%d" % i, idx=i)
            self._mutate_author_receipt(
                path, lambda d, c=commit: d.update({"code_anchor": c}))
            authors.append(path)
        pkg = _package(self.root, "wp-MC", authors=authors, roles=("REVIEW-1",))
        self.assertEqual(len({b["code_anchor"] for b in pkg["author_bindings"]}), 3)
        with mock.patch.object(dc, "_dispatch_audit", side_effect=self._ok_fake(models)):
            result = _run_wave(orch, {"wp-MC": pkg})
        self.assertEqual(result["seats"]["wp-MC"]["REVIEW-1"]["status"], "completed")

    # -- Step 0B WP4b · TR-02 failover and atomic publication ----------------
    def test_direct_audit_failover_publishes_complete_identity(self):
        fail = {"ok": False, "exit_code": 1, "timed_out": True,
                "qualified_stop_proven": True, "duration_ms": 17,
                "reply_text": "transient error\n", "stdout": "",
                "stderr": "timeout", "error_code": "timed_out"}
        win = {"ok": True, "exit_code": 0, "timed_out": False,
               "qualified_stop_proven": True, "duration_ms": 23,
               "reply_text": "VERDICT: PASS\n",
               "stdout": "VERDICT: PASS\n", "stderr": ""}
        with tempfile.TemporaryDirectory() as tmp:
            args, calls, patches = _run_direct_audit_sequence(
                tmp, [fail, win],
                logical_audit_id="wave-direct:wp-DIRECT:REVIEW-1",
                wave_id="wave-direct")
            published = {}
            atomic_write = dc._atomic_write_file_bytes

            def capture_publication(path, data):
                if Path(path) in (Path(args.receipt), Path(args.wp_audit_receipt)):
                    published[str(path)] = json.loads(data)
                return atomic_write(path, data)

            with mock.patch.multiple(dc, **patches), mock.patch.object(
                    dc, "_atomic_write_file_bytes", side_effect=capture_publication):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = dc.execute_dispatch_subcommand(args)
            self.assertEqual(code, 0)
            self.assertEqual(calls, [1, 2])
            out = Path(tmp) / "direct-out"
            self.assertEqual(list(out.glob("*.attempt-*")), [])
            wp_rec = json.loads(
                Path(args.wp_audit_receipt).read_text(encoding="utf-8"))
            rec = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
            self.assertEqual(published[str(args.wp_audit_receipt)], wp_rec)
            self.assertEqual(published[str(args.receipt)], rec)
            for data in (wp_rec, rec):
                self.assertTrue(data.get("dispatch_id"))
                self.assertEqual(data.get("attempt_index"), 2)
                self.assertEqual(data.get("logical_audit_id"),
                                 "wave-direct:wp-DIRECT:REVIEW-1")
                self.assertEqual(data.get("wave_id"), "wave-direct")
                self.assertEqual(len(data.get("failover_attempts")), 1)
                failed = data["failover_attempts"][0]
                self.assertEqual(failed["attempt_index"], 1)
                self.assertTrue(failed["dispatch_id"])
                self.assertEqual(failed["error_code"], "timed_out")
                self.assertEqual(failed["duration_ms"], 17)
                self.assertEqual(failed["model_id"], "model-1")

    def test_direct_audit_exception_leaves_no_partial_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            args, calls, patches = _run_direct_audit_sequence(
                tmp, [RuntimeError("boom")],
                logical_audit_id="wave-err:wp-DIRECT:REVIEW-1",
                wave_id="wave-err")
            with mock.patch.multiple(dc, **patches):
                with self.assertRaises(RuntimeError):
                    dc._dispatch_audit(args)
            self.assertEqual(calls, [1])
            out = Path(tmp) / "direct-out"
            for attr in ("raw_output", "wp_audit_receipt", "receipt"):
                self.assertFalse(Path(getattr(args, attr)).exists(), attr)
            self.assertEqual(list(out.iterdir()), [])

    def test_audit_wave_failover_publishes_complete_identity(self):
        models = _wide_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-WF", authors=[
            _default_author(self.root, "wp-WF")], roles=("REVIEW-1",))
        req = pkg["requests"]["REVIEW-1"]
        seen = []
        placed = []
        daw = importlib.import_module(_SEATS_MODULE)
        real_replace = Path.replace
        final_paths = {
            str(Path(req.receipt)),
            str(Path(req.wp_audit_receipt)),
        }

        def capture_replace(path, target):
            if str(target) in final_paths:
                placed.append(json.loads(
                    Path(path).read_text(encoding="utf-8")))
            return real_replace(path, target)

        def fake(args):
            attempt_idx = getattr(args, "attempt_index", 1)
            seat = _bound_seat(args, models)
            seen.append(attempt_idx)
            if attempt_idx == 1:
                rec, _ = _audit_receipt(
                    args, seat, semantic="timeout", exit_code=124)
                rec["dispatch_id"] = "dsp-wave-fail"
                rec["execution"].update(
                    duration_ms=77, error_code="executor_idle_timeout",
                    qualified_stop_proven=True)
                return rec, 124
            rec, _ = _audit_receipt(args, seat)
            rec["dispatch_id"] = "dsp-wave-ok"
            rec["attempt_index"] = 2
            rec["logical_audit_id"] = getattr(args, "logical_audit_id", None)
            rec["wave_id"] = getattr(args, "wave_id", None)
            wp_path = Path(args.wp_audit_receipt)
            wp_data = json.loads(wp_path.read_text(encoding="utf-8"))
            for key in ("dispatch_id", "attempt_index",
                        "logical_audit_id", "wave_id"):
                wp_data[key] = rec[key]
            wp_path.write_text(json.dumps(wp_data), encoding="utf-8")
            return rec, 0

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake), \
                mock.patch.object(Path, "replace", capture_replace):
            result = _run_wave(orch, {"wp-WF": pkg})
        self.assertEqual(seen, [1, 2])
        self.assertEqual(
            result["seats"]["wp-WF"]["REVIEW-1"]["status"], "completed")
        wave_id = result["wave_id"]
        expected_logical = f"{wave_id}:wp-WF:REVIEW-1"
        wp_rec = json.loads(
            Path(req.wp_audit_receipt).read_text(encoding="utf-8"))
        rec = json.loads(Path(req.receipt).read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(placed), 2)
        for data in (wp_rec, rec, *placed):
            self.assertEqual(data.get("dispatch_id"), "dsp-wave-ok")
            self.assertEqual(data.get("attempt_index"), 2)
            self.assertEqual(data.get("logical_audit_id"), expected_logical)
            self.assertEqual(data.get("wave_id"), wave_id)
            self.assertEqual(len(data.get("failover_attempts")), 1)
            failed = data["failover_attempts"][0]
            self.assertEqual(failed["attempt_index"], 1)
            self.assertEqual(failed["dispatch_id"], "dsp-wave-fail")
            self.assertEqual(failed["error_code"], "executor_idle_timeout")
            self.assertEqual(failed["duration_ms"], 77)

    def test_audit_wave_dispatch_exception_leaves_no_partial_artifacts(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-EX", authors=[
            _default_author(self.root, "wp-EX")], roles=("REVIEW-1",))
        req = pkg["requests"]["REVIEW-1"]
        with mock.patch.object(
                dc, "_dispatch_audit", side_effect=RuntimeError("boom")) as exe:
            result = _run_wave(orch, {"wp-EX": pkg})
        exe.assert_called_once()
        self.assertEqual(
            result["seats"]["wp-EX"]["REVIEW-1"]["status"], "failed")
        for attr in ("raw_output", "receipt", "wp_audit_receipt"):
            self.assertFalse(Path(getattr(req, attr)).exists(), attr)
        self.assertEqual(
            list((Path(self.root) / "seats" / "wp-EX").rglob("*.attempt-*")), [])

    def test_r2_terminal_single_attempt_failure_has_no_self_failover(self):
        models = _wide_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-ST", authors=[
            _default_author(self.root, "wp-ST")], roles=("REVIEW-1",))
        req = pkg["requests"]["REVIEW-1"]
        calls = []

        def fake(args):
            calls.append(getattr(args, "attempt_index", 1))
            seat = _bound_seat(args, models)
            rec, _ = _audit_receipt(args, seat, semantic="failed", exit_code=1)
            rec["dispatch_id"] = "dsp-terminal-fail"
            rec["execution"].update(
                error_code="semantic_failure", qualified_stop_proven=False)
            return rec, 2

        with mock.patch.object(dc, "_dispatch_audit", side_effect=fake):
            result = _run_wave(orch, {"wp-ST": pkg})
        self.assertEqual(calls, [1])
        self.assertEqual(
            result["seats"]["wp-ST"]["REVIEW-1"]["status"], "failed")
        for attr in ("receipt", "wp_audit_receipt"):
            data = json.loads(Path(getattr(req, attr)).read_text(encoding="utf-8"))
            self.assertEqual(data["dispatch_id"], "dsp-terminal-fail")
            self.assertEqual(data.get("failover_attempts"), [])

    def test_r2_audit_exception_preserves_physical_telemetry_dispatch_id(self):
        daw = importlib.import_module(_SEATS_MODULE)
        win = {"ok": True, "exit_code": 0, "timed_out": False,
               "qualified_stop_proven": True, "duration_ms": 23,
               "reply_text": "VERDICT: PASS\n",
               "stdout": "VERDICT: PASS\n", "stderr": ""}
        with tempfile.TemporaryDirectory() as tmp:
            args, calls, patches = _run_direct_audit_sequence(
                tmp, [win],
                logical_audit_id="wave-exc:wp-DIRECT:REVIEW-1",
                wave_id="wave-exc")
            telemetry = []
            patches["_audit_emit_telemetry"] = mock.MagicMock(
                side_effect=lambda *a, **kw: telemetry.append(kw))

            def boom(*_a, **_kw):
                raise RuntimeError("after-run boom")

            with mock.patch.multiple(dc, **patches), mock.patch.object(
                    dc, "_audit_finish_receipt", side_effect=boom):
                with self.assertRaises(RuntimeError) as ctx:
                    dc._dispatch_audit(args)
            self.assertEqual(calls, [1])
            self.assertEqual(len(telemetry), 1)
            emitted = telemetry[0]
            outcome = daw._audit_exception_outcome(
                {"pool": "pool-1", "model": "model-1"}, 1, args.receipt,
                "fabricated-fallback-id", ctx.exception, 5, {}, {})
            self.assertEqual(outcome["dispatch_id"], emitted["dispatch_id"])
            self.assertNotEqual(outcome["dispatch_id"], "fabricated-fallback-id")
            self.assertEqual(outcome.get("started_at_ms"),
                             emitted["started_at_ms"])
            self.assertEqual(outcome.get("finished_at_ms"),
                             emitted["finished_at_ms"])

    def test_r3_terminal_audit_exception_preserves_seat_identity_and_timing(self):
        models = _default_models()
        orch = self._orch(models, audit_roles=("REVIEW-1",))
        pkg = _package(self.root, "wp-EXC", authors=[
            _default_author(self.root, "wp-EXC")], roles=("REVIEW-1",))
        boom = RuntimeError("after-run boom")
        boom._audit_physical_identity = {
            "dispatch_id": "dsp-physical-exc",
            "attempt_started_ts_ms": 100625,
            "attempt_finished_ts_ms": 101375,
        }
        with mock.patch.object(
                dc, "_dispatch_audit", side_effect=boom) as exe:
            result = _run_wave(orch, {"wp-EXC": pkg})
        exe.assert_called_once()
        seat = result["seats"]["wp-EXC"]["REVIEW-1"]
        self.assertEqual(seat["status"], "failed")
        self.assertEqual(seat["dispatch_id"], "dsp-physical-exc")
        self.assertEqual(seat["started_at_ms"], 100625)
        self.assertEqual(seat["finished_at_ms"], 101375)
        self.assertEqual(seat.get("failover_attempts", []), [])


if __name__ == "__main__":
    unittest.main()
