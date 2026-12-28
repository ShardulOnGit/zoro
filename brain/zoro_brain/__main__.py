"""Entry point: ``python -m zoro_brain`` starts the brain API on 127.0.0.1:7790."""

from __future__ import annotations

import argparse
import sys

import uvicorn

from .app import create_app
from .config import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zoro-brain",
        description="Zoro Brain - streaming desktop-agent orchestrator (perceive, plan, gate, act, verify).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="bind address (default 127.0.0.1, or ZORO_BRAIN_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="bind port (default 7790, or ZORO_BRAIN_PORT)",
    )
    parser.add_argument(
        "--companion",
        default=None,
        help="companion base URL for pet reactions (default http://127.0.0.1:7788; pass an empty string to disable)",
    )
    parser.add_argument(
        "--no-pet", action="store_true", help="do not talk to the pet companion at all"
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="workspace root checked by live file criteria (default: current directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    if args.no_pet:
        settings.companion_url = ""
    elif args.companion is not None:
        settings.companion_url = args.companion
    if args.workspace:
        settings.workspace = args.workspace
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
