"""Gemini voice layer: speech-to-text and criteria suggestions over chat/completions.

Gemini's OpenAI compatibility layer supports ``chat.completions`` with an ``input_audio``
content part, but NOT ``audio.transcriptions`` or the Responses API. The classes here
mirror :class:`zoro_brain.voice.OpenAITranscriber` and
:class:`zoro_brain.voice.OpenAICriteriaSuggester` so Zoro can run voice on a Gemini API
key with no changes to the rest of the pipeline.

``client`` is an ``openai.AsyncOpenAI`` instance whose ``base_url`` points at
``https://generativelanguage.googleapis.com/v1beta/openai/``.

Usage::

    from openai import AsyncOpenAI
    from zoro_brain.gemini_voice import GeminiTranscriber, GeminiCriteriaSuggester

    client = AsyncOpenAI(
        api_key="GEMINI_API_KEY",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    transcriber = GeminiTranscriber(client, model="gemini-2.5-flash")
    suggester = GeminiCriteriaSuggester(client, model="gemini-2.5-flash")
"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Any

from .models import Criterion
from .voice import (
    DEFAULT_STT_MODEL,
    _CRITERIA_INSTRUCTIONS,
    VoiceError,
    parse_criteria_payload,
)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _chat_text(response: Any) -> str:
    """Extract assistant text from a chat completion result (object or plain dict)."""
    choices = _field(response, "choices") or []
    if not choices:
        return ""
    choice = choices[0]
    message = _field(choice, "message", {})
    content = _field(message, "content", None)
    if isinstance(content, str):
        return content
    return ""


def _strip_fences(text: str) -> str:
    """Remove surrounding markdown code fences (```json ... ```) from model output."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped[3:]
    if body[:4].lower() == "json":
        body = body[4:]
    if body.endswith("```"):
        body = body[:-3]
    return body.strip()


class GeminiTranscriber:
    """Speech-to-text through Gemini's chat.completions input_audio support."""

    def __init__(
        self,
        client: Any,
        *,
        model: str = DEFAULT_STT_MODEL,
        language: str | None = None,
        prompt: str | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._client = client
        self.model = model
        self.language = language
        self.prompt = prompt
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _instruction(language: str | None, prompt: str | None) -> str:
        parts = [
            "Transcribe the attached audio verbatim. "
            "Output ONLY the transcript text, with no commentary, "
            "no quotes and no formatting."
        ]
        if language:
            parts.append(
                f"The audio is spoken in {language}; transcribe it in {language}."
            )
        if prompt:
            parts.append(f"Expected vocabulary hint: {prompt}")
        return " ".join(parts)

    async def transcribe(
        self, wav: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> str:
        chosen_language = language or self.language
        chosen_prompt = prompt or self.prompt
        content: list[dict[str, Any]] = [
            {"type": "text", "text": self._instruction(chosen_language, chosen_prompt)},
            {
                "type": "input_audio",
                "input_audio": {
                    "data": base64.b64encode(wav).decode("ascii"),
                    "format": "wav",
                },
            },
        ]
        messages = [{"role": "user", "content": content}]
        try:
            response = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self.model, messages=messages
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise VoiceError(
                504,
                "transcription_failed",
                f"Speech-to-text timed out after {self.timeout_seconds:g}s.",
            ) from exc
        except VoiceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise VoiceError(
                502,
                "transcription_failed",
                f"Speech-to-text failed: {type(exc).__name__}: {exc}",
            ) from exc
        text = " ".join(_chat_text(response).split())
        if not text:
            raise VoiceError(
                502, "empty_transcript", "No speech was recognized in the audio."
            )
        return text

    async def aclose(self) -> None:
        return None


class GeminiCriteriaSuggester:
    """Ask a Gemini model for independently checkable file criteria for a spoken goal."""

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        workspace: str | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        self._client = client
        self.model = model
        self.workspace = workspace
        self.timeout_seconds = timeout_seconds

    async def suggest(self, goal: str) -> list[Criterion]:
        workspace = self.workspace or os.getcwd()
        messages = [
            {
                "role": "system",
                "content": _CRITERIA_INSTRUCTIONS.format(workspace=workspace),
            },
            {
                "role": "user",
                "content": (
                    f"Goal: {goal}\n\nRespond with ONLY a JSON object of the form "
                    '{"criteria": [...]} where each item has type, path, text. '
                    "No markdown, no code fences."
                ),
            },
        ]
        try:
            response = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    response_format={"type": "json_object"},
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"criteria suggestion timed out after {self.timeout_seconds:g}s"
            ) from exc
        return parse_criteria_payload(_strip_fences(_chat_text(response)))

    async def aclose(self) -> None:
        return None
