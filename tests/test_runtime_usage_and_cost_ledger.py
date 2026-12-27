import argparse
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_command
from synodx.storage.analytics import dispatch_analytics
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient, AcpUsageAccumulator, parse_native_usage
from synodx.policy.routing.cost_quota_policy import COST_ESTIMATE_SCHEMA, COST_QUOTA_POLICY_SCHEMA, CostQuotaPolicyError, derive_usage_total_tokens, estimate_usage_cost, evaluate_pool_quota_status, normalize_cost_quota_policy, resolve_effective_record_cost, summarize_cost_breakdown, summarize_cost_estimates
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.runtime.discovery.runtime_usage_extractor import USAGE_SCHEMA, _merge_turn_usages, extract_runtime_token_usage, unknown_usage
from synodx.storage.ledgers.store_cost_quota_ledger import COST_QUOTA_LEDGER_SCHEMA, LEDGER_FILENAME, POLICY_FILENAME, load_cost_quota_policy_file, read_quota_ledger_summary, record_quota_consumption
from synodx.storage.ledgers.store_locked_json import canonical_digest


def _policy():
    return normalize_cost_quota_policy({
        "schema": COST_QUOTA_POLICY_SCHEMA,
        "model_pricing_table": {
            "model-x": {
                "input_per_1m_usd": 2.0,
                "cached_input_per_1m_usd": 0.5,
                "output_per_1m_usd": 6.0,
                "reasoning_per_1m_usd": 1.5,
            },
            "model-fallback-rates": {
                "input_per_1m_usd": 4.0,
                "output_per_1m_usd": 8.0,
            },
        },
        "pool_quota_policies": {
            "pool-a": {
                "period_limit": 10.0,
                "period_unit": "usd",
                "reserve_flagship_threshold": 0.25,
                "account_id": "acct-a",
            },
            "pool-tokens": {
                "period_limit": 1000,
                "period_unit": "tokens",
                "reserve_flagship_threshold": 0.2,
                "account_id": "default",
            },
        },
    })


