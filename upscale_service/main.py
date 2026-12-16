"""CLI entrypoint for the standalone SeedVR2 upscale service."""
from __future__ import annotations

import argparse
import logging

import uvicorn

from .app import create_upscale_app
from .config import load_upscale_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_upscale_settings()
    parser = argparse.ArgumentParser(description="Flow Canvas Standalone Upscale Service (SeedVR2)")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()
    settings.host = args.host
    settings.port = args.port
    app = create_upscale_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
