"""模型能力覆盖与交集过滤测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from unify_llm_api.config import Config
from unify_llm_api.server import Gateway
from unify_llm_api.storage import ConfigStore


class _FakeUpstream:
    def __init__(self, product: dict):
        self.product = product

    async def get_json(self, path: str) -> dict:
        return self.product


class _BrokenUpstream:
    async def get_json(self, path: str) -> dict:
        raise ConnectionError("upstream down")


class TestModelOverrides(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "test_overrides.db"
        self.store = ConfigStore(tmp)
        self.store.initialize()
        payload = {
            "provider": "vllm",
            "name": "test",
            "mimic": "vllm",
            "base_url": "http://127.0.0.1:8000/v1",
            "headers": {},
            "chat_path": "/v2/chat/completions",
            "models_path": "/v3/config",
            "timeout": 120,
            "max_context_tokens": None,
            "host": "127.0.0.1",
            "port": 8000,
            "admin_port": 2766,
            "proxy": None,
            "trust_env_proxy": False,
            "active": True,
            "models": {
                "m1": {"vision": True, "tools": False},
                "m2": {"vision": False, "tools": True},
            },
        }
        self.row_id = self.store.upsert(payload)
        self.config = Config(
            base_url="http://127.0.0.1:8000/v1",
            provider="vllm",
            mimic="vllm",
        )
        self.gateway = Gateway(self.config, self.store)
        self.gateway.active_id = self.row_id

    async def test_intersection_filters_models(self):
        """只输出同时在上游和本地配置中的模型。"""
        product = {
            "object": "list",
            "data": [
                {"id": "m1", "owned_by": "vllm", "max_model_len": 8192, "metadata": {}},
                {"id": "m2", "owned_by": "vllm", "max_model_len": 4096, "metadata": {}},
                {"id": "m3", "owned_by": "vllm", "max_model_len": 2048, "metadata": {}},
            ],
        }
        self.gateway.upstream = _FakeUpstream(product)
        result = await self.gateway._products()
        ids = [m["id"] for m in result["data"]]
        self.assertEqual(ids, ["m1", "m2"])
        self.assertNotIn("m3", ids)

    async def test_vision_override_applied(self):
        """用户显式覆盖 vision=true 会转成 supports_images=True。"""
        product = {
            "object": "list",
            "data": [
                {"id": "m1", "owned_by": "vllm", "max_model_len": 8192, "metadata": {}},
            ],
        }
        self.gateway.upstream = _FakeUpstream(product)
        result = await self.gateway._products()
        model = result["data"][0]
        self.assertIs(model["metadata"]["supports_images"], True)
        self.assertIs(model["metadata"]["supports_tools"], False)

    async def test_context_length_override(self):
        """用户显式覆盖 context_length 会更新 max_model_len。"""
        self.store.set_model_config(self.row_id, "m1", {"context_length": 16384})
        product = {
            "object": "list",
            "data": [
                {"id": "m1", "owned_by": "vllm", "max_model_len": 8192, "metadata": {}},
            ],
        }
        self.gateway.upstream = _FakeUpstream(product)
        result = await self.gateway._products()
        model = result["data"][0]
        self.assertEqual(model["max_model_len"], 16384)
        self.assertEqual(model["metadata"]["max_model_len"], 16384)

    async def test_upstream_unreachable_returns_empty(self):
        """上游不可达时模型列表为空，不抛错。"""
        self.gateway.upstream = _BrokenUpstream()
        result = await self.gateway._products()
        self.assertEqual(result, {"object": "list", "data": []})


if __name__ == "__main__":
    unittest.main()
