"""Web 管理界面与配置 API 测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.config import MASK, Config, load_config
from unify_llm_api.server import create_app


async def models_upstream(_req: web.Request) -> web.Response:
    return web.json_response({
        "agents": [{"name": "cli", "models": ["m1"]}],
        "models": [{"id": "m1", "name": "Model 1"}],
    })


class TestAdmin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        upstream = web.Application()
        upstream.router.add_get("/v3/config", models_upstream)
        self.upstream = TestClient(TestServer(upstream))
        await self.upstream.start_server()

        self.tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(json.dumps({
            "base_url": str(self.upstream.make_url("")),
            "headers": {"Authorization": "Bearer original"},
        }), encoding="utf-8")
        config = load_config(str(self.config_path))
        self.client = TestClient(TestServer(create_app(config, str(self.config_path))))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.upstream.close()
        self.tmp.cleanup()

    async def test_ui_served(self) -> None:
        resp = await self.client.get("/ui/")
        self.assertEqual(resp.status, 200)
        self.assertIn("text/html", resp.headers["Content-Type"])
        self.assertIn("自定义请求头", await resp.text())

    async def test_get_config_masks_secret(self) -> None:
        resp = await self.client.get("/api/config")
        data = await resp.json()
        self.assertEqual(data["headers"]["Authorization"], MASK)
        self.assertIn("tencent_cnb", data["providers"])

    async def test_post_config_saves_and_reloads(self) -> None:
        resp = await self.client.post("/api/config", json={
            "base_url": str(self.upstream.make_url("")),
            "headers": {"Authorization": "Bearer updated"},
            "models_path": "/v3/config",
            "chat_path": "/v2/chat/completions",
            "timeout": 30,
            "host": "127.0.0.1",
            "port": 8000,
        })
        data = await resp.json()
        self.assertTrue(data["ok"])
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["headers"]["Authorization"], "Bearer updated")
        self.assertEqual(load_config(str(self.config_path)).headers["Authorization"], "Bearer updated")

    async def test_masked_value_keeps_original(self) -> None:
        resp = await self.client.post("/api/config", json={
            "base_url": str(self.upstream.make_url("")),
            "headers": {"Authorization": MASK},
            "models_path": "/v3/config",
        })
        self.assertTrue((await resp.json())["ok"])
        self.assertEqual(load_config(str(self.config_path)).headers["Authorization"], "Bearer original")

    async def test_connection_test(self) -> None:
        resp = await self.client.post("/api/test", json={})
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["models"], 1)
        self.assertEqual(data["ids"], ["m1"])

    async def test_connection_test_failure(self) -> None:
        resp = await self.client.post("/api/test", json={
            "base_url": "http://127.0.0.1:1",
            "models_path": "/v3/config",
        })
        data = await resp.json()
        self.assertFalse(data["ok"])
        self.assertIn("error", data)


if __name__ == "__main__":
    unittest.main()
