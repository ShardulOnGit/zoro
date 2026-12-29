"""Voice layer for Zoro.

Microphone -> speech-to-text -> task, plus spoken approvals.

- Audio helpers and an energy-based :class:`UtteranceSegmenter` (pure Python, testable).
- :func:`record_utterance` captures one spoken utterance from the microphone using
  ``sounddevice`` (optional dependency: ``pip install sounddevice``).
- :class:`OpenAITranscriber` calls the OpenAI Audio Transcriptions API.
- :class:`OpenAICriteriaSuggester` turns a spoken goal into independently verifiable file
  criteria (the brain never trusts a completion claim without criteria).
- :func:`match_wake` / :func:`parse_reply` are the deterministic language rules for wake
  words and approval answers.
- :class:`VoiceLoop` is the hands-free client: listen, submit the spoken command to the
  brain, follow the task and answer approval prompts by voice. Run it with
  ``python -m zoro_brain.voice`` (or start the brain with ``--voice``).
"""

from __future__ import annotations

import argparse
import array
import asyncio
import contextlib
import inspect
import io
import json
import math
import os
import queue
import re
import sys
import threading
import time
import wave
from typing import Any, Callable, Protocol

from .sapi_tts import Speaker

import httpx

from .config import DEFAULT_COMPANION_URL, DEFAULT_STT_MODEL, Settings
from .connections import OpenAICredentials, is_gemini
from .models import TERMINAL_STATUSES, Criterion

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_VAD_THRESHOLD = 0.02
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_AUDIO_SECONDS = 300.0
MAX_CRITERIA = 8

_AUTO_CRITERION_TYPES = (
    "file_exists",
    "file_absent",
    "file_contains",
    "file_not_contains",
    "file_equals",
)
_TEXT_CRITERION_TYPES = ("file_contains", "file_not_contains", "file_equals")


