"""Entry point: ``python -m zoro_brain`` starts the brain API on 127.0.0.1:7790.

With ``--voice`` the process also listens on the microphone: spoken commands become
tasks and approval questions can be answered by voice (``python -m zoro_brain.voice``
runs the voice loop on its own against an already running brain).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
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
    parser.add_argument(
        "--say/--no-say",
        action="store_true",
        default=True,
        help="with --voice: speak aloud with the local Windows SAPI voice (default on; no API key needed)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="with --voice: hear the wake word with Windows local speech recognition (no STT API key)",
    )
    parser.add_argument(
        "--ptt",
        action="store_true",
        help="with --voice: push-to-talk (press Enter/Space to speak one command) instead of always-on wake word",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow binding a non-loopback address (requires ZORO_AUTH_TOKEN; off by default)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="log level for the brain (default INFO, or ZORO_LOG_LEVEL)",
    )
    return parser


def _local_url(host: str, port: int) -> str:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{connect_host}:{port}"


async def _serve_with_voice(
    app,
    settings: Settings,
    *,
    wake: str | None,
    once: bool,
    say: bool,
    offline: bool,
    ptt: bool,
) -> int:
    """Run the HTTP API and the microphone voice loop in one process."""
    has_openai = bool(settings.openai_api_key)
    if not has_openai and settings.data_dir:
        from .connections import ConnectionStore, ConnectionStoreError

        try:
            has_openai = ConnectionStore(settings.data_dir).credentials().available
        except ConnectionStoreError:
            has_openai = False
    # In offline mode the wake word is heard locally (no STT key). A planner
    # connection is still needed for real tasks, but task-creation failures are
    # reported gracefully by the loop, so we do not hard-gate here.
    if not has_openai and not offline:
        print(
            "--voice needs an OpenAI connection (speech-to-text, automatic success criteria and the planner). "
            "Add one in Connections, set OPENAI_API_KEY, run with --offline for local speech "
            "recognition, or start the API without --voice.",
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
            say=say,
            offline=offline,
            ptt=ptt,
            printer=lambda message: print(message, flush=True),
        )
        if ptt:
            mode = "Push-to-talk: press Enter or Space to speak one command."
        elif offline:
            mode = (
                f'Offline wake word: say "{wake or "zoro"}, create notes.txt with hello".'
                if wake
                else "Offline: every utterance is a command."
            )
        else:
            mode = (
                f'Wake word: "{wake}" - say e.g. "{wake}, create notes.txt with hello".'
                if wake
                else "Every utterance is a command."
            )
        hearing = "local speech (offline)" if offline else "brain STT"
        print(
            f"Zoro voice ready. Hearing: {hearing}. {mode} Ctrl+C to stop.",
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
    if not settings.data_dir:
        from .connections import default_data_dir

        settings.data_dir = str(default_data_dir())
    from .logging_setup import configure_logging

    log_level = args.log_level or os.environ.get("ZORO_LOG_LEVEL") or "INFO"
    log_path = configure_logging(settings.data_dir, level=log_level)
    if log_path is not None:
        print(f"Zoro brain logging to {log_path}", file=sys.stderr)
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
    if args.allow_remote:
        settings.allow_remote = True
    if (
        settings.host not in ("127.0.0.1", "localhost", "::1")
        and not settings.allow_remote
    ):
        print(
            f"Refusing to bind {settings.host!r}: Zoro Brain only listens on loopback by default. "
            "Pass --allow-remote together with ZORO_AUTH_TOKEN to expose it deliberately.",
            file=sys.stderr,
        )
        return 2
    if not settings.auth_token:
        if settings.allow_remote:
            print(
                "ZORO_AUTH_TOKEN is required when remote access is enabled.",
                file=sys.stderr,
            )
            return 2
        print(
            "Warning: ZORO_AUTH_TOKEN is not set; the local API accepts unauthenticated "
            "loopback requests (dev mode). The Zoro launcher always sets a token.",
            file=sys.stderr,
        )
    app = create_app(settings)
    if args.voice:
        wake = (args.wake or "").strip() or None
        try:
            return asyncio.run(
                _serve_with_voice(
                    app,
                    settings,
                    wake=wake,
                    once=args.voice_once,
                    say=args.say,
                    offline=args.offline,
                    ptt=args.ptt,
                )
            )
        except KeyboardInterrupt:
            return 0
    uvicorn.run(app, host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