class RuntimeUsageExtractorTests(unittest.TestCase):
    def test_unknown_usage_contract_and_non_structured_fallback(self):
        expected = {
            "schema": USAGE_SCHEMA,
            "usage_source": "unknown",
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
            "input_includes_cached": False,
            "output_includes_reasoning": False,
        }
        self.assertEqual(unknown_usage(), expected)
        first = unknown_usage()
        first["input_tokens"] = 1
        self.assertIsNone(unknown_usage()["input_tokens"])
        samples = [
            None,
            "",
            "plain log without counters",
            "{}",
            "not-json tokens used: 12.5",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(extract_runtime_token_usage(sample), expected)

    def test_invalid_structured_values_reject_to_unknown(self):
        invalid_samples = [
            json.dumps({"usage": {"input_tokens": True}}),
            json.dumps({"usage": {"input_tokens": -1}}),
            json.dumps({"usage": {"input_tokens": 1.5}}),
            '{"usage": {"input_tokens": NaN}}',
            json.dumps({"usage": {"input_tokens": "12"}}),
            json.dumps({"usage": {"input_tokens": 10, "output_tokens": False}}),
            json.dumps({"usage": {"prompt_tokens": 10,
                                  "prompt_tokens_details": "bad"}}),
        ]
        for sample in invalid_samples:
            with self.subTest(sample=sample):
                result = extract_runtime_token_usage(sample)
                self.assertEqual(result, unknown_usage())

    def test_extract_json_aliases_nested_details_and_preserve_missing(self):
        payload = {
            "type": "result",
            "usage": {
                "prompt_tokens": 100,
                "cache_read_input_tokens": 40,
                "completion_tokens": 50,
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
        }
        result = extract_runtime_token_usage(
            json.dumps(payload),
            adapter_hint="ignored-hint",
            input_includes_cached=True,
            output_includes_reasoning=True,
        )
        self.assertEqual(result["schema"], USAGE_SCHEMA)
        self.assertEqual(result["usage_source"], "runtime_reported")
        self.assertEqual(result["input_tokens"], 100)
        self.assertEqual(result["cached_input_tokens"], 40)
        self.assertEqual(result["output_tokens"], 50)
        self.assertEqual(result["reasoning_tokens"], 20)
        self.assertIsNone(result["total_tokens"])
        self.assertTrue(result["input_includes_cached"])
        self.assertTrue(result["output_includes_reasoning"])
        partial = extract_runtime_token_usage(
            json.dumps({"usage": {"input_tokens": 7}})
        )
        self.assertEqual(partial["usage_source"], "runtime_reported")
        self.assertEqual(partial["input_tokens"], 7)
        for key in ("cached_input_tokens", "output_tokens",
                    "reasoning_tokens", "total_tokens"):
            self.assertIsNone(partial[key])

    def test_extract_jsonl_and_nested_prompt_details(self):
        lines = [
            json.dumps({"type": "progress", "text": "working"}),
            json.dumps({"type": "done", "usage": {
                "input_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 10},
                "output_tokens": 25,
                "total_tokens": 55,
            }}),
        ]
        result = extract_runtime_token_usage("\n".join(lines))
        self.assertEqual(result["usage_source"], "runtime_reported")
        self.assertEqual(result["input_tokens"], 30)
        self.assertEqual(result["cached_input_tokens"], 10)
        self.assertEqual(result["output_tokens"], 25)
        self.assertEqual(result["reasoning_tokens"], None)
        self.assertEqual(result["total_tokens"], 55)

    def test_extract_plain_tokens_used_requires_exact_integer(self):
        newline_result = extract_runtime_token_usage("tokens used\n12,345\n")
        self.assertEqual(newline_result["usage_source"], "runtime_reported")
        self.assertEqual(newline_result["total_tokens"], 12345)
        self.assertIsNone(newline_result["input_tokens"])
        inline_result = extract_runtime_token_usage("tokens used: 99")
        self.assertEqual(inline_result["total_tokens"], 99)
        invalid_lines = [
            "tokens used: 12.5",
            "tokens used: -12",
            "tokens used: 12,34",
            "tokens used: 12,345 extra",
            "tokens used: twelve",
        ]
        for sample in invalid_lines:
            with self.subTest(sample=sample):
                self.assertEqual(
                    extract_runtime_token_usage(sample), unknown_usage()
                )

    def test_camel_case_usage_metadata_and_responses_nested_details(self):
        camel = extract_runtime_token_usage(json.dumps({
            "usage": {
                "inputTokens": 120,
                "outputTokens": 45,
                "cachedReadTokens": 30,
                "reasoningTokens": 15,
                "totalTokens": 165,
            }
        }))
        self.assertEqual(camel["usage_source"], "runtime_reported")
        self.assertEqual(camel["input_tokens"], 120)
        self.assertEqual(camel["output_tokens"], 45)
        self.assertEqual(camel["cached_input_tokens"], 30)
        self.assertEqual(camel["reasoning_tokens"], 15)
        self.assertEqual(camel["total_tokens"], 165)

        gemini_meta = extract_runtime_token_usage(json.dumps({
            "usageMetadata": {
                "promptTokenCount": 80,
                "candidatesTokenCount": 25,
                "cachedContentTokenCount": 10,
                "thoughtsTokenCount": 5,
                "totalTokenCount": 110,
            }
        }))
        self.assertEqual(gemini_meta["usage_source"], "runtime_reported")
        self.assertEqual(gemini_meta["input_tokens"], 80)
        self.assertEqual(gemini_meta["output_tokens"], 25)
        self.assertEqual(gemini_meta["cached_input_tokens"], 10)
        self.assertEqual(gemini_meta["reasoning_tokens"], 5)
        self.assertEqual(gemini_meta["total_tokens"], 110)

        responses_nested = extract_runtime_token_usage(json.dumps({
            "usage": {
                "input_tokens": 50,
                "output_tokens": 20,
                "input_tokens_details": {"cached_tokens": 12},
                "output_tokens_details": {"reasoning_tokens": 8},
                "total_tokens": 70,
            }
        }))
        self.assertEqual(responses_nested["cached_input_tokens"], 12)
        self.assertEqual(responses_nested["reasoning_tokens"], 8)

    def test_restricted_event_context_short_keys_and_business_object_negative(self):
        short_usage = extract_runtime_token_usage(json.dumps({
            "usage": {"input": 10, "output": 5, "cache": {"read": 2}},
        }))
        self.assertEqual(short_usage["usage_source"], "runtime_reported")
        self.assertEqual(short_usage["input_tokens"], 10)
        self.assertEqual(short_usage["output_tokens"], 5)
        self.assertEqual(short_usage["cached_input_tokens"], 2)

        part_tokens = extract_runtime_token_usage(json.dumps({
            "part": {"tokens": {"input": 10, "output": 5}},
        }))
        self.assertEqual(part_tokens["usage_source"], "runtime_reported")
        self.assertEqual(part_tokens["input_tokens"], 10)
        self.assertEqual(part_tokens["output_tokens"], 5)

        business_obj = extract_runtime_token_usage(json.dumps({
            "inventory": {"tokens": {"total": 5}},
        }))
        self.assertEqual(business_obj, unknown_usage())

    def test_markdown_code_fence_hijack_prevention(self):
        fenced_json = 'Here is an example:\n```json\n{"usage":{"output_tokens":10}}\n```\n'
        self.assertEqual(extract_runtime_token_usage(fenced_json), unknown_usage())
        fenced_plain = "Output sample:\n```\ntokens used: 99\n```\nDone."
        self.assertEqual(extract_runtime_token_usage(fenced_plain), unknown_usage())

    def test_jsonl_multi_turn_completed_completeness_and_terminal_precedence(self):
        complete_turns = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 60, "output_tokens": 15}}),
        ])
        summed = extract_runtime_token_usage(complete_turns)
        self.assertEqual(summed["usage_source"], "runtime_reported")
        self.assertEqual(summed["input_tokens"], 100)
        self.assertEqual(summed["output_tokens"], 25)

        complementary = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 10}}),
        ])
        comp_usage = extract_runtime_token_usage(complementary)
        self.assertEqual(comp_usage, unknown_usage())
        comp_cost = resolve_effective_record_cost(
            {"pool": "pool-a", "model": "model-x", "token_usage": comp_usage},
            pricing_table={"model-x": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        )
        self.assertEqual(comp_cost["cost_source"], "unknown")
        self.assertIsNone(comp_cost["cost_usd"])

        for missing_turn in (
            {"type": "turn.completed", "usage": {}},
            {"type": "turn.completed"},
        ):
            stream = "\n".join([
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}),
                json.dumps(missing_turn),
            ])
            self.assertEqual(extract_runtime_token_usage(stream), unknown_usage())

        terminal_over_turns = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}),
            json.dumps({"type": "result", "usage": {"input_tokens": 90, "output_tokens": 30}}),
            json.dumps({"type": "progress", "usage": {"input_tokens": 1, "output_tokens": 1}}),
            json.dumps({"type": "message.delta", "usage": {"input_tokens": 2, "output_tokens": 2}}),
            json.dumps({"type": "step_finish", "usage": {"input_tokens": 3, "output_tokens": 3}}),
        ])
        term = extract_runtime_token_usage(terminal_over_turns)
        self.assertEqual(term["input_tokens"], 90)
        self.assertEqual(term["output_tokens"], 30)

        turns_with_progress = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}),
            json.dumps({"type": "progress", "usage": {"input_tokens": 1, "output_tokens": 1}}),
            json.dumps({"type": "message.delta", "usage": {"input_tokens": 2, "output_tokens": 2}}),
            json.dumps({"type": "step_finish", "usage": {"input_tokens": 3, "output_tokens": 3}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 60, "output_tokens": 15}}),
        ])
        turns_only = extract_runtime_token_usage(turns_with_progress)
        self.assertEqual(turns_only["input_tokens"], 100)
        self.assertEqual(turns_only["output_tokens"], 25)

    def test_broken_json_fragment_and_conflicting_aliases_fail_closed(self):
        broken = extract_runtime_token_usage(
            '{"usage":{"input_tokens":1',
            "tokens used: 99",
        )
        self.assertEqual(broken, unknown_usage())
        conflict = extract_runtime_token_usage(json.dumps({
            "usage": {"input_tokens": 10, "prompt_tokens": 20},
        }))
        self.assertEqual(conflict, unknown_usage())

    def test_dual_stream_upgrade_and_excess_guard(self):
        upgraded = extract_runtime_token_usage(
            "tokens used\n150",
            "input_tokens=100, output_tokens=50",
        )
        self.assertEqual(upgraded["usage_source"], "runtime_reported")
        self.assertEqual(upgraded["input_tokens"], 100)
        self.assertEqual(upgraded["output_tokens"], 50)

        stderr_both = extract_runtime_token_usage(
            "",
            "tokens used\n150\ninput_tokens=100, output_tokens=50\n",
        )
        self.assertEqual(stderr_both["input_tokens"], 100)
        self.assertEqual(stderr_both["output_tokens"], 50)

        excess = extract_runtime_token_usage(
            "tokens used: 90",
            "input_tokens: 100\noutput_tokens: 10\ntotal_tokens: 90",
        )
        self.assertEqual(excess["usage_source"], "runtime_reported")
        self.assertEqual(excess["total_tokens"], 90)
        self.assertIsNone(excess["input_tokens"])
        self.assertIsNone(excess["output_tokens"])

    def test_stderr_whole_line_multi_field_summary_and_negatives(self):
        pos = extract_runtime_token_usage(
            "",
            "[usage] input_tokens=12, output_tokens=8 | total_tokens=20\n",
        )
        self.assertEqual(pos["usage_source"], "runtime_reported")
        self.assertEqual(pos["input_tokens"], 12)
        self.assertEqual(pos["output_tokens"], 8)
        self.assertEqual(pos["total_tokens"], 20)

        for bad_stderr in (
            "input_tokens=12.5, output_tokens=8",
            "input_tokens=-1, output_tokens=8",
            "input_tokens=10, prompt_tokens=20",
        ):
            with self.subTest(bad_stderr=bad_stderr):
                self.assertEqual(
                    extract_runtime_token_usage("", bad_stderr),
                    unknown_usage(),
                )

    def test_wp1_regressions_truncated_jsonl_total_guard_and_cached_alias(self):
        # B-01: truncated JSON / JSONL fragments with stderr must fail closed
        for label, stdout, stderr in (
            (
                "truncated_json_with_stderr_total",
                '{\n"usage":\n{"input_tokens":40,"output_tokens":10}',
                "tokens used: 99",
            ),
            (
                "truncated_jsonl_tail_with_stderr_split",
                '{"type":"start"}\n{\n"usage":\n{"input_tokens":40,"output_tokens":10}',
                "input_tokens=40, output_tokens=10",
            ),
            (
                "multi_untyped_jsonl_records",
                '{"input_tokens":40,"output_tokens":10}\n{"input_tokens":1,"output_tokens":2}',
                "",
            ),
        ):
            with self.subTest(case=label):
                self.assertEqual(
                    extract_runtime_token_usage(stdout, stderr),
                    unknown_usage(),
                )

        # B-03: stderr total guard (conflict keeps unsplit stdout; equal upgrades; no stderr total drops total)
        conflict = extract_runtime_token_usage(
            "tokens used: 90",
            "tokens used: 150\ninput_tokens=40, output_tokens=10",
        )
        self.assertEqual(conflict["usage_source"], "runtime_reported")
        self.assertEqual(conflict["total_tokens"], 90)
        self.assertIsNone(conflict["input_tokens"])
        self.assertIsNone(conflict["output_tokens"])

        equal_total = extract_runtime_token_usage(
            "tokens used: 150",
            "tokens used: 150\ninput_tokens=40, output_tokens=10",
        )
        self.assertEqual(equal_total["usage_source"], "runtime_reported")
        self.assertEqual(equal_total["input_tokens"], 40)
        self.assertEqual(equal_total["output_tokens"], 10)
        self.assertEqual(equal_total["total_tokens"], 150)

        no_stderr_total = extract_runtime_token_usage(
            "tokens used: 150",
            "input_tokens=40, output_tokens=10",
        )
        self.assertEqual(no_stderr_total["usage_source"], "runtime_reported")
        self.assertEqual(no_stderr_total["input_tokens"], 40)
        self.assertEqual(no_stderr_total["output_tokens"], 10)
        self.assertIsNone(no_stderr_total["total_tokens"])

        # M-01: cacheReadInputTokens alias in stderr
        cached = extract_runtime_token_usage(
            "",
            "input_tokens=40, output_tokens=10, cacheReadInputTokens=20",
        )
        self.assertEqual(cached["usage_source"], "runtime_reported")
        self.assertEqual(cached["input_tokens"], 40)
        self.assertEqual(cached["output_tokens"], 10)
        self.assertEqual(cached["cached_input_tokens"], 20)

    def test_b03_structured_result_stderr_split_with_tokens_used(self):
        # B-03: JSON `result` 结构化 stderr 拆分与 stdout `tokens used` 并存的三组对照
        result_json = '{"type":"result","usage":{"input_tokens":40,"output_tokens":10}}'

        conflict = extract_runtime_token_usage(
            "tokens used: 90",
            f"tokens used: 150\n{result_json}",
        )
        self.assertEqual(conflict["usage_source"], "runtime_reported")
        self.assertEqual(conflict["total_tokens"], 90)
        self.assertIsNone(conflict["input_tokens"])
        self.assertIsNone(conflict["output_tokens"])

        equal_total = extract_runtime_token_usage(
            "tokens used: 90",
            f"tokens used: 90\n{result_json}",
        )
        self.assertEqual(equal_total["usage_source"], "runtime_reported")
        self.assertEqual(equal_total["input_tokens"], 40)
        self.assertEqual(equal_total["output_tokens"], 10)
        self.assertEqual(equal_total["total_tokens"], 90)

        no_stderr_total = extract_runtime_token_usage(
            "tokens used: 90",
            result_json,
        )
        self.assertEqual(no_stderr_total["usage_source"], "runtime_reported")
        self.assertEqual(no_stderr_total["input_tokens"], 40)
        self.assertEqual(no_stderr_total["output_tokens"], 10)
        self.assertIsNone(no_stderr_total["total_tokens"])


