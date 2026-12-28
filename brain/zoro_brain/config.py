"""Runtime configuration for Zoro Brain. Everything can be overridden with env vars."""

from __future__ import annotations

import os
from dataclasses import dataclass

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
        )
