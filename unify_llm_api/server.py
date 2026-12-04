"""代理网关 HTTP 服务：只暴露 OpenAI 兼容协议，不参与上游鉴权。"""

from __future__ import annotations

import copy
import json
import logging
import os

from aiohttp import web

from . import __version__
from .auth_workbuddy import WorkBuddyAuth
from .catalog import find_model
from .config import Config, load_stored_config
from .errors import GatewayError, require
from .protocol import Accumulator, iter_chunks, validate_chat
from .providers import get_adapter
from .storage import DEFAULT_DB_PATH, ConfigStore
from .upstream import Upstream

logger = logging.getLogger("unify_llm_api")


def jresponse(value: dict, status: int = 200) -> web.Response:
    return web.json_response(
        value,
        status=status,
        headers={"Cache-Control": "no-store"},
        dumps=lambda v: json.dumps(v, ensure_ascii=False),
    )


def as_gateway_error(exc: Exception) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    logger.exception("未处理的网关异常")
    return GatewayError(500, "网关内部错误", "internal_error")


class Gateway:
    def __init__(self, config: Config, store: ConfigStore | None = None):
        self.config = config
        self.adapter = get_adapter(config.provider)
        self.store = store
        active = store.active() if store is not None else None
        self.active_id = active["id"] if active else None
        self.auth = self._make_auth(config)
        self.upstream = Upstream(config, self.adapter, self.auth)

    def _make_auth(self, config: Config) -> WorkBuddyAuth | None:
        if config.provider != "workbuddy" or self.store is None or self.active_id is None:
            return None
        return WorkBuddyAuth(self.store, self.active_id, config)

    async def start(self, _app: web.Application) -> None:
        await self.upstream.start()

    async def close(self, _app: web.Application) -> None:
        await self.upstream.close()

    async def reload(self, config: Config) -> None:
        """不重启进程地替换上游配置。"""
        await self.upstream.close()
        self.config = config
        self.adapter = get_adapter(config.provider)
        self.auth = self._make_auth(config)
        self.upstream = Upstream(config, self.adapter, self.auth)
        await self.upstream.start()

    async def health(self, _req: web.Request) -> web.Response:
        return jresponse({
            "status": "ok",
            "version": __version__,
            "implementation": "python",
            "provider": self.config.provider or "custom",
            "upstream": "user-provided",
            "auth": "not-handled",
            "capabilities": {"chat_completions": True, "models": True, "streaming": True},
        })

    async def models(self, _req: web.Request) -> web.Response:
        product = await self.upstream.get_json(self.config.models_path)
        return jresponse(self.adapter.to_openai_models(product))

    async def model(self, req: web.Request) -> web.Response:
        model_id = req.match_info["model_id"]
        product = await self.upstream.get_json(self.config.models_path)
        found = find_model(product, model_id)
        require(found is not None, f"模型不存在: {model_id}", 404, "model_not_found")
        return jresponse(found)

    async def chat_completions(self, req: web.Request) -> web.Response:
        try:
            raw = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc

        chat = validate_chat(copy.deepcopy(raw))
        upstream_body = self.adapter.prepare_request(chat)
        response_model = chat["model"]
        upstream_response = await self.upstream.post_stream(self.config.chat_path, upstream_body)

        try:
            if chat.get("stream"):
                return await self._stream(req, upstream_response, response_model, chat, raw)
            accumulator = Accumulator(response_model)
            async for chunk in iter_chunks(upstream_response, self.adapter.normalize_chunk):
                chunk["model"] = response_model
                accumulator.add(chunk)
            return jresponse(accumulator.finish())
        finally:
            upstream_response.release()

    async def _stream(self, req: web.Request, upstream_response, model: str,
                      chat: dict, raw: dict) -> web.StreamResponse:
        stream = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        })
        await stream.prepare(req)
        include_usage = bool((raw.get("stream_options") or {}).get("include_usage"))

        async def emit(payload) -> None:
            data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            await stream.write(("data: " + data + "\n\n").encode())

        try:
            async for chunk in iter_chunks(upstream_response, self.adapter.normalize_chunk):
                chunk["model"] = model
                if chunk.get("choices") or (include_usage and chunk.get("usage")):
                    await emit(chunk)
            await emit("[DONE]")
        except Exception as exc:
            error = as_gateway_error(exc)
            await stream.write(("event: error\ndata: " +
                                json.dumps(error.body(), ensure_ascii=False) + "\n\n").encode())
        await stream.write_eof()
        return stream


def create_app(config: Config | None = None, db_path: str | None = None) -> web.Application:
    db_path = db_path or os.environ.get("UNIFY_CONFIG_DB", DEFAULT_DB_PATH)
    store = ConfigStore(db_path)
    store.initialize()
    if config is None:
        config = load_stored_config(db_path)
    gateway = Gateway(config, store)

    @web.middleware
    async def errors(req: web.Request, handler):
        try:
            return await handler(req)
        except GatewayError as exc:
            return jresponse(exc.body(), exc.status)
        except Exception as exc:
            error = as_gateway_error(exc)
            return jresponse(error.body(), error.status)

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024 * 1024)
    app.router.add_get("/health", gateway.health)
    app.router.add_post("/v1/chat/completions", gateway.chat_completions)
    app.router.add_get("/v1/models", gateway.models)
    app.router.add_get("/v1/models/{model_id}", gateway.model)

    from .admin import register_admin
    register_admin(app, gateway)

    app.on_startup.append(gateway.start)
    app.on_cleanup.append(gateway.close)
    return app
