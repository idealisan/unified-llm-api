"""配置加载测试：代理与环境变量覆盖。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unify_llm_api.config import Config, load_config
from unify_llm_api.errors import GatewayError


class TestConfig(unittest.TestCase):
    def test_proxy_validation(self):
        with self.assertRaises(GatewayError):
            Config(base_url="https://example.com", proxy="not-a-url")
        config = Config(base_url="https://example.com", proxy="http://127.0.0.1:10808")
        self.assertEqual(config.proxy, "http://127.0.0.1:10808")

    def test_trust_env_proxy_validation(self):
        with self.assertRaises(GatewayError):
            Config(base_url="https://example.com", trust_env_proxy="yes")

    def test_provider_preset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({
                "provider": "tencent_cnb",
                "headers": {"Authorization": "Bearer x"},
            }), encoding="utf-8")
            config = load_config(str(path))
        self.assertEqual(config.base_url, "https://api.cnb.cool/finalappstore/BigDays/-/ai-ide")
        self.assertEqual(config.port, 11434)
        self.assertEqual(config.headers["X-Agent-Intent"], "craft")
        self.assertEqual(config.headers["X-Product"], "SaaS")
        self.assertEqual(config.headers["Authorization"], "Bearer x")

    def test_unknown_provider_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"provider": "not_a_provider",
                                        "base_url": "https://example.com"}), encoding="utf-8")
            with self.assertRaises(GatewayError):
                load_config(str(path))

    def test_load_proxy_from_env(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"base_url": "https://example.com"}), encoding="utf-8")
            env = {"UNIFY_PROXY": "http://127.0.0.1:10808", "UNIFY_TRUST_ENV_PROXY": "true"}
            with patch.dict(os.environ, env):
                config = load_config(str(path))
        self.assertEqual(config.proxy, "http://127.0.0.1:10808")
        self.assertTrue(config.trust_env_proxy)


if __name__ == "__main__":
    unittest.main()
