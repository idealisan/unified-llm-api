"""代理网关 HTTP 服务：只暴露 OpenAI 兼容协议，不参与上游鉴权。"""

from __future__ import annotations

import asyncio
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
SITE_STATE_KEY = web.AppKey("site_state", dict)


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
        # 运行时实际监听地址；配置里的 host/port 可能是待重启的管理端地址。
        self.runtime_mimic_host: str | None = None
        self.runtime_mimic_port: int | None = None
        # 由 __main__ 注入；测试里的单应用模式没有独立监听器，仍走热重载。
        self.runtime = None
        # 串行化管理端的配置保存、激活、删除与监听切换。
        self.config_lock = asyncio.Lock()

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
        """不重启进程地替换上游配置；新上游启动成功后才替换旧状态。"""
        adapter = get_adapter(config.provider)
        profile = get_profile(config.mimic)
        auth = self._make_auth(config)
        upstream = Upstream(config, adapter, auth)
        try:
            await upstream.start()
        except Exception:
            await upstream.close()
            raise
        old_upstream = self.upstream
        self.config = config
        self.adapter = adapter
        self.profile = profile
        self.auth = auth
        self.upstream = upstream
        try:
            await old_upstream.close()
        except Exception:
            logger.warning("关闭旧上游连接失败", exc_info=True)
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

    def _local_model_overrides(self) -> dict[str, dict]:
        """返回当前激活配置行里已显式配置的模型覆盖：{model_id: {vision, tools, ...}}。"""
        if self.store is None:
            return {}
        active = self.store.active()
        if active is None:
            return {}
        return self.store.get_model_configs(active["id"])

    async def _products(self) -> dict:
        """拉取上游模型配置并按当前画像生成 OpenAI 模型列表。

        只输出与本地显式配置取交集后的模型；上游不可达时返回空列表。
        用户显式覆盖的能力优先于上游声明，不按模型名猜测、不补默认能力。
        """
        try:
            product = await self.upstream.get_json(self.config.models_path)
        except Exception as exc:
            logger.warning("上游模型列表不可达，返回空列表", exc_info=True)
            return {"object": "list", "data": []}

        models = self.adapter.to_openai_models(product)
        local_overrides = self._local_model_overrides()
        if local_overrides:
            kept = []
            for model in models.get("data") or []:
                model_id = model.get("id")
                if not isinstance(model_id, str) or model_id not in local_overrides:
                    continue
                merged = dict(model)
                metadata = dict(merged.get("metadata") or {})
                overrides = local_overrides[model_id]
                if isinstance(overrides, dict):
                    # 把用户友好的覆盖字段转成上游声明风格，供 profiles 统一读取。
                    # vision -> supports_images，tools -> supports_tools，以此类推。
                    for user_key, meta_key in (
                        ("vision", "supports_images"),
                        ("tools", "supports_tools"),
                        ("audio", "supports_audio"),
                        ("video", "supports_video"),
                        ("reasoning", "supports_reasoning"),
                    ):
                        value = overrides.get(user_key)
                        if value is True:
                            metadata[meta_key] = True
                        elif value is False:
                            metadata[meta_key] = False
                    ctx = overrides.get("context_length")
                    if isinstance(ctx, int) and ctx > 0:
                        metadata["max_model_len"] = ctx
                        merged["max_model_len"] = ctx
                merged["metadata"] = metadata
                kept.append(merged)
            models["data"] = kept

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


class ListenerTransaction:
    """一次模仿监听切换的预绑定结果；提交前旧监听始终保持不变。"""

    def __init__(self, manager: RuntimeListeners, config: Config, kind: str,
                 runner: web.AppRunner | None = None,
                 site: web.TCPSite | None = None):
        self.manager = manager
        self.config = config
        self.kind = kind
        self.runner = runner
        self.site = site
        self.finished = False

    async def commit(self) -> None:
        if self.finished:
            return
        self.finished = True
        await self.manager.commit(self)

    async def rollback(self) -> None:
        if self.finished:
            return
        self.finished = True
        await self.manager.rollback(self)


