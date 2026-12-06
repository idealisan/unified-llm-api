"""WorkBuddy 授权流程测试（模拟官方端点，无真实网络）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from unify_llm_api.auth_workbuddy import REGIONS, WorkBuddyAuth, auth_values
from unify_llm_api.config import Config
from unify_llm_api.storage import ConfigStore

_COUNTER = {"token_calls": 0}


async def state_handler(req: web.Request) -> web.Response:
    assert req.headers.get("X-No-Authorization") == "true"
    return web.json_response({
        "code": 0,
        "data": {"state": "s1", "authUrl": "https://www.workbuddy.cn/auth?x=1"},
    })


async def token_handler(req: web.Request) -> web.Response:
    _COUNTER["token_calls"] += 1
    if _COUNTER["token_calls"] == 1:
        return web.json_response({"code": 11217})
    return web.json_response({
        "code": 0,
        "data": {"accessToken": "tok", "refreshToken": "ref",
                 "expiresIn": 3600, "refreshExpiresIn": 7200},
    })


async def account_handler(_req: web.Request) -> web.Response:
    return web.json_response({
        "code": 0,
        "data": {"uid": "u1", "nickname": "tester", "enterpriseId": "e1"},
    })


async def refresh_handler(_req: web.Request) -> web.Response:
    return web.json_response({
        "code": 0,
        "data": {"accessToken": "tok2", "refreshToken": "ref2", "expiresIn": 3600},
    })


async def accounts_handler(_req: web.Request) -> web.Response:
    return web.json_response({
        "code": 0,
        "data": [{"uid": "u1", "nickname": "tester2", "enterpriseId": "e1"}],
    })


class TestWorkBuddyAuth(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _COUNTER["token_calls"] = 0
        app = web.Application()
        app.router.add_post("/v2/plugin/auth/state", state_handler)
        app.router.add_get("/v2/plugin/auth/token", token_handler)
        app.router.add_get("/v2/plugin/login/account", account_handler)
        app.router.add_post("/v2/plugin/auth/token/refresh", refresh_handler)
        app.router.add_get("/v2/plugin/accounts", accounts_handler)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

        region = dict(REGIONS["cn"])
        region["endpoint"] = str(self.client.make_url(""))
        patcher = patch.dict(REGIONS, {"cn": region})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "providers.db"
        self.store = ConfigStore(self.db)
        self.store.initialize()
        self.row_id = self.store.upsert({
            "base_url": "https://www.workbuddy.cn", "provider": "workbuddy", "active": True,
        })
        self.config = Config(base_url="https://www.workbuddy.cn", provider="workbuddy")
        self.auth = WorkBuddyAuth(self.store, self.row_id, self.config)

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def _poll(self, login_id: str) -> dict:
        self.auth.pending[login_id]["next_poll"] = 0
        return await self.auth.poll_login(login_id)

    def _row(self) -> dict:
        return next(row["config"] for row in self.store.all() if row["id"] == self.row_id)

    async def test_full_login_flow_and_persistence(self) -> None:
        started = await self.auth.start_login("cn")
        self.assertIn("version=5.6.2", started["auth_url"])
        login_id = started["login_id"]

        pending = await self._poll(login_id)
        self.assertEqual(pending["status"], "pending")
        done = await self._poll(login_id)
        self.assertEqual(done["status"], "complete")
        self.assertEqual(done["account"]["uid"], "u1")

        accounts = self.auth.accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(self._row()["workbuddy"]["accounts"][0]["auth"]["refreshToken"], "ref")
        # 令牌只写进 SQLite 配置行，不产生其他文件
        self.assertEqual(sorted(p.name for p in Path(self.tmp.name).iterdir()), ["providers.db"])

        headers = await self.auth.headers()
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(headers["X-User-Id"], "u1")
        self.assertEqual(headers["X-Enterprise-Id"], "e1")

    async def test_refresh_updates_row(self) -> None:
        await self.auth.start_login("cn")
        login_id = next(iter(self.auth.pending))
        await self._poll(login_id)
        await self._poll(login_id)

        row = self._row()
        row["workbuddy"]["accounts"][0]["auth"]["expiresAt"] = 0
        self.store.upsert(row, self.row_id)

        headers = await self.auth.headers()
        self.assertEqual(headers["Authorization"], "Bearer tok2")
        saved = self._row()["workbuddy"]["accounts"][0]
        self.assertEqual(saved["auth"]["accessToken"], "tok2")
        self.assertEqual(saved["profile"]["nickname"], "tester2")

    async def test_remove_account(self) -> None:
        await self.auth.start_login("cn")
        login_id = next(iter(self.auth.pending))
        await self._poll(login_id)
        await self._poll(login_id)
        account_id = self.auth.accounts()[0]["id"]
        self.auth.remove_account(account_id)
        self.assertEqual(self.auth.accounts(), [])

    async def test_headers_switch_base_url_by_region(self) -> None:
        row = self._row()
        row["workbuddy"] = {"accounts": [{
            "id": "wb_intl", "region": "intl",
            "auth": {"accessToken": "tok", "expiresAt": 9999999999999},
            "profile": {"uid": "u2"},
        }]}
        self.store.upsert(row, self.row_id)
        headers = await self.auth.headers()
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(self.config.base_url, REGIONS["intl"]["endpoint"])

    def test_auth_values(self) -> None:
        values = auth_values({"accessToken": "a", "expiresIn": 60})
        self.assertIsNotNone(values["expiresAt"])
        self.assertEqual(values["accessToken"], "a")
