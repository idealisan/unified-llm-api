"""向上游 API 转发请求：地址与 header 均来自用户配置。"""

from __future__ import annotations

import json
import logging
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .config import Config
from .errors import GatewayError, require

logger = logging.getLogger("unify_llm_api.upstream")


class Upstream:
    def __init__(self, config: Config, adapter=None, auth=None):
        self.config = config
        self.adapter = adapter
        self.auth = auth
        self.session: ClientSession | None = None

    async def start(self) -> None:
        self.session = ClientSession(
            timeout=ClientTimeout(total=self.config.timeout, connect=30,
                                  sock_read=self.config.timeout),
            proxy=self.config.proxy,
            trust_env=self.config.trust_env_proxy,
        )

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _session(self) -> ClientSession:
        require(self.session is not None, "网关尚未启动", 500, "internal_error")
        return self.session

    def _headers(self, body: dict | None = None) -> dict[str, str]:
        headers = self.config.upstream_headers()
        if self.adapter is not None:
            # 用户本地配置的同名 header 优先于适配器动态生成的值。
            for key, value in self.adapter.request_headers(self.config.base_url, body).items():
                headers.setdefault(key, value)
        return headers

    async def _request_headers(self, body: dict | None = None) -> dict[str, str]:
        # 先让授权模块确定账号 region（会调整 config.base_url / X-Domain），
        # 再按最终域名生成适配器头，避免 X-Domain 与请求 URL 不一致。
        auth_headers = await self.auth.headers() if self.auth is not None else {}
        headers = self._headers(body)
        # 授权模块生成的 token / 账号头优先级最高。
        headers.update(auth_headers)
        return headers

    async def post_stream(self, path: str, body: dict) -> Any:
        """发起流式 POST，返回原始响应（由调用方读取）。"""
        # 先取鉴权头：WorkBuddy 会按账号 region 调整 config.base_url。
        headers = await self._request_headers(body)
        try:
            response = await self._session().post(
                self.config.url(path),
                json=body,
                headers=headers,
                allow_redirects=False,
            )
        except TimeoutError as exc:
            raise GatewayError(504, "上游请求超时", "upstream_timeout") from exc
        except ClientError as exc:
            raise GatewayError(502, f"上游连接失败: {exc}", "upstream_connection_error") from exc
        if not 200 <= response.status < 300:
            await self._raise_upstream_error(response)
        return response

    async def get_json(self, path: str) -> dict:
        """发起 GET 并解析 JSON。"""
        # 先取鉴权头：WorkBuddy 会按账号 region 调整 config.base_url。
        headers = await self._request_headers()
        try:
            async with self._session().get(
                self.config.url(path),
                headers=headers,
                allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    await self._raise_upstream_error(response)
                raw = await response.content.read()
        except TimeoutError as exc:
            raise GatewayError(504, "上游请求超时", "upstream_timeout") from exc
        except ClientError as exc:
            raise GatewayError(502, f"上游连接失败: {exc}", "upstream_connection_error") from exc
        require(len(raw) <= 32 * 1024 * 1024, "上游响应过大", 502, "response_too_large")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise GatewayError(502, f"上游返回的不是合法 JSON: {exc}", "invalid_upstream") from exc
        require(isinstance(data, dict), "上游响应必须是 JSON 对象", 502, "invalid_upstream")
        return data

    @staticmethod
    async def _raise_upstream_error(response) -> None:
        raw = await response.content.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        detail = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else data
        if isinstance(detail, dict):
            message = detail.get("message") or detail.get("msg") or "上游拒绝请求"
            code = detail.get("code") or detail.get("type")
        else:
            message = "上游拒绝请求"
            code = None
        status = response.status if 400 <= response.status < 500 else 502
        # 只记录错误码与状态码等元数据，不记录上游返回的消息正文。
        logger.warning("上游返回错误 status=%s upstream_code=%s", response.status, code)
        raise GatewayError(status, str(message)[:500], f"upstream_{code or 'error'}")
