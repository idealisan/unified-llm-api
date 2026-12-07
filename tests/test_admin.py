"""Web 管理界面与配置 API 测试。"""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientConnectorError, ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.__main__ import _start_sites
from unify_llm_api.config import MASK, Config, load_config
from unify_llm_api.server import (create_admin_app, create_app, create_gateway,
                                  create_mimic_app)
from unify_llm_api.storage import ConfigStore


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
            "headers": {"Authorization": "Bearer original", "X-Api-Key": "key-secret"},
        }), encoding="utf-8")
        config = load_config(str(self.config_path))
        self.db_path = Path(self.tmp.name) / "providers.db"
        self.store = ConfigStore(self.db_path)
        self.store.initialize()
        self.store.upsert({**config.to_dict(), "active": True})
        self.client = TestClient(TestServer(create_app(config, str(self.db_path))))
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
        self.assertIn("最大上下文 Token", await resp.text())
        self.assertIn('class="switch"', await resp.text())
        self.assertIn('id="trust_env_proxy"', await resp.text())
        text = await resp.text()
        self.assertIn('<div id="panel-list" class="tab-panel">', text)
        self.assertIn('<div id="panel-form" class="tab-panel" hidden>', text)
        self.assertIn("beginAdd()", text)
        self.assertIn("beginEdit(s.id)", text)
        self.assertIn("updateProviderFields()", text)
        self.assertIn('id="field-base-url"', text)
        self.assertIn('id="headers-card"', text)
        self.assertIn('id="models-table"', text)
        self.assertIn("renderModels(", text)
        self.assertIn('id="models-price-th"', text)
        self.assertIn('data-sort="name"', text)
        self.assertIn('data-sort="price"', text)
        self.assertIn("sortModels(", text)
        self.assertIn('id="name"', text)
        self.assertIn("配置名称（可选）", text)
        self.assertIn("wbQuery()", text)
        self.assertIn("请先保存这条配置，再回来做账号授权", text)

    async def _add_second(self, headers=None, extras=None) -> int:
        payload = {
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "headers": headers or {"Authorization": "Bearer second", "X-Api-Key": "second-secret"},
        }
        if extras:
            payload.update(extras)
        data = await (await self.client.post("/api/providers", json=payload)).json()
        return next(item["id"] for item in data["saved"] if not item["active"])

    async def test_get_provider_by_id(self) -> None:
        second_id = await self._add_second()
        data = await (await self.client.get(f"/api/providers/{second_id}")).json()
        self.assertEqual(data["id"], second_id)
        self.assertFalse(data["active"])
        self.assertEqual(data["headers"]["Authorization"], "Bearer second")
        self.assertEqual(data["headers"]["X-Api-Key"], MASK)

    async def test_name_saved_listed_edited_and_activated(self) -> None:
        second_id = await self._add_second(extras={"provider": "workbuddy", "name": "备用账号"})
        saved = (await (await self.client.get("/api/config")).json())["saved"]
        row = next(item for item in saved if item["id"] == second_id)
        self.assertEqual(row["name"], "备用账号")
        data = await (await self.client.get(f"/api/providers/{second_id}")).json()
        self.assertEqual(data["name"], "备用账号")
        resp = await self.client.post(f"/api/providers/{second_id}", json={
            "base_url": str(self.upstream.make_url("")),
            "name": "改名后",
            "provider": "workbuddy",
        })
        self.assertTrue((await resp.json())["ok"])
        self.assertEqual((await (await self.client.get(
            f"/api/providers/{second_id}")).json())["name"], "改名后")
        await self.client.post(f"/api/providers/{second_id}/activate")
        self.assertEqual((await (await self.client.get(
            "/api/config")).json())["name"], "改名后")

    async def test_provider_by_id_invalid_and_missing(self) -> None:
        resp = await self.client.get("/api/providers/abc")
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "invalid_id")
        resp = await self.client.get("/api/providers/9999")
        self.assertEqual(resp.status, 404)
        self.assertEqual((await resp.json())["error"]["code"], "config_not_found")
        resp = await self.client.post("/api/providers/9999", json={})
        self.assertEqual(resp.status, 404)

    async def test_edit_inactive_keeps_active_and_no_reload(self) -> None:
        second_id = await self._add_second()
        before = await (await self.client.get("/health")).json()
        active_id = (await (await self.client.get("/api/config")).json())["active_id"]
        resp = await self.client.post(f"/api/providers/{second_id}", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "mimic": "ollama",
            "port": 11434,
            "headers": {"Authorization": "Bearer edited"},
        })
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["active"])
        rows = {row["id"]: row["config"] for row in self.store.all()}
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[second_id]["headers"]["Authorization"], "Bearer edited")
        self.assertEqual(rows[second_id]["mimic"], "ollama")
        self.assertFalse(rows[second_id]["active"])
        self.assertEqual(rows[active_id]["headers"]["Authorization"], "Bearer original")
        self.assertEqual((await (await self.client.get("/api/config")).json())["active_id"], active_id)
        self.assertEqual((await (await self.client.get("/health")).json())["mimic"], before["mimic"])

    async def test_edit_restores_mask_from_own_row(self) -> None:
        second_id = await self._add_second()
        active_id = (await (await self.client.get("/api/config")).json())["active_id"]
        resp = await self.client.post(f"/api/providers/{second_id}", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "headers": {"Authorization": "Bearer edited", "X-Api-Key": MASK},
        })
        self.assertTrue((await resp.json())["ok"])
        rows = {row["id"]: row["config"] for row in self.store.all()}
        self.assertEqual(rows[second_id]["headers"]["X-Api-Key"], "second-secret")
        self.assertEqual(rows[active_id]["headers"]["X-Api-Key"], "key-secret")

    async def test_edit_active_row_reloads(self) -> None:
        active_id = (await (await self.client.get("/api/config")).json())["active_id"]
        resp = await self.client.post(f"/api/providers/{active_id}", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "mimic": "ollama",
            "port": 11434,
            "headers": {"Authorization": "Bearer original"},
        })
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["active"])
        self.assertTrue(data["restart_required"])  # 端口随 mimic 改为 11434
        self.assertEqual((await (await self.client.get("/health")).json())["mimic"], "ollama")
        self.assertEqual((await (await self.client.get("/api/config")).json())["active_id"], active_id)

    async def test_edit_preserves_extras(self) -> None:
        second_id = await self._add_second(extras={"workbuddy": {"accounts": [{"id": "wb_keep"}]}})
        resp = await self.client.post(f"/api/providers/{second_id}", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "headers": {"Authorization": "Bearer edited"},
        })
        self.assertTrue((await resp.json())["ok"])
        row = next(item for item in self.store.all() if item["id"] == second_id)
        self.assertEqual(row["config"]["workbuddy"]["accounts"][0]["id"], "wb_keep")

    async def test_post_config_preserves_extras(self) -> None:
        active_id = (await (await self.client.get("/api/config")).json())["active_id"]
        row = dict(self.store.all()[0]["config"])
        row["workbuddy"] = {"accounts": [{"id": "wb_keep"}]}
        self.store.upsert(row, active_id)
        resp = await self.client.post("/api/config", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "headers": {"Authorization": "Bearer refreshed"},
        })
        self.assertTrue((await resp.json())["ok"])
        self.assertEqual(self.store.all()[0]["config"]["workbuddy"]["accounts"][0]["id"], "wb_keep")

    async def test_get_config_shows_authorization_masks_other_secrets(self) -> None:
        resp = await self.client.get("/api/config")
        data = await resp.json()
        self.assertEqual(data["headers"]["Authorization"], "Bearer original")
        self.assertEqual(data["headers"]["X-Api-Key"], MASK)
        self.assertIn("tencent_cnb", data["providers"])
        self.assertEqual(data["mimic"], "vllm")
        self.assertEqual(data["mimics"]["ollama"]["default_port"], 11434)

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
        rows = self.store.all()
        self.assertEqual(len(rows), 1)  # 保存只更新原行，不新增
        self.assertEqual(rows[0]["config"]["headers"]["Authorization"], "Bearer updated")

    async def test_save_mimic_changes_profile(self) -> None:
        current = await (await self.client.get("/api/config")).json()
        current["mimic"] = "ollama"
        current["port"] = 11434
        resp = await self.client.post("/api/config", json=current)
        self.assertTrue((await resp.json())["ok"])
        self.assertEqual((await (await self.client.get("/health")).json())["mimic"], "ollama")
        models = await (await self.client.get("/v1/models")).json()
        self.assertEqual(models["data"][0]["owned_by"], "library")

    async def test_save_context_limit_takes_effect(self) -> None:
        current = await (await self.client.get("/api/config")).json()
        current["max_context_tokens"] = 2048
        self.assertTrue((await (await self.client.post("/api/config", json=current)).json())["ok"])
        model = (await (await self.client.get("/v1/models")).json())["data"][0]
        self.assertEqual(model["max_model_len"], 2048)
        self.assertEqual(model["metadata"]["max_input_tokens"], 2048)

    async def test_masked_value_keeps_original(self) -> None:
        resp = await self.client.post("/api/config", json={
            "base_url": str(self.upstream.make_url("")),
            "headers": {"Authorization": "Bearer original", "X-Api-Key": MASK},
            "models_path": "/v3/config",
        })
        self.assertTrue((await resp.json())["ok"])
        self.assertEqual(self.store.all()[0]["config"]["headers"]["X-Api-Key"], "key-secret")

    async def test_provider_list_add_activate_delete(self) -> None:
        resp = await self.client.post("/api/providers", json={
            "base_url": str(self.upstream.make_url("")),
            "models_path": "/v3/config",
            "headers": {"Authorization": "Bearer second"},
        })
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["saved"]), 2)
        new_id = next(item["id"] for item in data["saved"] if not item["active"])

        resp = await self.client.post(f"/api/providers/{new_id}/activate")
        data = await resp.json()
        self.assertTrue(data["ok"])
        active = next(row["config"] for row in self.store.all() if row["config"].get("active"))
        self.assertEqual(active["headers"]["Authorization"], "Bearer second")

        # 激活行也能删除：自动接管到剩下的那条并更新激活指针。
        old_id = next(item["id"] for item in data["saved"] if item["id"] != new_id)
        resp = await self.client.delete(f"/api/providers/{new_id}")
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["takeover_id"], old_id)
        rows = self.store.all()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["config"]["active"])
        self.assertEqual((await (await self.client.get("/api/config")).json())["active_id"], old_id)

        resp = await self.client.delete(f"/api/providers/{old_id}")
        self.assertEqual(resp.status, 400)  # 至少保留一条

    async def test_delete_non_active_keeps_active(self) -> None:
        second_id = await self._add_second()
        active_id = (await (await self.client.get("/api/config")).json())["active_id"]
        before = await (await self.client.get("/health")).json()
        data = await (await self.client.delete(f"/api/providers/{second_id}")).json()
        self.assertTrue(data["ok"])
        self.assertIsNone(data["takeover_id"])
        self.assertEqual(len(self.store.all()), 1)
        self.assertEqual((await (await self.client.get("/api/config")).json())["active_id"], active_id)
        self.assertEqual((await (await self.client.get("/health")).json())["mimic"], before["mimic"])

    async def test_workbuddy_form_uses_preset_defaults(self) -> None:
        resp = await self.client.post("/api/providers", json={
            "provider": "workbuddy",
            "mimic": "vllm",
            "timeout": 120,
            "host": "127.0.0.1",
            "port": 8000,
        })
        self.assertTrue((await resp.json())["ok"])
        row = next(item["config"] for item in self.store.all()
                   if not item["config"].get("active"))
        self.assertEqual(row["base_url"], "https://www.workbuddy.cn")
        self.assertEqual(row["chat_path"], "/v2/chat/completions")
        self.assertEqual(row["models_path"], "/v3/config")
        self.assertIn("X-Product", row["headers"])

    async def test_workbuddy_auth_requires_workbuddy_provider(self) -> None:
        resp = await self.client.get("/api/workbuddy/accounts")
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "workbuddy_auth_unavailable")

    async def test_workbuddy_auth_targets_given_inactive_row(self) -> None:
        # 新建一条未激活的 workbuddy 行，写入账号后必须落在这条行上。
        second_id = await self._add_second(extras={"provider": "workbuddy", "name": "备用账号"})
        self.assertFalse(self.store.all()[1]["config"].get("active"))
        auth = self.client.app["gateway"].auth_for_row(second_id)
        self.assertIsNotNone(auth)
        self.assertEqual(auth.row_id, second_id)
        auth._upsert_account({"id": "wb_inactive", "profile": {"uid": "u"}, "auth": {}})
        rows = {item["id"]: item["config"] for item in self.store.all()}
        ids = [a["id"] for a in rows[second_id]["workbuddy"]["accounts"]]
        self.assertIn("wb_inactive", ids)
        self.assertNotIn("wb_inactive", [a["id"] for a in rows[1].get("workbuddy", {}).get("accounts", [])])

        resp = await self.client.get(f"/api/workbuddy/accounts?row_id={second_id}")
        self.assertEqual(resp.status, 200)
        self.assertIn("wb_inactive", [a["id"] for a in (await resp.json())["accounts"]])
        resp = await self.client.get("/api/workbuddy/accounts?row_id=9999")
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "workbuddy_auth_unavailable")

    async def test_workbuddy_auth_header_row_id(self) -> None:
        # 前端也可以用 X-Provider-Row 头指定目标行（fetch 带 query 之外的兼容路径）。
        resp = await self.client.get("/api/workbuddy/accounts", headers={"X-Provider-Row": "abc"})
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["error"]["code"], "invalid_id")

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


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class TestAdminPortSplit(unittest.IsolatedAsyncioTestCase):
    """管理端与模仿端分端口：mimic 端口被占用时管理端仍可启动。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.tmp.name) / "providers.db")
        self.gateway = None
        self.runners: list[web.AppRunner] = []
        self.blocker = None

    async def asyncTearDown(self) -> None:
        if self.blocker is not None:
            self.blocker.close()
        if self.gateway is not None:
            await self.gateway.close(None)
        for runner in self.runners:
            await runner.cleanup()
        self.tmp.cleanup()

    async def test_admin_and_mimic_routes_are_split(self) -> None:
        gateway = create_gateway(Config(base_url="https://example.com"),
                                 self.db_path)
        admin_paths = {route.resource.canonical
                       for route in create_admin_app(gateway).router.routes()}
        mimic_paths = {route.resource.canonical
                       for route in create_mimic_app(gateway).router.routes()}
        self.assertIn("/ui/", admin_paths)
        self.assertIn("/api/config", admin_paths)
        # 管理页「查看当前模型」需要同源 /v1/models，但对话接口只在模仿端。
        self.assertIn("/v1/models", admin_paths)
        self.assertNotIn("/v1/chat/completions", admin_paths)
        self.assertIn("/v1/models", mimic_paths)
        self.assertIn("/v1/chat/completions", mimic_paths)
        self.assertIn("/api/chat", mimic_paths)
        self.assertNotIn("/ui/", mimic_paths)
        self.assertNotIn("/api/config", mimic_paths)

    async def test_admin_starts_when_mimic_port_is_occupied(self) -> None:
        self.blocker = socket.socket()
        self.blocker.bind(("127.0.0.1", 0))
        self.blocker.listen(1)
        mimic_port = self.blocker.getsockname()[1]
        admin_port = _free_port()
        config = Config(base_url="https://example.com", port=mimic_port,
                        admin_port=admin_port)
        self.gateway, self.runners, admin_site, mimic_site = await _start_sites(
            config, self.db_path, admin_port)
        self.assertIsNotNone(admin_site)
        self.assertIsNone(mimic_site)
        self.assertFalse(self.gateway.mimic_listening)
        self.assertTrue(self.gateway.mimic_error)
        async with ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{admin_port}/ui/") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("unify-llm-api", await resp.text())
            async with session.get(
                    f"http://127.0.0.1:{admin_port}/api/config") as resp:
                data = await resp.json()
                self.assertFalse(data["mimic_status"]["listening"])
                self.assertEqual(data["mimic_status"]["port"], mimic_port)

    async def test_admin_root_redirects_to_ui(self) -> None:
        gateway = create_gateway(Config(base_url="https://example.com"),
                                 self.db_path)
        client = TestClient(TestServer(create_admin_app(gateway)))
        await client.start_server()
        try:
            resp = await client.get("/", allow_redirects=False)
            self.assertEqual(resp.status, 302)
            self.assertEqual(resp.headers["Location"], "/ui/")
            resp = await client.get("/ui/")
            self.assertEqual(resp.status, 200)
            resp = await client.get("/not-exist")
            self.assertEqual(resp.status, 404)
        finally:
            await client.close()

    async def test_favicon_is_served(self) -> None:
        gateway = create_gateway(Config(base_url="https://example.com"),
                                 self.db_path)
        client = TestClient(TestServer(create_admin_app(gateway)))
        await client.start_server()
        try:
            resp = await client.get("/favicon.svg")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.content_type, "image/svg+xml")
            self.assertIn("<svg", await resp.text())
            resp = await client.get("/ui/")
            self.assertIn('rel="icon"', await resp.text())
        finally:
            await client.close()

    async def test_admin_models_endpoint_works(self) -> None:
        # 管理页「查看当前模型」走管理端 /v1/models，不依赖模仿端口。
        upstream = web.Application()
        upstream.router.add_get("/v3/config", models_upstream)
        server = TestClient(TestServer(upstream))
        await server.start_server()
        try:
            config = Config(base_url=str(server.make_url("")),
                            chat_path="/v2/chat/completions",
                            models_path="/v3/config")
            gateway = create_gateway(config, self.db_path)
            await gateway.start(None)
            try:
                client = TestClient(TestServer(create_admin_app(gateway)))
                await client.start_server()
                try:
                    resp = await client.get("/v1/models")
                    self.assertEqual(resp.status, 200)
                    data = await resp.json()
                    self.assertEqual(data["data"][0]["id"], "m1")
                finally:
                    await client.close()
            finally:
                await gateway.close(None)
        finally:
            await server.close()

    async def test_mimic_unknown_path_is_404(self) -> None:
        gateway = create_gateway(Config(base_url="https://example.com"),
                                 self.db_path)
        client = TestClient(TestServer(create_mimic_app(gateway)))
        await client.start_server()
        try:
            resp = await client.get("/not-exist")
            self.assertEqual(resp.status, 404)
        finally:
            await client.close()


class TestRuntimeListenerSwitch(unittest.IsolatedAsyncioTestCase):
    """真实 socket 验证模仿端口动态切换、合并端口与失败回滚。"""

    async def asyncSetUp(self) -> None:
        tmp_root = Path(__file__).resolve().parent.parent / "TMP"
        tmp_root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=tmp_root,
                                               ignore_cleanup_errors=True)
        self.db_path = str(Path(self.tmp.name) / "providers.db")
        self.gateway = None
        self.blocker = None

    async def asyncTearDown(self) -> None:
        if self.gateway is not None:
            if self.gateway.runtime is not None:
                await self.gateway.runtime.close()
            await self.gateway.close(None)
        if self.blocker is not None:
            self.blocker.close()
        self.tmp.cleanup()

    async def _start_gateway(self, mimic_port: int, admin_port: int,
                             mimic: str = "vllm"):
        config = Config(base_url="https://example.com", mimic=mimic,
                        host="127.0.0.1", port=mimic_port,
                        admin_port=admin_port)
        store = ConfigStore(self.db_path)
        store.initialize()
        store.upsert({**config.to_dict(), "active": True})
        self.gateway, self.runners, self.admin_site, self.mimic_site = \
            await _start_sites(config, self.db_path, admin_port)
        return config

    def _block_port(self) -> int:
        self.blocker = socket.socket()
        self.blocker.bind(("127.0.0.1", 0))
        self.blocker.listen(1)
        return self.blocker.getsockname()[1]

    @staticmethod
    async def _request(method: str, url: str, payload=None):
        async with ClientSession() as session:
            async with session.request(method, url, json=payload) as resp:
                raw = await resp.text()
                try:
                    data = json.loads(raw) if raw else None
                except ValueError:
                    data = None
                return resp.status, data, raw

    async def _reachable(self, url: str) -> bool:
        try:
            await self._request("GET", url)
            return True
        except (ClientConnectorError, OSError):
            return False

    def _payload(self, **changes) -> dict:
        data = self.gateway.config.to_dict()
        data.update(changes)
        return data

    async def test_switch_mimic_rebinds_port_without_restart(self) -> None:
        vllm_port, ollama_port = _free_port(), _free_port()
        lmstudio_port, admin_port = _free_port(), _free_port()
        await self._start_gateway(vllm_port, admin_port)

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/config",
            self._payload(mimic="ollama", port=ollama_port))
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["restart_required"])
        self.assertEqual(data["mimic_status"]["port"], ollama_port)
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{vllm_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{ollama_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/config",
            self._payload(mimic="lmstudio", port=lmstudio_port))
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{ollama_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{lmstudio_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "lmstudio")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

    async def test_occupied_mimic_port_rolls_back_listener_profile_and_config(self) -> None:
        old_port, admin_port = _free_port(), _free_port()
        await self._start_gateway(old_port, admin_port)
        before = self.gateway.config.to_dict()
        before_rows = self.gateway.store.all()
        blocked_port = self._block_port()

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/config",
            self._payload(mimic="ollama", port=blocked_port))
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "mimic_port_unavailable")
        self.assertEqual(self.gateway.config.to_dict(), before)
        self.assertEqual(self.gateway.profile.name, "vllm")
        self.assertEqual(self.gateway.store.all(), before_rows)
        self.assertTrue(self.gateway.mimic_listening)
        self.assertIsNone(self.gateway.mimic_error)
        self.assertEqual(self.gateway.runtime.mimic_port, old_port)
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{old_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "vllm")
        status, config, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(config["mimic"], "vllm")
        self.assertEqual(config["port"], old_port)
        self.assertEqual(config["mimic_status"]["port"], old_port)
        self.assertTrue(config["mimic_status"]["listening"])
        self.assertIsNone(config["mimic_status"]["error"])

    async def test_update_active_port_conflict_rolls_back_row_then_retries(self) -> None:
        old_port, admin_port = _free_port(), _free_port()
        await self._start_gateway(old_port, admin_port)
        active_id = self.gateway.active_id
        before_rows = self.gateway.store.all()
        blocked_port = self._block_port()
        payload = self._payload(mimic="ollama", port=blocked_port)

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers/{active_id}",
            payload)
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "mimic_port_unavailable")
        self.assertEqual(self.gateway.active_id, active_id)
        self.assertEqual(self.gateway.config.mimic, "vllm")
        self.assertEqual(self.gateway.config.port, old_port)
        self.assertEqual(self.gateway.store.all(), before_rows)
        self.assertTrue(self.gateway.mimic_listening)
        self.assertIsNone(self.gateway.mimic_error)
        self.assertEqual(self.gateway.runtime.mimic_port, old_port)
        self.assertTrue(await self._reachable(
            f"http://127.0.0.1:{old_port}/health"))

        self.blocker.close()
        self.blocker = None
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers/{active_id}",
            payload)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["active"])
        self.assertFalse(data["restart_required"])
        self.assertEqual(data["mimic_status"]["port"], blocked_port)
        self.assertEqual(self.gateway.active_id, active_id)
        self.assertEqual(self.gateway.config.mimic, "ollama")
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{old_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{blocked_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

    async def test_delete_active_port_conflict_restores_row_then_retries(self) -> None:
        old_port, admin_port = _free_port(), _free_port()
        await self._start_gateway(old_port, admin_port)
        active_id = self.gateway.active_id
        blocked_port = self._block_port()
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers", {
                "base_url": "https://example.com",
                "mimic": "ollama",
                "host": "127.0.0.1",
                "port": blocked_port,
            })
        self.assertEqual(status, 200)
        takeover_id = next(item["id"] for item in data["saved"]
                           if not item["active"])
        before_rows = self.gateway.store.all()

        status, data, _ = await self._request(
            "DELETE", f"http://127.0.0.1:{admin_port}/api/providers/{active_id}")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "mimic_port_unavailable")
        self.assertEqual(self.gateway.active_id, active_id)
        self.assertEqual(self.gateway.config.mimic, "vllm")
        self.assertEqual(self.gateway.config.port, old_port)
        self.assertEqual(self.gateway.store.all(), before_rows)
        self.assertTrue(self.gateway.mimic_listening)
        self.assertIsNone(self.gateway.mimic_error)
        self.assertEqual(self.gateway.runtime.mimic_port, old_port)
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{old_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "vllm")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

        self.blocker.close()
        self.blocker = None
        status, data, _ = await self._request(
            "DELETE", f"http://127.0.0.1:{admin_port}/api/providers/{active_id}")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["takeover_id"], takeover_id)
        self.assertEqual(self.gateway.active_id, takeover_id)
        self.assertEqual(data["mimic_status"]["port"], blocked_port)
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{old_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{blocked_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        self.assertEqual([row["id"] for row in self.gateway.store.all()],
                         [takeover_id])
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

    async def test_activate_port_conflict_rolls_back_then_retries(self) -> None:
        old_port, admin_port = _free_port(), _free_port()
        await self._start_gateway(old_port, admin_port)
        active_id = self.gateway.active_id
        blocked_port = self._block_port()
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers", {
                "base_url": "https://example.com",
                "mimic": "ollama",
                "host": "127.0.0.1",
                "port": blocked_port,
            })
        self.assertEqual(status, 200)
        new_id = next(item["id"] for item in data["saved"] if not item["active"])

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers/{new_id}/activate")
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "mimic_port_unavailable")
        self.assertEqual(self.gateway.active_id, active_id)
        self.assertEqual(self.gateway.config.mimic, "vllm")
        self.assertEqual(self.gateway.config.port, old_port)
        rows = {row["id"]: row["config"] for row in self.gateway.store.all()}
        self.assertTrue(rows[active_id]["active"])
        self.assertFalse(rows[new_id]["active"])
        self.assertTrue(await self._reachable(
            f"http://127.0.0.1:{old_port}/health"))

        self.blocker.close()
        self.blocker = None
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers/{new_id}/activate")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["restart_required"])
        self.assertEqual(data["mimic_status"]["port"], blocked_port)
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{old_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{blocked_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

    async def test_delete_active_switches_to_takeover_port(self) -> None:
        vllm_port, ollama_port = _free_port(), _free_port()
        admin_port = _free_port()
        await self._start_gateway(vllm_port, admin_port)
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers", {
                "base_url": "https://example.com",
                "mimic": "ollama",
                "host": "127.0.0.1",
                "port": ollama_port,
            })
        self.assertEqual(status, 200)
        new_id = next(item["id"] for item in data["saved"] if not item["active"])
        status, _, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/providers/{new_id}/activate")
        self.assertEqual(status, 200)
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{vllm_port}/health"))

        status, data, _ = await self._request(
            "DELETE", f"http://127.0.0.1:{admin_port}/api/providers/{new_id}")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["takeover_id"], self.gateway.active_id)
        self.assertEqual(data["mimic_status"]["port"], vllm_port)
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{ollama_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{vllm_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "vllm")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)

    async def test_combined_listener_splits_and_recombines(self) -> None:
        combined_port, ollama_port = _free_port(), _free_port()
        await self._start_gateway(combined_port, combined_port)
        self.assertIs(self.admin_site, self.mimic_site)
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "vllm")

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{combined_port}/api/config",
            self._payload(mimic="ollama", port=ollama_port))
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["restart_required"])
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/ui/")
        self.assertEqual(status, 200)
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/api/config")
        self.assertEqual(status, 200)
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/health")
        self.assertEqual(status, 404)
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{ollama_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{ollama_port}/ui/")
        self.assertEqual(status, 404)

        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{combined_port}/api/config",
            self._payload(mimic="vllm", port=combined_port))
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["restart_required"])
        self.assertFalse(await self._reachable(
            f"http://127.0.0.1:{ollama_port}/health"))
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "vllm")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{combined_port}/ui/")
        self.assertEqual(status, 200)

    async def test_recovers_when_initial_mimic_port_is_occupied(self) -> None:
        blocked_port, admin_port = self._block_port(), _free_port()
        await self._start_gateway(blocked_port, admin_port)
        self.assertIsNone(self.mimic_site)
        self.assertFalse(self.gateway.mimic_listening)
        status, config, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/api/config")
        self.assertEqual(status, 200)
        self.assertFalse(config["mimic_status"]["listening"])
        self.assertEqual(config["mimic_status"]["port"], blocked_port)

        new_port = _free_port()
        status, data, _ = await self._request(
            "POST", f"http://127.0.0.1:{admin_port}/api/config",
            self._payload(mimic="ollama", port=new_port))
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["mimic_status"]["listening"])
        self.assertEqual(data["mimic_status"]["port"], new_port)
        status, health, _ = await self._request(
            "GET", f"http://127.0.0.1:{new_port}/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["mimic"], "ollama")
        status, _, _ = await self._request(
            "GET", f"http://127.0.0.1:{admin_port}/ui/")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
