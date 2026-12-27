"""Credit cost routing: config, tier+cost turn routing, seats, allocator, dashboard."""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from synodx.capability_discovery_allocator import (
    AllocationHoldError, allocate_diverse_topology,
)
from synodx.cost_routing_policy import order_models_by_credit
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dispatch_seats import select_seats
from synodx.layered_config_manager import (
    LayeredConfigError, apply_config_patch, load_effective_config, preview_config_patch,
)
from synodx.mobile_task_executor import TaskTurnError, select_turn_executor
from synodx.user_selection_policy import validate_selection_policy

_ECHO = "import sys; sys.stdout.write('ok')"


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _config(**extra) -> dict:
    config = {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_include_models": {}, "pool_exclude_models": {},
        "pool_preferred_models": {},
    }
    config.update(extra)
    return config


def _slotted(model: str = "entry-model") -> dict:
    return {"pool": "alpha", "model_id": model, "skip_which_check": True,
            "argv_template": [sys.executable, "-c", _ECHO, "{model}"]}


def _fixed(model: str) -> dict:
    return {"pool": "alpha", "model_id": model, "skip_which_check": True,
            "argv_template": [sys.executable, "-c", _ECHO, model]}


class CreditMultipliersConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sample-repo"
        self.root.mkdir()
        self.global_path = Path(self._tmp.name) / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _paths(self):
        return {"global_config_path": self.global_path,
                "project_config_path": self.project_path}

    def test_show_set_and_cas_round_trip(self):
        view = load_effective_config(self.root, **self._paths())
        self.assertEqual(view["effective"]["model_credit_multipliers"], {})
        self.assertEqual(view["provenance"]["model_credit_multipliers"], "default")
        patch = {"model_credit_multipliers": {"model-a": 1.5, "tier_e2": 0.5}}
        preview = preview_config_patch(self.root, patch, **self._paths())
        self.assertEqual(preview["next_effective"]["model_credit_multipliers"],
                         {"model-a": 1.5, "tier_e2": 0.5})
        applied = apply_config_patch(self.root, patch,
                                     expected_sha256=preview["base_sha256"], **self._paths())
        self.assertEqual(
            applied["effective_config"]["effective"]["model_credit_multipliers"],
            {"model-a": 1.5, "tier_e2": 0.5})
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["model_credit_multipliers"], {"model-a": 1.5, "tier_e2": 0.5})
        with self.assertRaises(LayeredConfigError) as stale:
            apply_config_patch(self.root, {"model_credit_multipliers": {"model-a": 2.0}},
                               expected_sha256=preview["base_sha256"], **self._paths())
        self.assertEqual(stale.exception.code, "config_cas_conflict")

    def test_invalid_values_fail_closed(self):
        for bad in ({"model-a": -0.1}, {"model-a": float("inf")}, {"model-a": float("nan")},
                    {"model-a": "0.5"}, {"model-a": True}, {"": 1.0}, {"unknown": 1.0}, [1.0]):
            with self.subTest(bad=bad):
                with self.assertRaises(LayeredConfigError) as caught:
                    preview_config_patch(
                        self.root, {"model_credit_multipliers": bad}, **self._paths())
                self.assertEqual(caught.exception.code, "model_credit_multipliers_invalid")

    def test_layer_merge_and_null_delete(self):
        _write(self.global_path, {"model_credit_multipliers": {"model-a": 1.0, "tier_s": 2.0}})
        view = load_effective_config(self.root, **self._paths())
        self.assertEqual(view["effective"]["model_credit_multipliers"],
                         {"model-a": 1.0, "tier_s2": 2.0})
        self.assertEqual(view["provenance"]["model_credit_multipliers"], "global")
        preview = preview_config_patch(
            self.root, {"model_credit_multipliers": {"model-a": 3.0, "tier_s": None,
                                                    "tier_e1": 0.25}},
            **self._paths())
        merged = preview["next_effective"]["model_credit_multipliers"]
        self.assertEqual(merged, {"model-a": 3.0, "tier_s2": 2.0, "tier_e1": 0.25})
        self.assertEqual(preview["next_provenance"]["model_credit_multipliers"], "project")
        _write(self.project_path, {"model_credit_multipliers": {"tier_e1": 0.25}})
        cleared = preview_config_patch(
            self.root, {"model_credit_multipliers": {"tier_e1": None}}, **self._paths())
        self.assertEqual(cleared["next_effective"]["model_credit_multipliers"],
                         {"model-a": 1.0, "tier_s2": 2.0})


class TurnExecTierRoutingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _select(self, config, executors=None, **kwargs):
        return select_turn_executor(self.root, executors=executors or [_slotted()],
                                    effective_config=_config(**config), **kwargs)

    def test_lowest_credit_model_wins_within_pool(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-costly", "model-cheap"]},
             "model_tier_overrides": {"model-costly": "tier_e1", "model-cheap": "tier_e2"},
             "model_credit_multipliers": {"model-costly": 2.0, "model-cheap": 0.5}},
            exec_tier="tier_e2")
        self.assertEqual(chosen["resolved_model"], "model-cheap")
        self.assertEqual((chosen["resolved_model_credit"], chosen["resolved_model_cost_source"]),
                         (0.5, "config_model"))

    def test_tier_key_cost_falls_back(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-a"]},
             "model_tier_overrides": {"model-a": "tier_e2"},
             "model_credit_multipliers": {"tier_e2": 0.75}},
            exec_tier="tier_e2")
        self.assertEqual((chosen["resolved_model_credit"], chosen["resolved_model_cost_source"]),
                         (0.75, "config_tier"))

    def test_unknown_cost_never_preempts_known(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-unknown", "model-known"]},
             "model_tier_overrides": {"model-unknown": "tier_e1", "model-known": "tier_e1"},
             "model_credit_multipliers": {"model-known": 2.0}},
            exec_tier="tier_e3")
        self.assertEqual(chosen["resolved_model"], "model-known")

    def test_all_unknown_costs_keep_preference_order(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-a", "model-b"]},
             "model_tier_overrides": {"model-a": "tier_e1", "model-b": "tier_e1"}},
            exec_tier="tier_e2")
        self.assertEqual(chosen["resolved_model"], "model-a")
        self.assertIsNone(chosen["resolved_model_credit"])
        self.assertIsNone(chosen["resolved_model_cost_source"])

    def test_exec_tier_filters_insufficient_models(self):
        config = {"pool_preferred_models": {"alpha": ["model-low"]},
                  "model_tier_overrides": {"model-low": "tier_e3"}}
        with self.assertRaises(TaskTurnError) as blocked:
            self._select(config, exec_tier="tier_e1")
        self.assertEqual(blocked.exception.code, "no_eligible_executor")
        with self.assertRaises(TaskTurnError) as unknown:
            self._select({"pool_preferred_models": {"alpha": ["model-a"]}}, exec_tier="tier_e1")
        self.assertEqual(unknown.exception.code, "no_eligible_executor")

    def test_exclusions_apply_under_exec_tier(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-a", "model-b"]},
             "model_tier_overrides": {"model-a": "tier_e1", "model-b": "tier_e1"},
             "model_credit_multipliers": {"model-a": 0.1, "model-b": 0.2},
             "exclude_models": ["model-a"]},
            exec_tier="tier_e2")
        self.assertEqual(chosen["resolved_model"], "model-b")
        with self.assertRaises(TaskTurnError) as caught:
            self._select(
                {"pool_preferred_models": {"alpha": ["model-a"]},
                 "model_tier_overrides": {"model-a": "tier_e1"},
                 "pool_exclude_models": {"alpha": ["model-a"]}},
                exec_tier="tier_e2")
        self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_candidate_models_narrow_the_pool(self):
        chosen = self._select(
            {"model_tier_overrides": {"model-a": "tier_e1", "model-b": "tier_e1"},
             "model_credit_multipliers": {"model-b": 0.1}},
            exec_tier="tier_e1", candidate_models=["model-a"])
        self.assertEqual(chosen["resolved_model"], "model-a")

    def test_fixed_rows_pick_lowest_credit_row(self):
        rows = [_fixed("model-costly"), _fixed("model-cheap")]
        chosen = self._select(
            {"model_tier_overrides": {"model-costly": "tier_e1", "model-cheap": "tier_e1"},
             "model_credit_multipliers": {"model-costly": 2.0, "model-cheap": 0.5}},
            executors=rows, exec_tier="tier_e1")
        self.assertEqual(chosen["model_id"], "model-cheap")
        self.assertEqual(chosen["resolved_model_credit"], 0.5)

    def test_no_exec_tier_keeps_legacy_behavior(self):
        chosen = self._select(
            {"pool_preferred_models": {"alpha": ["model-first", "model-second"]},
             "model_tier_overrides": {"model-first": "tier_e3", "model-second": "tier_e1"},
             "model_credit_multipliers": {"model-first": 5.0, "model-second": 0.1}})
        self.assertEqual(chosen["resolved_model"], "model-first")
        self.assertNotIn("resolved_model_credit", chosen)