class RuntimeListeners:
    """管理端与模仿端监听器；只动态切换模仿端，管理端保持原监听。"""

    def __init__(self, gateway: Gateway, admin_host: str, admin_port: int):
        self.gateway = gateway
        self.admin_host = admin_host
        self.admin_port = admin_port
        self.admin_runner: web.AppRunner | None = None
        self.admin_site: web.TCPSite | None = None
        self.mimic_runner: web.AppRunner | None = None
        self.mimic_site: web.TCPSite | None = None
        self.mimic_host: str | None = None
        self.mimic_port: int | None = None
        # _start_sites 返回这个活动列表，调用方退出时统一清理。
        self.runners: list[web.AppRunner] = []
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        config = self.gateway.config
        combined = self.admin_port == config.port
        mode = "combined" if combined else "admin"
        self.admin_runner = web.AppRunner(create_runtime_app(self.gateway, mode))
        await self.admin_runner.setup()
        self.runners.append(self.admin_runner)
        self.admin_site = web.TCPSite(self.admin_runner, self.admin_host,
                                      self.admin_port)
        await self.admin_site.start()
        logger.info("管理界面已启动: http://%s:%s/ui/",
                    self.admin_host, self.admin_port)

        if combined:
            self.mimic_runner = self.admin_runner
            self.mimic_site = self.admin_site
            self.mimic_host = self.admin_host
            self.mimic_port = self.admin_port
            self._set_status(True, self.mimic_host, self.mimic_port, None)
            logger.info("网关与管理界面共用监听: http://%s:%s (mimic=%s)",
                        config.host, config.port, config.mimic)
            return

        try:
            runner, site = await self._bind_mimic(config.host, config.port)
        except OSError as exc:
            self._set_status(False, config.host, config.port, str(exc))
            logger.error(
                "模仿端口 %s:%s 绑定失败: %s；管理界面仍可用: http://%s:%s/ui/",
                config.host, config.port, exc, self.admin_host, self.admin_port,
            )
            return
        self.mimic_runner, self.mimic_site = runner, site
        self.mimic_host, self.mimic_port = config.host, config.port
        self.runners.append(runner)
        self._set_status(True, config.host, config.port, None)
        logger.info("网关已启动: http://%s:%s (mimic=%s)",
                    config.host, config.port, config.mimic)

    async def _bind_mimic(self, host: str, port: int):
        runner = web.AppRunner(create_mimic_app(self.gateway))
        try:
            await runner.setup()
            site = web.TCPSite(runner, host, port)
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        return runner, site

    def _set_status(self, listening: bool, host: str | None,
                    port: int | None, error: str | None) -> None:
        self.gateway.mimic_listening = listening
        self.gateway.runtime_mimic_host = host
        self.gateway.runtime_mimic_port = port
        self.gateway.mimic_error = error

    async def prepare(self, config: Config) -> ListenerTransaction:
        """预绑定目标模仿端口；失败时不修改当前监听和配置。"""
        async with self._lock:
            target = (config.host, config.port)
            admin_target = (self.admin_host, self.admin_port)
            if target == admin_target:
                return ListenerTransaction(self, config, "reuse_admin")
            if (self.mimic_site is not None and
                    target == (self.mimic_host, self.mimic_port)):
                return ListenerTransaction(self, config, "same")
            try:
                runner, site = await self._bind_mimic(config.host, config.port)
            except OSError as exc:
                message = f"模仿端口 {config.host}:{config.port} 绑定失败: {exc}"
                if self.mimic_site is not None:
                    message += f"；继续保留原监听 {self.mimic_host}:{self.mimic_port}"
                else:
                    message += "；管理端不受影响"
                logger.error("%s", message)
                raise GatewayError(409, message, "mimic_port_unavailable") from exc
            return ListenerTransaction(self, config, "new", runner, site)

    async def commit(self, txn: ListenerTransaction) -> None:
        """新上游已生效后切换监听；旧监听清理失败不影响新服务。"""
        async with self._lock:
            old_site, old_runner = self.mimic_site, self.mimic_runner
            old_was_admin = old_site is not None and old_site is self.admin_site
            if txn.kind == "new":
                self.runners.append(txn.runner)
                self.mimic_runner, self.mimic_site = txn.runner, txn.site
                self.mimic_host, self.mimic_port = txn.config.host, txn.config.port
                if old_was_admin:
                    self.admin_runner.app[SITE_STATE_KEY]["mode"] = "admin"
                if old_site is not None and not old_was_admin:
                    await self._retire(old_site, old_runner)
            elif txn.kind == "reuse_admin":
                self.admin_runner.app[SITE_STATE_KEY]["mode"] = "combined"
                self.mimic_runner, self.mimic_site = self.admin_runner, self.admin_site
                self.mimic_host, self.mimic_port = self.admin_host, self.admin_port
                if old_site is not None and not old_was_admin:
                    await self._retire(old_site, old_runner)
            else:  # 端口未变化，只同步画像和状态。
                if self.mimic_site is self.admin_site:
                    self.admin_runner.app[SITE_STATE_KEY]["mode"] = "combined"
                elif self.mimic_site is not None:
                    self.admin_runner.app[SITE_STATE_KEY]["mode"] = "admin"
                self.mimic_host, self.mimic_port = txn.config.host, txn.config.port
            self._set_status(True, self.mimic_host, self.mimic_port, None)

    async def rollback(self, txn: ListenerTransaction) -> None:
        """丢弃预绑定监听，旧监听、旧画像和旧配置保持原样。"""
        async with self._lock:
            if txn.kind == "new":
                await self._retire(txn.site, txn.runner)

    async def _retire(self, site, runner) -> None:
        if site is not None:
            try:
                await site.stop()
            except Exception:
                logger.warning("停止旧模仿监听失败", exc_info=True)
        if runner is not None and runner is not self.admin_runner:
            try:
                await runner.cleanup()
            except Exception:
                logger.warning("清理旧模仿监听 runner 失败", exc_info=True)
            if runner in self.runners:
                self.runners.remove(runner)

    async def close(self) -> None:
        async with self._lock:
            sites = []
            for site in (self.mimic_site, self.admin_site):
                if site is not None and site not in sites:
                    sites.append(site)
            for site in sites:
                try:
                    await site.stop()
                except Exception:
                    logger.warning("停止监听失败", exc_info=True)
            for runner in list(self.runners):
                try:
                    await runner.cleanup()
                except Exception:
                    logger.warning("清理监听 runner 失败", exc_info=True)
            self.runners.clear()
            self.mimic_site = None
            self.mimic_runner = None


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


