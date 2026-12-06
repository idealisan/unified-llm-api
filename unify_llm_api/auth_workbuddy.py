"""WorkBuddy 官方账号授权与令牌维护。

参考 yxxawa/workbuddy_to_api 的授权流程：state -> 用户网页授权 -> token + account，
以及 accessToken 到期前的 refresh。所有持久化数据（accessToken / refreshToken /
账号资料）都写回当前 provider 配置行的 JSON 字符串，不落任何额外文件；
未完成的登录仅保存在内存并在 5 分钟后过期。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from aiohttp import ClientSession, ClientTimeout

from .config import Config
from .errors import GatewayError, require
from .storage import ConfigStore

REGIONS = {
    "cn": {
        "endpoint": "https://www.workbuddy.cn",
        "platform": "workbuddy",
        "applicationName": "WorkBuddy",
    },
    "intl": {
        "endpoint": "https://www.workbuddy.ai",
        "platform": "workbuddy-ai",
        "applicationName": "workbuddy-ai",
    },
}
VERSION = "5.6.2"
logger = logging.getLogger("unify_llm_api.auth")
_OK_CODES = (None, 0, 200, "0", "200")
_TRUSTED_HOSTS = {
    "www.workbuddy.cn", "www.workbuddy.ai", "www.codebuddy.cn",
    "www.codebuddy.ai", "copilot.tencent.com",
}
_PROFILE_FIELDS = ("uid", "nickname", "type", "enterpriseId",
                   "enterpriseName", "departmentFullName", "lastLogin", "avatar")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _uid(prefix: str) -> str:
    return prefix + uuid.uuid4().hex


def _number(value) -> bool:
    return type(value) in (int, float)


def auth_values(data: dict, previous: dict | None = None) -> dict:
    """合并令牌字段并把 expiresIn / refreshExpiresIn 换算为绝对时间戳。"""
    result = {**(previous or {}), **data}
    require(isinstance(result.get("accessToken"), str) and result["accessToken"],
            "上游未提供 accessToken", 502, "upstream_error")
    result["lastRefreshTime"] = _now_ms()
    for field, target in (("expiresIn", "expiresAt"), ("refreshExpiresIn", "refreshExpiresAt")):
        if _number(data.get(field)):
            result[target] = _now_ms() + data[field] * 1000
    return result


def profile(data: dict) -> dict:
    return {key: data[key] for key in _PROFILE_FIELDS if key in data}


class WorkBuddyAuth:
    """单个 provider 配置行上的授权状态机。"""

    def __init__(self, store: ConfigStore, row_id: int, config: Config):
        self.store = store
        self.row_id = row_id
        self.config = config
        self.pending: dict[str, dict] = {}

    # ---------- 配置行内的状态 ----------

    def _row(self) -> dict:
        for item in self.store.all():
            if item["id"] == self.row_id:
                return item["config"]
        return {}

    def _save(self, data: dict) -> None:
        data = dict(data)
        data["active"] = self._row().get("active", True)
        self.store.upsert(data, self.row_id)

    def _workbuddy(self) -> dict:
        data = self._row().get("workbuddy")
        return data if isinstance(data, dict) else {}

    def _accounts(self) -> list[dict]:
        accounts = self._workbuddy().get("accounts")
        return accounts if isinstance(accounts, list) else []

    def _upsert_account(self, record: dict) -> None:
        config = self._row()
        workbuddy = dict(config.get("workbuddy") or {})
        accounts = list(workbuddy.get("accounts") or [])
        index = next(
            (i for i, item in enumerate(accounts)
             if item.get("id") == record.get("id") or
             (item.get("profile", {}).get("uid") == record.get("profile", {}).get("uid") and
              item.get("profile", {}).get("enterpriseId") == record.get("profile", {}).get("enterpriseId"))),
            None,
        )
        if index is None:
            accounts.append(record)
        else:
            accounts[index] = record
        workbuddy["accounts"] = accounts
        config["workbuddy"] = workbuddy
        self._save(config)

    # ---------- 上游请求 ----------

    def _session(self) -> ClientSession:
        return ClientSession(
            timeout=ClientTimeout(total=30, connect=10),
            proxy=self.config.proxy,
            trust_env=self.config.trust_env_proxy,
        )

    async def _call(self, region: str, path: str, method: str = "GET",
                    body: dict | None = None, headers: dict | None = None) -> dict:
        require(region in REGIONS, "region 必须是 cn 或 intl", 400, "invalid_request")
        settings = REGIONS[region]
        url = settings["endpoint"].rstrip("/") + path
        application = settings["applicationName"]
        request_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Product": "SaaS",
            "X-Requested-With": "XMLHttpRequest",
            "X-Domain": urlsplit(settings["endpoint"]).netloc,
            "X-IDE-Type": application,
            "X-IDE-Name": application,
            "X-IDE-Version": VERSION,
            "X-Product-Version": VERSION,
            "User-Agent": f"CLI/unknown {application}/{VERSION} WorkBuddyStandaloneProxy/1.0",
        }
        if headers:
            request_headers.update(headers)
        async with self._session() as session:
            async with session.request(method, url, json=body, headers=request_headers,
                                       allow_redirects=False) as response:
                raw = await response.content.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        require(isinstance(data, dict), "授权接口返回的不是 JSON", 502, "invalid_upstream")
        return data

    @staticmethod
    def _anonymous_headers() -> dict:
        return {key: "true" for key in
                ("X-No-Authorization", "X-No-User-Id", "X-No-Enterprise-Id", "X-No-Department-Info")}

    def _account_headers(self, auth: dict, user: dict) -> dict:
        headers = {
            "Authorization": "Bearer " + auth["accessToken"],
            "X-Request-ID": _uid("req_"),
        }
        for field, key in (("uid", "X-User-Id"), ("enterpriseId", "X-Enterprise-Id"),
                           ("departmentFullName", "X-Department-Info")):
            if user.get(field) is not None:
                headers[key] = quote(str(user[field]), safe="")
        return headers

    # ---------- 授权流程 ----------

    async def start_login(self, region: str = "cn") -> dict:
        require(region in REGIONS, "region 必须是 cn 或 intl", 400, "invalid_request")
        now = _now_ms()
        self.pending = {key: value for key, value in self.pending.items()
                        if value["expires_at"] > now}
        require(len(self.pending) < 32, "待授权请求过多", 429, "too_many_logins")

        settings = REGIONS[region]
        result = await self._call(
            region, f"/v2/plugin/auth/state?platform={quote(settings['platform'])}",
            "POST", {}, self._anonymous_headers(),
        )
        require(not result.get("error") and result.get("code") in _OK_CODES,
                "获取授权地址失败", 502, "upstream_error")
        payload = result.get("data", result)
        require(isinstance(payload, dict) and
                isinstance(payload.get("state"), str) and isinstance(payload.get("authUrl"), str),
                "授权地址格式无效", 502, "upstream_error")
        parsed = urlsplit(payload["authUrl"])
        require(parsed.scheme == "https" and parsed.hostname in _TRUSTED_HOSTS
                and not parsed.username and not parsed.password,
                "不可信的授权地址", 502, "untrusted_auth_url")
        query = dict(parse_qsl(parsed.query))
        query["version"] = VERSION
        auth_url = urlunsplit(parsed._replace(query=urlencode(query)))

        login_id = _uid("login_")
        expires_at = now + 300000
        self.pending[login_id] = {
            "region": region, "state": payload["state"], "expires_at": expires_at,
            "next_poll": 0, "lock": asyncio.Lock(),
        }
        return {
            "login_id": login_id, "auth_url": auth_url,
            "expires_at": expires_at, "interval_ms": 1000,
        }

    async def poll_login(self, login_id: str) -> dict:
        pending = self.pending.get(login_id)
        require(pending is not None and pending["expires_at"] > _now_ms(),
                "授权请求已过期", 410, "login_expired")
        async with pending["lock"]:
            if pending.get("result"):
                return pending["result"]
            now = _now_ms()
            if now < pending["next_poll"]:
                return {"status": "pending", "interval_ms": 1000}
            pending["next_poll"] = now + 1000
            region = pending["region"]
            query = "?state=" + quote(pending["state"])

            if not pending.get("auth"):
                answer = await self._call(region, "/v2/plugin/auth/token" + query,
                                          "GET", None, self._anonymous_headers())
                if str(answer.get("code")) == "11217":
                    return {"status": "pending", "interval_ms": 1000}
                require(not answer.get("error") and answer.get("code") in _OK_CODES,
                        "令牌获取失败", 502, "upstream_error")
                payload = answer.get("data", answer)
                if not isinstance(payload, dict) or not payload.get("accessToken"):
                    return {"status": "pending", "interval_ms": 1000}
                pending["auth"] = auth_values(payload)

            answer = await self._call(
                region, "/v2/plugin/login/account" + query, "GET", None,
                self._account_headers(pending["auth"], {}),
            )
            if str(answer.get("code")) == "12151":
                return {"status": "pending", "interval_ms": 1000}
            require(not answer.get("error") and answer.get("code") in _OK_CODES,
                    "账号信息获取失败", 502, "upstream_error")
            user = profile(answer.get("data", answer))
            require(bool(user.get("uid")), "账号资料不完整", 502, "upstream_error")
            record = {
                "id": _uid("wb_"), "region": region,
                "auth": pending["auth"], "profile": user,
            }
            self._upsert_account(record)
            logger.info("WorkBuddy 授权完成 account_id=%s region=%s", record["id"], region)
            result = {"status": "complete", "account_id": record["id"],
                      "region": region, "account": user}
            pending["result"] = result
            self.pending.pop(login_id, None)
            return result

    def cancel_login(self, login_id: str) -> None:
        self.pending.pop(login_id, None)

    # ---------- 账号维护 ----------

    def accounts(self) -> list[dict]:
        result = []
        for item in self._accounts():
            auth = item.get("auth") or {}
            result.append({
                "id": item.get("id"), "region": item.get("region"),
                "profile": item.get("profile") or {},
                "expires_at": auth.get("expiresAt"),
                "has_refresh_token": bool(auth.get("refreshToken")),
            })
        return result

    def remove_account(self, account_id: str) -> None:
        config = self._row()
        workbuddy = dict(config.get("workbuddy") or {})
        accounts = [item for item in (workbuddy.get("accounts") or [])
                    if item.get("id") != account_id]
        require(len(accounts) != len(workbuddy.get("accounts") or []),
                "账号不存在", 404, "account_not_found")
        workbuddy["accounts"] = accounts
        config["workbuddy"] = workbuddy
        self._save(config)

    async def _refresh(self, account: dict) -> dict | None:
        auth = account.get("auth") or {}
        if not auth.get("refreshToken"):
            return None
        region = account.get("region", "cn")
        answer = await self._call(
            region, "/v2/plugin/auth/token/refresh", "POST", {},
            {"X-Refresh-Token": auth["refreshToken"], "X-Auth-Refresh-Source": "plugin"},
        )
        require(not answer.get("error") and answer.get("code") in _OK_CODES,
                "令牌刷新失败", 502, "login_required")
        refreshed = auth_values(answer.get("data", answer), auth)
        account["auth"] = refreshed
        try:
            rows = await self._call(
                region, "/v2/plugin/accounts", "GET", None,
                self._account_headers(refreshed, account.get("profile") or {}),
            )
            rows = rows.get("data", rows)
            items = rows if isinstance(rows, list) else rows.get("accounts", [])
            user = account.get("profile") or {}
            matched = next((item for item in items
                            if item.get("uid") == user.get("uid")
                            and item.get("enterpriseId") == user.get("enterpriseId")), None)
            if matched:
                account["profile"] = profile(matched)
        except Exception:
            pass  # 账号资料同步失败不影响刷新后的令牌
        self._upsert_account(account)
        return refreshed

    def _apply_region(self, region: str) -> None:
        """按账号地区切换上游域名与 X-Domain（参考 upstream 的 X-Domain 约束）。"""
        settings = REGIONS.get(region) or REGIONS["cn"]
        self.config.base_url = settings["endpoint"]
        self.config.headers["X-Domain"] = urlsplit(settings["endpoint"]).netloc

    async def headers(self) -> dict:
        """为上游请求生成鉴权 header，并按账号 region 切换上游域名。"""
        self._apply_region("cn")
        now = _now_ms()
        for account in self._accounts():
            auth = account.get("auth") or {}
            if not auth.get("accessToken"):
                continue
            if (auth.get("expiresAt") or 0) <= now + 60000:
                if not auth.get("refreshToken"):
                    continue
                try:
                    auth = await self._refresh(account)
                except Exception:
                    logger.warning("刷新 WorkBuddy 令牌失败 account_id=%s",
                                   account.get("id"), exc_info=True)
                    continue
                if not auth:
                    continue
            region = account.get("region", "cn")
            self._apply_region(region)
            return self._account_headers(auth, account.get("profile") or {})
        return {}
