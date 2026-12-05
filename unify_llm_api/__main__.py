"""命令行入口：python -m unify_llm_api"""

from __future__ import annotations

import argparse
import logging

from aiohttp import web

from .config import load_stored_config
from .profiles import get_profile
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="统一大语言模型 API 协议转换网关")
    parser.add_argument("--db", help="SQLite 数据库路径（默认 providers_configuration.db）")
    parser.add_argument("--config", help="旧版 config.json 路径，仅首次迁移使用")
    parser.add_argument("--mimic", choices=("vllm", "ollama", "lmstudio"),
                        help="对外模仿的服务；未指定 --port 时自动使用该服务的默认端口")
    parser.add_argument("--host", help="监听地址，覆盖数据库配置")
    parser.add_argument("--port", type=int, help="监听端口，覆盖数据库配置")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