_ADMIN_PATH_PREFIXES = (
    "/ui", "/favicon.svg", "/api/config", "/api/usage", "/api/providers",
    "/api/workbuddy", "/api/test",
)
_MIMIC_ONLY_PATHS = {
    "/health", "/v1/chat/completions", "/api/version", "/api/tags",
    "/api/chat", "/api/v1/models",
}


def _path_has_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


@web.middleware
async def _site_gate_middleware(req: web.Request, handler):
    """按站点角色开放接口；合并/拆分监听时无需重建应用。"""
    mode = req.app.get(SITE_STATE_KEY, {"mode": "combined"})["mode"]
    if mode == "combined":
        return await handler(req)
    path = req.path
    # 根路径由分发 handler 按角色返回 Ollama 探针或管理页跳转；
    # 模型列表是管理页「查看当前模型」与模仿端共用的只读接口。
    if path == "/" or (req.method == "GET" and
                       (path == "/v1/models" or path.startswith("/v1/models/"))):
        return await handler(req)
    if mode == "admin" and path in _MIMIC_ONLY_PATHS:
        raise web.HTTPNotFound()
    if mode == "mimic" and any(_path_has_prefix(path, prefix)
                               for prefix in _ADMIN_PATH_PREFIXES):
        raise web.HTTPNotFound()
    return await handler(req)


def _base_app(gateway: Gateway, site_mode: str | None = None) -> web.Application:
    middlewares = [_error_middleware()]
    if site_mode is not None:
        middlewares.append(_site_gate_middleware)
    app = web.Application(middlewares=middlewares,
                          client_max_size=16 * 1024 * 1024)
    app["gateway"] = gateway
    if site_mode is not None:
        app[SITE_STATE_KEY] = {"mode": site_mode}
    return app


def _register_api_routes(app: web.Application, gateway: Gateway,
                         include_root: bool = True) -> None:
    """客户端看到的模仿接口（OpenAI / Ollama / LM Studio）。"""
    app.router.add_get("/health", gateway.health)
    app.router.add_post("/v1/chat/completions", gateway.chat_completions)
    app.router.add_get("/v1/models", gateway.models)
    app.router.add_get("/v1/models/{model_id}", gateway.model)

    # Ollama 原生端点（任何画像下都可用，方便客户端直接用 Ollama 模式接入）
    if include_root:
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


def create_runtime_app(gateway: Gateway, site_mode: str) -> web.Application:
    """运行时站点应用：角色可变，支持合并端口与独立端口之间热切换。"""
    app = _base_app(gateway, site_mode=site_mode)
    _register_api_routes(app, gateway, include_root=False)
    _register_admin_routes(app, gateway)

    async def root(req: web.Request) -> web.Response:
        if "mimic" in req.app[SITE_STATE_KEY]["mode"]:
            return await gateway.ollama_root(req)
        raise web.HTTPFound("/ui/")

    app.router.add_get("/", root)
    return app


def create_app(config: Config | None = None,
               db_path: str | None = None) -> web.Application:
    """完整单端口应用（测试与兼容入口）。"""
    gateway = create_gateway(config, db_path)
    app = create_combined_app(gateway)
    app.on_startup.append(gateway.start)
    app.on_cleanup.append(gateway.close)
    return app