class CostQuotaPolicyTests(unittest.TestCase):
    def test_normalize_policy_defaults_and_validation(self):
        empty = normalize_cost_quota_policy(None)
        self.assertEqual(empty, {
            "schema": COST_QUOTA_POLICY_SCHEMA,
            "model_pricing_table": {},
            "pool_quota_policies": {},
        })
        policy = _policy()
        self.assertEqual(policy["model_pricing_table"]["model-x"]["input_per_1m_usd"], 2.0)
        self.assertIsNone(
            policy["model_pricing_table"]["model-fallback-rates"]["cached_input_per_1m_usd"]
        )
        self.assertEqual(policy["pool_quota_policies"]["pool-a"]["period_limit"], 10.0)
        bad_policies = [
            [],
            {"schema": "wrong/1"},
            {"model_pricing_table": []},
            {"model_pricing_table": {"m": {"input_per_1m_usd": True,
                                           "output_per_1m_usd": 1}}},
            {"model_pricing_table": {"m": {"input_per_1m_usd": -1,
                                           "output_per_1m_usd": 1}}},
            {"model_pricing_table": {"m": {"input_per_1m_usd": math.nan,
                                           "output_per_1m_usd": 1}}},
            {"model_pricing_table": {"m": {"input_per_1m_usd": math.inf,
                                           "output_per_1m_usd": 1}}},
            {"pool_quota_policies": {"p": {"period_limit": 0,
                                           "period_unit": "usd",
                                           "reserve_flagship_threshold": 0.2}}},
            {"pool_quota_policies": {"p": {"period_limit": 5,
                                           "period_unit": "dollars",
                                           "reserve_flagship_threshold": 0.2}}},
            {"pool_quota_policies": {"p": {"period_limit": 5,
                                           "period_unit": "usd",
                                           "reserve_flagship_threshold": 0}}},
            {"pool_quota_policies": {"p": {"period_limit": 5,
                                           "period_unit": "usd",
                                           "reserve_flagship_threshold": 1}}},
            {"pool_quota_policies": {"p": {"period_limit": True,
                                           "period_unit": "usd",
                                           "reserve_flagship_threshold": 0.2}}},
        ]
        for bad in bad_policies:
            with self.subTest(bad=bad):
                with self.assertRaises(CostQuotaPolicyError) as raised:
                    normalize_cost_quota_policy(bad)
                self.assertTrue(raised.exception.code)

    def test_estimate_cost_separation_unknown_never_zero(self):
        policy = _policy()
        pricing = policy["model_pricing_table"]
        usage = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": 1_000_000,
            "cached_input_tokens": None,
            "output_tokens": 500_000,
            "reasoning_tokens": None,
            "total_tokens": 1_500_000,
            "input_includes_cached": False,
            "output_includes_reasoning": False,
        }
        missing_model = estimate_usage_cost(usage, "model-missing", pricing)
        self.assertEqual(missing_model, {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": "unknown",
            "cost_usd": None,
        })
        unknown_estimate = estimate_usage_cost(
            unknown_usage(), "model-x", pricing
        )
        self.assertEqual(unknown_estimate["usage_source"], "unknown")
        self.assertEqual(unknown_estimate["cost_source"], "unknown")
        self.assertIsNone(unknown_estimate["cost_usd"])
        no_output = dict(usage, output_tokens=None)
        incomplete = estimate_usage_cost(no_output, "model-x", pricing)
        self.assertEqual(incomplete["usage_source"], "runtime_reported")
        self.assertEqual(incomplete["cost_source"], "unknown")
        self.assertIsNone(incomplete["cost_usd"])
        known = estimate_usage_cost(usage, "model-x", pricing)
        self.assertEqual(known["usage_source"], "runtime_reported")
        self.assertEqual(known["cost_source"], "pricing_table")
        self.assertEqual(known["cost_usd"], 5.0)

    def test_estimate_cost_no_double_counting_for_cached_and_reasoning(self):
        pricing = _policy()["model_pricing_table"]
        usage = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": 1_000_000,
            "cached_input_tokens": 400_000,
            "output_tokens": 500_000,
            "reasoning_tokens": 100_000,
            "total_tokens": 1_500_000,
            "input_includes_cached": True,
            "output_includes_reasoning": True,
        }
        estimate = estimate_usage_cost(usage, "model-x", pricing)
        expected = 600_000 * 2.0 / 1_000_000
        expected += 400_000 * 0.5 / 1_000_000
        expected += 400_000 * 6.0 / 1_000_000
        expected += 100_000 * 1.5 / 1_000_000
        self.assertAlmostEqual(estimate["cost_usd"], expected, places=8)
        fallback_usage = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": 1_000_000,
            "cached_input_tokens": 250_000,
            "output_tokens": 1_000_000,
            "reasoning_tokens": 500_000,
            "total_tokens": None,
            "input_includes_cached": True,
            "output_includes_reasoning": True,
        }
        fallback = estimate_usage_cost(
            fallback_usage, "model-fallback-rates", pricing
        )
        self.assertEqual(fallback["cost_usd"], 12.0)
        clipped = dict(usage, cached_input_tokens=2_000_000,
                       reasoning_tokens=2_000_000)
        clipped_estimate = estimate_usage_cost(clipped, "model-x", pricing)
        expected_clipped = 2_000_000 * 0.5 / 1_000_000
        expected_clipped += 2_000_000 * 1.5 / 1_000_000
        self.assertEqual(clipped_estimate["cost_usd"], expected_clipped)

    def test_summarize_cost_coverage_mixed_and_empty(self):
        empty = summarize_cost_estimates([])
        self.assertEqual(empty, {
            "known_cost_usd": None,
            "known_count": 0,
            "total_count": 0,
            "cost_coverage_ratio": None,
            "usage_source": "unknown",
            "cost_source": "unknown",
        })
        mixed = summarize_cost_estimates([
            {"usage_source": "runtime_reported", "cost_source": "pricing_table",
             "cost_usd": 1.25},
            {"usage_source": "runtime_reported", "cost_source": "unknown",
             "cost_usd": None},
            {"usage_source": "unknown", "cost_source": "unknown",
             "cost_usd": None},
            {"usage_source": "runtime_reported", "cost_source": "pricing_table",
             "cost_usd": 0.75},
        ])
        self.assertEqual(mixed["known_cost_usd"], 2.0)
        self.assertEqual(mixed["known_count"], 2)
        self.assertEqual(mixed["total_count"], 4)
        self.assertEqual(mixed["cost_coverage_ratio"], 0.5)
        self.assertEqual(mixed["usage_source"], "runtime_reported")
        self.assertEqual(mixed["cost_source"], "partial")
        all_known = summarize_cost_estimates([
            {"usage_source": "runtime_reported", "cost_source": "pricing_table",
             "cost_usd": 0.0},
        ])
        self.assertEqual(all_known["known_cost_usd"], 0.0)
        self.assertEqual(all_known["cost_source"], "pricing_table")
        all_unknown = summarize_cost_estimates([
            {"usage_source": "unknown", "cost_source": "unknown",
             "cost_usd": None},
        ])
        self.assertIsNone(all_unknown["known_cost_usd"])
        self.assertEqual(all_unknown["cost_coverage_ratio"], 0.0)
        self.assertEqual(all_unknown["cost_source"], "unknown")
        self.assertEqual(all_unknown["usage_source"], "unknown")

    def test_estimate_usage_cost_free_tier_policy_flag_default_and_true(self):
        pricing = {"pool-free:model-free": {
            "input_per_1m_usd": 0.0,
            "cached_input_per_1m_usd": 0.0,
            "output_per_1m_usd": 0.0,
            "reasoning_per_1m_usd": 0.0,
        }}
        total_only = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": 900,
            "input_includes_cached": False,
            "output_includes_reasoning": False,
        }
        default = estimate_usage_cost(
            total_only, "pool-free:model-free", pricing)
        self.assertEqual(default["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(default["cost_usd"])
        self.assertEqual(default["usage_source"], "runtime_reported")
        explicit_false = estimate_usage_cost(
            total_only, "pool-free:model-free", pricing,
            allow_free_tier_policy=False)
        self.assertEqual(explicit_false, default)
        enabled = estimate_usage_cost(
            total_only, "pool-free:model-free", pricing,
            allow_free_tier_policy=True)
        self.assertEqual(enabled["cost_source"], "free_tier_policy")
        self.assertEqual(enabled["cost_usd"], 0.0)
        self.assertEqual(enabled["usage_source"], "runtime_reported")
        unknown = estimate_usage_cost(
            unknown_usage(), "pool-free:model-free", pricing,
            allow_free_tier_policy=True)
        self.assertEqual(unknown["cost_source"], "free_tier_policy")
        self.assertEqual(unknown["cost_usd"], 0.0)
        self.assertEqual(unknown["usage_source"], "unknown")
        default_unknown = estimate_usage_cost(
            unknown_usage(), "pool-free:model-free", pricing)
        self.assertEqual(default_unknown["cost_source"], "unknown")
        self.assertIsNone(default_unknown["cost_usd"])

    def test_evaluate_pool_quota_hard_precedence_and_soft_thresholds(self):
        policy = _policy()["pool_quota_policies"]
        entry = policy["pool-a"]
        hard_with_soft_room = evaluate_pool_quota_status(
            "pool-a",
            policy_entry=entry,
            consumed=0.0,
            hard_quota_exhausted=True,
        )
        self.assertTrue(hard_with_soft_room["quota_exhausted"])
        self.assertTrue(hard_with_soft_room["quota_low"])
        self.assertEqual(hard_with_soft_room["status"], "hard_exhausted")
        hard_without_policy = evaluate_pool_quota_status(
            "pool-x",
            policy_entry=None,
            consumed=0.0,
            hard_quota_exhausted=True,
        )
        self.assertTrue(hard_without_policy["quota_exhausted"])
        self.assertTrue(hard_without_policy["quota_low"])
        self.assertEqual(hard_without_policy["status"], "hard_exhausted")
        unknown = evaluate_pool_quota_status(
            "pool-x", policy_entry=None, consumed=3.0
        )
        self.assertFalse(unknown["quota_exhausted"])
        self.assertFalse(unknown["quota_low"])
        self.assertIsNone(unknown["remaining_ratio"])
        self.assertEqual(unknown["status"], "unknown")
        ok_status = evaluate_pool_quota_status(
            "pool-a", policy_entry=entry, consumed=1.0
        )
        self.assertAlmostEqual(ok_status["remaining_ratio"], 0.9)
        self.assertFalse(ok_status["quota_low"])
        self.assertEqual(ok_status["status"], "ok")
        low_boundary = evaluate_pool_quota_status(
            "pool-a", policy_entry=entry, consumed=7.5
        )
        self.assertAlmostEqual(low_boundary["remaining_ratio"], 0.25)
        self.assertTrue(low_boundary["quota_low"])
        self.assertFalse(low_boundary["quota_exhausted"])
        self.assertEqual(low_boundary["status"], "low")
        exhausted = evaluate_pool_quota_status(
            "pool-a", policy_entry=entry, consumed=10.0
        )
        self.assertEqual(exhausted["remaining_ratio"], 0.0)
        self.assertTrue(exhausted["quota_exhausted"])
        self.assertTrue(exhausted["quota_low"])
        self.assertEqual(exhausted["status"], "exhausted")
        over = evaluate_pool_quota_status(
            "pool-a", policy_entry=entry, consumed=12.0
        )
        self.assertEqual(over["remaining_ratio"], 0.0)
        self.assertTrue(over["quota_exhausted"])
        with self.assertRaises(CostQuotaPolicyError):
            evaluate_pool_quota_status("pool-a", policy_entry=entry, consumed=-1)


class CostQuotaLedgerStoreTests(unittest.TestCase):
    def test_load_policy_file_priority_and_graceful_degradation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            global_dir = Path(tmp) / "global"
            root.mkdir()
            missing = load_cost_quota_policy_file(root, global_dir=global_dir)
            self.assertFalse(missing["loaded"])
            self.assertEqual(missing["source"], "missing")
            self.assertEqual(missing["policy"], normalize_cost_quota_policy(None))
            self.assertIsNone(missing["policy_digest"])
            self.assertIsNone(missing["path"])
            project_runtime = root / ".synodx"
            project_runtime.mkdir()
            project_file = project_runtime / POLICY_FILENAME
            project_file.write_text(json.dumps(_policy()), encoding="utf-8")
            global_dir.mkdir()
            global_file = global_dir / POLICY_FILENAME
            global_file.write_text(json.dumps({
                "schema": COST_QUOTA_POLICY_SCHEMA,
                "model_pricing_table": {},
                "pool_quota_policies": {},
            }), encoding="utf-8")
            project_loaded = load_cost_quota_policy_file(root, global_dir=global_dir)
            self.assertTrue(project_loaded["loaded"])
            self.assertEqual(project_loaded["source"], "project_runtime")
            self.assertEqual(project_loaded["policy"], _policy())
            self.assertEqual(
                project_loaded["policy_digest"], canonical_digest(_policy())
            )
            self.assertEqual(project_loaded["path"], str(project_file))
            project_file.unlink()
            global_loaded = load_cost_quota_policy_file(root, global_dir=global_dir)
            self.assertTrue(global_loaded["loaded"])
            self.assertEqual(global_loaded["source"], "global")
            self.assertEqual(global_loaded["path"], str(global_file))
            project_file.write_text("{not json", encoding="utf-8")
            corrupt_json = load_cost_quota_policy_file(root, global_dir=global_dir)
            self.assertFalse(corrupt_json["loaded"])
            self.assertEqual(corrupt_json["source"], "corrupt")
            self.assertIsNone(corrupt_json["path"])
            self.assertEqual(corrupt_json["policy"], normalize_cost_quota_policy(None))
            project_file.write_text(json.dumps({
                "schema": "wrong-schema/1",
                "pool_quota_policies": {},
            }), encoding="utf-8")
            corrupt_schema = load_cost_quota_policy_file(root, global_dir=global_dir)
            self.assertFalse(corrupt_schema["loaded"])
            self.assertEqual(corrupt_schema["source"], "corrupt")
            self.assertIsNone(corrupt_schema["policy_digest"])

    def test_record_idempotency_multi_account_and_cross_period(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            ledger_path = Path(tmp) / "ledger" / LEDGER_FILENAME
            first = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2026-12",
                dispatch_id="d-1",
                attempt_index=0,
                delta=4.0,
                reset_at=100,
                ledger_path=ledger_path,
            )
            self.assertTrue(first["applied"])
            self.assertFalse(first["duplicate"])
            self.assertEqual(first["consumed"], 4.0)
            duplicate = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2026-12",
                dispatch_id="d-1",
                attempt_index=0,
                delta=4.0,
                reset_at=100,
                ledger_path=ledger_path,
            )
            self.assertFalse(duplicate["applied"])
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(duplicate["consumed"], 4.0)
            second_attempt = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2026-12",
                dispatch_id="d-1",
                attempt_index=1,
                delta=0.1,
                ledger_path=ledger_path,
            )
            self.assertTrue(second_attempt["applied"])
            third = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2026-12",
                dispatch_id="d-2",
                attempt_index=0,
                delta=0.2,
                ledger_path=ledger_path,
            )
            self.assertEqual(third["consumed"], 4.3)
            other_account = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-b",
                period_key="2026-12",
                dispatch_id="d-1",
                attempt_index=0,
                delta=9.0,
                ledger_path=ledger_path,
            )
            self.assertEqual(other_account["consumed"], 9.0)
            other_period = record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2027-01",
                dispatch_id="d-1",
                attempt_index=0,
                delta=2.0,
                ledger_path=ledger_path,
            )
            self.assertEqual(other_period["consumed"], 2.0)
            stored = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["schema"], COST_QUOTA_LEDGER_SCHEMA)
            self.assertEqual(len(stored["records"]), 5)
            summary = read_quota_ledger_summary(
                root,
                policy=_policy(),
                period_key="2026-12",
                ledger_path=ledger_path,
            )
            accounts = summary["pools"]["pool-a"]["accounts"]
            self.assertEqual(accounts["acct-a"]["consumed"], 4.3)
            self.assertEqual(accounts["acct-b"]["consumed"], 9.0)
            next_period = read_quota_ledger_summary(
                root,
                policy=_policy(),
                period_key="2027-01",
                ledger_path=ledger_path,
            )
            next_accounts = next_period["pools"]["pool-a"]["accounts"]
            self.assertEqual(next_accounts["acct-a"]["consumed"], 2.0)
            self.assertNotIn("acct-b", next_accounts)

    def test_read_summary_zero_creation_and_quota_low_pools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            policy = _policy()
            before = sorted(str(path) for path in root.rglob("*"))
            empty_summary = read_quota_ledger_summary(
                root,
                policy=policy,
                hard_exhausted_pools=frozenset({"pool-hard"}),
                period_key="2026-12",
            )
            after = sorted(str(path) for path in root.rglob("*"))
            self.assertEqual(before, after)
            self.assertFalse(empty_summary["ledger_present"])
            self.assertFalse(empty_summary["ledger_corrupt"])
            self.assertIn("pool-hard", empty_summary["quota_low_pools"])
            self.assertIn("pool-hard", empty_summary["quota_exhausted_pools"])
            self.assertEqual(
                empty_summary["pools"]["pool-hard"]["status"], "hard_exhausted"
            )
            self.assertEqual(
                empty_summary["pools"]["pool-a"]["status"], "ok"
            )
            record_quota_consumption(
                root,
                pool="pool-a",
                account_id="acct-a",
                period_key="2026-12",
                dispatch_id="d-1",
                attempt_index=0,
                delta=8.0,
                reset_at=999,
            )
            summary = read_quota_ledger_summary(
                root,
                policy=policy,
                hard_exhausted_pools=frozenset({"pool-hard"}),
                period_key="2026-12",
            )
            self.assertTrue(summary["ledger_present"])
            pool_a = summary["pools"]["pool-a"]
            self.assertAlmostEqual(pool_a["remaining_ratio"], 0.2)
            self.assertTrue(pool_a["quota_low"])
            self.assertFalse(pool_a["quota_exhausted"])
            self.assertEqual(pool_a["status"], "low")
            self.assertIn("pool-a", summary["quota_low_pools"])
            self.assertIn("pool-hard", summary["quota_low_pools"])
            self.assertEqual(
                pool_a["accounts"]["acct-a"]["consumed"], 8.0
            )
            self.assertEqual(pool_a["reset_at"], 999)
            hard = summary["pools"]["pool-hard"]
            self.assertTrue(hard["quota_exhausted"])
            self.assertTrue(hard["quota_low"])
            self.assertEqual(hard["status"], "hard_exhausted")
            self.assertNotIn("pool-tokens", summary["quota_low_pools"])
            other_period = read_quota_ledger_summary(
                root,
                policy=policy,
                period_key="2027-01",
            )
            self.assertEqual(
                other_period["pools"]["pool-a"]["accounts"]["acct-a"]["consumed"],
                0.0,
            )
            self.assertFalse(other_period["pools"]["pool-a"]["quota_low"])
            after_read = sorted(str(path) for path in root.rglob("*"))
            self.assertTrue(any(path.endswith(LEDGER_FILENAME) for path in after_read))