class VoiceError(Exception):
    """A voice-pipeline error with a stable machine-readable code (rendered as JSON)."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


# ======================================================================================
# Audio helpers
# ======================================================================================


def pcm16_to_wav(
    pcm: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE, channels: int = 1
) -> bytes:
    """Wrap mono signed 16-bit little-endian PCM in a WAV container."""
    if len(pcm) % 2:
        pcm = pcm[:-1]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


def wav_info(data: bytes) -> tuple[int, int, int, int]:
    """Parse WAV bytes. Returns ``(sample_rate, channels, sample_width, frames)``.

    Raises ``ValueError`` for anything that is not a usable RIFF/WAVE file.
    """
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("audio must be a RIFF/WAVE file")
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.getnframes()
    except (wave.Error, EOFError, ValueError) as exc:
        raise ValueError(f"unsupported or corrupt WAV audio: {exc}") from exc
    if channels <= 0 or width <= 0 or rate <= 0:
        raise ValueError("WAV header is missing valid channel / rate information")
    if frames <= 0:
        raise ValueError("WAV file contains no audio frames")
    return rate, channels, width, frames


def validate_audio(data: bytes) -> tuple[int, int, int, int]:
    """Validate an uploaded WAV, raising :class:`VoiceError` on the first problem."""
    if not data:
        raise VoiceError(
            400, "invalid_audio", "Request body is empty; send WAV audio bytes."
        )
    if len(data) > MAX_AUDIO_BYTES:
        raise VoiceError(
            413,
            "audio_too_large",
            f"Audio upload is limited to {MAX_AUDIO_BYTES // (1024 * 1024)} MB.",
        )
    try:
        info = wav_info(data)
    except ValueError as exc:
        raise VoiceError(400, "invalid_audio", str(exc)) from exc
    rate, _channels, _width, frames = info
    if frames / float(rate) > MAX_AUDIO_SECONDS:
        raise VoiceError(
            400,
            "invalid_audio",
            f"Audio is longer than the {MAX_AUDIO_SECONDS:g}s limit.",
        )
    return info


def pcm16_rms(pcm: bytes) -> float:
    """Root-mean-square amplitude of signed 16-bit mono PCM, normalised to 0..1."""
    count = len(pcm) // 2
    if count <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: count * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    total = sum(sample * sample for sample in samples)
    return math.sqrt(total / count) / 32768.0


def pcm16_peak(pcm: bytes) -> float:
    """Peak absolute amplitude of signed 16-bit mono PCM, normalised to 0..1."""
    count = len(pcm) // 2
    if count <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: count * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return max(abs(min(samples)), abs(max(samples))) / 32768.0


class UtteranceSegmenter:
    """Energy-based endpointing over mono int16 PCM chunks.

    Feed microphone blocks with :meth:`feed`. While idle, audio is kept in a short
    pre-roll buffer and discarded unless enough consecutive voiced audio arrives; once
    speech starts, audio is collected until a trailing silence of ``silence_ms`` or
    ``max_ms`` of speech. The completed utterance PCM is returned exactly once.
    """

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        threshold: float = DEFAULT_VAD_THRESHOLD,
        *,
        start_ms: int = 180,
        silence_ms: int = 800,
        max_ms: int = 15000,
        min_ms: int = 150,
        pre_roll_ms: int = 250,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if threshold < 0:
            raise ValueError("threshold must be non-negative")
        self.sample_rate = int(sample_rate)
        self.threshold = float(threshold)
        self.start_bytes = self._bytes_for(start_ms)
        self.silence_bytes = self._bytes_for(silence_ms)
        self.max_bytes = self._bytes_for(max_ms)
        self.min_bytes = self._bytes_for(min_ms)
        self.pre_roll_bytes = self._bytes_for(pre_roll_ms)
        self._pre = bytearray()
        self._buf = bytearray()
        self._voiced = 0
        self._silence = 0
        # Bytes of the buffered utterance up to the end of the last voiced chunk; used to
        # reject short blips (coughs, clicks) that never became real speech.
        self._body = 0
        self.active = False

    def _bytes_for(self, ms: float) -> int:
        return max(2, int(self.sample_rate * 2 * ms / 1000.0)) // 2 * 2

    def _reset(self) -> None:
        self._pre.clear()
        self._buf.clear()
        self._voiced = 0
        self._silence = 0
        self._body = 0
        self.active = False

    def feed(self, pcm: bytes) -> bytes | None:
        """Consume one PCM chunk; returns the finished utterance PCM, or ``None``."""
        if len(pcm) % 2:
            pcm = pcm[:-1]
        if not pcm:
            return None
        voiced = pcm16_rms(pcm) >= self.threshold
        if not self.active:
            self._pre.extend(pcm)
            if len(self._pre) > self.pre_roll_bytes:
                del self._pre[: len(self._pre) - self.pre_roll_bytes]
            if voiced:
                self._voiced += len(pcm)
                if self._voiced >= self.start_bytes:
                    self.active = True
                    self._buf = bytearray(self._pre)
                    self._pre.clear()
                    self._voiced = 0
                    self._silence = 0
                    self._body = len(self._buf)
                    if len(self._buf) >= self.max_bytes:
                        return self._finish()
            else:
                self._voiced = 0
            return None
        self._buf.extend(pcm)
        if voiced:
            self._silence = 0
            self._body = len(self._buf)
        else:
            self._silence += len(pcm)
        if len(self._buf) >= self.max_bytes:
            return self._finish()
        if self._silence >= self.silence_bytes:
            if self._body >= self.min_bytes:
                return self._finish()
            # Too short to be speech: drop it and go back to listening.
            self._reset()
        return None

    def _finish(self) -> bytes | None:
        out = bytes(self._buf) if self._body >= self.min_bytes else None
        self._reset()
        return out

    def flush(self) -> bytes | None:
        """Finish the current utterance (if one is active) and reset to idle."""
        if self.active:
            return self._finish()
        self._reset()
        return None


# ======================================================================================
# Microphone capture (needs the optional ``sounddevice`` package)
# ======================================================================================


def _import_sounddevice() -> Any:
    try:
        import sounddevice as sd  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        raise VoiceError(
            503,
            "microphone_unavailable",
            "Microphone capture needs the `sounddevice` package "
            f"(python -m pip install sounddevice): {type(exc).__name__}: {exc}",
        ) from exc
    return sd


def list_input_devices() -> list[dict[str, Any]]:
    """Describe the available audio input devices (for ``--devices``)."""
    sd = _import_sounddevice()
    try:
        try:
            default_in = sd.default.device[0]
        except Exception:  # noqa: BLE001
            default_in = None
        devices: list[dict[str, Any]] = []
        for index, dev in enumerate(sd.query_devices()):
            channels = int(dev.get("max_input_channels", 0) or 0)
            if channels <= 0:
                continue
            hostapi = ""
            with contextlib.suppress(Exception):
                hostapi = sd.query_hostapis(dev["hostapi"])["name"]
            devices.append(
                {
                    "index": index,
                    "name": str(dev.get("name", "")),
                    "hostapi": hostapi,
                    "channels": channels,
                    "default_samplerate": dev.get("default_samplerate"),
                    "default": index == default_in,
                }
            )
        return devices
    except VoiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VoiceError(
            503,
            "microphone_unavailable",
            f"Could not query audio devices: {type(exc).__name__}: {exc}",
        ) from exc


def record_utterance(
    *,
    device: int | str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    threshold: float = DEFAULT_VAD_THRESHOLD,
    start_ms: int = 180,
    silence_ms: int = 800,
    max_ms: int = 15000,
    wait_seconds: float = 30.0,
    stop_event: threading.Event | None = None,
) -> bytes | None:
    """Block until one spoken utterance is captured and return it as WAV bytes.

    Returns ``None`` if nobody starts speaking within ``wait_seconds`` (or if
    ``stop_event`` is set while listening). The wait limit does not cut off an
    utterance that has already started. Raises :class:`VoiceError` when the microphone
    cannot be opened.
    """
    sd = _import_sounddevice()
    block_ms = 50
    blocksize = int(sample_rate * block_ms / 1000)
    chunks: "queue.Queue[bytes]" = queue.Queue()

    def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:  # noqa: ANN001
        chunks.put(bytes(indata))

    segmenter = UtteranceSegmenter(
        sample_rate,
        threshold,
        start_ms=start_ms,
        silence_ms=silence_ms,
        max_ms=max_ms,
    )
    deadline = time.monotonic() + max(0.0, wait_seconds)
    try:
        with sd.InputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="int16",
            device=device,
            blocksize=blocksize,
            callback=callback,
        ):
            while True:
                if (
                    stop_event is not None
                    and stop_event.is_set()
                    and not segmenter.active
                ):
                    return None
                if not segmenter.active and time.monotonic() >= deadline:
                    tail = segmenter.flush()
                    return pcm16_to_wav(tail, sample_rate) if tail else None
                try:
                    chunk = chunks.get(timeout=0.1)
                except queue.Empty:
                    continue
                done = segmenter.feed(chunk)
                if done is not None:
                    return pcm16_to_wav(done, sample_rate)
    except VoiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VoiceError(
            503,
            "microphone_unavailable",
            f"Could not record from the microphone: {type(exc).__name__}: {exc}",
        ) from exc


def measure_noise(
    *,
    device: int | str | None = None,
    seconds: float = 2.0,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> dict[str, float]:
    """Record ``seconds`` of ambient audio and report RMS / peak (for ``--calibrate``)."""
    sd = _import_sounddevice()
    try:
        recording = sd.rec(
            int(max(0.2, seconds) * sample_rate),
            samplerate=sample_rate,
            channels=1,
            dtype="int16",
            device=device,
        )
        sd.wait()
        pcm = recording.tobytes()
    except VoiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VoiceError(
            503,
            "microphone_unavailable",
            f"Could not record from the microphone: {type(exc).__name__}: {exc}",
        ) from exc
    rms = pcm16_rms(pcm)
    return {
        "seconds": float(seconds),
        "rms": rms,
        "peak": pcm16_peak(pcm),
        "suggested_threshold": round(max(0.008, min(0.2, rms * 4.0)), 4),
    }


# ======================================================================================
# Speech-to-text
# ======================================================================================


class Transcriber(Protocol):
    async def transcribe(
        self, wav: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> str: ...

    async def aclose(self) -> None: ...


class OpenAITranscriber:
    """Speech-to-text through the OpenAI Audio Transcriptions API."""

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

    async def transcribe(
        self, wav: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> str:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "file": ("speech.wav", wav, "audio/wav"),
        }
        chosen_language = language or self.language
        if chosen_language:
            kwargs["language"] = chosen_language
        chosen_prompt = prompt or self.prompt
        if chosen_prompt:
            kwargs["prompt"] = chosen_prompt
        try:
            response = await asyncio.wait_for(
                self._client.audio.transcriptions.create(**kwargs),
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
        text = (
            response
            if isinstance(response, str)
            else getattr(response, "text", "") or ""
        )
        return " ".join(str(text).split())

    async def aclose(self) -> None:
        return None


# ======================================================================================
# Verifiable criteria for spoken goals
# ======================================================================================

_CRITERIA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": list(_AUTO_CRITERION_TYPES)},
                    "path": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["type", "path", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["criteria"],
    "additionalProperties": False,
}

_CRITERIA_INSTRUCTIONS = """\
You turn a spoken goal for a Windows desktop agent into independently verifiable success criteria.
The agent will carry out the goal with the mouse and keyboard. Afterwards a verifier checks each criterion directly on disk - never by trusting the agent or a screenshot.

