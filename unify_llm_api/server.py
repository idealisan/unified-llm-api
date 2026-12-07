"""代理网关 HTTP 服务：只暴露 OpenAI 兼容协议，不参与上游鉴权。"""

from __future__ import annotations

import copy
import json
import logging
import os

from aiohttp import web

from . import __version__
from .auth_workbuddy import WorkBuddyAuth
from .catalog import clamp_context
from .config import Config, load_stored_config
from .errors import GatewayError, require
from .profiles import (OllamaChatEncoder, get_profile, lmstudio_models,
                       ollama_models, ollama_to_openai)
from .protocol import Accumulator, iter_chunks, validate_chat
from .providers import get_adapter
from .storage import DEFAULT_DB_PATH, ConfigStore
from .upstream import Upstream
from .usage import UsageCounters, UsageTracker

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
        self.profile = get_profile(config.mimic)
        self.store = store
        active = store.active() if store is not None else None
        self.active_id = active["id"] if active else None
        self.auth = self._make_auth(config)
        self.upstream = Upstream(config, self.adapter, self.auth)
        # 统计挂在 Gateway 上，热重载替换 adapter / upstream 时不会丢失。
        self.usage = UsageTracker(store.path if store is not None else None)
        # 管理页针对任意 workbuddy 配置行授权时使用的实例缓存（含未完成的登录）。
        self.auth_by_row: dict[int, WorkBuddyAuth] = {}
        # 模仿端口实际监听状态，供管理界面展示；None 表示尚未启动或未知。
        self.mimic_listening: bool | None = None
        self.mimic_error: str | None = None

    def _make_auth(self, config: Config) -> WorkBuddyAuth | None:
        if config.provider != "workbuddy" or self.store is None or self.active_id is None:
            return None
        return WorkBuddyAuth(self.store, self.active_id, config)

    def auth_for_row(self, row_id: int) -> WorkBuddyAuth | None:
        """取指定配置行的授权实例（仅 workbuddy 行）；实例按行缓存以保留 pending 登录。"""
        if self.store is None:
            return None
        row = next((item for item in self.store.all() if item["id"] == row_id), None)
        if row is None or row["config"].get("provider") != "workbuddy":
            return None
        auth = self.auth_by_row.get(row_id)
        if auth is None:
            from .config import config_from_data

            config = config_from_data(row["config"], apply_env=False)
            auth = WorkBuddyAuth(self.store, row_id, config)
            self.auth_by_row[row_id] = auth
        else:
            # 用最新的配置行刷新代理等设置，避免编辑后仍用旧代理。
            from .config import config_from_data

            auth.config = config_from_data(row["config"], apply_env=False)
        return auth

    async def start(self, _app: web.Application) -> None:
        await self.upstream.start()
        await self.usage.start()

    async def close(self, _app: web.Application) -> None:
        await self.usage.close()
        await self.upstream.close()

    async def reload(self, config: Config) -> None:
        """不重启进程地替换上游配置。"""
        await self.upstream.close()
        self.config = config
        self.adapter = get_adapter(config.provider)
        self.profile = get_profile(config.mimic)
        self.auth = self._make_auth(config)
        self.upstream = Upstream(config, self.adapter, self.auth)
        await self.upstream.start()
        logger.info("热重载配置 provider=%s mimic=%s host=%s port=%s",
                    config.provider, config.mimic, config.host, config.port)

    async def health(self, _req: web.Request) -> web.Response:
        return jresponse(self.profile.health({
            "status": "ok",
            "version": __version__,
            "implementation": "python",
            "provider": self.config.provider or "custom",
            "upstream": "user-provided",
            "auth": "not-handled",
            "capabilities": {"chat_completions": True, "models": True, "streaming": True},
        }))

    async def _products(self) -> dict:
        """拉取上游模型配置并按当前画像生成 OpenAI 模型列表。"""
        product = await self.upstream.get_json(self.config.models_path)
        models = self.adapter.to_openai_models(product)
        clamp_context(models, self.config.max_context_tokens)
        return self.profile.apply_models(models)

    async def models(self, _req: web.Request) -> web.Response:
        return jresponse(await self._products())

    async def model(self, req: web.Request) -> web.Response:
        model_id = req.match_info["model_id"]
        found = next((item for item in (await self._products())["data"]
                      if item["id"] == model_id), None)
        require(found is not None, f"模型不存在: {model_id}", 404, "model_not_found")
        return jresponse(found)

    @staticmethod
    async def _read_json(req: web.Request) -> dict:
        try:
            raw = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        require(isinstance(raw, dict), "请求体必须是 JSON 对象", 400, "invalid_json")
        return raw

    async def _chunks(self, chat: dict, model: str):
        """上游流式响应 -> 统一的 OpenAI chunk 流；所有客户端协议共用。"""
        # 捕获本次请求使用的 adapter/provider，避免热重载导致统计归属错乱。
        adapter = self.adapter
        provider = self.config.name or self.config.provider or adapter.name
        upstream_body = adapter.prepare_request(chat)
        response = await self.upstream.post_stream(self.config.chat_path, upstream_body)
        local = UsageCounters()
        try:
            async for chunk in iter_chunks(response, adapter.normalize_chunk):
                chunk["model"] = model
                try:
                    local.absorb(adapter.usage_from_chunk(chunk))
                except Exception:
                    logger.warning("解析 token 用量失败", exc_info=True)
                yield chunk
            # 只有完整读完上游响应才计入；失败或中途断开的请求不统计。
            self._record_usage(provider, model, local)
        finally:
            response.release()

    def _record_usage(self, provider: str, model: str, counters: UsageCounters) -> None:
        try:
            self.usage.record(provider, model, counters)
        except Exception:
            logger.warning("记录 token 用量失败", exc_info=True)

    def usage_stats(self) -> dict:
        """供管理 API 读取的用量快照。"""
        return self.usage.snapshot()

    async def chat_completions(self, req: web.Request) -> web.Response:
        raw = await self._read_json(req)
        chat = validate_chat(copy.deepcopy(raw))
        model = chat["model"]
        if chat.get("stream"):
            return await self._openai_stream(req, self._chunks(chat, model), raw)
        accumulator = Accumulator(model)
        async for chunk in self._chunks(chat, model):
            accumulator.add(chunk)
        return jresponse(accumulator.finish())

    async def _openai_stream(self, req: web.Request, chunks, raw: dict) -> web.StreamResponse:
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
            async for chunk in chunks:
                if chunk.get("choices") or (include_usage and chunk.get("usage")):
                    await emit(chunk)
            await emit("[DONE]")
        except Exception as exc:
            error = as_gateway_error(exc)
            await stream.write(("event: error\ndata: " +
                                json.dumps(error.body(), ensure_ascii=False) + "\n\n").encode())
        await stream.write_eof()
        return stream

    # -- Ollama 原生端点 -----------------------------------------------------

    async def ollama_root(self, _req: web.Request) -> web.Response:
        return web.Response(text="Ollama is running", content_type="text/plain")

    async def ollama_version(self, _req: web.Request) -> web.Response:
        return jresponse({"version": self.profile.version or "0.0.0"})

    async def ollama_tags(self, _req: web.Request) -> web.Response:
        return jresponse(ollama_models(await self._products()))

    @staticmethod
    async def _write_ndjson(stream: web.StreamResponse, payload: dict) -> None:
        await stream.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())

    async def ollama_chat(self, req: web.Request) -> web.Response:
        raw = await self._read_json(req)
        chat = validate_chat(ollama_to_openai(raw))
        model = chat["model"]
        encoder = OllamaChatEncoder(model)

        if not raw.get("stream", True):
            async for chunk in self._chunks(chat, model):
                encoder.add(chunk)
            return jresponse(encoder.finish_frame(full=True))

        stream = web.StreamResponse(headers={
            "Content-Type": "application/x-ndjson; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        })
        await stream.prepare(req)
        try:
            async for chunk in self._chunks(chat, model):
                frame = encoder.add(chunk)
                if frame is not None:
                    await self._write_ndjson(stream, frame)
            await self._write_ndjson(stream, encoder.finish_frame())
        except Exception as exc:
            error = as_gateway_error(exc)
            await self._write_ndjson(stream, {"error": error.body()["error"]})
        await stream.write_eof()
        return stream

    # -- LM Studio 原生端点 --------------------------------------------------

    async def lmstudio_models(self, _req: web.Request) -> web.Response:
        return jresponse(lmstudio_models(await self._products()))


def create_gateway(config: Config | None = None,
                   db_path: str | None = None) -> Gateway:
    """创建并初始化网关实例，供管理端与模仿端共享。"""
    db_path = db_path or os.environ.get("UNIFY_CONFIG_DB", DEFAULT_DB_PATH)
    store = ConfigStore(db_path)
    store.initialize()
    if config is None:
        config = load_stored_config(db_path)
    return Gateway(config, store)


def _error_middleware():
    @web.middleware
    async def errors(req: web.Request, handler):
        try:
            return await handler(req)
        except web.HTTPException:
            # 404/405 等 HTTP 语义异常交回 aiohttp，避免被误报成 500。
            raise
        except GatewayError as exc:
            return jresponse(exc.body(), exc.status)
        except Exception as exc:
            error = as_gateway_error(exc)
            return jresponse(error.body(), error.status)
    return errors


def _base_app(gateway: Gateway) -> web.Application:
    app = web.Application(middlewares=[_error_middleware()],
                          client_max_size=16 * 1024 * 1024)
    app["gateway"] = gateway
    return app


def _register_api_routes(app: web.Application, gateway: Gateway) -> None:
    """客户端看到的模仿接口（OpenAI / Ollama / LM Studio）。"""
    app.router.add_get("/health", gateway.health)
    app.router.add_post("/v1/chat/completions", gateway.chat_completions)
    app.router.add_get("/v1/models", gateway.models)
    app.router.add_get("/v1/models/{model_id}", gateway.model)

    # Ollama 原生端点（任何画像下都可用，方便客户端直接用 Ollama 模式接入）
    app.router.add_get("/", gateway.ollama_root)
    app.router.add_get("/api/version", gateway.ollama_version)
    app.router.add_get("/api/tags", gateway.ollama_tags)
    app.router.add_post("/api/chat", gateway.ollama_chat)

    # LM Studio 原生模型列表
    app.router.add_get("/api/v1/models", gateway.lmstudio_models)


def _register_admin_routes(app: web.Application, gateway: Gateway) -> None:
    from .admin import register_admin
    register_admin(app, gateway)


def create_mimic_app(gateway: Gateway) -> web.Application:
    """只含客户端模仿接口，生命周期由调用方管理。"""
    app = _base_app(gateway)
    _register_api_routes(app, gateway)
    return app


def create_admin_app(gateway: Gateway) -> web.Application:
    """只含管理界面与配置 API，生命周期由调用方管理。"""
    app = _base_app(gateway)
    _register_admin_routes(app, gateway)
    # 管理页「查看当前模型」走同源 /v1/models；即使模仿端口被占用也能用。
    app.router.add_get("/v1/models", gateway.models)
    app.router.add_get("/v1/models/{model_id}", gateway.model)

    async def index(_req: web.Request) -> web.Response:
        # 直接打开管理端口根路径时进入管理页。
        raise web.HTTPFound("/ui/")

    app.router.add_get("/", index)
    return app


def create_combined_app(gateway: Gateway) -> web.Application:
    """管理端与模仿端合并到同一端口，生命周期由调用方管理。"""
    app = _base_app(gateway)
    _register_api_routes(app, gateway)
    _register_admin_routes(app, gateway)
    return app


def create_app(config: Config | None = None,
               db_path: str | None = None) -> web.Application:
    """完整单端口应用（测试与兼容入口）。"""
    gateway = create_gateway(config, db_path)
    app = create_combined_app(gateway)
    app.on_startup.append(gateway.start)
    app.on_cleanup.append(gateway.close)
    return app
