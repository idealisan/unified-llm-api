"""端到端测试：用本地模拟上游验证转发与格式转换。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.config import Config
from unify_llm_api.errors import GatewayError
from unify_llm_api.server import create_app
from unify_llm_api.upstream import Upstream


received_chat_bodies: list[dict] = []


async def upstream_chat(req: web.Request) -> web.StreamResponse:
    assert req.headers.get("X-Custom-Auth") == "secret"  # 自定义 header 被透传
    body = await req.json()
    received_chat_bodies.append(body)
    if body.get("model") == "fail":
        return web.json_response({"error": {"message": "upstream rejected"}}, status=500)
    assert body["stream"] is True  # 上游始终收到流式请求
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(req)
    if body.get("reasoning_effort"):
        chunk = {"choices": [{"index": 0, "delta": {
            "reasoning_content": "想"}, "finish_reason": None}]}
        await resp.write(("data: " + json.dumps(chunk) + "\n\n").encode())
    for text in ("hel", "lo"):
        chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
        await resp.write(("data: " + json.dumps(chunk) + "\n\n").encode())
    tail = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2}}
    await resp.write(("data: " + json.dumps(tail) + "\n\n").encode())
    await resp.write(b"data: [DONE]\n\n")
    await resp.write_eof()
    return resp


async def upstream_models(_req: web.Request) -> web.Response:
    return web.json_response({
        "agents": [{"name": "craft", "models": ["m1"]}],
        "availableModels": ["m1"],
        "models": [{"id": "m1", "name": "Model 1", "supportsToolCall": True}],
    })


class TestGateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        received_chat_bodies.clear()
        upstream = web.Application()
        upstream.router.add_post("/v2/chat/completions", upstream_chat)
        upstream.router.add_get("/v3/config", upstream_models)
        self.upstream = TestClient(TestServer(upstream))
        await self.upstream.start_server()

        config = Config(
            base_url=str(self.upstream.make_url("")),
            headers={"X-Custom-Auth": "secret"},
        )
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "providers.db")
        self.gateway = TestClient(TestServer(create_app(config, db_path)))
        await self.gateway.start_server()

    async def asyncTearDown(self) -> None:
        await self.gateway.close()
        await self.upstream.close()
        self.tmp.cleanup()

    async def test_health(self) -> None:
        resp = await self.gateway.get("/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["status"], "ok")

    async def test_non_streaming_chat(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["object"], "chat.completion")
        self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")

    async def test_multimodal_and_reasoning_request_passthrough(self) -> None:
        content = [
            {"type": "text", "text": "描述图片"},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64,aW1hZ2U=",
            }},
        ]
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": content}],
            "reasoning_effort": "high",
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "chat_template_kwargs": {"enable_thinking": True},
        })
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        self.assertEqual(data["choices"][0]["message"]["reasoning_content"], "想")

        upstream = received_chat_bodies[-1]
        self.assertEqual(upstream["messages"][0]["content"], content)
        self.assertEqual(upstream["reasoning_effort"], "high")
        self.assertEqual(upstream["thinking"],
                         {"type": "enabled", "budget_tokens": 1024})
        self.assertEqual(upstream["chat_template_kwargs"],
                         {"enable_thinking": True})

    async def test_streaming_reasoning_is_preserved(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
            "stream": True,
        })
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        chunks = [json.loads(line[6:]) for line in body.splitlines()
                  if line.startswith("data: ") and line[6:] != "[DONE]"]
        reasoning = "".join(
            chunk["choices"][0]["delta"].get("reasoning_content", "")
            for chunk in chunks if chunk.get("choices")
        )
        self.assertEqual(reasoning, "想")

    async def test_streaming_chat(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.headers["Content-Type"])
        body = await resp.text()
        self.assertIn("[DONE]", body)
        chunks = [json.loads(line[6:]) for line in body.splitlines()
                  if line.startswith("data: ") and line[6:] != "[DONE]"]
        text = "".join(c["choices"][0]["delta"].get("content", "")
                       for c in chunks if c.get("choices"))
        self.assertEqual(text, "hello")

    async def _usage(self) -> dict:
        resp = await self.gateway.get("/api/usage")
        self.assertEqual(resp.status, 200)
        return await resp.json()

    async def test_usage_non_streaming(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(resp.status, 200)
        await resp.json()
        usage = await self._usage()
        expected = {"requests": 1, "prompt_tokens": 1, "completion_tokens": 2,
                    "total_tokens": 3}
        self.assertEqual(usage["all_time"]["project"], expected)
        self.assertEqual(usage["all_time"]["providers"]["custom"], expected)
        self.assertEqual(usage["all_time"]["models"]["custom/m1"], expected)

    async def test_usage_streaming_without_client_include_usage(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("[DONE]", body)
        # 客户端未请求 include_usage 时，网关内部仍应统计到上游返回的 usage。
        usage = await self._usage()
        self.assertEqual(usage["all_time"]["project"]["requests"], 1)
        self.assertEqual(usage["all_time"]["project"]["total_tokens"], 3)

    async def test_usage_provider_uses_config_name(self) -> None:
        # 单独建一个带 name 的 app：本测试的默认 app 没有预置配置行。
        from unify_llm_api.config import config_from_data
        from unify_llm_api.storage import ConfigStore

        named_dir = tempfile.TemporaryDirectory()
        self.addCleanup(named_dir.cleanup)
        db = str(Path(named_dir.name) / "providers.db")
        ConfigStore(db).initialize()
        config = config_from_data({
            "base_url": str(self.upstream.make_url("")),
            "name": "我的主号",
            "provider": "custom",
            "headers": {"X-Custom-Auth": "secret"},
        }, apply_env=False)
        client = TestClient(TestServer(create_app(config, db)))
        await client.start_server()
        self.addCleanup(client.close)
        resp = await client.post("/v1/chat/completions", json={
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(resp.status, 200)
        await resp.json()
        usage = await (await client.get("/api/usage")).json()
        self.assertIn("我的主号", usage["all_time"]["providers"])
        self.assertIn("我的主号/m1", usage["all_time"]["models"])
        self.assertNotIn("custom/m1", usage["all_time"]["models"])

    async def test_no_db_write_in_request_path(self) -> None:
        from unittest.mock import patch

        from unify_llm_api.usage import UsageTracker

        with patch.object(UsageTracker, "_write_rows",
                          side_effect=AssertionError("请求路径不应写库")) as write:
            resp = await self.gateway.post("/v1/chat/completions", json={
                "model": "m1",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(resp.status, 200)
            await resp.json()
            self.assertEqual(write.call_count, 0)

    async def test_failed_request_not_counted(self) -> None:
        resp = await self.gateway.post("/v1/chat/completions", json={
            "model": "fail",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(resp.status, 502)
        usage = await self._usage()
        self.assertEqual(usage["all_time"]["project"]["requests"], 0)

    async def test_usage_hook_error_does_not_break_chat(self) -> None:
        from unittest.mock import patch

        from unify_llm_api.providers.base import ProviderAdapter

        with self.assertLogs("unify_llm_api", level="WARNING"), patch.object(
                ProviderAdapter, "usage_from_chunk",
                side_effect=RuntimeError("hook failed")):
            resp = await self.gateway.post("/v1/chat/completions", json={
                "model": "m1",
                "messages": [{"role": "user", "content": "hi"}],
            })
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertEqual(data["choices"][0]["message"]["content"], "hello")
            self.assertEqual((await self._usage())["all_time"]["project"]["requests"], 1)

    async def test_admin_page_has_usage_tab(self) -> None:
        resp = await self.gateway.get("/ui/")
        text = await resp.text()
        self.assertIn('id="tab-usage-btn"', text)
        self.assertIn('id="panel-usage"', text)

    async def test_models(self) -> None:
        resp = await self.gateway.get("/v1/models")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["object"], "list")
        self.assertEqual(data["data"][0]["id"], "m1")

    async def test_proxy_is_used_for_upstream(self) -> None:
        # 指向一个不可达的代理：若代理生效，请求会在连代理时失败，
        # 而不是直连到本地正常运行的模拟上游。
        config = Config(base_url=str(self.upstream.make_url("")),
                        proxy="http://127.0.0.1:1")
        client = Upstream(config)
        await client.start()
        try:
            with self.assertRaises(GatewayError) as ctx:
                await client.get_json("/v3/config")
            self.assertEqual(ctx.exception.code, "upstream_connection_error")
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