class CostFourStateSummaryContractTests(unittest.TestCase):
    """cost_four_state_and_task_usage_contract@1.3 summary and breakdown."""

    def test_summarize_cost_estimates_six_keys_free_tier_compat(self):
        free_records = [
            {"schema": COST_ESTIMATE_SCHEMA, "usage_source": "unknown",
             "cost_source": "free_tier_policy", "cost_usd": 0.0},
            {"schema": COST_ESTIMATE_SCHEMA, "usage_source": "runtime_reported",
             "cost_source": "free_tier_policy", "cost_usd": 0.0},
        ]
        summary = summarize_cost_estimates(free_records)
        self.assertEqual(set(summary), {
            "known_cost_usd", "known_count", "total_count",
            "cost_coverage_ratio", "usage_source", "cost_source",
        })
        self.assertEqual(summary["cost_source"], "free_tier_policy")
        self.assertEqual(summary["known_cost_usd"], 0.0)
        self.assertEqual(summary["known_count"], 2)
        self.assertEqual(summary["total_count"], 2)
        self.assertEqual(summary["cost_coverage_ratio"], 1.0)
        self.assertEqual(summary["usage_source"], "runtime_reported")

    def test_summarize_cost_breakdown_four_states_and_credit_counts(self):
        records = [
            {"cost_estimate": {"schema": COST_ESTIMATE_SCHEMA,
                              "usage_source": "runtime_reported",
                              "cost_source": "pricing_table", "cost_usd": 1.25},
             "token_usage": {"schema": USAGE_SCHEMA,
                             "usage_source": "runtime_reported",
                             "input_tokens": 1000, "cached_input_tokens": 0,
                             "output_tokens": 250, "reasoning_tokens": 0},
             "credit_multiplier": 0.5},
            {"cost_estimate": {"schema": COST_ESTIMATE_SCHEMA,
                              "usage_source": "unknown",
                              "cost_source": "free_tier_policy", "cost_usd": 0.0},
             "credit_multiplier": 0.0},
            {"cost_estimate": {"schema": COST_ESTIMATE_SCHEMA,
                              "usage_source": "runtime_reported",
                              "cost_source": "total_tokens_unsplit",
                              "cost_usd": None}},
            {"cost_estimate": {"schema": COST_ESTIMATE_SCHEMA,
                              "usage_source": "unknown",
                              "cost_source": "unknown", "cost_usd": None},
             "credit_multiplier": 2.0},
        ]
        breakdown = summarize_cost_breakdown(records)
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["total_tokens_unsplit_count"], 1)
        self.assertEqual(breakdown["unknown_count"], 1)
        self.assertEqual(breakdown["known_count"], 2)
        self.assertEqual(breakdown["total_count"], 4)
        self.assertEqual(breakdown["cost_coverage_ratio"], 0.5)
        self.assertEqual(breakdown["known_cost_usd"], 1.25)
        self.assertEqual(breakdown["cost_source"], "partial")
        self.assertEqual(breakdown["usage_source"], "runtime_reported")
        self.assertEqual(breakdown["known_credit_units"], 2.5)
        self.assertEqual(breakdown["credit_known_count"], 3)
        self.assertEqual(breakdown["zero_credit_count"], 1)
        forged = [{k: v for k, v in records[0].items() if k != "token_usage"}]
        rejected = summarize_cost_breakdown(forged)
        self.assertEqual(rejected["priced_count"], 0)
        self.assertEqual(rejected["unknown_count"], 1)
        self.assertIsNone(rejected["known_cost_usd"])

    def test_resolve_effective_record_cost_unsplit_and_zero_credit_safeguard(self):
        pricing = _policy()["model_pricing_table"]
        unsplit_rec = {
            "pool": "pool-paid", "model": "model-x", "credit_multiplier": 0.0,
            "token_usage": {"usage_source": "runtime_reported",
                            "input_tokens": None, "output_tokens": None,
                            "total_tokens": 500},
        }
        unsplit = resolve_effective_record_cost(unsplit_rec, pricing_table=pricing)
        self.assertEqual(unsplit["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(unsplit["cost_usd"])
        no_rate = resolve_effective_record_cost(
            {**unsplit_rec, "model": "model-unpriced",
             "token_usage": {"usage_source": "runtime_reported",
                             "input_tokens": 1000, "output_tokens": 1000}},
            pricing_table=pricing)
        self.assertEqual(no_rate["cost_source"], "unknown")
        self.assertIsNone(no_rate["cost_usd"])

    def _assert_total_tokens_only_free_tier_chain(
            self, *, pricing_table, prior):
        token_usage = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": 500,
            "input_includes_cached": False,
            "output_includes_reasoning": False,
        }
        seat = {"pool": "pool-free", "model": "model-free"}
        bundle = {
            "policy": {"model_pricing_table": pricing_table},
            "public_prior": prior,
        }
        attempt = dispatch_command._estimate_attempt_cost(
            token_usage, seat, bundle)
        self.assertEqual(attempt["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(attempt["cost_usd"])
        self.assertEqual(attempt["usage_source"], "runtime_reported")
        record = {
            "pool": "pool-free",
            "model": "model-free",
            "token_usage": token_usage,
            "cost_estimate": attempt,
            "credit_multiplier": 0.0,
        }
        resolved = resolve_effective_record_cost(
            record, pricing_table=pricing_table, prior=prior)
        self.assertEqual(resolved["cost_source"], "free_tier_policy")
        self.assertEqual(resolved["cost_usd"], 0.0)
        self.assertEqual(resolved["usage_source"], "runtime_reported")
        breakdown = summarize_cost_breakdown(
            [{**record, "cost_estimate": resolved}])
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["priced_count"], 0)
        self.assertEqual(breakdown["total_tokens_unsplit_count"], 0)
        self.assertEqual(breakdown["unknown_count"], 0)
        self.assertEqual(breakdown["known_cost_usd"], 0.0)
        self.assertEqual(breakdown["known_count"], 1)
        self.assertEqual(breakdown["total_count"], 1)

    def test_total_tokens_only_attempt_cost_chain_free_tier_zero_priced(self):
        zero_pricing = {"pool-free:model-free": {
            "input_per_1m_usd": 0.0,
            "cached_input_per_1m_usd": 0.0,
            "output_per_1m_usd": 0.0,
            "reasoning_per_1m_usd": 0.0,
        }}
        free_prior = {
            "entries": {"pool-free:model-free": {"free_tier": True}},
        }
        cases = (
            ("zero_pricing", zero_pricing, None),
            ("free_tier_prior", {}, free_prior),
        )
        for label, pricing_table, prior in cases:
            with self.subTest(case=label):
                self._assert_total_tokens_only_free_tier_chain(
                    pricing_table=pricing_table, prior=prior)

    def test_poisoned_old_prior_priced_estimate_rejected_and_recomputed(self):
        free_prior = {
            "entries": {"pool-free:model-free": {"free_tier": True}},
        }
        token_usage = {
            "usage_source": "runtime_reported",
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": 500,
        }
        poisoned = {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": "public_prior_pricing",
            "cost_usd": 0.0,
        }
        record = {
            "pool": "pool-free",
            "model": "model-free",
            "token_usage": token_usage,
            "cost_estimate": poisoned,
        }
        resolved = resolve_effective_record_cost(record, prior=free_prior)
        self.assertEqual(resolved["cost_source"], "free_tier_policy")
        self.assertEqual(resolved["cost_usd"], 0.0)
        breakdown = summarize_cost_breakdown(
            [{**record, "cost_estimate": resolved}])
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["priced_count"], 0)
        paid = resolve_effective_record_cost(
            record,
            pricing_table={"pool-free:model-free": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}})
        self.assertEqual(paid["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(paid["cost_usd"])


def _reported_usage(**overrides) -> dict:
    payload = {
        "schema": USAGE_SCHEMA,
        "usage_source": "runtime_reported",
        "input_tokens": 100,
        "cached_input_tokens": 40,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "input_includes_cached": False,
        "input_includes_cached_known": True,
        "output_includes_reasoning": False,
        "output_includes_reasoning_known": True,
        "total_tokens": 140,
    }
    payload.update(overrides)
    return payload


def _usage_from_stdout(payload: dict) -> dict:
    return extract_runtime_token_usage(
        json.dumps({"type": "result", "usage": payload}))


def _charge_tokens_ledger(root: Path, token_usage: dict) -> dict | None:
    policy = _policy()["pool_quota_policies"]["pool-tokens"]
    bundle = {
        "loaded": True,
        "policy": {"pool_quota_policies": {"pool-tokens": policy}},
    }
    args = argparse.Namespace(no_record_usage=False)
    dispatch_command._maybe_record_quota(
        root, args, bundle,
        {"pool": "pool-tokens", "model": "model-x"}, None, "EXEC-E2",
        "d-stat02", 1, 1700000000, token_usage, {})
    path = resolve_project_runtime_dir(root) / LEDGER_FILENAME
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


class Stat02InclusionAndTotalTruthTests(unittest.TestCase):
    """STAT-02: three-state inclusion/total truth table across all extraction paths."""

    def test_acp_messages_inclusion_prices_exact_and_derives_total(self):
        raw = {
            "input_tokens": 100,
            "cache_read_input_tokens": 9000,
            "cache_creation_input_tokens": 0,
            "output_tokens": 100,
        }
        native = parse_native_usage(raw)
        self.assertEqual(
            (native["input_tokens"], native["cached_input_tokens"],
             native["output_tokens"], native["total_tokens"]),
            (9100, 9000, 100, 9200),
        )
        self.assertTrue(native["input_includes_cached"])
        self.assertTrue(native["input_includes_cached_known"])
        accumulator = AcpUsageAccumulator()
        accumulator.observe_response(raw, message_id="msg-1")
        snapshot = accumulator.snapshot()
        self.assertEqual(snapshot["total_tokens"], 9200)
        self.assertTrue(snapshot["input_includes_cached_known"])
        usage = _usage_from_stdout(snapshot)
        pricing = {"model-x": {
            "input_per_1m_usd": 1.0,
            "cached_input_per_1m_usd": 0.1,
            "output_per_1m_usd": 10.0,
        }}
        estimate = estimate_usage_cost(usage, "model-x", pricing)
        self.assertEqual(estimate["cost_source"], "pricing_table")
        self.assertEqual(estimate["cost_usd"], 0.0020)
        self.assertEqual(derive_usage_total_tokens(usage), 9200)

    def test_known_disjoint_and_unknown_cached_truth_table(self):
        pricing_disjoint = {"model-x": {
            "input_per_1m_usd": 1.0,
            "cached_input_per_1m_usd": 0.5,
            "output_per_1m_usd": 0.0,
        }}
        usage = _usage_from_stdout(_reported_usage())
        estimate = estimate_usage_cost(usage, "model-x", pricing_disjoint)
        self.assertEqual(estimate["cost_source"], "pricing_table")
        self.assertEqual(estimate["cost_usd"], 0.000120)
        self.assertEqual(derive_usage_total_tokens(usage), 140)
        native = parse_native_usage({
            "inputTokens": 100, "cachedReadTokens": 40, "outputTokens": 0,
            "input_includes_cached": False,
            "input_includes_cached_known": True,
        })
        self.assertEqual(native["total_tokens"], 140)
        self.assertEqual(derive_usage_total_tokens(native), 140)
        ambiguous_native = parse_native_usage({
            "inputTokens": 100, "cachedReadTokens": 40, "outputTokens": 0,
            "input_includes_cached_known": False,
        })
        self.assertFalse(ambiguous_native["input_includes_cached_known"])
        self.assertIsNone(derive_usage_total_tokens(ambiguous_native))
        self.assertIsNone(ambiguous_native.get("total_tokens"))
        unknown_sem = _usage_from_stdout(_reported_usage(
            input_includes_cached_known=False, total_tokens=None))
        same_price = {"model-x": {
            "input_per_1m_usd": 1.0,
            "cached_input_per_1m_usd": 1.0,
            "output_per_1m_usd": 0.0,
        }}
        fail_closed = estimate_usage_cost(unknown_sem, "model-x", same_price)
        self.assertEqual(fail_closed["cost_source"], "unknown")
        self.assertIsNone(fail_closed["cost_usd"])
        self.assertIsNone(derive_usage_total_tokens(unknown_sem))

    def test_accumulator_conflicting_semantics_downgrade_and_ignore_hint(self):
        accumulator = AcpUsageAccumulator()
        accumulator.observe_response({
            "inputTokens": 100, "cachedReadTokens": 40, "outputTokens": 0,
            "input_includes_cached": False,
            "input_includes_cached_known": True,
        }, message_id="m-1")
        accumulator.observe_response({
            "inputTokens": 50, "cachedReadTokens": 20, "outputTokens": 0,
            "input_includes_cached": True,
            "input_includes_cached_known": True,
        }, message_id="m-2")
        snapshot = accumulator.snapshot()
        self.assertFalse(snapshot["input_includes_cached"])
        self.assertFalse(snapshot["input_includes_cached_known"])
        self.assertIsNone(snapshot["total_tokens"])
        usage = extract_runtime_token_usage(
            json.dumps({"usage": snapshot}), adapter_hint="messages_disjoint")
        self.assertFalse(usage["input_includes_cached_known"])
        self.assertIsNone(usage["total_tokens"])
        estimate = estimate_usage_cost(usage, "model-x", {
            "model-x": {"input_per_1m_usd": 1.0,
                        "cached_input_per_1m_usd": 0.5,
                        "output_per_1m_usd": 0.0},
        })
        self.assertEqual(estimate["cost_source"], "unknown")
        self.assertIsNone(estimate["cost_usd"])
        self.assertIsNone(derive_usage_total_tokens(usage))

    def test_reasoning_inclusion_disjoint_and_unknown_truth_table(self):
        pricing = {"model-x": {
            "input_per_1m_usd": 0.0,
            "output_per_1m_usd": 1.0,
            "reasoning_per_1m_usd": 2.0,
        }}
        base = _reported_usage(
            input_tokens=10, cached_input_tokens=0, output_tokens=100,
            reasoning_tokens=40, total_tokens=None,
            input_includes_cached_known=False,
            output_includes_reasoning=True,
            output_includes_reasoning_known=True)
        included = _usage_from_stdout(base)
        self.assertEqual(
            estimate_usage_cost(included, "model-x", pricing)["cost_usd"],
            0.000140)
        disjoint = _usage_from_stdout({**base, "output_includes_reasoning": False})
        self.assertEqual(
            estimate_usage_cost(disjoint, "model-x", pricing)["cost_usd"],
            0.000180)
        self.assertEqual(derive_usage_total_tokens(disjoint), 150)
        ambiguous = _usage_from_stdout({**base, "output_includes_reasoning_known": False})
        same_rate = {"model-x": {
            "input_per_1m_usd": 0.0,
            "output_per_1m_usd": 1.0,
            "reasoning_per_1m_usd": 1.0,
        }}
        est = estimate_usage_cost(ambiguous, "model-x", same_rate)
        self.assertEqual(est["cost_source"], "unknown")
        self.assertIsNone(est["cost_usd"])
        self.assertIsNone(derive_usage_total_tokens(ambiguous))

    def test_zero_pricing_missing_input_still_short_circuits_unknown(self):
        zero_table = {"model-free": {
            "input_per_1m_usd": 0.0,
            "cached_input_per_1m_usd": 0.0,
            "output_per_1m_usd": 0.0,
        }}
        usage = _usage_from_stdout(_reported_usage(
            input_tokens=None, output_tokens=100, total_tokens=100,
            cached_input_tokens=0))
        estimate = estimate_usage_cost(usage, "model-free", zero_table)
        self.assertEqual(estimate["cost_source"], "unknown")
        self.assertIsNone(estimate["cost_usd"])
        explicit = estimate_usage_cost(
            usage, "model-free", zero_table, allow_free_tier_policy=False)
        self.assertEqual(explicit, estimate)

    def test_cli_stdout_known_disjoint_charges_tokens_ledger_unknown_does_not(self):
        usage = extract_runtime_token_usage(json.dumps({
            "type": "result", "usage": _reported_usage(),
        }))
        self.assertEqual(dispatch_command._quota_delta(
            {"period_unit": "tokens"}, usage, {}, 0.0), 140.0)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = _charge_tokens_ledger(Path(tmp), usage)
            self.assertIsNotNone(ledger)
            self.assertEqual(len(ledger["records"]), 1)
            consumed = sum(
                row["consumed"] for pool in ledger["buckets"].values()
                for acct in pool.values() for row in acct.values())
            self.assertEqual(consumed, 140.0)
        unknown_sem = _usage_from_stdout(_reported_usage(
            input_includes_cached_known=False, total_tokens=None))
        self.assertIsNone(dispatch_command._quota_delta(
            {"period_unit": "tokens"}, unknown_sem, {}, 0.0))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(_charge_tokens_ledger(Path(tmp), unknown_sem))

    def test_r2_acp_snapshot_keeps_explicit_final_total_after_unreliable_inclusion(self):
        accumulator = AcpUsageAccumulator()
        accumulator.observe_response({
            "inputTokens": 100, "cachedReadTokens": 40, "outputTokens": 0,
        }, message_id="m-1")
        self.assertTrue(accumulator._total_unreliable)
        self.assertIsNone(accumulator.snapshot()["total_tokens"])
        accumulator.observe_turn_or_rpc({"totalTokens": 170})
        snapshot = accumulator.snapshot()
        self.assertEqual(snapshot["total_tokens"], 170)
        self.assertFalse(snapshot["input_includes_cached_known"])

    def test_r2_single_turn_explicit_total_survives_unknown_subcount_inclusion(self):
        turn = {
            "input_tokens": 100, "cached_input_tokens": 40,
            "output_tokens": 30, "reasoning_tokens": 10,
            "total_tokens": 170,
            "input_includes_cached": False, "input_includes_cached_known": False,
            "output_includes_reasoning": False,
            "output_includes_reasoning_known": False,
        }
        merged = _merge_turn_usages(
            [turn], input_includes_cached=False, output_includes_reasoning=False)
        self.assertEqual(merged["total_tokens"], 170)
        self.assertEqual(derive_usage_total_tokens(merged), 170)
        self.assertFalse(merged["input_includes_cached_known"])
        self.assertFalse(merged["output_includes_reasoning_known"])
        self.assertNotEqual(merged.get("usage_ambiguous"), True)

    def test_r2_multi_turn_omitted_subcount_never_yields_undercounted_total_or_cost(self):
        turn1 = {
            "input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 0,
            "total_tokens": None,
            "input_includes_cached": False, "input_includes_cached_known": True,
        }
        turn2 = {
            "input_tokens": 50, "cached_input_tokens": None,
            "output_tokens": 0, "total_tokens": None,
        }
        merged = _merge_turn_usages(
            [turn1, turn2], input_includes_cached=False,
            output_includes_reasoning=False)
        self.assertIsNone(merged["total_tokens"])
        self.assertNotEqual(merged["total_tokens"], 150)
        self.assertTrue(merged["usage_ambiguous"])
        self.assertIsNone(derive_usage_total_tokens(merged))
        estimate = estimate_usage_cost(
            merged, "model-x", _policy()["model_pricing_table"])
        self.assertEqual(estimate["cost_source"], "unknown")
        self.assertIsNone(estimate["cost_usd"])
        self.assertNotEqual(estimate["cost_usd"], 0.000300)

    def test_r2_extreme_pricing_rates_degrade_cleanly_without_overflow(self):
        usage = _reported_usage(input_tokens=100, output_tokens=100,
                                total_tokens=200)
        huge = estimate_usage_cost(usage, "model-huge", {
            "model-huge": {
                "input_per_1m_usd": 10 ** 350,
                "output_per_1m_usd": 1.0,
            },
        })
        self.assertEqual(huge["cost_source"], "unknown")
        self.assertIsNone(huge["cost_usd"])
        with self.assertRaises(CostQuotaPolicyError) as ctx:
            normalize_cost_quota_policy({
                "model_pricing_table": {"model-huge": {
                    "input_per_1m_usd": 10 ** 350,
                    "output_per_1m_usd": 1.0,
                }},
            })
        self.assertEqual(ctx.exception.code, "model_pricing_invalid")
        policy = normalize_cost_quota_policy({
            "model_pricing_table": {"model-overflow": {
                "input_per_1m_usd": 1e308, "output_per_1m_usd": 1e308,
            }},
        })
        estimate = estimate_usage_cost(
            usage, "model-overflow", policy["model_pricing_table"])
        self.assertEqual(estimate["cost_source"], "unknown")
        self.assertIsNone(estimate["cost_usd"])
        self.assertNotEqual(estimate["cost_usd"], float("inf"))


class Step0BR3CostAndUsageRegressionTests(unittest.TestCase):
    """Lock the six R3 micro-fixes for explicit totals and fail-closed pricing."""

    def test_r3_acp_run_prompt_keeps_explicit_final_total_over_meta_usage(self):
        client = AcpStdioClient.__new__(AcpStdioClient)
        response_update = {
            "sessionId": "s-r3",
            "update": {
                "sessionUpdate": "response_completed",
                "usage": {
                    "inputTokens": 100, "cachedReadTokens": 40,
                    "outputTokens": 0, "input_includes_cached_known": False,
                },
            },
        }
        final_rpc = {
            "stopReason": "end_turn",
            "usage": {"totalTokens": 170},
            "_meta": {"usage": {"inputTokens": 100, "outputTokens": 50}},
        }

        def fake_request(*_args, **kwargs):
            kwargs["on_notification"]("session/update", response_update)
            return final_rpc

        with mock.patch.object(client, "request", side_effect=fake_request):
            first = client.run_prompt("s-r3", "review")
        self.assertEqual(first["usage"]["total_tokens"], 170)
        self.assertNotEqual(first["usage"]["total_tokens"], 150)
        self.assertFalse(first["usage"]["input_includes_cached_known"])
        with mock.patch.object(client, "request", side_effect=fake_request), \
                mock.patch.object(client, "_query_optional_rpc",
                                  return_value={"totalTokens": 180}):
            second = client.run_prompt(
                "s-r3", "review", usage_method="usage/get")
        self.assertEqual(second["usage"]["total_tokens"], 180)

    def test_r3_string_and_extreme_pricing_rates_are_rejected(self):
        usage = _reported_usage(input_tokens=100, output_tokens=100,
                                total_tokens=200)
        for bad_rate in ("2", 10 ** 350, 1e308 * 100):
            with self.subTest(bad_rate=bad_rate):
                catalog = {"model-bad": {
                    "input_per_1m_usd": bad_rate,
                    "output_per_1m_usd": 1.0,
                }}
                estimate = estimate_usage_cost(usage, "model-bad", catalog)
                self.assertEqual(estimate["cost_source"], "unknown")
                self.assertIsNone(estimate["cost_usd"])
                with self.assertRaises(CostQuotaPolicyError) as ctx:
                    normalize_cost_quota_policy({"model_pricing_table": catalog})
                self.assertEqual(ctx.exception.code, "model_pricing_invalid")
                resolved = resolve_effective_record_cost(
                    {"pool": "pool-a", "model": "model-bad",
                     "token_usage": usage, "cost_estimate": estimate},
                    pricing_table=catalog)
                self.assertEqual(resolved["cost_source"], "unknown")
                self.assertIsNone(resolved["cost_usd"])

    def test_r3_ambiguous_multi_turn_rejects_attached_historical_cost(self):
        turn1 = {
            "input_tokens": 100, "cached_input_tokens": 40,
            "output_tokens": 0, "total_tokens": None,
            "input_includes_cached": False, "input_includes_cached_known": True,
        }
        turn2 = {
            "input_tokens": 50, "cached_input_tokens": None,
            "output_tokens": 0, "total_tokens": None,
        }
        ambiguous = _merge_turn_usages(
            [turn1, turn2], input_includes_cached=False,
            output_includes_reasoning=False)
        self.assertTrue(ambiguous["usage_ambiguous"])
        historical = {
            "schema": COST_ESTIMATE_SCHEMA,
            "usage_source": "runtime_reported",
            "cost_source": "pricing_table",
            "cost_usd": 0.000300,
        }
        pricing = {"model-x": {
            "input_per_1m_usd": 2.0, "output_per_1m_usd": 6.0,
        }}
        record = {
            "pool": "pool-a", "model": "model-x",
            "pricing_table": pricing,
            "token_usage": ambiguous,
            "cost_estimate": historical,
        }
        resolved = resolve_effective_record_cost(record, pricing_table=pricing)
        self.assertEqual(resolved["cost_source"], "unknown")
        self.assertIsNone(resolved["cost_usd"])
        self.assertNotEqual(resolved["cost_usd"], 0.000300)
        self.assertIsNone(dispatch_analytics._record_cost_usd(record))
        clean = dict(ambiguous)
        clean.pop("usage_ambiguous")
        self.assertEqual(
            resolve_effective_record_cost(
                {**record, "token_usage": clean}, pricing_table=pricing),
            historical)


if __name__ == "__main__":
    unittest.main()