_WRITE_PROBE = (
    'import re, sys\n'
    'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
    'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
    'if match:\n'
    '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
    'sys.stdout.write("PROBE-OK")\n'
)
_NOW = 12345


class SeatsConfigCreditTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _executors(self):
        script = self.root / 'probe-executor.py'
        script.write_text(_WRITE_PROBE, encoding='utf-8')
        return [{'pool': 'pool-exec', 'model_id': 'model-exec', 'modes': ['work'],
                 'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}]

    def _select(self, *, multipliers=None, quota=None, max_credit_multiplier=None):
        return select_seats(
            self.root, models=[{'pool': 'pool-exec', 'model_id': 'model-exec',
                                'origin_family': 'fam-exec', 'capability_tier': 'tier_e2'}],
            selection_policy=validate_selection_policy(None),
            executors=self._executors(), exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=_NOW, ttl_seconds=600, quota_evidence=quota,
            model_credit_multipliers=multipliers,
            max_credit_multiplier=max_credit_multiplier)

    def _seat(self, result):
        return result['allocation']['exec_assignments']['EXEC-E2']

    def test_config_model_cost_source(self):
        result = self._select(multipliers={'model-exec': 0.4},
                              quota={('pool-exec', 'model-exec'): {'quota_exhausted': False}})
        self.assertTrue(result['ok'])
        seat = self._seat(result)
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']), (0.4, 'config_model'))

    def test_config_tier_cost_source(self):
        result = self._select(multipliers={'tier_e2': 0.6},
                              quota={('pool-exec', 'model-exec'): {'quota_exhausted': False}})
        seat = self._seat(result)
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']), (0.6, 'config_tier'))

    def test_explicit_quota_cost_wins_over_config(self):
        result = self._select(
            multipliers={'model-exec': 0.9},
            quota={('pool-exec', 'model-exec'): {'quota_exhausted': False,
                                                 'credit_multiplier': 0.3}})
        seat = self._seat(result)
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']), (0.3, 'declared'))

    def test_missing_cost_stays_missing(self):
        result = self._select(quota={('pool-exec', 'model-exec'): {'quota_exhausted': False}})
        self.assertFalse(result['ok'])
        self.assertIn({'pool': 'pool-exec', 'model': 'model-exec',
                       'reason': 'cost_evidence_missing'},
                      result['skipped']['quota_or_cost'])

    def test_max_credit_multiplier_param_and_default_metadata(self):
        result = self._select(
            multipliers={'model-exec': 0.5},
            quota={('pool-exec', 'model-exec'): {'quota_exhausted': False}})
        self.assertEqual(result['cost_routing'],
                         {'max_credit_multiplier': {'value': 0.85, 'source': 'allocate_default'},
                          'config_credit_entries': 1})
        capped = self._select(
            multipliers={'model-exec': 0.5},
            quota={('pool-exec', 'model-exec'): {'quota_exhausted': False}},
            max_credit_multiplier=0.2)
        self.assertEqual(capped['cost_routing'],
                         {'max_credit_multiplier': {'value': 0.2, 'source': 'explicit'},
                          'config_credit_entries': 1})
        self.assertFalse(capped['ok'])
        self.assertEqual(capped['hold']['code'], 'execution_pool_starved_or_quorum_conflict')


def _entry(profile, family, *, model=None, pool=None, tier='tier_e1', cost=0.2,
           permission='verified_isolated_worktree_write',
           evidence='verified_isolated_write', expiry=2000):
    return {
        'profile_id': profile, 'runtime_id': 'runtime', 'model_id': model or profile,
        'permission_set_id': permission, 'origin_family': family,
        'backend_pool_id': pool or profile, 'tier': tier, 'evidence_tier': evidence,
        'handshake_passed': True, 'available': True, 'quota_exhausted': False,
        'expires_at': expiry, 'credit_multiplier': cost, 'supported_efforts': ['high'],
    }


def _audit(profile, family, *, tier='tier_s1', pool=None, model=None, cost=0.2):
    return _entry(profile, family, model=model, pool=pool, tier=tier, cost=cost,
                  permission='readonly_zero_shell_zero_write',
                  evidence='verified_readonly_invocation')


class WaveScopedConcurrencyTests(unittest.TestCase):
    def test_cross_wave_usage_no_longer_blocks_high_usage_pool(self):
        rows = [
            _entry('exec-a', 'f1', model='m1', pool='codebuddy-pool'),
            _audit('aud-a', 'f2', model='m2', pool='codebuddy-pool'),
        ]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(rows, exec_roles=('EXEC-E1',), audit_roles=('SUP',),
                                      pool_concurrency_limits={'codebuddy-pool': 1})
        self.assertEqual(caught.exception.code, 'backend_pool_capacity_exceeded')
        result = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1',), audit_roles=('SUP',),
            pool_concurrency_limits={'codebuddy-pool': 1}, wave_scoped_concurrency=True)
        pools = ({row['backend_pool_id'] for row in result['exec_assignments'].values()}
                 | {row['backend_pool_id'] for row in result['audit_assignments'].values()})
        self.assertEqual(pools, {'codebuddy-pool'})

    def test_wave_limit_still_binds_within_one_wave(self):
        rows = [
            _entry('exec-a', 'f1', model='m1', pool='codebuddy-pool'),
            _entry('exec-b', 'f2', model='m2', pool='codebuddy-pool'),
        ]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(rows, exec_roles=('EXEC-E1', 'EXEC-E2'),
                                      audit_roles=(),
                                      pool_concurrency_limits={'codebuddy-pool': 1},
                                      wave_scoped_concurrency=True)
        self.assertEqual(caught.exception.code, 'backend_pool_capacity_exceeded')


class CreditWeightedPressureTests(unittest.TestCase):
    def test_credit_weighted_pressure_changes_spread(self):
        rows = [
            _entry('p1a', 'f1', model='m1', pool='pool-cheap', cost=0.2),
            _entry('p1b', 'f2', model='m2', pool='pool-cheap', cost=0.2),
            _entry('p2a', 'f3', model='m3', pool='pool-pricey', cost=0.5),
        ]
        default = allocate_diverse_topology(rows, exec_roles=('EXEC-E1', 'EXEC-E2'),
                                            audit_roles=())
        self.assertEqual({row['backend_pool_id'] for row in default['exec_assignments'].values()},
                         {'pool-cheap', 'pool-pricey'})
        weighted = allocate_diverse_topology(rows, exec_roles=('EXEC-E1', 'EXEC-E2'),
                                              audit_roles=(),
                                              credit_weighted_pressure=True)
        self.assertEqual({row['backend_pool_id'] for row in weighted['exec_assignments'].values()},
                         {'pool-cheap'})
        self.assertEqual(weighted['weighted_pool_pressure'], {'pool-cheap': 0.4})


_JS_PROBE_HEAD = r"""
function El(id) { this.id = id; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.innerHTML = ""; this.attrs = {}; this.listeners = {}; }
El.prototype.getAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null; };
El.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
El.prototype.addEventListener = function (type, fn) { this.listeners[type] = fn; };
El.prototype.closest = function () { return null; };
El.prototype.querySelector = function () { return null; };
El.prototype.querySelectorAll = function () { return []; };
El.prototype.replaceChildren = function () {};
function tierSelect(pool, model, value) { const el = new El("tier-" + model); el.attrs["data-tier-override"] = "1"; el.attrs["data-pool"] = pool; el.attrs["data-model"] = model; el.value = value; return el; }
function creditModelInput(model, value) { const el = new El("credit-" + model); el.attrs["data-credit-model"] = "1"; el.attrs["data-model"] = model; el.value = value; return el; }
function creditTierInput(tier, value) { const el = new El("credit-tier-" + tier); el.attrs["data-credit-tier"] = tier; el.value = value; return el; }
const tierSelects = [tierSelect("pool-a", "model-a", "tier_e1")];
const creditInputs = [creditModelInput("model-a", "1.5"), creditModelInput("model-<&>x", "")];
const creditTierInputs = [creditTierInput("tier_e1", "2.0"), creditTierInput("tier_e2", "")];
const byIdMap = {};
["cc-pool-model-matrix", "cc-model-policy-output", "discovered-models-body", "cc-quorum-source", "btn-model-policy-preview", "btn-model-policy-apply"].forEach((id) => { byIdMap[id] = new El(id); });
byIdMap["cfg-pool-preferred-models"] = new El("cfg-pool-preferred-models"); byIdMap["cfg-pool-preferred-models"].value = "{}";
byIdMap["cfg-role-model-bindings"] = new El("cfg-role-model-bindings"); byIdMap["cfg-role-model-bindings"].value = "{}";
["cfg-include-models", "cfg-exclude-models", "cfg-ranking-preference", "cfg-allowed-sources", "cfg-quorum-reviewers", "cfg-quorum-supervisors"].forEach((id) => { byIdMap[id] = new El(id); });
const document = {readyState: "complete", getElementById: function (id) { return byIdMap[id] || null; }, querySelector: function () { return null; }, querySelectorAll: function (sel) {
  if (sel === 'select[data-tier-override="1"]') return tierSelects;
  if (sel === '#cc-pool-model-matrix input[data-credit-model="1"]') return creditInputs;
  if (sel === "input[data-credit-tier]") return creditTierInputs;
  return [];
}, addEventListener: function () {}};
const localStorage = {getItem: function () { return ""; }}; const sessionStorage = localStorage;
const window = {location: {search: ""}, dispatchEvent: function () {}};
const summary = {project_sha256: "a".repeat(64), global_sha256: "b".repeat(64), provenance: {quorum_min_reviewers: "default"}, discovery: {models: [{pool: "pool-a", model_id: "model-a", origin_family: "f", capability_tier: "tier_e2", model_source: "official", available: true}, {pool: "pool-a", model_id: "model-<&>x", origin_family: "f", capability_tier: "tier_e1", model_source: "official", available: true}], pools: [{pool: "pool-a", enabled: true}]}, effective_config: {ranking_preference: "capability_first", allowed_model_sources: ["official", "custom"], include_models: [], exclude_models: [], pool_include_models: {}, pool_exclude_models: {}, pool_preferred_models: {}, pool_gates: {}, pool_usage_weights: {}, role_model_bindings: {}, model_tier_overrides: {}, model_credit_multipliers: {"model-a": 1.5, "tier_e1": 2.0}, quorum_min_reviewers: 3, quorum_min_supervisors: 2}};
const captured = [];
const fetch = async function (path, opts) { const body = opts && opts.body ? JSON.parse(opts.body) : null; if (String(path).indexOf("preview") >= 0) { captured.push(body); return {ok: true, json: async function () { return {base_sha256: "c".repeat(64), changed_fields: []}; }}; } return {ok: true, json: async function () { return summary; }}; };
"""

_JS_PROBE_TAIL = r"""
(async function () {
  const waitFor = async (fn) => { for (let i = 0; i < 50; i += 1) { const found = fn(); if (found) return found; await new Promise((resolve) => setTimeout(resolve, 15)); } throw new Error("timeout"); };
  await waitFor(() => byIdMap["cc-pool-model-matrix"].innerHTML);
  creditInputs[0].value = "1.5";
  creditInputs[1].value = "";
  creditTierInputs[0].value = "0.5";
  creditTierInputs[1].value = "";
  byIdMap["btn-model-policy-preview"].listeners["click"]();
  await waitFor(() => captured.length >= 1);
  console.log(JSON.stringify({patch: captured[0].patch, matrix: byIdMap["cc-pool-model-matrix"].innerHTML}));
})().catch(function (error) { console.error(String(error && error.stack || error)); process.exit(1); });
"""


class DashboardCreditEditingBehaviorTests(unittest.TestCase):
    def test_credit_multipliers_patch_and_escaping(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not on PATH")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "probe.js"
        path.write_text(_JS_PROBE_HEAD + get_control_center_client_js() + _JS_PROBE_TAIL,
                        encoding="utf-8")
        done = subprocess.run([node, str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["patch"]["model_credit_multipliers"],
                         {"model-a": 1.5, "model-<&>x": None,
                          "tier_e1": 0.5, "tier_e2": None})
        matrix = payload["matrix"]
        for item in ('data-credit-model="1"', 'data-model="model-&lt;&amp;&gt;x"',
                     'value="1.5"', "credit"):
            self.assertIn(item, matrix)
        self.assertNotIn("<&>", matrix)

    def test_non_finite_credit_inputs_raise_instead_of_nulling(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not on PATH")
        tail = r"""
(async function () {
  const waitFor = async (fn) => { for (let i = 0; i < 50; i += 1) { const found = fn(); if (found) return found; await new Promise((resolve) => setTimeout(resolve, 15)); } throw new Error("timeout"); };
  await waitFor(() => byIdMap["cc-pool-model-matrix"].innerHTML);
  creditInputs[0].value = "1e999"; creditInputs[1].value = "1.5";
  creditTierInputs[0].value = ""; creditTierInputs[1].value = "";
  byIdMap["btn-model-policy-preview"].listeners["click"]();
  await new Promise((resolve) => setTimeout(resolve, 60));
  const overflow = {captured: captured.length, output: String(byIdMap["cc-model-policy-output"].innerHTML)};
  creditInputs[0].value = "abc";
  byIdMap["btn-model-policy-preview"].listeners["click"]();
  await new Promise((resolve) => setTimeout(resolve, 60));
  console.log(JSON.stringify({overflow: overflow, nan: {captured: captured.length, output: String(byIdMap["cc-model-policy-output"].innerHTML)}}));
})().catch(function (error) { console.error(String(error && error.stack || error)); process.exit(1); });
"""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "probe.js"
        path.write_text(_JS_PROBE_HEAD + get_control_center_client_js() + tail,
                        encoding="utf-8")
        done = subprocess.run([node, str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["overflow"]["captured"], 0)
        self.assertIn("有限数字", payload["overflow"]["output"])
        self.assertIn("1e999", payload["overflow"]["output"])
        self.assertEqual(payload["nan"]["captured"], 0)
        self.assertIn("abc", payload["nan"]["output"])

    def test_panel_and_script_wire_credit_editing(self):
        from synodx.dashboard_control_center_layout import render_control_center_panel_html
        html = render_control_center_panel_html()
        for item in ('data-credit-tier="tier_e1"', 'data-credit-tier="tier_s2"',
                     "model_credit_multipliers", "Credit 消耗倍率"):
            self.assertIn(item, html)
        script = get_control_center_client_js()
        for item in ('data-credit-model="1"', "readCreditMultipliers()",
                    "model_credit_multipliers: readCreditMultipliers()",
                    'node.hasAttribute("data-credit-model")',
                    'node.hasAttribute("data-credit-tier")'):
            self.assertIn(item, script)


class CostRoutingPolicyUnitTests(unittest.TestCase):
    def test_order_models_by_credit(self):
        self.assertEqual(order_models_by_credit(["a", "b", "c"], {"b": 0.4, "a": 0.9}),
                         ["b", "a", "c"])
        self.assertEqual(order_models_by_credit(["a", "b"], {}), ["a", "b"])

    def test_order_models_by_credit_tier_fallback_beats_pricier_exact_key(self):
        ordered = order_models_by_credit(
            ["model-a", "model-b"], {"tier_e2": 0.5, "model-b": 2.0},
            {"model-a": "tier_e2", "model-b": "tier_e2"})
        self.assertEqual(ordered, ["model-a", "model-b"])
        self.assertEqual(order_models_by_credit(
            ["model-b", "model-a"], {"tier_e2": 0.5, "model-b": 2.0},
            {"model-a": "tier_e2", "model-b": "tier_e2"}),
            ["model-a", "model-b"])


if __name__ == "__main__":
    unittest.main()
