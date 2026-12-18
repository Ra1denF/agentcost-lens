from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agentcost_lens.attribution import (
    analyze_request,
    finalize_record,
    normalize_usage,
)
from agentcost_lens.config import GuardrailsConfig, load_config
from agentcost_lens.db import Database
from agentcost_lens.models import (
    LLMRequest,
    LLMResponse,
    LensValidationError,
    normalize_timestamp,
)
from agentcost_lens.pricing import PriceTable
from agentcost_lens.tokens import HeuristicTokenizer, get_tokenizer


class UsageNormalizationTests(unittest.TestCase):
    def test_openai_prompt_tokens_include_cached_and_are_subtracted(self) -> None:
        info = normalize_usage(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 600},
                "completion_tokens_details": {"reasoning_tokens": 40},
            }
        )
        self.assertTrue(info.measured)
        self.assertEqual(info.input_tokens, 400)
        self.assertEqual(info.cache_read_tokens, 600)
        self.assertEqual(info.output_tokens, 100)
        self.assertEqual(info.reasoning_tokens, 40)
        self.assertEqual(info.input_tokens + info.cache_read_tokens, 1000)

    def test_deepseek_cache_hit_fields(self) -> None:
        info = normalize_usage(
            {"prompt_tokens": 100, "completion_tokens": 5, "prompt_cache_hit_tokens": 70, "prompt_cache_miss_tokens": 30}
        )
        self.assertEqual((info.input_tokens, info.cache_read_tokens, info.output_tokens), (30, 70, 5))
        self.assertEqual(info.source, "openai:prompt_tokens")

    def test_anthropic_usage_is_exclusive_of_cache_buckets(self) -> None:
        info = normalize_usage(
            {
                "input_tokens": 300,
                "output_tokens": 50,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 200,
            }
        )
        self.assertTrue(info.measured)
        self.assertEqual(info.input_tokens, 300)
        self.assertEqual(info.cache_read_tokens, 1000)
        self.assertEqual(info.cache_write_tokens, 200)
        self.assertEqual(info.output_tokens, 50)
        self.assertEqual(info.source, "anthropic:usage")

    def test_openai_responses_usage_cached_is_subtracted(self) -> None:
        info = normalize_usage(
            {
                "input_tokens": 500,
                "output_tokens": 20,
                "input_tokens_details": {"cached_tokens": 350},
                "output_tokens_details": {"reasoning_tokens": 9},
            }
        )
        self.assertEqual(info.input_tokens, 150)
        self.assertEqual(info.cache_read_tokens, 350)
        self.assertEqual(info.reasoning_tokens, 9)
        self.assertEqual(info.source, "openai:input_tokens")

    def test_ollama_native_usage_and_compute_seconds(self) -> None:
        info = normalize_usage(
            {
                "prompt_eval_count": 90,
                "eval_count": 12,
                "total_duration": 9_000_000_000,
                "prompt_eval_duration": 1_500_000_000,
                "eval_duration": 500_000_000,
                "load_duration": 2_000_000_000,
            }
        )
        self.assertTrue(info.measured)
        self.assertEqual((info.input_tokens, info.output_tokens), (90, 12))
        self.assertEqual(info.local_compute_seconds, 2.0)
        self.assertEqual(info.source, "ollama:native_usage")

    def test_incomplete_or_invalid_usage_is_not_measured(self) -> None:
        for usage in (
            None,
            {},
            {"prompt_tokens": 10},
            {"prompt_tokens": -5, "completion_tokens": 1},
            {"prompt_tokens": True, "completion_tokens": 1},
        ):
            info = normalize_usage(usage)
            self.assertFalse(info.measured, usage)

    def test_cache_counts_are_clamped_when_inconsistent(self) -> None:
        info = normalize_usage(
            {"prompt_tokens": 100, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 120}}
        )
        self.assertTrue(info.measured)
        self.assertEqual(info.cache_read_tokens, 100)
        self.assertEqual(info.input_tokens, 0)

    def test_reasoning_is_clamped_to_output_subset(self) -> None:
        info = normalize_usage(
            {"prompt_tokens": 10, "completion_tokens": 3, "completion_tokens_details": {"reasoning_tokens": 99}}
        )
        self.assertEqual(info.reasoning_tokens, 3)


class PricingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.table = PriceTable.from_mapping(
            {
                "currency": "USD",
                "models": {
                    "demo": {"input": 2, "output": 8, "cache_read": 0.5, "cache_write": 2.5},
                    "demo-*": {"input": 1, "output": 4},
                },
            }
        )

    def test_cost_uses_canonical_buckets_and_does_not_double_charge_reasoning(self) -> None:
        price = self.table.match("demo")
        assert price is not None
        cost = price.cost(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        self.assertEqual(cost, Decimal("13.0"))
        # Reasoning is not an argument to cost(); output is charged once.
        quote = self.table.quote(
            "demo",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=0,
            cache_write_tokens=0,
        )
        assert quote is not None
        self.assertEqual(quote.cost, Decimal("10"))
        self.assertEqual(quote.source, "table:demo")

    def test_cache_rates_fall_back_to_input_rate(self) -> None:
        price = self.table.match("demo-2026")
        assert price is not None
        self.assertEqual(price.effective_cache_read(), Decimal("1"))
        self.assertEqual(price.effective_cache_write(), Decimal("1"))

    def test_unknown_model_is_unpriced_not_zero(self) -> None:
        self.assertIsNone(self.table.quote("mystery", input_tokens=100, output_tokens=10))
        self.assertIsNone(self.table.match("mystery"))

    def test_exact_model_name_beats_wildcard(self) -> None:
        quote = self.table.quote("demo", input_tokens=1_000_000, output_tokens=0)
        assert quote is not None
        self.assertEqual(quote.cost, Decimal("2"))

    def test_invalid_rates_rejected(self) -> None:
        with self.assertRaises(LensValidationError):
            PriceTable.from_mapping({"models": {"bad": {"input": -1, "output": 1}}})
        with self.assertRaises(LensValidationError):
            PriceTable.from_mapping({"models": {"bad": {"input": 1}}})

    def test_from_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prices.toml"
            path.write_text(
                'currency = "USD"\n[models."demo"]\ninput = 1.5\noutput = 3\ncache_read = 0.25\n',
                encoding="utf-8",
            )
            table = PriceTable.from_toml(path)
            quote = table.quote("demo", input_tokens=100, output_tokens=10, cache_read_tokens=10)
            assert quote is not None
            self.assertEqual(quote.cost, Decimal("0.0001825"))
            self.assertEqual(table.currency, "USD")


class ConfigurationTests(unittest.TestCase):
    def test_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(db_path=Path(tmp) / "lens.sqlite3")
            self.assertFalse(cfg.enrichment.enabled)
            self.assertFalse(cfg.enrichment.auto_on_session_end)
            self.assertEqual(cfg.proxy.host, "127.0.0.1")
            self.assertEqual(cfg.dashboard.host, "127.0.0.1")
            self.assertTrue(str(cfg.db_path).endswith("lens.sqlite3"))

    def test_toml_and_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                "\n".join(
                    [
                        "[storage]",
                        'db_path = "data/lens.sqlite3"',
                        'prices_path = "prices.toml"',
                        "[guardrails]",
                        "max_queue_size = 12",
                        "loop_repeat_threshold = 4",
                        "[proxy]",
                        'upstream = "http://127.0.0.1:11434"',
                        "port = 9999",
                        "[enrichment]",
                        "enabled = true",
                        "sample_rate = 0.25",
                        "daily_limit = 3",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.db_path, root / "data" / "lens.sqlite3")
            self.assertEqual(cfg.prices_path, root / "prices.toml")
            self.assertEqual(cfg.guardrails.max_queue_size, 12)
            self.assertEqual(cfg.guardrails.loop_repeat_threshold, 4)
            self.assertEqual(cfg.proxy.port, 9999)
            self.assertTrue(cfg.enrichment.enabled)
            self.assertEqual(cfg.enrichment.sample_rate, 0.25)
            override = load_config(cfg_path, db_path=root / "override.sqlite3")
            self.assertEqual(override.db_path, root / "override.sqlite3")

    def test_invalid_config_values_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text("[enrichment]\nsample_rate = 2.0\n", encoding="utf-8")
            with self.assertRaises(LensValidationError):
                load_config(cfg_path, db_path=Path(tmp) / "x.sqlite3")
            with self.assertRaises(LensValidationError):
                load_config(Path(tmp) / "missing.toml", db_path=Path(tmp) / "x.sqlite3")

    def test_timestamp_normalization_is_sortable_utc(self) -> None:
        self.assertEqual(normalize_timestamp("2026-01-02T08:00:00+08:00"), "2026-01-02T00:00:00.000Z")
        self.assertEqual(normalize_timestamp(0), "1970-01-01T00:00:00.000Z")
        self.assertEqual(normalize_timestamp("2026-01-02T00:00:00Z"), "2026-01-02T00:00:00.000Z")
        with self.assertRaises(LensValidationError):
            normalize_timestamp("not-a-date")


class TokenizerTests(unittest.TestCase):
    def test_deterministic_and_empty_safe(self) -> None:
        tokenizer = HeuristicTokenizer()
        self.assertEqual(tokenizer.count_text(""), 0)
        self.assertEqual(tokenizer.count_text("hello world"), tokenizer.count_text("hello world"))
        self.assertGreaterEqual(tokenizer.count_text("你好世界"), 4)
        self.assertGreater(tokenizer.count_text("a " * 50), tokenizer.count_text("a"))

    def test_json_counting_is_key_order_independent(self) -> None:
        tokenizer = HeuristicTokenizer()
        self.assertEqual(
            tokenizer.count_json({"b": 1, "a": [2, 3]}),
            tokenizer.count_json({"a": [2, 3], "b": 1}),
        )
        self.assertGreater(tokenizer.count_json({"type": "function", "function": {"name": "x"}}), 5)

    def test_environment_cannot_force_unavailable_backend_to_fail(self) -> None:
        self.assertEqual(get_tokenizer("made-up").name, "heuristic-v2")

    def test_calibrated_v2_and_legacy_v1_are_explicitly_selectable(self) -> None:
        v2 = get_tokenizer("heuristic-v2")
        v1 = get_tokenizer("heuristic-v1")
        self.assertEqual(v2.name, "heuristic-v2")
        self.assertEqual(v1.name, "heuristic-v1")
        self.assertEqual(get_tokenizer().name, "heuristic-v2")
        # v2 groups punctuation/word pieces like BPE instead of charging one
        # token per symbol; legacy v1 remains available to reproduce old rows.
        schema = '{"name":"read_file","parameters":{"type":"object","properties":{"path":{"type":"string"}}}}'
        self.assertLess(v2.count_text(schema), v1.count_text(schema))
        self.assertEqual(v1.count_text("hello world"), 4)
        self.assertEqual(v2.count_text("hello world"), 2)
        self.assertEqual(v2.count_text(""), 0)
        self.assertEqual(v2.count_text("a" * 20), 4)


class PrivacyAndModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "lens.sqlite3")
        self.tokenizer = HeuristicTokenizer()
        self.key = self.db.fingerprint_key()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _record(self, *, secret: str = "TOP_SECRET_PROMPT_123") -> object:
        request = LLMRequest(
            session_id="s1",
            task_id="task-1",
            model="demo",
            provider="openai",
            messages=[{"role": "system", "content": "system " + secret}, {"role": "user", "content": secret}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "description": "read a file " + secret,
                        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                    },
                },
                {"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}},
            ],
            metadata={"feature": "unit-test", "prompt": secret, "client": "pytest"},
        )
        analysis = analyze_request(request, self.tokenizer, fingerprint_key=self.key, request_id="req-1")
        response = LLMResponse(
            request_id="req-1",
            usage={"prompt_tokens": 120, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 80}},
            output_text="response " + secret,
            tool_calls=[{"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": secret})}}],
        )
        return finalize_record(
            analysis,
            response,
            tokenizer=self.tokenizer,
            price_table=PriceTable.from_mapping(
                {"models": {"demo": {"input": 2, "output": 8, "cache_read": 0.5}}}
            ),
            fingerprint_key=self.key,
        )

    def test_default_record_never_contains_prompt_response_or_arguments(self) -> None:
        record = self._record()
        serialized = json.dumps(record.to_dict(), ensure_ascii=False)
        self.assertNotIn("TOP_SECRET_PROMPT_123", serialized)
        self.assertNotIn("read a file", serialized)
        self.assertEqual(record.metadata.get("feature"), "unit-test")
        self.assertNotIn("prompt", record.metadata)
        self.assertTrue(record.tool_calls[0].args_hash)
        self.assertNotIn("TOP_SECRET", record.tool_calls[0].args_hash)

    def test_persisted_database_files_do_not_contain_secrets(self) -> None:
        record = self._record()
        result = self.db.apply_record(record)
        self.assertTrue(result.inserted)
        self.assertEqual(self.db.count_requests(), 1)
        for candidate in (self.db.path, Path(str(self.db.path) + "-wal"), Path(str(self.db.path) + "-shm")):
            if candidate.exists():
                self.assertNotIn(b"TOP_SECRET_PROMPT_123", candidate.read_bytes(), candidate.name)
                self.assertNotIn(b"read a file", candidate.read_bytes(), candidate.name)

    def test_roundtrip_and_duplicate_is_idempotent(self) -> None:
        record = self._record()
        self.assertTrue(self.db.apply_record(record).inserted)
        self.assertFalse(self.db.apply_record(record).inserted)
        loaded = self.db.get_records(session_id="s1")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].to_dict(), record.to_dict())
        self.assertEqual(loaded[0].input_tokens, 40)
        self.assertEqual(loaded[0].cache_read_tokens, 80)
        self.assertEqual(loaded[0].output_tokens, 15)
        self.assertEqual(loaded[0].unused_tool_schema_tokens, next(t.schema_tokens for t in loaded[0].tools if t.name == "search"))
        self.assertEqual(loaded[0].estimated_cost, record.estimated_cost)

    def test_fallback_estimation_is_explicit(self) -> None:
        request = LLMRequest(
            session_id="s-est",
            model="demo",
            messages=[{"role": "user", "content": "explain token accounting"}],
            tools=[{"type": "function", "function": {"name": "calc", "parameters": {"type": "object"}}}],
        )
        analysis = analyze_request(request, self.tokenizer, fingerprint_key=self.key, request_id="req-est")
        record = finalize_record(
            analysis,
            LLMResponse(request_id="req-est", output_text="a deterministic estimated answer", tool_calls=[]),
            tokenizer=self.tokenizer,
            price_table=PriceTable(),
            fingerprint_key=self.key,
        )
        self.assertTrue(record.is_estimated)
        self.assertEqual(record.usage_source, "tokenizer:heuristic-v2")
        self.assertEqual(record.input_tokens, analysis.context_breakdown.total())
        self.assertGreater(record.output_tokens, 0)
        self.assertIsNone(record.estimated_cost)
        self.assertEqual(record.price_source, "unpriced")
        self.assertEqual(record.tool_schema_tokens, analysis.tool_schema_tokens)

    def test_measured_usage_is_not_marked_estimated(self) -> None:
        record = self._record()
        self.assertFalse(record.is_estimated)
        self.assertEqual(record.usage_source, "openai:prompt_tokens")
        self.assertIsNotNone(record.estimated_cost)

    def test_error_without_usage_does_not_fabricate_billable_tokens(self) -> None:
        request = LLMRequest(session_id="s-err", model="demo", messages=[{"role": "user", "content": "hi"*100}])
        analysis = analyze_request(request, self.tokenizer, fingerprint_key=self.key, request_id="req-err")
        record = finalize_record(
            analysis,
            LLMResponse(request_id="req-err", status="error", error_class="http_500"),
            tokenizer=self.tokenizer,
            price_table=PriceTable(),
            fingerprint_key=self.key,
        )
        self.assertEqual(record.input_tokens, 0)
        self.assertEqual(record.output_tokens, 0)
        self.assertEqual(record.status, "error")
        self.assertEqual(record.error_class, "http_500")
        self.assertTrue(record.usage_source.startswith("unavailable:"))

    def test_context_classification_and_keyed_fingerprint(self) -> None:
        request = LLMRequest(
            session_id="s-ctx",
            model="demo",
            messages=[
                {"role": "system", "content": "rules"},
                {"role": "user", "content": "question"},
                {"role": "assistant", "content": "earlier answer"},
                {"role": "memory", "content": "user prefers concise replies"},
                {"role": "retrieved", "content": "retrieved document chunk"},
            ],
            tools=[{"type": "function", "function": {"name": "calc"}}],
            memory="extra memory",
            retrieved="extra retrieved",
        )
        one = analyze_request(request, self.tokenizer, fingerprint_key=self.key, request_id="a")
        two = analyze_request(request, self.tokenizer, fingerprint_key=b"different-key", request_id="a")
        self.assertGreater(one.context_breakdown.system, 0)
        self.assertGreater(one.context_breakdown.history, 0)
        self.assertGreater(one.context_breakdown.memory, 0)
        self.assertGreater(one.context_breakdown.retrieved, 0)
        self.assertEqual(one.context_breakdown.tools, one.tool_schema_tokens)
        self.assertEqual(one.context_breakdown.total(), one.estimated_prompt_tokens)
        self.assertEqual(one.request_fingerprint, analyze_request(request, self.tokenizer, fingerprint_key=self.key, request_id="b").request_fingerprint)
        self.assertNotEqual(one.request_fingerprint, two.request_fingerprint)


if __name__ == "__main__":
    unittest.main()
