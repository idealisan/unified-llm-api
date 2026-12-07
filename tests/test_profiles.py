"""模仿画像与 Ollama / LM Studio 原生端点测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.catalog import clamp_context
from unify_llm_api.config import Config, config_from_data
from unify_llm_api.errors import GatewayError
from unify_llm_api.profiles import (OllamaChatEncoder, get_profile,
                                    list_profiles, lmstudio_models,
                                    ollama_models, ollama_to_openai)
from unify_llm_api.server import create_app


def _sse(chunk: dict) -> bytes:
    return ("data: " + json.dumps(chunk) + "\n\n").encode()


async def upstream_chat(req: web.Request) -> web.Response:
    body = await req.json()
    assert body["stream"] is True
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(req)
    await resp.write(_sse({"choices": [{"index": 0, "delta": {
        "reasoning_content": "嗯"}, "finish_reason": None}]}))
    for text in ("hel", "lo"):
        await resp.write(_sse({"choices": [{"index": 0, "delta": {
            "content": text}, "finish_reason": None}]}))
    await resp.write(_sse({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5},
    }))
    await resp.write(b"data: [DONE]\n\n")
    await resp.write_eof()
    return resp


async def upstream_models(_req: web.Request) -> web.Response:
    return web.json_response({
        "agents": [{"name": "craft", "models": ["m1"]}],
        "availableModels": ["m1"],
        "models": [{
            "id": "m1", "name": "Model 1", "maxInputTokens": 8192,
            "maxOutputTokens": 4096,
            "contextWindow": {"supportedLengths": [3000, 6000, 8192]},
            "supportsToolCall": True, "supportsImages": False,
        }],
    })


class TestProfiles(unittest.TestCase):
    def test_registry(self) -> None:
        profiles = list_profiles()
        self.assertEqual(set(profiles), {"vllm", "ollama", "lmstudio"})
        self.assertEqual(profiles["vllm"]["default_port"], 8000)
        self.assertEqual(profiles["ollama"]["default_port"], 11434)
        self.assertEqual(profiles["lmstudio"]["default_port"], 1234)
        self.assertEqual(get_profile(None).name, "vllm")
        with self.assertRaises(GatewayError):
            get_profile("unknown")

    def test_apply_models(self) -> None:
        payload = {"data": [{"id": "m1", "owned_by": "user"}]}
        self.assertEqual(get_profile("ollama").apply_models(payload)["data"][0]["owned_by"],
                         "library")
        self.assertEqual(get_profile("vllm").apply_models(payload)["data"][0]["owned_by"],
                         "vllm")

    def test_health_fields(self) -> None:
        health = get_profile("ollama").health({"status": "ok"})
        self.assertEqual(health["mimic"], "ollama")
        self.assertEqual(health["mimic_default_port"], 11434)
        self.assertEqual(health["mimic_version"], "0.5.1")

    def test_config_mimic_and_default_port(self) -> None:
        base = config_from_data({"base_url": "http://example.com"})
        self.assertEqual((base.mimic, base.port), ("vllm", 8000))
        lm = config_from_data({"base_url": "http://example.com", "mimic": "lmstudio"})
        self.assertEqual((lm.mimic, lm.port), ("lmstudio", 1234))
        explicit = config_from_data({"base_url": "http://example.com",
                                     "mimic": "ollama", "port": 9999})
        self.assertEqual(explicit.port, 9999)
        self.assertEqual(config_from_data({"base_url": "http://example.com",
                                           "mimic": "ollama"}).to_dict()["mimic"], "ollama")
        with self.assertRaises(GatewayError):
            Config(base_url="http://example.com", mimic="nope")

    def test_config_context_limit(self) -> None:
        self.assertIsNone(config_from_data({"base_url": "http://example.com"})
                          .max_context_tokens)
        limited = config_from_data({"base_url": "http://example.com",
                                    "max_context_tokens": 4096})
        self.assertEqual(limited.max_context_tokens, 4096)
        self.assertEqual(limited.to_dict()["max_context_tokens"], 4096)
        for bad in (0, -1, "abc"):
            with self.assertRaises(GatewayError):
                config_from_data({"base_url": "http://example.com",
                                  "max_context_tokens": bad})

    def test_clamp_context(self) -> None:
        payload = {"data": [{
            "id": "m1", "max_model_len": 8192,
            "metadata": {"max_input_tokens": 8192,
                         "max_output_tokens": 4096,
                         "context_lengths": [3000, 6000, 8192]},
        }]}
        result = clamp_context(payload, 4096)
        model = result["data"][0]
        self.assertEqual(model["max_model_len"], 4096)
        self.assertEqual(model["metadata"]["max_input_tokens"], 4096)
        self.assertEqual(model["metadata"]["context_lengths"], [3000, 4096])
        self.assertEqual(model["metadata"]["max_output_tokens"], 4096)
        self.assertIs(clamp_context(payload, None), payload)

    def test_ollama_request_conversion(self) -> None:
        result = ollama_to_openai({
            "model": "m1",
            "messages": [{"role": "user", "content": "hi", "thinking": "ok"}],
            "format": "json",
            "options": {"temperature": 0.5, "num_predict": 128},
        })
        self.assertEqual(result["model"], "m1")
        self.assertEqual(result["messages"][0]["reasoning_content"], "ok")
        self.assertEqual(result["response_format"], {"type": "json_object"})
        self.assertEqual(result["temperature"], 0.5)
        self.assertEqual(result["max_tokens"], 128)

    def test_ollama_images_are_converted_to_openai_content(self) -> None:
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
               "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        result = ollama_to_openai({
            "model": "m1",
            "messages": [{
                "role": "user",
                "content": "描述图片",
                "images": [png],
            }],
        })
        content = result["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "描述图片"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith(
            "data:image/png;base64,"))
        self.assertTrue(content[1]["image_url"]["url"].endswith(png))

    def test_ollama_think_levels_and_switches_are_converted(self) -> None:
        base = {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
        custom = ollama_to_openai({**base, "think": "ultra"})
        self.assertEqual(custom["reasoning_effort"], "ultra")
        self.assertNotIn("chat_template_kwargs", custom)

        enabled = ollama_to_openai({**base, "think": True})
        self.assertEqual(enabled["chat_template_kwargs"], {"enable_thinking": True})
        self.assertNotIn("reasoning_effort", enabled)

        disabled = ollama_to_openai({**base, "think": False})
        self.assertEqual(disabled["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(disabled["reasoning_effort"], "none")

        unset = ollama_to_openai({**base, "think": None})
        self.assertNotIn("chat_template_kwargs", unset)
        self.assertNotIn("reasoning_effort", unset)

    def test_ollama_encoder(self) -> None:
        encoder = OllamaChatEncoder("m1")
        first = encoder.add({"choices": [{"index": 0, "delta": {"content": "hi"},
                                          "finish_reason": None}]})
        self.assertEqual(first["message"]["content"], "hi")
        self.assertFalse(first["done"])
        self.assertIsNone(encoder.add({"choices": [{"index": 0, "delta": {},
                                                   "finish_reason": None}]}))
        encoder.add({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 2, "completion_tokens": 1}})
        done = encoder.finish_frame()
        self.assertTrue(done["done"])
        self.assertEqual(done["message"]["content"], "")
        self.assertEqual(done["done_reason"], "stop")
        self.assertEqual(done["prompt_eval_count"], 2)
        full = encoder.finish_frame(full=True)
        self.assertEqual(full["message"]["content"], "hi")

    def test_ollama_encoder_accepts_reasoning_aliases(self) -> None:
        for field in ("reasoning_content", "reasoning", "thinking"):
            encoder = OllamaChatEncoder("m1")
            frame = encoder.add({"choices": [{
                "index": 0,
                "delta": {field: "先思考"},
                "finish_reason": None,
            }]})
            self.assertEqual(frame["message"]["thinking"], "先思考")
            self.assertNotIn("content", frame["message"])

    def test_native_model_lists(self) -> None:
        openai = {"data": [{"id": "m1", "owned_by": "vllm", "max_model_len": 8192,
                            "metadata": {"name": "Model 1", "supports_tools": True}}]}
        tags = ollama_models(openai)
        self.assertEqual(tags["models"][0]["name"], "m1")
        self.assertEqual(len(tags["models"][0]["digest"]), 64)
        self.assertEqual(tags["models"][0]["capabilities"], ["tools"])
        lm_model = lmstudio_models(openai)["models"][0]
        self.assertEqual(lm_model["key"], "m1")
        self.assertEqual(lm_model["max_context_length"], 8192)
        self.assertEqual(lm_model["capabilities"], {
            "vision": False,
            "trained_for_tool_use": True,
        })
        self.assertNotIn("capabilities", lm_model["loaded_instances"][0])
        self.assertEqual(lm_model["loaded_instances"][0]["config"]["context_length"],
                         8192)

    def test_native_capabilities_follow_upstream_metadata(self) -> None:
        openai = {"data": [{
            "id": "m1",
            "max_model_len": 32768,
            "metadata": {
                "name": "Model 1",
                "format": "gguf",
                "architecture": "qwen3",
                "supports_images": False,
                "supports_tools": True,
                "supports_reasoning": True,
                "reasoning_efforts": ["off", "low", "ultra"],
                "default_reasoning_effort": "low",
            },
        }]}
        tags = ollama_models(openai)["models"][0]
        self.assertEqual(tags["capabilities"], ["tools", "thinking"])

        lm = lmstudio_models(openai)["models"][0]
        self.assertEqual(lm["max_context_length"], 32768)
        self.assertEqual(lm["format"], "gguf")
        self.assertEqual(lm["architecture"], "qwen3")
        self.assertEqual(lm["capabilities"], {
            "vision": False,
            "trained_for_tool_use": True,
            "reasoning": {
                "allowed_options": ["off", "low", "ultra"],
                "default": "low",
            },
        })

    def test_native_models_do_not_invent_capabilities(self) -> None:
        openai = {"data": [{"id": "unknown", "metadata": {"name": "Unknown"}}]}
        tags = ollama_models(openai)["models"][0]
        self.assertNotIn("capabilities", tags)
        lm = lmstudio_models(openai)["models"][0]
        self.assertNotIn("capabilities", lm)
        self.assertIn("max_context_length", lm)
        self.assertIsNone(lm["max_context_length"])
        self.assertEqual(lm["loaded_instances"], [])

    def test_lmstudio_models_satisfy_opencode_discovery_schema(self) -> None:
        openai = {"data": [
            {"id": "partial", "metadata": {"supports_tools": True}},
            {"id": "unknown", "metadata": {"name": "Unknown"}},
        ]}
        models = lmstudio_models(openai)["models"]
        self.assertEqual(models[0]["capabilities"], {
            "vision": False,
            "trained_for_tool_use": True,
        })
        for model in models:
            self.assertIsInstance(model["type"], str)
            self.assertIsInstance(model["key"], str)
            self.assertIsInstance(model["display_name"], str)
            self.assertIn("max_context_length", model)
            self.assertIsInstance(model["loaded_instances"], list)
            for instance in model["loaded_instances"]:
                self.assertIsInstance(
                    instance["config"]["context_length"], int)
            if "capabilities" in model:
                self.assertIsInstance(model["capabilities"]["vision"], bool)
                self.assertIsInstance(
                    model["capabilities"]["trained_for_tool_use"], bool)

    def test_lmstudio_reasoning_false_overrides_stale_levels(self) -> None:
        openai = {"data": [{
            "id": "m1",
            "metadata": {
                "supports_reasoning": False,
                "reasoning_efforts": ["low", "high"],
                "default_reasoning_effort": "high",
            },
        }]}
        lm = lmstudio_models(openai)["models"][0]
        self.assertNotIn("reasoning", lm.get("capabilities", {}))


class TestNativeEndpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        upstream = web.Application()
        upstream.router.add_post("/v2/chat/completions", upstream_chat)
        upstream.router.add_get("/v3/config", upstream_models)
        self.upstream = TestClient(TestServer(upstream))
        await self.upstream.start_server()

        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "providers.db")
        config = Config(base_url=str(self.upstream.make_url("")), mimic="ollama")
        self.client = TestClient(TestServer(create_app(config, db_path)))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.upstream.close()
        self.tmp.cleanup()

    async def test_health_reports_mimic(self) -> None:
        data = await (await self.client.get("/health")).json()
        self.assertEqual(data["mimic"], "ollama")
        self.assertEqual(data["mimic_default_port"], 11434)

    async def test_openai_models_use_profile_owner(self) -> None:
        data = await (await self.client.get("/v1/models")).json()
        self.assertEqual(data["data"][0]["owned_by"], "library")

    async def test_ollama_tags(self) -> None:
        data = await (await self.client.get("/api/tags")).json()
        self.assertEqual(data["models"][0]["model"], "m1")

    async def test_ollama_version_and_root(self) -> None:
        self.assertEqual((await (await self.client.get("/api/version")).json())["version"],
                         "0.5.1")
        self.assertIn("running", await (await self.client.get("/")).text())

    async def test_lmstudio_models(self) -> None:
        data = await (await self.client.get("/api/v1/models")).json()
        self.assertEqual(data["models"][0]["display_name"], "Model 1")

    async def test_ollama_chat_non_streaming(self) -> None:
        resp = await self.client.post("/api/chat", json={
            "model": "m1", "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        })
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["message"]["content"], "hello")
        self.assertEqual(data["message"]["thinking"], "嗯")
        self.assertTrue(data["done"])
        self.assertEqual(data["done_reason"], "stop")
        self.assertEqual(data["prompt_eval_count"], 3)
        self.assertEqual(data["eval_count"], 5)

    async def test_ollama_chat_streaming(self) -> None:
        resp = await self.client.post("/api/chat", json={
            "model": "m1", "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        self.assertEqual(resp.status, 200)
        self.assertIn("ndjson", resp.headers["Content-Type"])
        frames = [json.loads(line) for line in (await resp.text()).splitlines() if line]
        self.assertTrue(any(f["message"].get("thinking") == "嗯" for f in frames))
        self.assertEqual("".join(f["message"].get("content", "") for f in frames), "hello")
        self.assertTrue(frames[-1]["done"])
        self.assertEqual(frames[-1]["message"]["content"], "")


class TestContextLimit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        upstream = web.Application()
        upstream.router.add_get("/v3/config", upstream_models)
        self.upstream = TestClient(TestServer(upstream))
        await self.upstream.start_server()

        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "providers.db")
        config = Config(base_url=str(self.upstream.make_url("")),
                        mimic="lmstudio", max_context_tokens=4096)
        self.client = TestClient(TestServer(create_app(config, db_path)))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.upstream.close()
        self.tmp.cleanup()

    async def test_openai_models_are_clamped(self) -> None:
        data = await (await self.client.get("/v1/models")).json()
        model = data["data"][0]
        self.assertEqual(model["max_model_len"], 4096)
        self.assertEqual(model["metadata"]["max_input_tokens"], 4096)
        self.assertEqual(model["metadata"]["context_lengths"], [3000, 4096])
        self.assertEqual(model["owned_by"], "organization_owner")

    async def test_single_model_is_clamped(self) -> None:
        model = await (await self.client.get("/v1/models/m1")).json()
        self.assertEqual(model["max_model_len"], 4096)

    async def test_lmstudio_native_models_are_clamped(self) -> None:
        data = await (await self.client.get("/api/v1/models")).json()
        instance = data["models"][0]["loaded_instances"][0]
        self.assertEqual(instance["config"]["context_length"], 4096)
        self.assertEqual(instance["config"]["max_context_length"], 4096)


if __name__ == "__main__":
    unittest.main()
