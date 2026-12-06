"""命令行入口：python -m unify_llm_api"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web

from .config import load_stored_config
from .profiles import get_profile
from .server import create_app

LOG_PATH = Path("logs/gateway.log")
LOG_MAX_BYTES = 5 * 1024 * 1024  # 单文件 5 MB，超过后轮转
LOG_BACKUPS = 3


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


def main() -> None:
    parser = argparse.ArgumentParser(description="统一大语言模型 API 协议转换网关")
    parser.add_argument("--db", help="SQLite 数据库路径（默认 providers_configuration.db）")
    parser.add_argument("--config", help="旧版 config.json 路径，仅首次迁移使用")
    parser.add_argument("--mimic", choices=("vllm", "ollama", "lmstudio"),
                        help="对外模仿的服务；未指定 --port 时自动使用该服务的默认端口")
    parser.add_argument("--host", help="监听地址，覆盖数据库配置")
    parser.add_argument("--port", type=int, help="监听端口，覆盖数据库配置")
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

    web.run_app(create_app(config, args.db), host=config.host, port=config.port)


if __name__ == "__main__":
    main()
