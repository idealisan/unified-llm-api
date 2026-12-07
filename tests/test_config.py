"""配置加载测试：代理与环境变量覆盖。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unify_llm_api.config import MASK, Config, config_from_data, load_config, load_stored_config
from unify_llm_api.errors import GatewayError
from unify_llm_api.storage import ConfigStore


class TestConfig(unittest.TestCase):
    def test_proxy_validation(self):
        with self.assertRaises(GatewayError):
            Config(base_url="https://example.com", proxy="not-a-url")
        config = Config(base_url="https://example.com", proxy="http://127.0.0.1:10808")
        self.assertEqual(config.proxy, "http://127.0.0.1:10808")

    def test_trust_env_proxy_validation(self):
        with self.assertRaises(GatewayError):
            Config(base_url="https://example.com", trust_env_proxy="yes")

    def test_extras_masked_and_preserved(self):
        extras = {"workbuddy": {"accounts": [{
            "id": "a", "auth": {"accessToken": "secret", "refreshToken": "ref"},
        }]}}
        config = Config(base_url="https://example.com", extras=extras)
        masked = config.to_dict(mask_secrets=True)
        self.assertEqual(masked["workbuddy"]["accounts"][0]["auth"]["accessToken"], MASK)
        self.assertEqual(config.to_dict()["workbuddy"]["accounts"][0]["auth"]["accessToken"], "secret")

        loaded = config_from_data({"base_url": "https://example.com", "workbuddy": extras["workbuddy"]},
                                  apply_env=False)
        self.assertEqual(loaded.extras["workbuddy"]["accounts"][0]["auth"]["refreshToken"], "ref")

    def test_provider_preset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({
                "provider": "tencent_cnb",
                "headers": {"Authorization": "Bearer x"},
            }), encoding="utf-8")
            config = load_config(str(path))
        self.assertEqual(config.base_url, "https://api.cnb.cool/finalappstore/BigDays/-/ai-ide")
        self.assertEqual(config.port, 8000)
        self.assertEqual(config.headers["X-Agent-Intent"], "craft")
        self.assertEqual(config.headers["X-Product"], "SaaS")
        self.assertEqual(config.headers["Authorization"], "Bearer x")

    def test_admin_port_default_override_and_validation(self):
        config = Config(base_url="https://example.com")
        self.assertEqual(config.admin_port, 2766)
        self.assertEqual(config.to_dict()["admin_port"], 2766)
        with patch.dict(os.environ, {"UNIFY_ADMIN_PORT": "2888"}, clear=True):
            self.assertEqual(
                config_from_data({"base_url": "https://example.com"}).admin_port,
                2888)
        with self.assertRaises(GatewayError):
            Config(base_url="https://example.com", admin_port=0)
        with self.assertRaises(GatewayError):
            config_from_data({"base_url": "https://example.com",
                              "admin_port": "abc"}, apply_env=False)

    def test_name_validation_and_roundtrip(self):
        config = config_from_data({"base_url": "https://example.com",
                                   "provider": "workbuddy", "name": "  我的主号  "},
                                  apply_env=False)
        self.assertEqual(config.name, "我的主号")
        self.assertEqual(config.to_dict()["name"], "我的主号")
        with self.assertRaises(GatewayError):
            config_from_data({"base_url": "https://example.com", "name": "x" * 65},
                             apply_env=False)
        with self.assertRaises(GatewayError):
            config_from_data({"base_url": "https://example.com", "name": 123}, apply_env=False)
        with patch.dict(os.environ, {"UNIFY_NAME": "env-name"}, clear=True):
            self.assertEqual(config_from_data({"base_url": "https://example.com"}).name,
                             "env-name")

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

    def test_configured_proxy_takes_priority_over_env(self):
        with patch.dict(os.environ, {"UNIFY_PROXY": "http://127.0.0.1:10808"}, clear=True):
            config = config_from_data({
                "base_url": "https://example.com",
                "proxy": "http://127.0.0.1:3030",
            })
        self.assertEqual(config.proxy, "http://127.0.0.1:3030")

    def test_empty_proxy_falls_back_to_env(self):
        with patch.dict(os.environ, {"UNIFY_PROXY": "http://127.0.0.1:10808"}, clear=True):
            config = config_from_data({
                "base_url": "https://example.com",
                "proxy": None,
            })
        self.assertEqual(config.proxy, "http://127.0.0.1:10808")

    def test_stored_ui_proxy_takes_priority_over_env(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "providers.db"
            store = ConfigStore(db_path)
            store.initialize()
            store.upsert({
                "base_url": "https://example.com",
                "proxy": "http://127.0.0.1:3030",
                "active": True,
            })
            env = {
                "UNIFY_CONFIG_DB": str(db_path),
                "UNIFY_PROXY": "http://127.0.0.1:10808",
            }
            with patch.dict(os.environ, env, clear=True):
                config = load_stored_config()
        self.assertEqual(config.proxy, "http://127.0.0.1:3030")


if __name__ == "__main__":
    unittest.main()
