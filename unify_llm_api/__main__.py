"""命令行入口：python -m unify_llm_api"""

from __future__ import annotations

import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web

from .config import load_stored_config
from .profiles import get_profile
from .server import (create_admin_app, create_combined_app, create_gateway,
                     create_mimic_app)

LOG_PATH = Path("logs/gateway.log")
LOG_MAX_BYTES = 5 * 1024 * 1024  # 单文件 5 MB，超过后轮转
LOG_BACKUPS = 3
logger = logging.getLogger("unify_llm_api")


def _setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, stream_handler])


async def _start_sites(config, db_path: str | None, admin_port: int):
    """启动管理端与模仿端；模仿端口被占用时管理端仍保持运行。

    返回 (gateway, runners, admin_site, mimic_site)；mimic_site 为 None
    表示模仿端口绑定失败，但管理端已经可用。
    """
    gateway = create_gateway(config, db_path)
    await gateway.start(None)
    runners: list[web.AppRunner] = []
    try:
        if admin_port == config.port:
            # 同一端口时合并为一个应用，避免重复绑定。
            runner = web.AppRunner(create_combined_app(gateway))
            await runner.setup()
            runners.append(runner)
            admin_site = web.TCPSite(runner, config.host, config.port)
            await admin_site.start()
            gateway.mimic_listening = True
            logger.info("网关与管理界面已启动: http://%s:%s/ui/",
                        config.host, config.port)
            return gateway, runners, admin_site, admin_site

        # 先启动管理端，确保模仿端口被占用时仍可观察与配置。
        admin_runner = web.AppRunner(create_admin_app(gateway))
        await admin_runner.setup()
        runners.append(admin_runner)
        admin_site = web.TCPSite(admin_runner, config.host, admin_port)
        await admin_site.start()
        logger.info("管理界面已启动: http://%s:%s/ui/",
                    config.host, admin_port)

        mimic_runner = web.AppRunner(create_mimic_app(gateway))
        await mimic_runner.setup()
        runners.append(mimic_runner)
        try:
            mimic_site = web.TCPSite(mimic_runner, config.host, config.port)
            await mimic_site.start()
        except OSError as exc:
            gateway.mimic_listening = False
            gateway.mimic_error = str(exc)
            logger.error(
                "模仿端口 %s:%s 绑定失败: %s；管理界面仍可用: http://%s:%s/ui/",
                config.host, config.port, exc, config.host, admin_port,
            )
            return gateway, runners, admin_site, None
        gateway.mimic_listening = True
        logger.info("网关已启动: http://%s:%s (mimic=%s)",
                    config.host, config.port, config.mimic)
        return gateway, runners, admin_site, mimic_site
    except Exception:
        await gateway.close(None)
        for runner in runners:
            await runner.cleanup()
        raise


async def _serve(config, db_path: str | None, admin_port: int) -> None:
    gateway, runners, _admin_site, _mimic_site = await _start_sites(
        config, db_path, admin_port)
    try:
        await asyncio.Event().wait()
    finally:
        await gateway.close(None)
        for runner in runners:
            await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="统一大语言模型 API 协议转换网关")
    parser.add_argument("--db", help="SQLite 数据库路径（默认 providers_configuration.db）")
    parser.add_argument("--config", help="旧版 config.json 路径，仅首次迁移使用")
    parser.add_argument("--mimic", choices=("vllm", "ollama", "lmstudio"),
                        help="对外模仿的服务；未指定 --port 时自动使用该服务的默认端口")
    parser.add_argument("--host", help="监听地址，覆盖数据库配置")
    parser.add_argument("--port", type=int, help="模仿接口监听端口，覆盖数据库配置")
    parser.add_argument("--admin-port", type=int,
                        help="管理界面监听端口（默认 2766，与模仿端口独立）")
    args = parser.parse_args()

    _setup_logging()
    config = load_stored_config(args.db, args.config)
    if args.mimic:
        config.mimic = args.mimic
        if args.port is None:
            config.port = get_profile(args.mimic).default_port
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port
    admin_port = args.admin_port or config.admin_port
    if not 1 <= admin_port < 65536:
        parser.error("--admin-port 必须是 1-65535 的整数")

    try:
        asyncio.run(_serve(config, args.db, admin_port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()