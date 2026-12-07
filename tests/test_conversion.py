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

    def test_multimodal_and_reasoning_params_are_preserved(self):
        content = [
            {"type": "text", "text": "描述图片"},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64,aW1hZ2U=",
            }},
        ]
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": content}],
            "reasoning_effort": "max",
            "thinking": {"type": "enabled", "budget_tokens": 2048},
            "chat_template_kwargs": {"enable_thinking": True},
        }
        prepared = prepare(validate_chat(body))
        self.assertEqual(prepared["messages"][0]["content"], content)
        self.assertEqual(prepared["reasoning_effort"], "max")
        self.assertEqual(prepared["thinking"],
                         {"type": "enabled", "budget_tokens": 2048})
        self.assertEqual(prepared["chat_template_kwargs"],
                         {"enable_thinking": True})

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

    def test_reasoning_fields_are_preserved(self):
        for field in ("reasoning_content", "reasoning", "thinking"):
            chunk = {
                "choices": [{
                    "index": 0,
                    "delta": {field: "先思考"},
                    "finish_reason": None,
                }],
            }
            out = normalize_chunk(chunk, {})
            self.assertEqual(out["choices"][0]["delta"][field], "先思考")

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

    def test_accumulates_reasoning_fields(self):
        acc = Accumulator("m")
        acc.add({"choices": [{
            "index": 0,
            "delta": {"reasoning_content": "先", "reasoning": "再"},
            "finish_reason": None,
        }]})
        acc.add({"choices": [{
            "index": 0,
            "delta": {"reasoning_content": "思考", "reasoning": "推理"},
            "finish_reason": "stop",
        }]})
        message = acc.finish()["choices"][0]["message"]
        self.assertEqual(message["reasoning_content"], "先思考")
        self.assertEqual(message["reasoning"], "再推理")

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
        self.assertEqual(model["metadata"]["name"], "Model 1 - 1.5 - 2 - 0.5")

    def test_no_pricing_key_when_absent(self):
        model = to_openai_models({"models": [{"id": "m1", "name": "Model 1"}]})["data"][0]
        self.assertNotIn("pricing", model["metadata"])
        self.assertEqual(model["metadata"]["name"], "Model 1")

    def test_single_effort_field_is_preserved_without_inventing_options(self):
        product = {
            "models": [{"id": "m1", "reasoning": {"effort": "high"}}],
        }
        model = to_openai_models(product)["data"][0]
        self.assertEqual(model["metadata"]["default_reasoning_effort"], "high")
        self.assertNotIn("reasoning_efforts", model["metadata"])

    def test_modalities_and_explicit_false_are_converted(self):
        product = {
            "models": [
                {"id": "vision", "input_modalities": ["text", "image"],
                 "supports_tools": False},
                {"id": "text", "input_modalities": ["text"]},
            ],
        }
        models = {item["id"]: item["metadata"]
                  for item in to_openai_models(product)["data"]}
        self.assertIs(models["vision"]["supports_images"], True)
        self.assertIs(models["vision"]["supports_tools"], False)
        self.assertNotIn("supports_reasoning", models["vision"])
        self.assertIs(models["text"]["supports_images"], False)
        self.assertNotIn("supports_tools", models["text"])

    def test_nested_capabilities_and_thinking_levels_are_converted(self):
        product = {
            "models": [{
                "id": "m1",
                "metadata": {
                    "capabilities": {
                        "vision": True,
                        "trained_for_tool_use": False,
                    },
                    "thinking": {
                        "values": ["low", "high"],
                        "default": "low",
                    },
                },
            }],
        }
        metadata = to_openai_models(product)["data"][0]["metadata"]
        self.assertIs(metadata["supports_images"], True)
        self.assertIs(metadata["supports_tools"], False)
        self.assertIs(metadata["supports_reasoning"], True)
        self.assertEqual(metadata["reasoning_efforts"], ["low", "high"])
        self.assertEqual(metadata["default_reasoning_effort"], "low")

    def test_empty_reasoning_object_does_not_invent_support(self):
        model = to_openai_models({"models": [{
            "id": "m1", "reasoning": {},
        }]})["data"][0]
        self.assertNotIn("supports_reasoning", model["metadata"])

        disabled = to_openai_models({"models": [{
            "id": "m2", "reasoning": {"supported": False},
        }]})["data"][0]
        self.assertIs(disabled["metadata"]["supports_reasoning"], False)

    def test_null_and_empty_capabilities_are_not_treated_as_false(self):
        model = to_openai_models({"models": [{
            "id": "m1",
            "supports_images": None,
            "supports_tools": "",
            "supports_reasoning": "unknown",
        }]})["data"][0]
        for key in ("supports_images", "supports_tools", "supports_reasoning"):
            self.assertNotIn(key, model["metadata"])

    def test_null_models_and_data_are_tolerated(self):
        self.assertEqual(to_openai_models({"models": None})["data"], [])
        self.assertEqual(to_openai_models({"code": 0, "data": None})["data"], [])

    def test_find_model(self):
        self.assertIsNotNone(find_model(self.PRODUCT, "m1"))
        self.assertIsNone(find_model(self.PRODUCT, "m2"))


if __name__ == "__main__":
    unittest.main()
