"""格式转换单元测试：不依赖网络。"""

from __future__ import annotations

import unittest

from unify_llm_api.catalog import find_model, to_openai_models
from unify_llm_api.errors import GatewayError
from unify_llm_api.protocol import Accumulator, normalize_chunk, prepare, validate_chat


class TestPrepare(unittest.TestCase):
    def test_merges_system_and_developer_messages(self):
        body = {
            "model": "m",
            "messages": [
                {"role": "system", "content": "S1"},
                {"role": "developer", "content": "D1"},
                {"role": "user", "content": "hi"},
            ],
        }
        prepared = prepare(validate_chat(body))
        self.assertEqual([m["role"] for m in prepared["messages"]], ["system", "user"])
        self.assertIn("S1", prepared["messages"][0]["content"])
        self.assertIn("D1", prepared["messages"][0]["content"])
        self.assertTrue(prepared["stream"])
        self.assertEqual(prepared["stream_options"], {"include_usage": True})

    def test_injects_json_schema_instruction(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"schema": {"type": "object"}},
            },
        }
        prepared = prepare(validate_chat(body))
        self.assertEqual(prepared["messages"][0]["role"], "system")
        self.assertIn("JSON Schema", prepared["messages"][0]["content"])

    def test_named_tool_choice_is_normalized(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "function", "function": {"name": "a"}},
                {"type": "function", "function": {"name": "b"}},
            ],
            "tool_choice": {"type": "function", "function": {"name": "b"}},
        }
        prepared = prepare(validate_chat(body))
        self.assertEqual(prepared["tool_choice"], "required")
        self.assertEqual([t["function"]["name"] for t in prepared["tools"]], ["b"])

    def test_max_completion_tokens_is_mapped(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 128,
        }
        prepared = prepare(validate_chat(body))
        self.assertEqual(prepared["max_tokens"], 128)
        self.assertNotIn("max_completion_tokens", prepared)

    def test_rejects_both_token_fields(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "max_completion_tokens": 10,
        }
        with self.assertRaises(GatewayError):
            prepare(validate_chat(body))

    def test_rejects_empty_messages(self):
        with self.assertRaises(GatewayError):
            validate_chat({"model": "m", "messages": []})


class TestNormalize(unittest.TestCase):
    def test_delta_chunk(self):
        chunk = {
            "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
        }
        out = normalize_chunk(chunk, {})
        self.assertEqual(out["object"], "chat.completion.chunk")
        self.assertEqual(out["choices"][0]["delta"]["content"], "hello")

    def test_snapshot_chunk_becomes_delta(self):
        seen = {("text", 0, "content"): "hel"}
        chunk = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
        }
        out = normalize_chunk(chunk, seen)
        self.assertEqual(out["choices"][0]["delta"]["content"], "lo")
        self.assertNotIn("message", out["choices"][0])

    def test_upstream_error_raises(self):
        with self.assertRaises(GatewayError):
            normalize_chunk({"error": {"message": "bad"}}, {})


class TestAccumulator(unittest.TestCase):
    def test_accumulates_text_and_usage(self):
        acc = Accumulator("m")
        acc.add({"choices": [{"index": 0, "delta": {"content": "a"}, "finish_reason": None}]})
        acc.add({"choices": [{"index": 0, "delta": {"content": "b"}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 1, "completion_tokens": 2}})
        result = acc.finish()
        self.assertEqual(result["object"], "chat.completion")
        self.assertEqual(result["choices"][0]["message"]["content"], "ab")
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")
        self.assertEqual(result["usage"]["completion_tokens"], 2)

    def test_requires_finish_reason(self):
        acc = Accumulator("m")
        acc.add({"choices": [{"index": 0, "delta": {"content": "a"}, "finish_reason": None}]})
        with self.assertRaises(GatewayError):
            acc.finish()


class TestCatalog(unittest.TestCase):
    PRODUCT = {
        "agents": [
            {"name": "craft", "models": ["m1", "m2"]},
        ],
        "availableModels": ["m1", "m2", "hidden"],
        "models": [
            {"id": "m1", "name": "Model 1", "supportsToolCall": True, "maxInputTokens": 100},
            {"id": "m2", "name": "Model 2", "hidden": True},
            {"id": "hidden", "name": "Hidden"},
        ],
    }

    def test_to_openai_models(self):
        result = to_openai_models(self.PRODUCT)
        self.assertEqual(result["object"], "list")
        self.assertEqual([m["id"] for m in result["data"]], ["m1"])
        model = result["data"][0]
        self.assertEqual(model["object"], "model")
        self.assertEqual(model["owned_by"], "vllm")
        self.assertEqual(model["max_model_len"], 100)
        self.assertTrue(model["metadata"]["supports_tools"])

    def test_pricing_fields_are_preserved(self):
        product = {"models": [{
            "id": "m1", "name": "Model 1",
            "price": 1.5, "inputCost": 2, "priceFactor": 0.5,
        }]}
        model = to_openai_models(product)["data"][0]
        self.assertEqual(model["metadata"]["pricing"], {
            "price": 1.5, "inputCost": 2, "priceFactor": 0.5,
        })
        self.assertEqual(model["id"], "m1")
        self.assertEqual(model["metadata"]["name"],
                         "Model 1 · price=1.5 · inputCost=2 · priceFactor=0.5")

    def test_no_pricing_key_when_absent(self):
        model = to_openai_models({"models": [{"id": "m1", "name": "Model 1"}]})["data"][0]
        self.assertNotIn("pricing", model["metadata"])
        self.assertEqual(model["metadata"]["name"], "Model 1")

    def test_single_effort_field_is_supported(self):
        product = {
            "models": [{"id": "m1", "reasoning": {"effort": "high"}}],
        }
        model = to_openai_models(product)["data"][0]
        self.assertEqual(model["metadata"]["reasoning_efforts"], ["high"])
        self.assertEqual(model["metadata"]["default_reasoning_effort"], "high")

    def test_null_models_and_data_are_tolerated(self):
        self.assertEqual(to_openai_models({"models": None})["data"], [])
        self.assertEqual(to_openai_models({"code": 0, "data": None})["data"], [])

    def test_find_model(self):
        self.assertIsNotNone(find_model(self.PRODUCT, "m1"))
        self.assertIsNone(find_model(self.PRODUCT, "m2"))


if __name__ == "__main__":
    unittest.main()
