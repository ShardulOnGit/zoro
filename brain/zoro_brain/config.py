"""Runtime configuration for Zoro Brain. Everything can be overridden with env vars."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7790
DEFAULT_MODEL = "gpt-6.1-terra"
DEFAULT_COMPANION_URL = "http://127.0.0.1:7788"
DEFAULT_STT_MODEL = "gpt-4o-transcribe"


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _env_optional(name: str) -> str | None:
    value = (os.environ.get(name) or "").strip()
    return value or None


def _env_float(name: str, default: float) -> float:
    raw = _env_optional(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    """Process-wide settings. Tests construct this directly; production uses `from_env`."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    companion_url: str | None = DEFAULT_COMPANION_URL
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    model: str = DEFAULT_MODEL
    # auto: use `sim` when the task supplies a sim plane, otherwise `openai` when a key is set.
    default_planner: str = "auto"
    # auto: `sim` for the sim planner, `live` for the OpenAI planner.
    default_desktop: str = "auto"
    # Upper bound for a single planner call (seconds), so a hung model call cannot stall a task.
    planner_timeout_seconds: float = 120.0
    # How many failed verifications of a completion claim are tolerated before the task ends
    # `unverified`. With the default of 2 the planner gets up to 3 claims in total.
    max_verify_retries: int = 2
    # Maximum number of events kept per session for WebSocket replay.
    event_history_limit: int = 4000
    # Workspace root used by the live desktop verifier for relative file criteria.
    workspace: str | None = None
    # Speech-to-text model used by the voice layer (OpenAI Audio Transcriptions API).
    stt_model: str = DEFAULT_STT_MODEL
    # Optional ISO-639-1 hint for speech-to-text (e.g. "en"); None lets the model auto-detect.
    stt_language: str | None = None
    # Shared secret required as `Authorization: Bearer <token>` on every HTTP/WS request.
    # None disables token auth (dev mode); the launcher always generates and passes one.
    auth_token: str | None = None
    # Explicit opt-in for non-loopback Host headers / remote binding. Loopback only by default.
    allow_remote: bool = False
    # Live-desktop tasks run one at a time (single mouse/keyboard/screen); extra live tasks
    # wait in a FIFO queue of at most this many entries.
    max_queued_tasks: int = 8
    # Sliding-window limits (per process) for task creation and voice uploads.
    tasks_per_minute: int = 120
    voice_per_minute: int = 60
    # Maximum tasks accepted per UTC day (cost guard against runaway loops).
    daily_task_limit: int = 500
    # Maximum accepted raw audio upload in bytes (enforced while streaming the body).
    max_audio_upload_bytes: int = 10 * 1024 * 1024
    # Directory holding connections.json / secrets.dat (the DPAPI credential vault) and
    # the SQLite journal/routines database. None disables them (env vars only); the
    # server entry point defaults it to %APPDATA%\Zoro.
    data_dir: str | None = None
    # How often the routine scheduler polls for due routines (seconds).
    routine_poll_seconds: float = 15.0
    # MCP servers whose tools are offered to the OpenAI planner. Each entry is a dict:
    # {"name": str, "command": str, "args": [str], "env": {str: str}}. Parsed from the
    # ZORO_MCP_SERVERS env var (a JSON array); see zoro_brain.mcp.McpServerSpec.
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Settings":
        port = int(_env_float("ZORO_BRAIN_PORT", float(DEFAULT_PORT)))
        if "ZORO_COMPANION_URL" in os.environ:
            # An explicit value wins; an empty string disables pet reactions.
            companion_url = os.environ["ZORO_COMPANION_URL"].strip()
        elif os.environ.get("ZORO_NO_PET") == "1":
            # ZORO_NO_PET=1 also disables pet reactions.
            companion_url = ""
        else:
            companion_url = DEFAULT_COMPANION_URL
        return cls(
            host=_env("ZORO_BRAIN_HOST", DEFAULT_HOST),
            port=port,
            companion_url=companion_url,
            openai_api_key=_env_optional("OPENAI_API_KEY"),
            openai_base_url=_env_optional("OPENAI_BASE_URL"),
            model=_env("ZORO_MODEL", DEFAULT_MODEL),
            default_planner=_env("ZORO_PLANNER", "auto"),
            default_desktop=_env("ZORO_DESKTOP", "auto"),
            planner_timeout_seconds=_env_float("ZORO_PLANNER_TIMEOUT", 120.0),
            max_verify_retries=int(_env_float("ZORO_MAX_VERIFY_RETRIES", 2.0)),
            event_history_limit=int(_env_float("ZORO_EVENT_HISTORY", 4000.0)),
            workspace=_env_optional("ZORO_WORKSPACE"),
            stt_model=_env("ZORO_STT_MODEL", DEFAULT_STT_MODEL),
            stt_language=_env_optional("ZORO_STT_LANGUAGE"),
            auth_token=_env_optional("ZORO_AUTH_TOKEN"),
            allow_remote=(_env("ZORO_ALLOW_REMOTE", "0") in ("1", "true", "yes")),
            max_queued_tasks=int(_env_float("ZORO_MAX_QUEUED_TASKS", 8.0)),
            tasks_per_minute=int(_env_float("ZORO_TASKS_PER_MINUTE", 120.0)),
            voice_per_minute=int(_env_float("ZORO_VOICE_PER_MINUTE", 60.0)),
            daily_task_limit=int(_env_float("ZORO_DAILY_TASK_LIMIT", 500.0)),
            max_audio_upload_bytes=int(
                _env_float("ZORO_MAX_AUDIO_UPLOAD_BYTES", float(10 * 1024 * 1024))
            ),
            data_dir=_env_optional("ZORO_DATA_DIR"),
            routine_poll_seconds=_env_float("ZORO_ROUTINE_POLL_SECONDS", 15.0),
            mcp_servers=_parse_mcp_servers(_env_optional("ZORO_MCP_SERVERS")),
        )


def _parse_mcp_servers(raw: str | None) -> list[dict[str, Any]]:
    """Parse the ZORO_MCP_SERVERS JSON array; invalid entries are skipped."""
    import json

    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]
