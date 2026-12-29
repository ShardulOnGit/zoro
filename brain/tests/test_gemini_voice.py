"""Gemini voice tests using a fake chat/completions client (no network, no key)."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from zoro_brain.config import Settings
from zoro_brain.connections import OpenAICredentials
from zoro_brain.gemini_voice import GeminiCriteriaSuggester, GeminiTranscriber
from zoro_brain.models import Criterion
from zoro_brain.voice import VoiceError, effective_stt_model


# ---- fake OpenAI-compatible chat client (Gemini surface) --------------------------


def chat_resp(message: dict) -> dict:
    """Wrap a message dict in a chat completion response envelope."""
    return {
        "id": "chatcmpl_fake",
        "model": "gemini-fake",
        "choices": [{"index": 0, "message": message}],
    }


def text_resp(text: str | None) -> dict:
    """A chat completion whose assistant message carries plain text content."""
    return chat_resp({"role": "assistant", "content": text})


class FakeCompletions:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("fake chat completions script was exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeChat:
    def __init__(self, completions: FakeCompletions) -> None:
        self.completions = completions


class FakeClient:
    def __init__(self, script: list) -> None:
        self._completions = FakeCompletions(script)
        self.chat = FakeChat(self._completions)


# ---- helpers -----------------------------------------------------------------------


def _user_content(call: dict) -> Any:
    messages = call["messages"]
    assert messages[0]["role"] == "user"
    return messages[0]["content"]


# ---- GeminiTranscriber --------------------------------------------------------------


def test_transcriber_returns_transcript_and_sends_input_audio() -> None:
    wav = b"RIFFfake-wav-bytes"
    client = FakeClient([text_resp("  create notes dot txt  ")])
    transcriber = GeminiTranscriber(client, model="gemini-fake")

    text = asyncio.run(transcriber.transcribe(wav))

    assert text == "create notes dot txt"
    call = client._completions.calls[0]
    assert call["model"] == "gemini-fake"
    content = _user_content(call)
    assert isinstance(content, list)
    text_parts = [p for p in content if p.get("type") == "text"]
    audio_parts = [p for p in content if p.get("type") == "input_audio"]
    assert len(text_parts) == 1
    assert len(audio_parts) == 1
    assert audio_parts[0]["input_audio"]["format"] == "wav"
    assert audio_parts[0]["input_audio"]["data"] == base64.b64encode(wav).decode(
        "ascii"
    )


def test_transcriber_language_and_prompt_overrides_in_instruction() -> None:
    client = FakeClient([text_resp("ok")])
    transcriber = GeminiTranscriber(
        client, model="gemini-fake", language="en", prompt="Zoro desktop"
    )

    asyncio.run(transcriber.transcribe(b"wav", language="fr", prompt="notes.txt"))

    content = _user_content(client._completions.calls[0])
    instruction = next(p for p in content if p.get("type") == "text")["text"]
    assert "fr" in instruction
    assert "notes.txt" in instruction
    # The instance defaults must NOT win over per-call overrides.
    assert "spoken in fr" in instruction
    assert "spoken in en" not in instruction
    assert "Zoro desktop" not in instruction


def test_transcriber_timeout_raises_voice_error() -> None:
    client = FakeClient([])

    async def slow_create(**kwargs):
        raise asyncio.TimeoutError()

    client._completions.create = slow_create  # type: ignore[method-assign]
    transcriber = GeminiTranscriber(client, model="gemini-fake", timeout_seconds=30.0)

    try:
        asyncio.run(transcriber.transcribe(b"wav"))
        assert False, "expected VoiceError"
    except VoiceError as exc:
        assert exc.status == 504
        assert exc.error == "transcription_failed"
        assert "30s" in exc.message


def test_transcriber_empty_content_raises_voice_error() -> None:
    client = FakeClient([text_resp(None), text_resp("   ")])
    transcriber = GeminiTranscriber(client, model="gemini-fake")

    for _ in range(2):
        try:
            asyncio.run(transcriber.transcribe(b"wav"))
            assert False, "expected VoiceError"
        except VoiceError as exc:
            assert exc.status == 502
            assert exc.error == "empty_transcript"


def test_transcriber_reraises_existing_voice_error() -> None:
    original = VoiceError(400, "invalid_audio", "bad wav")
    client = FakeClient([original])
    transcriber = GeminiTranscriber(client, model="gemini-fake")

    try:
        asyncio.run(transcriber.transcribe(b"wav"))
        assert False, "expected VoiceError"
    except VoiceError as exc:
        assert exc is original


def test_transcriber_generic_failure_raises_voice_error() -> None:
    client = FakeClient([])

    async def failing_create(**kwargs):
        raise RuntimeError("network down")

    client._completions.create = failing_create  # type: ignore[method-assign]
    transcriber = GeminiTranscriber(client, model="gemini-fake")

    try:
        asyncio.run(transcriber.transcribe(b"wav"))
        assert False, "expected VoiceError"
    except VoiceError as exc:
        assert exc.status == 502
        assert exc.error == "transcription_failed"
        assert "network down" in exc.message


def test_transcriber_aclose_returns_none() -> None:
    transcriber = GeminiTranscriber(FakeClient([]), model="gemini-fake")
    assert asyncio.run(transcriber.aclose()) is None


# ---- GeminiCriteriaSuggester ---------------------------------------------------------


def test_suggester_parses_criteria_and_sends_json_response_format() -> None:
    payload = json.dumps(
        {
            "criteria": [
                {"type": "file_contains", "path": "notes.txt", "text": "hello"},
                {"type": "file_exists", "path": "report.txt", "text": ""},
            ]
        }
    )
    client = FakeClient([text_resp(payload)])
    suggester = GeminiCriteriaSuggester(
        client, model="gemini-fake", workspace=r"C:\ws\demo"
    )

    criteria = asyncio.run(suggester.suggest("Create notes.txt with hello"))

    assert criteria == [
        Criterion(type="file_contains", path="notes.txt", text="hello"),
        Criterion(type="file_exists", path="report.txt"),
    ]
    call = client._completions.calls[0]
    assert call["model"] == "gemini-fake"
    assert call["response_format"] == {"type": "json_object"}
    messages = call["messages"]
    assert messages[0]["role"] == "system"
    assert r"C:\ws\demo" in messages[0]["content"]
    assert messages[1]["role"] == "user"
    assert "Goal: Create notes.txt with hello" in messages[1]["content"]


def test_suggester_strips_markdown_fences() -> None:
    payload = '```json\n{"criteria": [{"type": "file_exists", "path": "a.txt", "text": ""}]}\n```'
    client = FakeClient([text_resp(payload)])
    suggester = GeminiCriteriaSuggester(client, model="gemini-fake", workspace=r"C:\ws")

    criteria = asyncio.run(suggester.suggest("Make a file"))

    assert criteria == [Criterion(type="file_exists", path="a.txt")]


def test_suggester_timeout_raises_timeout_error() -> None:
    client = FakeClient([])

    async def slow_create(**kwargs):
        raise asyncio.TimeoutError()

    client._completions.create = slow_create  # type: ignore[method-assign]
    suggester = GeminiCriteriaSuggester(
        client, model="gemini-fake", workspace=r"C:\ws", timeout_seconds=20.0
    )

    try:
        asyncio.run(suggester.suggest("Make a file"))
        assert False, "expected TimeoutError"
    except TimeoutError as exc:
        assert "timed out" in str(exc)


def test_suggester_drops_invalid_criteria() -> None:
    payload = json.dumps(
        {
            "criteria": [
                {"type": "file_exists", "path": "good.txt", "text": ""},
                {"type": "file_exists", "path": r"C:\absolute\evil.txt", "text": ""},
                {"type": "launch_rocket", "path": "x.txt", "text": ""},
                {"type": "file_contains", "path": "no-text.txt", "text": ""},
            ]
        }
    )
    client = FakeClient([text_resp(payload)])
    suggester = GeminiCriteriaSuggester(client, model="gemini-fake", workspace=r"C:\ws")

    criteria = asyncio.run(suggester.suggest("Do things"))

    # Absolute paths, unknown types and empty text for text criteria are dropped.
    assert criteria == [Criterion(type="file_exists", path="good.txt")]


def test_suggester_aclose_returns_none() -> None:
    suggester = GeminiCriteriaSuggester(FakeClient([]), model="gemini-fake")
    assert asyncio.run(suggester.aclose()) is None


# ---- effective_stt_model (health honesty for Gemini) --------------------------------


def test_effective_stt_model_gemini_falls_back_to_planner() -> None:
    # A Gemini connection with the default OpenAI STT model must report the planner
    # model (which accepts audio), never the non-existent gpt-4o-transcribe.
    creds = OpenAICredentials(
        api_key="k",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        planner_model="gemini-2.5-flash",
        stt_model="gpt-4o-transcribe",
    )
    settings = Settings(model="gemini-2.5-flash", stt_model="gpt-4o-transcribe")
    assert effective_stt_model(creds, settings) == "gemini-2.5-flash"


def test_effective_stt_model_gemini_explicit_model_wins() -> None:
    creds = OpenAICredentials(
        api_key="k",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        planner_model="gemini-2.5-flash",
        stt_model="gemini-2.5-pro",
    )
    settings = Settings(model="gemini-2.5-flash")
    assert effective_stt_model(creds, settings) == "gemini-2.5-pro"


def test_effective_stt_model_openai_unchanged() -> None:
    creds = OpenAICredentials(
        api_key="k",
        base_url="https://api.openai.com/v1",
        planner_model="gpt-6.1-terra",
        stt_model="gpt-4o-transcribe",
    )
    settings = Settings(model="gpt-6.1-terra", stt_model="gpt-4o-transcribe")
    assert effective_stt_model(creds, settings) == "gpt-4o-transcribe"


def test_effective_stt_model_gemini_detected_by_model_name() -> None:
    # Even without a Gemini base URL, a gemini* planner model triggers the fallback.
    creds = OpenAICredentials(
        api_key="k",
        base_url=None,
        planner_model="gemini-2.5-flash",
        stt_model="gpt-4o-transcribe",
    )
    settings = Settings(model="gemini-2.5-flash")
    assert effective_stt_model(creds, settings) == "gemini-2.5-flash"
