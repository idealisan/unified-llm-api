"""适配器抽象与注册表测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.config import Config
from unify_llm_api.errors import GatewayError
from unify_llm_api.providers import (ADAPTERS, GenericAdapter, ProviderAdapter,
                                     TencentCnbAdapter, VLLMAdapter,
                                     WorkBuddyAdapter, get_adapter)
from unify_llm_api.server import create_app
from unify_llm_api.upstream import Upstream


class TestAdapters(unittest.TestCase):
    def test_abstract_class_cannot_be_instantiated(self):
        with self.assertRaises(TypeError):
            ProviderAdapter()

    def test_registry_resolution(self):
        self.assertIsInstance(get_adapter("tencent_cnb"), TencentCnbAdapter)
        self.assertIsInstance(get_adapter("vllm"), VLLMAdapter)
        self.assertIsInstance(get_adapter(None), GenericAdapter)
        with self.assertRaises(GatewayError):
            get_adapter("not_registered")

    def test_vllm_adapter(self):
        adapter = get_adapter("vllm")
        self.assertIsInstance(adapter, VLLMAdapter)
        config = adapter.default_config()
        self.assertEqual(config["base_url"], "http://localhost:8000/v1")
        self.assertEqual(config["chat_path"], "/chat/completions")
        self.assertEqual(config["models_path"], "/models")
        self.assertEqual(config["headers"], {})

    def test_vllm_to_openai_models(self):
        adapter = get_adapter("vllm")
        product = {
            "object": "list",
            "data": [
                {"id": "meta-llama/Llama-3-8b-instruct", "object": "model",
                 "created": 0, "owned_by": "vllm"},
                {"id": "Qwen/Qwen2.5-7b-instruct", "object": "model",
                 "created": 1, "owned_by": "vllm"},
            ],
        }
        result = adapter.to_openai_models(product)
        self.assertEqual(result["object"], "list")
        ids = [m["id"] for m in result["data"]]
        self.assertEqual(ids, ["Qwen/Qwen2.5-7b-instruct", "meta-llama/Llama-3-8b-instruct"])
        for m in result["data"]:
            self.assertEqual(m["object"], "model")
            self.assertEqual(m["root"], m["id"])
            self.assertIsNone(m["max_model_len"])
            self.assertEqual(m["metadata"]["name"], m["id"])
            # 上游未声明能力时不补 false，避免把未知能力伪造成纯文本。
            self.assertNotIn("supports_tools", m["metadata"])
            self.assertNotIn("supports_images", m["metadata"])
            self.assertNotIn("supports_reasoning", m["metadata"])

    def test_vllm_declared_capabilities_are_converted(self):
        adapter = get_adapter("vllm")
        product = {
            "object": "list",
            "data": [{
                "id": "Qwen/Qwen2.5-VL-7B-Instruct",
                "object": "model",
                "created": 1,
                "owned_by": "vllm",
                "max_model_len": 32768,
                "input_modalities": ["text", "image"],
                "supports_tools": True,
                "reasoning": {
                    "allowed_options": ["low", "high"],
                    "default": "high",
                },
                "custom_upstream_field": {"keep": True},
            }],
        }
        model = adapter.to_openai_models(product)["data"][0]
        metadata = model["metadata"]
        self.assertEqual(model["max_model_len"], 32768)
        self.assertTrue(metadata["supports_images"])
        self.assertTrue(metadata["supports_tools"])
        self.assertTrue(metadata["supports_reasoning"])
        self.assertEqual(metadata["input_modalities"], ["text", "image"])
        self.assertEqual(metadata["reasoning_efforts"], ["low", "high"])
        self.assertEqual(metadata["default_reasoning_effort"], "high")
        self.assertEqual(metadata["custom_upstream_field"], {"keep": True})

    def test_vllm_explicit_false_capabilities_are_preserved(self):
        adapter = get_adapter("vllm")
        model = adapter.to_openai_models({"data": [{
            "id": "text-only",
            "supports_images": False,
            "supports_tools": False,
            "supports_reasoning": False,
        }]})["data"][0]
        self.assertIs(model["metadata"]["supports_images"], False)
        self.assertIs(model["metadata"]["supports_tools"], False)
        self.assertIs(model["metadata"]["supports_reasoning"], False)

    def test_workbuddy_adapter(self):
        adapter = get_adapter("workbuddy")
        self.assertIsInstance(adapter, WorkBuddyAdapter)
        config = adapter.default_config()
        self.assertEqual(config["base_url"], "https://www.workbuddy.cn")
        self.assertEqual(config["headers"]["X-IDE-Type"], "WorkBuddy")
        headers = adapter.request_headers("https://www.workbuddy.ai", {"model": "m1"})
        self.assertEqual(headers["X-Domain"], "www.workbuddy.ai")
        self.assertEqual(headers["X-Model-ID"], "m1")
        self.assertEqual(headers["X-Agent-Intent"], "craft")
        self.assertEqual(headers["X-Agent-Purpose"], "conversation")
        self.assertEqual(headers["x-codebuddy-request"], "1")
        self.assertEqual(headers["X-Private-Data"], "true")

    def test_workbuddy_prepends_system_prompt(self):
        adapter = get_adapter("workbuddy")
        body = adapter.prepare_request({
            "model": "m1", "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("helpful assistant", body["messages"][0]["content"])
        self.assertEqual(body["messages"][1]["role"], "user")

    def test_dynamic_header_can_be_overridden_by_user(self):
        adapter = get_adapter("workbuddy")
        config = Config(base_url="https://www.workbuddy.cn",
                        headers={"X-Domain": "custom.example"})
        headers = Upstream(config, adapter)._headers()
        self.assertEqual(headers["X-Domain"], "custom.example")

        config = Config(base_url="https://www.workbuddy.cn")
        self.assertEqual(Upstream(config, adapter)._headers()["X-Domain"],
                         "www.workbuddy.cn")

    def test_preset_is_isolated(self):
        config = get_adapter("tencent_cnb").default_config()
        config["headers"]["X-Agent-Intent"] = "changed"
        fresh = get_adapter("tencent_cnb").default_config()
        self.assertEqual(fresh["headers"]["X-Agent-Intent"], "craft")

    def test_default_hooks_delegate_to_generic_protocol(self):
        adapter = get_adapter("tencent_cnb")
        body = adapter.prepare_request({
            "model": "m", "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertTrue(body["stream"])
        chunk = adapter.normalize_chunk({
            "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}],
        }, {})
        self.assertEqual(chunk["object"], "chat.completion.chunk")


class MarkerAdapter(ProviderAdapter):
    """用于验证网关确实走适配器的钩子。"""

    name = "marker"

    def default_config(self) -> dict:
        return {}

    def to_openai_models(self, product: dict) -> dict:
        return {"object": "list", "data": [{"id": "from-adapter", "object": "model"}]}


async def models_upstream(_req: web.Request) -> web.Response:
    return web.json_response({"models": [{"id": "raw"}]})


class TestGatewayUsesAdapter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        upstream = web.Application()
        upstream.router.add_get("/v3/config", models_upstream)
        self.upstream = TestClient(TestServer(upstream))
        await self.upstream.start_server()

        patcher = patch.dict(ADAPTERS, {MarkerAdapter.name: MarkerAdapter()})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = Config(base_url=str(self.upstream.make_url("")),
                        provider="marker", models_path="/v3/config")
        db_path = str(Path(self.tmp.name) / "providers.db")
        self.client = TestClient(TestServer(create_app(config, db_path)))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.upstream.close()

    async def test_gateway_uses_adapter_model_conversion(self) -> None:
        resp = await self.client.get("/v1/models")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["data"][0]["id"], "from-adapter")


if __name__ == "__main__":
    unittest.main()
