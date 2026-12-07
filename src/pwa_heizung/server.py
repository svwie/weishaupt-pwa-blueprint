"""Entrypoint for the Weishaupt Smart Heating PWA & Collector Daemon."""
from __future__ import annotations

import logging
import sys
from aiohttp import web

from .app import create_app
from .config import AppConfig


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
        stream=sys.stdout,
    )
    cfg = AppConfig.from_env()
    app = create_app(cfg)
    web.run_app(app, host=cfg.host, port=cfg.port, access_log=None)


if __name__ == "__main__":
    main()

