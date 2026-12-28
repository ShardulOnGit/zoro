"""Entry point: ``python -m zoro_brain`` starts the brain API on 127.0.0.1:7790.

With ``--voice`` the process also listens on the microphone: spoken commands become
tasks and approval questions can be answered by voice (``python -m zoro_brain.voice``
runs the voice loop on its own against an already running brain).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys

import uvicorn

from .app import create_app
from .config import Settings
from .voice import VoiceError, build_voice_loop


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
    parser.add_argument(
        "--voice",
        action="store_true",
        help="also listen on the microphone: spoken commands become tasks and approvals can be answered by voice "
        "(needs OPENAI_API_KEY and the optional sounddevice package)",
    )
    parser.add_argument(
        "--wake",
        default="zoro",
        help="wake word for --voice (default 'zoro'; pass an empty string to accept any speech as a command)",
    )
    parser.add_argument(
        "--voice-once",
        action="store_true",
        help="with --voice: handle one spoken command (including its approval) and exit",
    )
    return parser


def _local_url(host: str, port: int) -> str:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{connect_host}:{port}"


async def _serve_with_voice(
    app, settings: Settings, *, wake: str | None, once: bool
) -> int:
    """Run the HTTP API and the microphone voice loop in one process."""
    if not settings.openai_api_key:
        print(
            "--voice needs OPENAI_API_KEY (speech-to-text, automatic success criteria and the planner). "
            "Set it, or start the API without --voice.",
            file=sys.stderr,
        )
        return 2
    server = uvicorn.Server(
        uvicorn.Config(app, host=settings.host, port=settings.port, log_level="info")
    )
    serve_task = asyncio.create_task(server.serve())
    voice_loop = None
    try:
        while not server.started and not serve_task.done():
            await asyncio.sleep(0.05)
        if not server.started:
            with contextlib.suppress(Exception):
                await serve_task
            return 1
        voice_loop = build_voice_loop(
            brain_url=_local_url(settings.host, settings.port),
            companion_url=settings.companion_url or "",
            wake=wake,
            once=once,
            printer=lambda message: print(message, flush=True),
        )
        print(
            "Zoro voice ready. "
            + (
                f'Wake word: "{wake}" - say e.g. "{wake}, create notes.txt with hello".'
                if wake
                else "Every utterance is a command."
            )
            + " Ctrl+C to stop.",
            flush=True,
        )
        try:
            return await voice_loop.run()
        except VoiceError as exc:
            print(f"Voice error: {exc.message}", file=sys.stderr)
            return 2
        finally:
            await voice_loop.aclose()
    finally:
        server.should_exit = True
        if not serve_task.done():
            await asyncio.wait({serve_task}, timeout=5.0)
        if not serve_task.done():
            serve_task.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await serve_task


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
    if args.voice:
        wake = (args.wake or "").strip() or None
        try:
            return asyncio.run(
                _serve_with_voice(app, settings, wake=wake, once=args.voice_once)
            )
        except KeyboardInterrupt:
            return 0
    uvicorn.run(app, host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