All criteria read files relative to the workspace root, which is "{workspace}".
Allowed criterion types:
- file_exists: `path` exists after the task.
- file_absent: `path` does not exist after the task (e.g. the user asked to delete it).
- file_contains: the existing file at `path` contains the exact substring `text`.
- file_not_contains: the existing file at `path` does not contain the substring `text`.
- file_equals: the existing file at `path` has exactly the content `text` (line endings are normalised; a trailing newline is ignored).

Rules:
- Return 1 to 4 criteria that together prove the goal was really achieved.
- Prefer the exact file names and exact content the user asked for (e.g. if they say "say hello" use "hello").
- `path` must be relative to the workspace root, such as "notes.txt" or "reports/summary.txt". Never use absolute paths or "..".
- `text` is only used by file_contains, file_not_contains and file_equals; use "" for file_exists and file_absent.
- Every criterion object must contain all three fields: type, path, text.
- Only use file criteria. If the goal cannot be verified by checking files (for example "open notepad", "play music", "what is on my screen"), return an empty list.
"""


def _is_safe_relative_path(path: str) -> bool:
    if not path or len(path) > 512:
        return False
    if path.startswith(("/", "\\")) or ":" in path:
        return False
    parts = re.split(r"[\\/]+", path)
    return all(part not in ("", ".", "..") for part in parts)


def _response_text(response: Any) -> str:
    """Extract assistant text from an OpenAI Responses result (object or plain dict)."""
    if isinstance(response, dict):
        text = response.get("output_text")
        if isinstance(text, str) and text.strip():
            return text
        output = response.get("output", []) or []
    else:
        text = getattr(response, "output_text", None)
        if isinstance(text, str) and text.strip():
            return text
        output = getattr(response, "output", []) or []
    parts: list[str] = []
    for item in output:
        if isinstance(item, dict):
            content = item.get("content", []) or []
        else:
            content = getattr(item, "content", []) or []
        for part in content:
            if isinstance(part, dict):
                part_type, part_text = part.get("type"), part.get("text")
            else:
                part_type, part_text = (
                    getattr(part, "type", None),
                    getattr(part, "text", None),
                )
            if part_type in ("output_text", "text") and isinstance(part_text, str):
                parts.append(part_text)
    return "".join(parts)


def parse_criteria_payload(raw: str, *, limit: int = MAX_CRITERIA) -> list[Criterion]:
    """Parse and validate model-proposed criteria; invalid entries are dropped."""
    try:
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"criteria suggester returned non-JSON output: {raw[:160]!r}"
        ) from exc
    if not isinstance(data, dict):
        return []
    items = data.get("criteria")
    if not isinstance(items, list):
        return []
    criteria: list[Criterion] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for item in items:
        if len(criteria) >= limit:
            break
        if not isinstance(item, dict):
            continue
        ctype = item.get("type")
        if ctype not in _AUTO_CRITERION_TYPES:
            continue
        path = item.get("path")
        text = item.get("text")
        path = path.strip() if isinstance(path, str) else ""
        if not _is_safe_relative_path(path):
            continue
        if ctype in _TEXT_CRITERION_TYPES:
            if not isinstance(text, str) or text == "":
                continue
            criterion = Criterion(type=ctype, path=path, text=text)
        else:
            criterion = Criterion(type=ctype, path=path)
        key = (criterion.type, criterion.path, criterion.text)
        if key in seen:
            continue
        seen.add(key)
        criteria.append(criterion)
    return criteria


class OpenAICriteriaSuggester:
    """Ask the model for independently checkable file criteria that prove a spoken goal."""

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
        try:
            response = await asyncio.wait_for(
                self._client.responses.create(
                    model=self.model,
                    instructions=_CRITERIA_INSTRUCTIONS.format(workspace=workspace),
                    input=f"Goal: {goal}",
                    text={
                        "format": {
                            "type": "json_schema",
                            "name": "success_criteria",
                            "schema": _CRITERIA_SCHEMA,
                            "strict": True,
                        }
                    },
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"criteria suggestion timed out after {self.timeout_seconds:g}s"
            ) from exc
        return parse_criteria_payload(_response_text(response))

    async def aclose(self) -> None:
        return None


# ======================================================================================
# Wake word + spoken approval replies
# ======================================================================================

_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_WAKE_ALIASES: dict[str, tuple[str, ...]] = {"zoro": ("zoro", "zorro")}

_APPROVE_WORDS = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "approve",
        "approved",
        "allow",
        "allowed",
        "ok",
        "okay",
        "sure",
        "proceed",
        "confirm",
        "confirmed",
        "affirmative",
        "aye",
        "go",
        "ahead",
        "do",
        "it",
        "please",
        "definitely",
        "absolutely",
        "fine",
    }
)
_DENY_WORDS = frozenset(
    {
        "no",
        "nope",
        "nah",
        "deny",
        "denied",
        "reject",
        "rejected",
        "stop",
        "negative",
        "not",
    }
)
_CANCEL_WORDS = frozenset({"cancel", "abort", "nevermind", "quit"})


def parse_reply(text: str, nonce: str | None = None) -> str:
    """Classify a spoken answer to an approval prompt.

    Returns ``"approve"``, ``"deny"``, ``"cancel"`` or ``"unknown"``. Negations win over
    positive words ("okay, don't do it" is a denial), and unknown replies never approve.

    When ``nonce`` is given (the per-request phrase shown with the approval, e.g.
    "amber 42"), approval additionally requires that exact phrase to be spoken: ambient
    "yes"/"ok"/"sure" in the room is classified as ``"unknown"`` and never approves.
    """
    cleaned = (text or "").lower().replace("n't", " not")
    tokens = _WORD_RE.findall(cleaned)
    if not tokens:
        return "unknown"
    words = set(tokens)
    if words & _CANCEL_WORDS or ("never" in words and "mind" in words):
        return "cancel"
    if words & _DENY_WORDS:
        return "deny"
    if nonce and nonce.strip():
        phrase = tuple(_WORD_RE.findall(nonce.lower()))
        if phrase:
            size = len(phrase)
            has_nonce = any(
                tuple(tokens[i : i + size]) == phrase
                for i in range(0, max(0, len(tokens) - size + 1))
            )
            if has_nonce and words & _APPROVE_WORDS:
                return "approve"
            return "unknown"
    if words & _APPROVE_WORDS:
        return "approve"
    return "unknown"


def _wake_variants(wake: str) -> list[tuple[str, ...]]:
    words = tuple(word.lower() for word in _WORD_RE.findall(wake))
    if not words:
        return []
    variants = [words]
    for alias in _WAKE_ALIASES.get(words[0], ()):
        if alias != words[0]:
            variants.append((alias,) + words[1:])
    return variants


def match_wake(transcript: str, wake: str | None) -> str | None:
    """Find the wake word and return the command spoken after it.

    - No wake word configured (``None`` or blank): the whole transcript is the command.
    - Wake word present: returns the text after it (``""`` when only the wake word was said).
    - Wake word absent: returns ``None``.
    """
    cleaned = " ".join((transcript or "").split())
    if wake is None or not wake.strip():
        return cleaned
    variants = _wake_variants(wake)
    if not variants or not cleaned:
        return None
    matches = list(_WORD_RE.finditer(cleaned))
    tokens = [match.group(0).lower() for match in matches]
    for index in range(len(tokens)):
        for variant in variants:
            size = len(variant)
            if tuple(tokens[index : index + size]) == variant:
                end = matches[index + size - 1].end()
                return cleaned[end:].lstrip(" ,.!?;:-")
    return None


# ======================================================================================
# Brain-side service used by the HTTP API
# ======================================================================================


def effective_stt_model(creds: OpenAICredentials, settings: Settings) -> str:
    """The speech-to-text model that will actually be used for the active connection.

    Mirrors :meth:`VoiceService._build_transcriber`: for a Gemini connection the OpenAI
    transcription model names (``gpt-4o-transcribe``, ``whisper-1``, ...) do not exist,
    so unless an explicit ``gemini*`` STT model was configured we report (and use) the
    planner model, which accepts audio input. The health endpoint uses this so it never
    advertises a model the brain cannot actually call.
    """
    stt = creds.stt_model or settings.stt_model
    if is_gemini(creds) and not stt.startswith("gemini"):
        return creds.planner_model or settings.model or stt
    return stt


class VoiceService:
    """Turns WAV audio into transcripts for the brain API (raw bytes in, text out)."""

    def __init__(
        self,
        settings: Settings,
        orchestrator: Any,
        *,
        transcriber: Transcriber | None = None,
        transcriber_factory: Callable[[Settings], Transcriber] | None = None,
    ) -> None:
        self.settings = settings
        self._orchestrator = orchestrator
        self._transcriber = transcriber
        self._factory = transcriber_factory
        self._transcriber_key: str | None = None
        self._injected = transcriber is not None or transcriber_factory is not None

    def _credentials(self) -> Any:
        getter = getattr(self._orchestrator, "credentials", None)
        if callable(getter):
            return getter()
        return None

    def available(self) -> bool:
        if self._injected or self._transcriber is not None:
            return True
        creds = self._credentials()
        if creds is not None:
            return bool(creds.available)
        return bool(self.settings.openai_api_key)

    def _build_transcriber(
        self, client: Any, *, gemini: bool, stt_model: str, fallback_model: str
    ) -> Transcriber:
        """Build the transcriber for the active provider.

        Gemini's compat layer has no ``audio.transcriptions`` endpoint, so a Gemini
        connection uses :class:`GeminiTranscriber` (chat.completions ``input_audio``).
        OpenAI transcription model names (``gpt-4o-transcribe``, ``whisper-1``, ...) do
        not exist on Gemini, so unless an explicit ``gemini*`` STT model was configured
        we fall back to the planner model, which accepts audio input.
        """
        if gemini:
            from .gemini_voice import (
                GeminiTranscriber,
            )  # lazy: gemini_voice imports voice

            model = (
                stt_model
                if stt_model.startswith("gemini")
                else (fallback_model or stt_model)
            )
            return GeminiTranscriber(
                client, model=model, language=self.settings.stt_language
            )
        return OpenAITranscriber(
            client, model=stt_model, language=self.settings.stt_language
        )

    async def _get_transcriber(self) -> Transcriber:
        if self._injected:
            if self._transcriber is None:
                self._transcriber = self._factory(self.settings)  # type: ignore[misc]
            return self._transcriber
        creds = self._credentials()
        if creds is None:
            if not self.settings.openai_api_key:
                raise VoiceError(
                    503,
                    "transcriber_unavailable",
                    "Speech-to-text is not configured: set OPENAI_API_KEY "
                    "(and optionally ZORO_STT_MODEL / ZORO_STT_LANGUAGE).",
                )
            key = f"env|{self.settings.openai_api_key}|{self.settings.stt_model}"
            if self._transcriber is None or self._transcriber_key != key:
                try:
                    client = await self._orchestrator.openai_client()
                except Exception as exc:  # noqa: BLE001
                    raise VoiceError(
                        503,
                        "transcriber_unavailable",
                        f"Speech-to-text client could not be created: {type(exc).__name__}: {exc}",
                    ) from exc
                self._transcriber = self._build_transcriber(
                    client,
                    gemini=is_gemini(
                        OpenAICredentials(
                            base_url=self.settings.openai_base_url,
                            planner_model=self.settings.model,
                        )
                    ),
                    stt_model=self.settings.stt_model,
                    fallback_model=self.settings.model,
                )
                self._transcriber_key = key
            return self._transcriber
        if not creds.available:
            raise VoiceError(
                503,
                "transcriber_unavailable",
                creds.error
                or "Speech-to-text is not configured: activate an OpenAI connection "
                "(or set OPENAI_API_KEY).",
            )
        from .connections import credential_fingerprint

        key = credential_fingerprint(creds) + "|" + creds.stt_model
        if self._transcriber is None or self._transcriber_key != key:
            old = self._transcriber
            try:
                client = await self._orchestrator.openai_client()
            except Exception as exc:  # noqa: BLE001
                raise VoiceError(
                    503,
                    "transcriber_unavailable",
                    f"Speech-to-text client could not be created: {type(exc).__name__}: {exc}",
                ) from exc
            if old is not None:
                with contextlib.suppress(Exception):
                    await old.aclose()
            self._transcriber = self._build_transcriber(
                client,
                gemini=is_gemini(creds),
                stt_model=creds.stt_model or self.settings.stt_model,
                fallback_model=creds.planner_model or self.settings.model,
            )
            self._transcriber_key = key
        return self._transcriber

    async def transcribe(self, audio: bytes, *, language: str | None = None) -> str:
        validate_audio(audio)
        transcriber = await self._get_transcriber()
        try:
            raw = await transcriber.transcribe(audio, language=language)
        except VoiceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise VoiceError(
                502,
                "transcription_failed",
                f"Speech-to-text failed: {type(exc).__name__}: {exc}",
            ) from exc
        text = " ".join(str(raw or "").split())
        if not text:
            raise VoiceError(
                400, "empty_transcript", "No speech was recognized in the audio."
            )
        return text

    async def aclose(self) -> None:
        transcriber = self._transcriber
        self._transcriber = None
        if transcriber is not None:
            with contextlib.suppress(Exception):
                await transcriber.aclose()


# ======================================================================================
# Hands-free voice loop (client of the brain HTTP API)
# ======================================================================================


class VoiceLoop:
    """Listen on the microphone, submit spoken commands to the brain, follow the task and
    answer approval prompts by voice.

    Everything external is injectable (``client``, ``record``, ``printer``) so the loop
    can be tested end to end without a microphone or network.
    """

    def __init__(
        self,
        *,
        brain_url: str = "http://127.0.0.1:7790",
        companion_url: str = "",
        wake: str | None = "zoro",
        once: bool = False,
        client: httpx.AsyncClient | None = None,
        pet_client: httpx.AsyncClient | None = None,
        record: Callable[[], Any] | None = None,
        printer: Callable[[str], None] = print,
        poll_interval: float = 0.15,
        max_questions: int = 3,
        planner: str = "auto",
        desktop: str = "auto",
        stop_recording: Callable[[], None] | None = None,
        auth_token: str | None = None,
        companion_token: str | None = None,
        speaker: Speaker | None = None,
        wake_listener: Any = None,
        ptt: bool = False,
        ptt_trigger: Callable[[], Any] | None = None,
    ) -> None:
        if record is None:
            raise ValueError(
                "VoiceLoop needs a `record` callable (see build_voice_loop)"
            )
        self._stop_recording = stop_recording
        self._brain_url = brain_url.rstrip("/")
        self._companion_url = (companion_url or "").rstrip("/")
        self._auth_token = auth_token or None
        self._companion_token = (companion_token or auth_token) or None
        self.wake = wake
        self.once = once
        self._client = client
        self._owns_client = client is None
        self._pet_client = pet_client
        self._owns_pet_client = False
        self._record = record
        self._print = printer
        self._speaker = speaker
        # Offline wake word: a local (no-API-key) speech listener. When set, _hear()
        # uses it instead of capturing + posting audio to the brain's STT endpoint.
        self._wake_listener = wake_listener
        # Push-to-talk: record one utterance per trigger instead of always-on wake word.
        self.ptt = ptt
        self._ptt_trigger = ptt_trigger
        self.poll_interval = poll_interval
        self.max_questions = max(1, int(max_questions))
        self.planner = planner
        self.desktop = desktop
        self.tasks_handled = 0

    def _bearer(self, token: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"} if token else {}

    # ---- lifecycle -----------------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._brain_url,
                timeout=60.0,
                headers=self._bearer(self._auth_token),
            )
            self._owns_client = True
        elif self._auth_token and "authorization" not in {
            key.lower() for key in self._client.headers
        }:
            # An injected client (tests, embedding) still authenticates when a token
            # was configured on the loop.
            self._client.headers["Authorization"] = f"Bearer {self._auth_token}"
        return self._client

    def _pet_http(self) -> httpx.AsyncClient | None:
        if self._pet_client is None and self._companion_url:
            self._pet_client = httpx.AsyncClient(
                base_url=self._companion_url,
                timeout=3.0,
                headers=self._bearer(self._companion_token),
            )
            self._owns_pet_client = True
        elif (
            self._pet_client is not None
            and self._companion_token
            and (
                "authorization" not in {key.lower() for key in self._pet_client.headers}
            )
        ):
            self._pet_client.headers["Authorization"] = (
                f"Bearer {self._companion_token}"
            )
        return self._pet_client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
        if self._owns_pet_client and self._pet_client is not None:
            with contextlib.suppress(Exception):
                await self._pet_client.aclose()
            self._pet_client = None

    def _say(self, message: str) -> None:
        self._print(message)
        if self._speaker is not None:
            # Fire and forget: SAPI speaks on its own daemon thread, so this never
            # blocks the async voice loop even for long utterances.
            self._speaker.speak(message)

    async def health(self) -> dict[str, Any]:
        response = await self._http().get("/health")
        if response.status_code != 200:
            raise VoiceError(
                response.status_code,
                "brain_unreachable",
                f"Brain /health returned HTTP {response.status_code}: {response.text[:200]}",
            )
        return response.json()

    # ---- pet cues ------------------------------------------------------------------
    async def _pet(
        self,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> None:
        pet = self._pet_http()
        if pet is None:
            return
        payload: dict[str, Any] = {"animation": animation}
        if speech:
            payload["speech"] = speech[:240]
        if duration_ms is not None:
            payload["duration_ms"] = duration_ms
        if priority is not None:
            payload["priority"] = priority
        with contextlib.suppress(Exception):
            await pet.post("/v1/pet/react", json=payload)

    # ---- capture + transcribe ------------------------------------------------------
    async def _hear(self) -> str | None:
        """Return the transcript of one utterance, or None if nothing was heard.

        Uses the offline local speech listener when one is configured (no API key
        required); otherwise captures microphone audio and transcribes it through the
        brain's STT endpoint. A :class:`VoiceError` from the STT path propagates so
        the caller can apply its existing retry/abort policy; local-speech failures
        are non-fatal and reported via ``_say``.
        """
        if self._wake_listener is not None:
            try:
                return await self._wake_listener.hear()
            except Exception as exc:  # noqa: BLE001 - local speech failures are non-fatal
                self._say(f"Local speech problem: {type(exc).__name__}: {exc}")
                return None
        wav = await self._capture()
        if not wav:
            return None
        return await self._transcribe(wav)

    async def _capture(self) -> bytes | None:
        try:
            result = self._record()
            if inspect.isawaitable(result):
                result = await result
            return result  # type: ignore[return-value]
        except asyncio.CancelledError:
            # Release a blocking microphone read promptly so shutdown does not wait for it.
            if self._stop_recording is not None:
                with contextlib.suppress(Exception):
                    self._stop_recording()
            raise

    async def _transcribe(self, wav: bytes) -> str:
        try:
            response = await self._http().post(
                "/v1/voice/transcribe",
                content=wav,
                headers={"Content-Type": "audio/wav"},
            )
        except httpx.HTTPError as exc:
            raise VoiceError(
                503, "brain_unreachable", f"Brain is unreachable: {exc}"
            ) from exc
        if response.status_code == 200:
            return str(response.json().get("transcript", ""))
        payload = _error_payload(response)
        raise VoiceError(
            response.status_code,
            str(payload.get("error") or "transcription_failed"),
            str(payload.get("message") or response.text[:200]),
        )

    # ---- main loop -----------------------------------------------------------------
    async def run(self) -> int:
        if self.ptt:
            return await self._run_ptt()
        while True:
            handled = await self._cycle()
            if self.once and handled:
                return 0

    # ---- push-to-talk loop ---------------------------------------------------------
    async def _run_ptt(self) -> int:
        """Push-to-talk: process one spoken command per trigger, then wait again.

        Unlike the always-on wake-word loop there is no wake word and no continuous
        listening: the loop idles until the PTT trigger fires, records a single
        utterance and treats the whole transcript as the command.
        """
        while True:
            handled = await self._ptt_cycle()
            if self.once and handled:
                return 0

    async def _ptt_cycle(self) -> bool:
        if not await self._wait_for_ptt():
            return False
        self._say("Listening...")
        try:
            transcript = await self._hear()
        except VoiceError as exc:
            if exc.error == "transcriber_unavailable":
                raise
            self._say(f"Speech-to-text problem: {exc.message}")
            if exc.status == 503:
                raise
            return False
        if not transcript or not transcript.strip():
            self._say("Nothing heard.")
            return False
        goal = transcript.strip()
        self._say(f'Heard: "{goal}"')
        task = await self._create_task(goal)
        if task is None:
            return False
        await self._follow(str(task["id"]))
        self.tasks_handled += 1
        return True

    async def _wait_for_ptt(self) -> bool:
        """Poll the injectable PTT trigger until it fires.

        With no trigger configured the loop stays alive but idle (returns False after
        a poll interval) rather than crashing, so a missing trigger source is safe.
        """
        if self._ptt_trigger is None:
            await asyncio.sleep(self.poll_interval)
            return False
        while True:
            try:
                result = self._ptt_trigger()
                if inspect.isawaitable(result):
                    result = await result
            except Exception:  # noqa: BLE001 - a broken trigger must not kill the loop
                await asyncio.sleep(self.poll_interval)
                continue
            if result:
                return True
            await asyncio.sleep(self.poll_interval)

    async def _cycle(self) -> bool:
        try:
            transcript = await self._hear()
        except VoiceError as exc:
            if exc.error == "transcriber_unavailable":
                raise
            self._say(f"Speech-to-text problem: {exc.message}")
            if exc.status == 503:
                raise
            return False
        if transcript is None:
            return False
        goal = match_wake(transcript, self.wake)
        if goal is None:
            self._say(f"(ignored - wake word '{self.wake}' not heard): {transcript}")
            return False
        if not goal:
            self._say(f'Heard: "{transcript}" -> listening for the command...')
            await self._pet("listen", "Yes?", duration_ms=4000, priority=2)
            try:
                follow_text = await self._hear()
            except VoiceError as exc:
                if exc.error == "transcriber_unavailable":
                    raise
                self._say(f"Speech-to-text problem: {exc.message}")
                return False
            if not follow_text:
                return False
            stripped = match_wake(follow_text, self.wake)
            goal = (follow_text if stripped is None else stripped).strip()
            if not goal:
                self._say("No command heard.")
                return False
        self._say(f'Heard: "{goal}"')
        task = await self._create_task(goal)
        if task is None:
            return False
        await self._follow(str(task["id"]))
        self.tasks_handled += 1
        return True

    async def _create_task(self, goal: str) -> dict[str, Any] | None:
        body: dict[str, Any] = {
            "goal": goal,
            "auto_criteria": True,
            "metadata": {"source": "voice"},
        }
        if self.planner and self.planner != "auto":
            body["planner"] = self.planner
        if self.desktop and self.desktop != "auto":
            body["desktop"] = self.desktop
        try:
            response = await self._http().post("/v1/tasks", json=body)
        except httpx.HTTPError as exc:
            self._say(f"Brain is unreachable: {exc}")
            return None
        if response.status_code != 201:
            payload = _error_payload(response)
            message = str(payload.get("message") or response.text[:200])
            self._say(f"Could not start that task: {message}")
            await self._pet("oops", message, duration_ms=5000, priority=2)
            return None
        task = response.json()["task"]
        self._say(f"Task {task['id']} started: {task['goal']}")
        return task

    async def _follow(self, task_id: str) -> None:
        seen_status: str | None = None
        asked_approval: set[str] = set()
        answered_questions: set[str] = set()
        while True:
            try:
                response = await self._http().get(f"/v1/tasks/{task_id}")
            except httpx.HTTPError as exc:
                self._say(f"Lost contact with the brain: {exc}")
                return
            if response.status_code != 200:
                self._say(f"Task lookup failed: {_error_payload(response)}")
                return
            task = response.json()
            status = str(task.get("status"))
            if status != seen_status:
                detail = task.get("summary") or task.get("error_message") or ""
                self._say(f"[{status}] {detail}".rstrip())
                seen_status = status
            if status in TERMINAL_STATUSES:
                self._report_final(task)
                return
            approval = task.get("pending_approval")
            if status == "awaiting_approval" and isinstance(approval, dict):
                approval_id = str(approval.get("id", ""))
                if approval_id and approval_id not in asked_approval:
                    asked_approval.add(approval_id)
                    await self._answer_approval(task, approval)
            question = task.get("pending_question")
            if status == "awaiting_question" and isinstance(question, dict):
                question_id = str(question.get("id", ""))
                if question_id and question_id not in answered_questions:
                    answered_questions.add(question_id)
                    await self._answer_question(task, question)
            await asyncio.sleep(self.poll_interval)

    async def _answer_question(
        self, task: dict[str, Any], question: dict[str, Any]
    ) -> None:
        question_text = str(question.get("question") or "").strip()
        options = question.get("options") or []
        self._say(f"Question: {question_text or 'the planner needs your input'}")
        if options:
            self._say("Options: " + "; ".join(str(option) for option in options))
        await self._pet(
            "wait",
            question_text or "The planner has a question.",
            duration_ms=8000,
            priority=3,
        )
        for _ in range(self.max_questions):
            wav = await self._capture()
            if not wav:
                continue
            try:
                reply = await self._transcribe(wav)
            except VoiceError as exc:
                if exc.error == "transcriber_unavailable":
                    raise
                self._say(f"Speech-to-text problem: {exc.message}")
                continue
            answer = reply.strip()
            if not answer:
                continue
            self._say(f'Heard: "{answer}"')
            await self._resolve_question(str(task["id"]), str(question["id"]), answer)
            return
        self._say("No answer heard; letting the planner continue with an assumption.")

    async def _resolve_question(
        self, task_id: str, question_id: str, answer: str
    ) -> None:
        body: dict[str, Any] = {"question_id": question_id, "answer": answer}
        try:
            response = await self._http().post(
                f"/v1/tasks/{task_id}/question", json=body
            )
        except httpx.HTTPError as exc:
            self._say(f"Could not send the answer: {exc}")
            return
        if response.status_code != 200:
            self._say(
                f"Answer rejected: {_error_payload(response).get('message', response.text[:200])}"
            )
            return
        self._say("Answer sent.")

    async def _answer_approval(
        self, task: dict[str, Any], approval: dict[str, Any]
    ) -> None:
        reasons = "; ".join(str(reason) for reason in (approval.get("reasons") or []))
        nonce = str(approval.get("nonce") or "").strip()
        fingerprint = str(approval.get("fingerprint") or "").strip()
        self._say(
            f"Approval needed: {reasons or approval.get('summary') or 'review the pending actions'}"
        )
        if nonce:
            self._say(f'Say "approve {nonce}", "deny" or "cancel".')
        else:
            self._say('Say "approve", "deny" or "cancel".')
        for _ in range(self.max_questions):
            wav = await self._capture()
            if not wav:
                continue
            try:
                reply = await self._transcribe(wav)
            except VoiceError as exc:
                if exc.error == "transcriber_unavailable":
                    raise
                self._say(f"Speech-to-text problem: {exc.message}")
                continue
            intent = parse_reply(reply, nonce=nonce or None)
            self._say(f'Heard: "{reply}" -> {intent}')
            if intent == "approve":
                await self._resolve_approval(
                    str(task["id"]),
                    str(approval["id"]),
                    "approve",
                    nonce=nonce or None,
                    fingerprint=fingerprint or None,
                )
                return
            if intent == "deny":
                await self._resolve_approval(
                    str(task["id"]),
                    str(approval["id"]),
                    "deny",
                    fingerprint=fingerprint or None,
                )
                return
            if intent == "cancel":
                await self._cancel(str(task["id"]))
                return
            await self._pet(
                "wait",
                f'Please say "approve {nonce}", deny or cancel.'
                if nonce
                else "Please say approve, deny or cancel.",
                duration_ms=4000,
                priority=3,
            )
        # Never leave an approval pending forever: after the last unclear answer, deny it
        # explicitly (the task continues with the risky actions skipped).
        self._say("No clear answer heard; denying the pending action.")
        await self._resolve_approval(
            str(task["id"]),
            str(approval["id"]),
            "deny",
            note="no clear spoken answer (auto-denied)",
            fingerprint=fingerprint or None,
        )

    async def _resolve_approval(
        self,
        task_id: str,
        approval_id: str,
        decision: str,
        *,
        nonce: str | None = None,
        fingerprint: str | None = None,
        note: str = "answered by voice",
    ) -> None:
        body: dict[str, Any] = {
            "approval_id": approval_id,
            "decision": decision,
            "note": note,
        }
        if nonce:
            body["nonce"] = nonce
        if fingerprint:
            body["fingerprint"] = fingerprint
        try:
            response = await self._http().post(
                f"/v1/sessions/{task_id}/approve",
                json=body,
            )
        except httpx.HTTPError as exc:
            self._say(f"Could not send the decision: {exc}")
            return
        if response.status_code != 200:
            self._say(
                f"Decision rejected: {_error_payload(response).get('message', response.text[:200])}"
            )
            return
        self._say(f"Decision sent: {decision}")

    async def _cancel(self, task_id: str) -> None:
        try:
            response = await self._http().post(f"/v1/tasks/{task_id}/cancel")
        except httpx.HTTPError as exc:
            self._say(f"Could not cancel the task: {exc}")
            return
        if response.status_code != 200:
            self._say(
                f"Cancel failed: {_error_payload(response).get('message', response.text[:200])}"
            )

    def _report_final(self, task: dict[str, Any]) -> None:
        status = task.get("status")
        if status == "completed":
            claim = task.get("claim") or task.get("goal") or ""
            self._say(f"Done (verified): {claim}")
        elif status == "unverified":
            message = (
                task.get("error_message")
                or task.get("summary")
                or "could not be verified"
            )
            self._say(f"Not verified: {message}")
        elif status == "cancelled":
            self._say("Task cancelled.")
        else:
            message = (
                task.get("error_message") or task.get("summary") or "unknown error"
            )
            self._say(f"Task {status}: {message}")


def _error_payload(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        return {"error": "http_error", "message": response.text[:200]}
    return (
        data
        if isinstance(data, dict)
        else {"error": "http_error", "message": str(data)[:200]}
    )


# ======================================================================================
# Building a default loop and the CLI
# ======================================================================================


def make_recorder(
    *,
    device: int | str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    threshold: float = DEFAULT_VAD_THRESHOLD,
    silence_ms: int = 800,
    max_seconds: float = 15.0,
    wait_seconds: float = 30.0,
) -> Callable[[], Any]:
    """Return a blocking recorder callable suitable for ``VoiceLoop(record=...)``.

    The callable carries a ``stop_event`` attribute that aborts a pending listen.
    """
    stop_event = threading.Event()

    def _record() -> bytes | None:
        return record_utterance(
            device=device,
            sample_rate=sample_rate,
            threshold=threshold,
            silence_ms=silence_ms,
            max_ms=int(max_seconds * 1000),
            wait_seconds=wait_seconds,
            stop_event=stop_event,
        )

    _record.stop_event = stop_event  # type: ignore[attr-defined]
    return _record


def build_voice_loop(
    *,
    brain_url: str = "http://127.0.0.1:7790",
    companion_url: str = "",
    wake: str | None = "zoro",
    once: bool = False,
    device: int | str | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    threshold: float = DEFAULT_VAD_THRESHOLD,
    silence_ms: int = 800,
    max_seconds: float = 15.0,
    wait_seconds: float = 30.0,
    planner: str = "auto",
    desktop: str = "auto",
    printer: Callable[[str], None] = print,
    say: bool = True,
    offline: bool = False,
    ptt: bool = False,
) -> VoiceLoop:
    """Create the default microphone-backed :class:`VoiceLoop`.

    When ``say`` is true (the default) Zoro speaks aloud through the local
    Windows SAPI voice; no cloud call and no API key are involved. When ``offline``
    is true the wake word is heard with Windows local speech recognition instead of
    the brain's STT endpoint, so no API key is needed. When ``ptt`` is true the loop
    is push-to-talk (press Enter/Space to speak one command) rather than always-on.
    """
    speaker = Speaker() if say else None

    wake_listener = None
    if offline:
        from .wake_word import create_local_listener  # lazy: only needed offline

        wake_listener = create_local_listener(wake=wake or "zoro")

    if offline:
        # The local listener owns the microphone in offline mode; the sounddevice
        # recorder is not used, so hand VoiceLoop a no-op recorder.
        async def record() -> bytes | None:
            return None

        stop_recording: Callable[[], None] | None = None
    else:
        recorder = make_recorder(
            device=device,
            sample_rate=sample_rate,
            threshold=threshold,
            silence_ms=silence_ms,
            max_seconds=max_seconds,
            wait_seconds=wait_seconds,
        )

        async def record() -> bytes | None:
            return await asyncio.to_thread(recorder)

        stop_recording = recorder.stop_event.set  # type: ignore[attr-defined]

    ptt_trigger = _console_ptt_trigger() if ptt else None

    return VoiceLoop(
        brain_url=brain_url,
        companion_url=companion_url,
        wake=wake,
        once=once,
        record=record,
        printer=printer,
        speaker=speaker,
        wake_listener=wake_listener,
        ptt=ptt,
        ptt_trigger=ptt_trigger,
        planner=planner,
        desktop=desktop,
        stop_recording=stop_recording,
        auth_token=os.environ.get("ZORO_AUTH_TOKEN") or None,
        companion_token=os.environ.get("ZORO_PET_TOKEN") or None,
    )


def _console_ptt_trigger() -> Callable[[], bool]:
    """A push-to-talk trigger backed by the console: Enter or Space fires it.

    Uses ``msvcrt`` for a non-blocking key poll on Windows; on other platforms (or if
    ``msvcrt`` is unavailable) it always returns False, so PTT then requires an
    injected trigger instead of hanging.
    """
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - non-Windows
        return lambda: False

    def trigger() -> bool:
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            return ch in ("\r", "\n", " ")
        return False

    return trigger


def _resolve_device(value: str | None) -> int | str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zoro-voice",
        description=(
            "Talk to Zoro: the microphone is transcribed by the brain, the spoken command "
            "becomes a task, and approval questions are answered by voice."
        ),
    )
    parser.add_argument(
        "--brain",
        default=os.environ.get("ZORO_BRAIN_URL") or "http://127.0.0.1:7790",
        help="brain base URL (default http://127.0.0.1:7790)",
    )
    parser.add_argument(
        "--companion",
        default=os.environ.get("ZORO_COMPANION_URL", DEFAULT_COMPANION_URL),
        help="companion base URL for spoken pet cues (default http://127.0.0.1:7788; empty to disable)",
    )
    parser.add_argument(
        "--wake",
        default="zoro",
        help="wake word a command must start with (default 'zoro'); pass an empty string to accept every utterance as a command",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="handle one voice command (including its approval) and exit",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="input device index or name substring (see --devices)",
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=DEFAULT_SAMPLE_RATE,
        help="capture sample rate in Hz (default 16000)",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_VAD_THRESHOLD,
        help="speech energy threshold, 0..1 RMS (default 0.02; use --calibrate to tune)",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=800,
        help="trailing silence that ends an utterance (default 800)",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=15.0,
        help="longest single utterance in seconds (default 15)",
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=30.0,
        help="how long to wait for someone to start speaking before idling again (default 30)",
    )
    parser.add_argument("--planner", default="auto", choices=["auto", "openai", "sim"])
    parser.add_argument("--desktop", default="auto", choices=["auto", "sim", "live"])
    parser.add_argument(
        "--devices", action="store_true", help="list audio input devices and exit"
    )
    parser.add_argument(
        "--calibrate",
        type=float,
        nargs="?",
        const=2.0,
        default=None,
        metavar="SECONDS",
        help="record ambient noise for SECONDS (default 2), print a suggested --threshold and exit",
    )
    parser.add_argument(
        "--say/--no-say",
        action="store_true",
        default=True,
        help="speak aloud with the local Windows SAPI voice (default on; no API key needed)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="use Windows local speech recognition for hearing (no STT API key needed)",
    )
    parser.add_argument(
        "--ptt",
        action="store_true",
        help="push-to-talk: press Enter/Space to speak one command instead of always-on wake word",
    )
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    device = _resolve_device(args.device)
    brain_url = args.brain.rstrip("/")
    token = os.environ.get("ZORO_AUTH_TOKEN") or ""
    # 90 s: longer than the brain's criteria-suggester + task-creation budget, so a slow
    # provider never looks like "brain unreachable" while the task actually started.
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(
        base_url=brain_url, timeout=90.0, headers=headers
    ) as client:
        try:
            response = await client.get("/health")
            health = response.json() if response.status_code == 200 else None
        except httpx.HTTPError as exc:
            print(
                f"Can't reach Zoro Brain at {brain_url} ({exc}).\n"
                "Start it first:  python -m zoro_brain",
                file=sys.stderr,
            )
            return 1
        if not isinstance(health, dict) or health.get("status") != "ok":
            print(
                f"Unexpected /health response from {brain_url}: {health!r}",
                file=sys.stderr,
            )
            return 1
        if not args.offline and not health.get("voice_available"):
            print(
                "The brain has no speech-to-text configured.\n"
                "Set OPENAI_API_KEY (optionally ZORO_STT_MODEL / ZORO_STT_LANGUAGE) and restart "
                "`python -m zoro_brain`, or run with --offline to use Windows local speech "
                "recognition (no API key).",
                file=sys.stderr,
            )
            return 2
        wake = (args.wake or "").strip() or None
        loop = build_voice_loop(
            brain_url=brain_url,
            companion_url=(args.companion or "").strip(),
            wake=wake,
            once=args.once,
            device=device,
            sample_rate=args.sample_rate,
            threshold=args.threshold,
            silence_ms=args.silence_ms,
            max_seconds=args.max_seconds,
            wait_seconds=args.wait_seconds,
            planner=args.planner,
            desktop=args.desktop,
            say=args.say,
            offline=args.offline,
            ptt=args.ptt,
            printer=lambda message: print(message, flush=True),
        )
        # Reuse the client that already passed the health check.
        loop._client = client  # noqa: SLF001
        loop._owns_client = False  # noqa: SLF001
        if args.ptt:
            mode = "Push-to-talk: press Enter or Space to speak one command."
        elif args.offline:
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
        hearing = "local speech (offline)" if args.offline else "brain STT"
        print(
            f"Zoro voice ready. Brain: {brain_url}. Hearing: {hearing}. {mode} "
            "Ctrl+C to stop.",
            flush=True,
        )
        try:
            return await loop.run()
        finally:
            await loop.aclose()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    device = _resolve_device(args.device)
    try:
        if args.devices:
            for entry in list_input_devices():
                marker = "*" if entry["default"] else " "
                print(
                    f"{marker} [{entry['index']:>2}] {entry['name']}  ({entry['hostapi']}, "
                    f"{entry['channels']}ch, {entry['default_samplerate']} Hz)"
                )
            return 0
        if args.calibrate is not None:
            stats = measure_noise(
                device=device, seconds=args.calibrate, sample_rate=args.sample_rate
            )
            print(
                f"Recorded {stats['seconds']:g}s: rms={stats['rms']:.4f} peak={stats['peak']:.4f}. "
                f"Suggested --threshold {stats['suggested_threshold']}."
            )
            print(
                "If you spoke during the recording, the suggestion is too high; re-run while quiet."
            )
            return 0
        try:
            return asyncio.run(_run_cli(args))
        except KeyboardInterrupt:
            print("\nStopped.", file=sys.stderr)
            return 0
        except VoiceError as exc:
            print(f"Voice error: {exc.message}", file=sys.stderr)
            return 2
    except VoiceError as exc:
        print(f"Voice error: {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
