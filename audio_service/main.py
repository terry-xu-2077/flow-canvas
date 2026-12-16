"""Entry point for running the standalone audio service."""
from __future__ import annotations

import argparse

import uvicorn

from .app import create_audio_app
from .config import load_audio_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Flow Canvas Standalone Audio Service")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    settings = load_audio_settings()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port

    app = create_audio_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
