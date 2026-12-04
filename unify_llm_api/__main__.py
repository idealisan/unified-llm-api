"""命令行入口：python -m unify_llm_api"""

from __future__ import annotations

import argparse
import logging

from aiohttp import web

from .config import load_config
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="统一大语言模型 API 协议转换网关")
    parser.add_argument("--config", help="配置文件路径（默认 config.json）")
    parser.add_argument("--host", help="监听地址，覆盖配置文件")
    parser.add_argument("--port", type=int, help="监听端口，覆盖配置文件")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config(args.config)
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port

    web.run_app(create_app(config, args.config), host=config.host, port=config.port)


if __name__ == "__main__":
    main()
