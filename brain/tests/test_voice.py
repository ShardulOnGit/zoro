"""Voice layer tests: audio helpers, endpointing, transcription, criteria, wake/approval
parsing, the HTTP API and the hands-free voice loop (all without microphone or network)."""

from __future__ import annotations

import array
import asyncio
import io
import json
import math
import wave
from types import SimpleNamespace

import httpx
import pytest

from conftest import RecordingPet
from helpers import create_task, wait_task
from zoro_brain.app import create_app
from zoro_brain.config import Settings
from zoro_brain.desktop import SimDesktop
from zoro_brain.models import Criterion, TaskRequest
from zoro_brain.planner import OpenAIPlanner
from zoro_brain.voice import (
    MAX_AUDIO_BYTES,
    MAX_CRITERIA,
    OpenAICriteriaSuggester,
    OpenAITranscriber,
    UtteranceSegmenter,
    VoiceError,
    VoiceLoop,
    VoiceService,
    match_wake,
    parse_criteria_payload,
    parse_reply,
    pcm16_peak,
    pcm16_rms,
    pcm16_to_wav,
    validate_audio,
    wav_info,
)

RATE = 16000
WAV_HEADERS = {"Content-Type": "audio/wav"}


# ---- helpers ---------------------------------------------------------------------------


def _pcm(ms: int, *, amp: float = 0.0, freq: float = 440.0, rate: int = RATE) -> bytes:
    """Signed 16-bit mono PCM: silence when ``amp`` is 0, otherwise a sine tone."""
    count = int(rate * ms / 1000)
    samples = array.array("h")
    for index in range(count):
        value = (
            amp * 32767 * math.sin(2 * math.pi * freq * index / rate) if amp else 0.0
        )
        samples.append(int(max(-32768, min(32767, round(value)))))
    return samples.tobytes()


def _wav(ms: int = 200, *, amp: float = 0.0) -> bytes:
    return pcm16_to_wav(_pcm(ms, amp=amp))


def _feed(segmenter: UtteranceSegmenter, pcm: bytes, chunk_ms: int = 20) -> list[bytes]:
    """Feed PCM in 20 ms chunks and collect every completed utterance."""
    size = int(RATE * chunk_ms / 1000) * 2
    finished: list[bytes] = []
    for offset in range(0, len(pcm), size):
        out = segmenter.feed(pcm[offset : offset + size])
        if out is not None:
            finished.append(out)
    return finished


class FakeTranscriber:
    def __init__(self, *texts: str, error: BaseException | None = None) -> None:
        self.texts = list(texts)
        self.error = error
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def transcribe(self, wav, *, language=None, prompt=None):
        self.calls.append({"wav": wav, "language": language, "prompt": prompt})
        if self.error is not None:
            raise self.error
        if not self.texts:
            raise AssertionError("fake transcriber script was exhausted")
        text = self.texts.pop(0)
        return text() if callable(text) else text

    async def aclose(self) -> None:
        self.closed = True


class FakeCriteriaSuggester:
    def __init__(self, criteria=None, error: BaseException | None = None) -> None:
        self.criteria = list(criteria or [])
        self.error = error
        self.goals: list[str] = []
        self.closed = False

    async def suggest(self, goal: str) -> list[Criterion]:
        self.goals.append(goal)
        if self.error is not None:
            raise self.error
        return list(self.criteria)

    async def aclose(self) -> None:
        self.closed = True


def _resp(response_id: str, *items: dict) -> dict:
    return {"id": response_id, "status": "completed", "output": list(items)}


def _computer_call(call_id: str, actions: list[dict]) -> dict:
    return {
        "type": "computer_call",
        "call_id": call_id,
        "pending_safety_checks": [],
        "status": "completed",
        "actions": actions,
    }


def _report_done(call_id: str, summary: str) -> dict:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": "report_done",
        "arguments": json.dumps({"summary": summary}),
    }


def _type_enter(text: str) -> list[dict]:
    return [{"type": "type", "text": text}, {"type": "keypress", "keys": ["ENTER"]}]


class _FakeResponses:
    def __init__(self, script: list[dict]) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("fake planner script was exhausted")
        return self.script.pop(0)


class _FakePlannerClient:
    def __init__(self, script: list[dict]) -> None:
        self.responses = _FakeResponses(script)


# ======================================================================================
# Audio helpers
# ======================================================================================


def test_pcm_wav_roundtrip_and_header_parsing():
    pcm = _pcm(250, amp=0.5, rate=22050)
    wav = pcm16_to_wav(pcm, 22050)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    frames = int(22050 * 0.25)
    assert wav_info(wav) == (22050, 1, 2, frames)
    assert validate_audio(wav) == (22050, 1, 2, frames)
    # Odd-length PCM is truncated to whole samples instead of producing a broken file.
    assert wav_info(pcm16_to_wav(b"\x01\x02\x03"))[3] == 1


def _wav_with_header(*, rate: int, frames: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


def test_validate_audio_reports_stable_error_codes():
    cases = [
        (b"", 400, "invalid_audio", "empty"),
        (b"not a wav file at all", 400, "invalid_audio", "RIFF/WAVE"),
        (b"RIFF" + b"\x00" * 40, 400, "invalid_audio", "RIFF/WAVE"),
        (
            _wav_with_header(rate=RATE, frames=0),
            400,
            "invalid_audio",
            "no audio frames",
        ),
        (_wav_with_header(rate=1, frames=301), 400, "invalid_audio", "longer than"),
        (b"x" * (MAX_AUDIO_BYTES + 1), 413, "audio_too_large", "MB"),
    ]
    for data, status, error, needle in cases:
        with pytest.raises(VoiceError) as excinfo:
            validate_audio(data)
        assert (excinfo.value.status, excinfo.value.error) == (status, error)
        assert needle in excinfo.value.message


def test_pcm_rms_and_peak_levels():
    assert pcm16_rms(b"") == 0.0
    assert pcm16_peak(b"") == 0.0
    assert pcm16_rms(_pcm(50)) == 0.0
    constant = array.array("h", [16384] * 1000).tobytes()
    assert abs(pcm16_rms(constant) - 0.5) < 1e-3
    assert pcm16_peak(array.array("h", [-32768, 0]).tobytes()) == 1.0
    tone = _pcm(100, amp=0.5)
    assert pcm16_peak(tone) > 0.45 and pcm16_rms(tone) > 0.3


# ======================================================================================
# Utterance endpointing
# ======================================================================================


def test_segmenter_ignores_silence_and_short_blips():
    segmenter = UtteranceSegmenter(
        threshold=0.05,
        start_ms=100,
        silence_ms=200,
        min_ms=150,
        pre_roll_ms=100,
        max_ms=5000,
    )
    assert _feed(segmenter, _pcm(1500)) == []
    assert not segmenter.active

    # A 120 ms blip starts an utterance, but trailing silence shows it was too short.
    assert _feed(segmenter, _pcm(120, amp=0.5)) == []
    assert segmenter.active
    assert _feed(segmenter, _pcm(400)) == []
    assert not segmenter.active
    assert segmenter.flush() is None


def test_segmenter_captures_utterance_with_preroll_and_resets_between_utterances():
    segmenter = UtteranceSegmenter(
        threshold=0.05,
        start_ms=100,
        silence_ms=300,
        min_ms=100,
        pre_roll_ms=100,
        max_ms=5000,
    )
    _feed(segmenter, _pcm(300))  # idle silence never leaks into the capture
    finished = _feed(segmenter, _pcm(500, amp=0.5) + _pcm(500))
    assert len(finished) == 1
    utterance_ms = len(finished[0]) / 2 / RATE * 1000
    # The 100 ms of onset that triggers capture fills the 100 ms pre-roll; then 400 ms more
    # speech and 300 ms of trailing silence end the utterance (~800 ms, in 20 ms chunks).
    assert 760 <= utterance_ms <= 860
    assert not segmenter.active

    second = _feed(segmenter, _pcm(400, amp=0.5) + _pcm(400))
    assert len(second) == 1
    second_ms = len(second[0]) / 2 / RATE * 1000
    # 100 ms onset + 300 ms more speech + 300 ms trailing silence (~700 ms).
    assert 660 <= second_ms <= 760


def test_segmenter_caps_a_continuous_utterance_at_max_ms():
    segmenter = UtteranceSegmenter(
        threshold=0.05,
        start_ms=100,
        silence_ms=1000,
        min_ms=100,
        pre_roll_ms=50,
        max_ms=400,
    )
    # 500 ms of continuous tone: cut at max_ms (plus at most one 20 ms chunk of overshoot);
    # the leftover 40 ms tail is too short to start a new utterance.
    finished = _feed(segmenter, _pcm(500, amp=0.5))
    assert len(finished) == 1
    total_ms = len(finished[0]) / 2 / RATE * 1000
    assert 400 <= total_ms <= 440
    assert not segmenter.active


def test_segmenter_flush_returns_active_utterance_and_validates_arguments():
    segmenter = UtteranceSegmenter(
        threshold=0.05, start_ms=50, silence_ms=2000, min_ms=100, pre_roll_ms=20
    )
    _feed(segmenter, _pcm(400, amp=0.5))
    assert segmenter.active
    tail = segmenter.flush()
    assert tail is not None and len(tail) >= int(RATE * 0.05) * 2
    assert not segmenter.active
    assert segmenter.flush() is None

    with pytest.raises(ValueError):
        UtteranceSegmenter(sample_rate=0)
    with pytest.raises(ValueError):
        UtteranceSegmenter(threshold=-0.1)


# ======================================================================================
# Wake word + spoken approval replies
# ======================================================================================


@pytest.mark.parametrize(
    ("transcript", "wake", "expected"),
    [
        ("Zoro create notes.txt with hello", "zoro", "create notes.txt with hello"),
        ("hey zorro, open the report!", "zoro", "open the report!"),
        ("ZORO", "zoro", ""),
        ("Zoro,", "zoro", ""),
        ("please create notes.txt", "zoro", None),
        ("", "zoro", None),
        ("create notes.txt", None, "create notes.txt"),
        ("create notes.txt", "", "create notes.txt"),
        ("Create  notes.txt   with   hello", None, "Create notes.txt with hello"),
        ("hey zoro do it", "hey zoro", "do it"),
        ("zoro do it", "hey zoro", None),
        ("okay so zoro please delete notes.txt", "zoro", "please delete notes.txt"),
    ],
)
def test_match_wake(transcript, wake, expected):
    assert match_wake(transcript, wake) == expected


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("yes", "approve"),
        ("Yes, go ahead.", "approve"),
        ("okay", "approve"),
        ("approved", "approve"),
        ("sure, do it", "approve"),
        ("no", "deny"),
        ("nope", "deny"),
        ("don't do it", "deny"),
        ("okay, don't do it", "deny"),
        ("no thanks", "deny"),
        ("definitely not", "deny"),
        ("I don't know", "deny"),
        ("not sure", "deny"),
        ("cancel", "cancel"),
        ("never mind", "cancel"),
        ("nevermind", "cancel"),
        ("abort it", "cancel"),
        ("maybe", "unknown"),
        ("", "unknown"),
        ("...", "unknown"),
        ("what?", "unknown"),
    ],
)
def test_parse_reply(text, intent):
    assert parse_reply(text) == intent


# ======================================================================================
# Speech-to-text + criteria suggester
# ======================================================================================


class _Transcriptions:
    def __init__(self, response=None, *, error=None, delay: float = 0.0) -> None:
        self.response = (
            response
            if response is not None
            else SimpleNamespace(text="  hello   world ")
        )
        self.error = error
        self.delay = delay
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response


class _AudioClient:
    def __init__(self, transcriptions: _Transcriptions) -> None:
        self.audio = SimpleNamespace(transcriptions=transcriptions)


def test_openai_transcriber_sends_wav_and_normalizes_text():
    transcriptions = _Transcriptions()
    wav = _wav(120, amp=0.3)
    transcriber = OpenAITranscriber(
        _AudioClient(transcriptions),
        model="gpt-4o-transcribe",
        language="en",
        prompt="Zoro",
    )
    assert asyncio.run(transcriber.transcribe(wav)) == "hello world"
    call = transcriptions.calls[0]
    assert call["model"] == "gpt-4o-transcribe"
    assert call["file"] == ("speech.wav", wav, "audio/wav")
    assert call["language"] == "en" and call["prompt"] == "Zoro"
    assert "response_format" not in call

    # Per-call overrides win over the constructor defaults; plain-string responses work.
    transcriptions.response = "  hi   there "
    assert (
        asyncio.run(transcriber.transcribe(wav, language="de", prompt="other"))
        == "hi there"
    )
    call = transcriptions.calls[1]
    assert call["language"] == "de" and call["prompt"] == "other"


def test_openai_transcriber_maps_failures_and_timeouts():
    failing = OpenAITranscriber(
        _AudioClient(_Transcriptions(error=RuntimeError("boom")))
    )
    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(failing.transcribe(_wav(50)))
    assert (excinfo.value.status, excinfo.value.error) == (502, "transcription_failed")
    assert "RuntimeError: boom" in excinfo.value.message

    slow = OpenAITranscriber(
        _AudioClient(_Transcriptions(delay=0.2)), timeout_seconds=0.01
    )
    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(slow.transcribe(_wav(50)))
    assert (excinfo.value.status, excinfo.value.error) == (504, "transcription_failed")
    assert "timed out" in excinfo.value.message
    assert asyncio.run(slow.aclose()) is None


def test_parse_criteria_payload_filters_invalid_and_duplicate_entries():
    raw = json.dumps(
        {
            "criteria": [
                {"type": "file_exists", "path": "report.txt", "text": ""},
                {"type": "file_contains", "path": "report.txt", "text": "total: 42"},
                {"type": "file_contains", "path": "report.txt", "text": ""},
                {"type": "file_equals", "path": " report.txt ", "text": "Total: 42\n"},
                {"type": "file_equals", "path": "report.txt", "text": "Total: 42\n"},
                {"type": "file_absent", "path": "old\\draft.txt"},
                {"type": "file_exists", "path": "/etc/passwd", "text": ""},
                {"type": "file_exists", "path": "..\\secret.txt", "text": ""},
                {"type": "file_exists", "path": "a/../b.txt", "text": ""},
                {"type": "file_exists", "path": "C:secret.txt", "text": ""},
                {"type": "file_exists", "path": "", "text": ""},
                {"type": "terminal_output_contains", "path": "report.txt", "text": "x"},
                "not a dict",
                {"type": "file_absent"},
            ]
        }
    )
    assert parse_criteria_payload(raw) == [
        Criterion(type="file_exists", path="report.txt"),
        Criterion(type="file_contains", path="report.txt", text="total: 42"),
        Criterion(type="file_equals", path="report.txt", text="Total: 42\n"),
        Criterion(type="file_absent", path="old\\draft.txt"),
    ]
    assert parse_criteria_payload(json.dumps({"criteria": "nope"})) == []
    assert parse_criteria_payload("[]") == []
    with pytest.raises(ValueError):
        parse_criteria_payload("not json at all")

    many = {
        "criteria": [
            {"type": "file_exists", "path": f"f{i}.txt", "text": ""} for i in range(12)
        ]
    }
    assert len(parse_criteria_payload(json.dumps(many))) == MAX_CRITERIA
    assert len(parse_criteria_payload(json.dumps(many), limit=3)) == 3


class _CriteriaResponses:
    def __init__(self, response=None, *, error=None, delay: float = 0.0) -> None:
        self.response = response
        self.error = error
        self.delay = delay
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response


def test_criteria_suggester_requests_strict_json_schema():
    payload = {
        "criteria": [
            {"type": "file_equals", "path": "notes.txt", "text": "hello world"},
            {"type": "file_exists", "path": "notes.txt", "text": ""},
        ]
    }
    responses = _CriteriaResponses(
        {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(payload)}],
                }
            ]
        }
    )
    client = SimpleNamespace(responses=responses)
    suggester = OpenAICriteriaSuggester(client, model="gpt-test", workspace="C:/work")
    criteria = asyncio.run(suggester.suggest("create notes.txt with hello world"))
    assert criteria == [
        Criterion(type="file_equals", path="notes.txt", text="hello world"),
        Criterion(type="file_exists", path="notes.txt"),
    ]
    call = responses.calls[0]
    assert call["model"] == "gpt-test"
    assert call["input"] == "Goal: create notes.txt with hello world"
    assert "C:/work" in call["instructions"] and "file_contains" in call["instructions"]
    fmt = call["text"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["name"] == "success_criteria" and fmt["strict"] is True
    item = fmt["schema"]["properties"]["criteria"]["items"]
    assert item["required"] == ["type", "path", "text"]
    assert item["additionalProperties"] is False
    assert asyncio.run(suggester.aclose()) is None


def test_criteria_suggester_accepts_object_responses_and_times_out():
    class _ObjPart:
        type = "output_text"
        text = json.dumps(
            {"criteria": [{"type": "file_absent", "path": "x.txt", "text": ""}]}
        )

    class _ObjItem:
        content = [_ObjPart()]

    class _ObjResponse:
        output = [_ObjItem()]

    responses = _CriteriaResponses(_ObjResponse())
    suggester = OpenAICriteriaSuggester(
        SimpleNamespace(responses=responses), model="gpt-test", workspace="C:/work"
    )
    assert asyncio.run(suggester.suggest("delete x.txt")) == [
        Criterion(type="file_absent", path="x.txt")
    ]

    slow = OpenAICriteriaSuggester(
        SimpleNamespace(responses=_CriteriaResponses(_ObjResponse(), delay=0.2)),
        model="gpt-test",
        timeout_seconds=0.01,
    )
    with pytest.raises(TimeoutError):
        asyncio.run(slow.suggest("delete x.txt"))


# ======================================================================================
# VoiceService (brain-side transcription service)
# ======================================================================================


class _UnusedOrchestrator:
    async def openai_client(self):
        raise AssertionError("the OpenAI client must not be created when no key is set")


def test_voice_service_without_transcriber_or_key_is_unavailable():
    settings = Settings(companion_url=None, openai_api_key=None)
    service = VoiceService(settings, _UnusedOrchestrator())
    assert service.available() is False
    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(service.transcribe(_wav(120)))
    assert (excinfo.value.status, excinfo.value.error) == (
        503,
        "transcriber_unavailable",
    )
    assert "OPENAI_API_KEY" in excinfo.value.message
    # A key alone makes the service available (no network call is made here).
    assert VoiceService(
        Settings(companion_url=None, openai_api_key="sk-test"), object()
    ).available()


def test_voice_service_validates_audio_before_looking_up_a_transcriber():
    settings = Settings(companion_url=None, openai_api_key=None)
    service = VoiceService(settings, _UnusedOrchestrator())
    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(service.transcribe(b"garbage"))
    assert (excinfo.value.status, excinfo.value.error) == (400, "invalid_audio")


def test_voice_service_transcribes_and_normalizes_errors():
    settings = Settings(companion_url=None, openai_api_key=None)
    transcriber = FakeTranscriber("  create  notes.txt ", "   ")
    service = VoiceService(settings, _UnusedOrchestrator(), transcriber=transcriber)
    assert (
        asyncio.run(service.transcribe(_wav(120), language="en")) == "create notes.txt"
    )
    assert transcriber.calls[0]["language"] == "en"

    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(service.transcribe(_wav(120)))
    assert (excinfo.value.status, excinfo.value.error) == (400, "empty_transcript")

    asyncio.run(service.aclose())
    assert transcriber.closed is True


def test_voice_service_lazy_factory_and_failure_mapping():
    settings = Settings(companion_url=None, openai_api_key=None)
    created: list[Settings] = []
    transcriber = FakeTranscriber("hello")

    def factory(settings_arg: Settings) -> FakeTranscriber:
        created.append(settings_arg)
        return transcriber

    service = VoiceService(settings, _UnusedOrchestrator(), transcriber_factory=factory)
    assert service.available() is True and created == []
    assert asyncio.run(service.transcribe(_wav(120))) == "hello"
    assert created == [settings]

    # The fake has no more scripted answers: the failure surfaces as a 502, never as text.
    with pytest.raises(VoiceError) as excinfo:
        asyncio.run(service.transcribe(_wav(120)))
    assert (excinfo.value.status, excinfo.value.error) == (502, "transcription_failed")
    assert "AssertionError" in excinfo.value.message

    asyncio.run(service.aclose())
    assert transcriber.closed is True


# ======================================================================================
# HTTP API
# ======================================================================================


def test_health_reports_voice_availability(client, make_client):
    body = client.get("/health").json()
    assert body["voice_available"] is False
    assert body["stt_model"] == "gpt-4o-transcribe"

    other, _ = make_client(
        app_settings=Settings(
            companion_url=None, openai_api_key=None, stt_model="whisper-test"
        ),
        transcriber=FakeTranscriber("hi"),
    )
    body = other.get("/v1/health").json()
    assert body["voice_available"] is True
    assert body["stt_model"] == "whisper-test"


def test_health_reports_offline_wake_availability(client):
    body = client.get("/health").json()
    # The offline wake-word probe is machine-dependent; only its type is asserted.
    assert isinstance(body["offline_wake_available"], bool)


def test_voice_endpoints_without_key_return_503(client):
    response = client.post(
        "/v1/voice/transcribe", content=_wav(120), headers=WAV_HEADERS
    )
    assert response.status_code == 503
    assert response.json()["error"] == "transcriber_unavailable"

    response = client.post("/v1/voice", content=_wav(120), headers=WAV_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"] == "transcriber_unavailable"

    # Invalid audio is rejected before the transcriber is looked up.
    response = client.post("/v1/voice/transcribe", content=b"nope", headers=WAV_HEADERS)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_audio"

    response = client.post("/v1/voice/transcribe", content=b"", headers=WAV_HEADERS)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_audio"


def test_transcribe_endpoint_accepts_wav_and_forwards_language(make_client):
    fake = FakeTranscriber("  hello   world  ", "second")
    test_client, _ = make_client(transcriber=fake)

    response = test_client.post(
        "/v1/voice/transcribe?language=en",
        content=_wav(150, amp=0.3),
        headers=WAV_HEADERS,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"transcript": "hello world"}
    assert fake.calls[0]["language"] == "en"
    assert fake.calls[0]["wav"] == _wav(150, amp=0.3)

    response = test_client.post(
        "/v1/voice/transcribe", content=_wav(100), headers=WAV_HEADERS
    )
    assert response.status_code == 200
    assert fake.calls[1]["language"] is None


def test_voice_endpoint_ignores_speech_without_wake_word_and_rejects_wake_only(
    make_client,
):
    fake = FakeTranscriber("open the pod bay doors", "Zoro.", "Zoro   ")
    test_client, _ = make_client(transcriber=fake)

    response = test_client.post(
        "/v1/voice?wake=zoro", content=_wav(150, amp=0.2), headers=WAV_HEADERS
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "transcript": "open the pod bay doors",
        "goal": None,
        "task": None,
        "wake_matched": False,
    }
    assert test_client.get("/v1/tasks").json()["tasks"] == []

    for _ in range(2):
        response = test_client.post(
            "/v1/voice?wake=zoro", content=_wav(150, amp=0.2), headers=WAV_HEADERS
        )
        assert response.status_code == 400
        assert response.json()["error"] == "empty_command"
    assert test_client.get("/v1/tasks").json()["tasks"] == []


def test_voice_endpoint_without_wake_query_accepts_any_speech(make_client):
    fake = FakeTranscriber("delete notes.txt", "yes")
    suggester = FakeCriteriaSuggester([Criterion(type="file_absent", path="notes.txt")])
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("delete notes.txt"))),
            _resp("r2", _report_done("d1", "Deleted notes.txt.")),
        ]
    )
    test_client, orchestrator = make_client(
        transcriber=fake,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop({"notes.txt": "stale"}),
    )
    response = test_client.post(
        "/v1/voice?planner=openai&desktop=sim",
        content=_wav(150, amp=0.2),
        headers=WAV_HEADERS,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["wake_matched"] is True
    assert (
        body["transcript"] == "delete notes.txt" and body["goal"] == "delete notes.txt"
    )
    task = body["task"]
    # Risky actions still stop for a human approval; the task must not complete yet.
    paused = wait_task(
        test_client,
        task["id"],
        until=lambda view: view["status"] == "awaiting_approval",
    )
    assert paused["pending_approval"]["reasons"]
    assert paused["status"] == "awaiting_approval"


def test_voice_endpoint_creates_task_with_suggested_criteria_and_verifies(
    make_client, pet
):
    fake = FakeTranscriber("Zoro create hello.txt with hello")
    suggester = FakeCriteriaSuggester(
        [Criterion(type="file_contains", path="hello.txt", text="hello")]
    )
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("write hello.txt hello"))),
            _resp("r2", _report_done("d1", "Created hello.txt.")),
        ]
    )
    test_client, _ = make_client(
        transcriber=fake,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop(),
    )
    response = test_client.post(
        "/v1/voice?wake=zoro&planner=openai&desktop=sim&language=en",
        content=_wav(200, amp=0.3),
        headers=WAV_HEADERS,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["transcript"] == "Zoro create hello.txt with hello"
    assert body["goal"] == "create hello.txt with hello"
    assert body["wake_matched"] is True
    task = body["task"]
    assert task["goal"] == "create hello.txt with hello"
    assert task["planner"] == "openai" and task["desktop"] == "sim"
    assert task["metadata"] == {"source": "voice"}
    assert task["success_criteria"] == [
        {"type": "file_contains", "path": "hello.txt", "text": "hello"}
    ]
    assert suggester.goals == ["create hello.txt with hello"]
    assert fake.calls[0]["language"] == "en"

    final = wait_task(test_client, task["id"])
    assert final["status"] == "completed", final
    assert final["claim"] == "Created hello.txt."
    assert final["verification"]["status"] == "verified"
    assert final["verification"]["checks"][0]["passed"] is True
    assert final["steps"][0]["executed"] is True
    assert pet.animations[-1] == "celebrate"
    assert pet.calls[-1]["speech"] == "Done! Created hello.txt."


def test_auto_criteria_errors_are_structured(make_client):
    settings = Settings(companion_url=None, openai_api_key=None)

    def untouched(req, driver, st):
        raise AssertionError("the planner must not run before criteria are derived")

    # 1. No key and no criteria suggester -> 503 criteria_unavailable.
    bare, _ = make_client(
        app_settings=settings,
        planner_factory=untouched,
        desktop_factory=lambda req, st: SimDesktop(),
    )
    response = bare.post(
        "/v1/tasks",
        json={
            "goal": "x",
            "planner": "openai",
            "desktop": "sim",
            "auto_criteria": True,
        },
    )
    assert response.status_code == 503
    assert response.json()["error"] == "criteria_unavailable"

    # 2. The model proposes nothing verifiable -> 400 criteria_required.
    empty, _ = make_client(
        app_settings=settings,
        planner_factory=untouched,
        desktop_factory=lambda req, st: SimDesktop(),
        criteria_suggester=FakeCriteriaSuggester([]),
    )
    response = empty.post(
        "/v1/tasks",
        json={
            "goal": "open notepad",
            "planner": "openai",
            "desktop": "sim",
            "auto_criteria": True,
        },
    )
    assert response.status_code == 400
    assert response.json()["error"] == "criteria_required"
    assert empty.get("/v1/tasks").json()["tasks"] == []

    # 3. The suggester call fails -> 502 criteria_failed.
    broken, _ = make_client(
        app_settings=settings,
        planner_factory=untouched,
        desktop_factory=lambda req, st: SimDesktop(),
        criteria_suggester=FakeCriteriaSuggester(error=RuntimeError("boom")),
    )
    response = broken.post(
        "/v1/tasks",
        json={
            "goal": "x",
            "planner": "openai",
            "desktop": "sim",
            "auto_criteria": True,
        },
    )
    assert response.status_code == 502
    assert response.json()["error"] == "criteria_failed"
    assert "boom" in response.json()["message"]


def test_auto_criteria_is_skipped_when_criteria_are_supplied(make_client):
    suggester = FakeCriteriaSuggester(error=AssertionError("must not be called"))
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("write notes.txt hello"))),
            _resp("r2", _report_done("d1", "Wrote notes.txt.")),
        ]
    )
    test_client, _ = make_client(
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop(),
    )
    task = create_task(
        test_client,
        {
            "goal": "write notes.txt",
            "planner": "openai",
            "desktop": "sim",
            "auto_criteria": True,
            "success_criteria": [
                {"type": "file_contains", "path": "notes.txt", "text": "hello"}
            ],
        },
    )
    assert suggester.goals == []
    assert task["success_criteria"] == [
        {"type": "file_contains", "path": "notes.txt", "text": "hello"}
    ]
    final = wait_task(test_client, task["id"])
    assert (
        final["status"] == "completed" and final["verification"]["status"] == "verified"
    )


def test_openapi_document_lists_voice_routes(make_client):
    test_client, _ = make_client()
    schema = test_client.get("/openapi.json").json()
    assert "/v1/voice" in schema["paths"]
    assert "/v1/voice/transcribe" in schema["paths"]


def test_voice_task_request_validation_rejects_unknown_fields():
    with pytest.raises(Exception):
        TaskRequest(goal="x", auto_criteria=True, bogus=True)


# ======================================================================================
# Hands-free voice loop (real app + ASGI transport + fake microphone)
# ======================================================================================


def test_voice_loop_hears_command_answers_approval_and_reports_verified():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()

    def _approve_with_nonce() -> str:
        # Spoken approval must repeat the per-request phrase shown in the approval view.
        pending = app.state.orchestrator.records
        nonce = next(
            r.approval.view.nonce for r in pending.values() if r.approval is not None
        )
        return f"yes, approve {nonce}"

    transcriber = FakeTranscriber("Zoro delete notes.txt", _approve_with_nonce)
    suggester = FakeCriteriaSuggester([Criterion(type="file_absent", path="notes.txt")])
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("delete notes.txt"))),
            _resp("r2", _report_done("d1", "Deleted notes.txt.")),
        ]
    )
    app = create_app(
        settings,
        pet=pet,
        transcriber=transcriber,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop({"notes.txt": "stale"}),
    )
    wavs = [_wav(200, amp=0.4), _wav(200, amp=0.4)]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    max_questions=2,
                    planner="openai",
                    desktop="sim",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                assert code == 0 and loop.tasks_handled == 1
                tasks = (await http.get("/v1/tasks")).json()["tasks"]
                return tasks

    tasks = asyncio.run(scenario())
    assert len(tasks) == 1
    task = tasks[0]
    assert task["goal"] == "delete notes.txt"
    assert task["status"] == "completed", task
    assert task["claim"] == "Deleted notes.txt."
    assert task["verification"]["status"] == "verified"
    assert task["success_criteria"] == [
        {"type": "file_absent", "path": "notes.txt", "text": None}
    ]
    assert task["steps"][0]["approval"] == "approved"
    assert task["steps"][0]["executed"] is True
    assert task["stats"]["approvals_requested"] == 1

    assert len(transcriber.calls) == 2  # command, then the spoken approval
    assert suggester.goals == ["delete notes.txt"]
    # The pet asked for approval, reset after the decision, then celebrated after the "yes".
    assert "waiting_approval" in pet.animations
    assert pet.animations[-1] == "celebrate"
    assert any("Approval needed" in line for line in lines)
    assert any(
        line.startswith("Done (verified):") and "Deleted notes.txt." in line
        for line in lines
    )


def test_voice_loop_answers_a_mid_task_question():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()
    # Command first, then the spoken answer to the planner's question.
    transcriber = FakeTranscriber("Zoro save the report", "Documents")
    suggester = FakeCriteriaSuggester(
        [Criterion(type="file_exists", path="report.txt")]
    )
    ask_user = {
        "type": "function_call",
        "call_id": "q1",
        "name": "ask_user",
        "arguments": json.dumps(
            {
                "question": "Which folder should I save to?",
                "options": ["Documents", "Desktop"],
            }
        ),
    }
    planner_client = _FakePlannerClient(
        [
            _resp("r1", ask_user),
            _resp("r2", _report_done("d1", "Saved report.txt to Documents.")),
        ]
    )
    app = create_app(
        settings,
        pet=pet,
        transcriber=transcriber,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop({"report.txt": "draft"}),
    )
    wavs = [_wav(200, amp=0.4), _wav(200, amp=0.4)]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    planner="openai",
                    desktop="sim",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                tasks = (await http.get("/v1/tasks")).json()["tasks"]
                return code, tasks

    code, tasks = asyncio.run(scenario())
    assert code == 0
    assert len(tasks) == 1
    task = tasks[0]
    assert task["status"] == "completed", task
    assert task["verification"]["status"] == "verified"
    # The command was transcribed, then the spoken answer.
    assert len(transcriber.calls) == 2
    # The loop asked the question aloud and confirmed the answer was sent.
    assert any("Question:" in line for line in lines)
    assert any("Answer sent." in line for line in lines)
    assert any(
        line.startswith("Done (verified):") and "Documents." in line for line in lines
    )


def test_voice_loop_denies_by_voice_and_ignores_unclear_answers():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()
    transcriber = FakeTranscriber(
        "Zoro delete notes.txt", "hmm maybe", "no, don't do it"
    )
    suggester = FakeCriteriaSuggester([Criterion(type="file_absent", path="notes.txt")])
    # After the denial the planner keeps claiming completion; the verifier checks the disk,
    # rejects all three claims, and the task ends `unverified`, never "done".
    claim = "Did not delete notes.txt; stopped as instructed."
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("delete notes.txt"))),
            _resp("r2", _report_done("d1", claim)),
            _resp("r3", _report_done("d2", claim)),
            _resp("r4", _report_done("d3", claim)),
        ]
    )
    app = create_app(
        settings,
        pet=pet,
        transcriber=transcriber,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop({"notes.txt": "keep me"}),
    )
    wavs = [_wav(200, amp=0.4) for _ in range(3)]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    max_questions=3,
                    planner="openai",
                    desktop="sim",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                assert code == 0 and loop.tasks_handled == 1
                return (await http.get("/v1/tasks")).json()["tasks"]

    tasks = asyncio.run(scenario())
    task = tasks[0]
    assert task["status"] == "unverified", task
    assert task["error"] == "verification_failed"
    assert task["verification"]["status"] == "failed"
    assert task["steps"][0]["approval"] == "denied"
    assert task["steps"][0]["executed"] is False
    assert task["stats"]["actions_denied"] == 2
    assert task["stats"]["actions_executed"] == 0
    assert task["stats"]["verify_rejections"] == 3
    # The unclear "hmm maybe" never approved: the loop asked again, then "no" denied.
    assert len(transcriber.calls) == 3
    assert sum(1 for line in lines if "Heard:" in line) == 3
    assert any("-> unknown" in line for line in lines)
    assert any("-> deny" in line for line in lines)
    assert any(line.startswith("Not verified:") for line in lines)
    assert pet.animations[-1] == "oops"


def test_voice_loop_ignores_speech_without_wake_word():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()
    transcriber = FakeTranscriber("just chatting to someone else", "still talking")
    app = create_app(settings, pet=pet, transcriber=transcriber)
    wavs = [_wav(150, amp=0.3), _wav(150, amp=0.3)]
    lines: list[str] = []

    async def record():
        if wavs:
            return wavs.pop(0)
        raise asyncio.CancelledError  # stop the loop like Ctrl+C would

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=False,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                )
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(loop.run(), timeout=10)
                assert loop.tasks_handled == 0
                return (await http.get("/v1/tasks")).json()["tasks"]

    tasks = asyncio.run(scenario())
    assert tasks == []
    assert len(transcriber.calls) == 2
    assert all("ignored - wake word 'zoro' not heard" in line for line in lines)
    assert pet.calls == []


def test_voice_loop_wake_word_only_then_follow_up_command():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()
    transcriber = FakeTranscriber(
        "Zoro.", "zoro create notes.txt with hello", "zorro create ignore.txt"
    )
    suggester = FakeCriteriaSuggester(
        [Criterion(type="file_contains", path="notes.txt", text="hello")]
    )
    planner_client = _FakePlannerClient(
        [
            _resp("r1", _computer_call("c1", _type_enter("write notes.txt hello"))),
            _resp("r2", _report_done("d1", "Created notes.txt.")),
        ]
    )
    app = create_app(
        settings,
        pet=pet,
        transcriber=transcriber,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: OpenAIPlanner(
            planner_client, model="gpt-test", timeout_seconds=5
        ),
        desktop_factory=lambda req, st: SimDesktop(),
    )
    wavs = [_wav(200, amp=0.4) for _ in range(3)]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    planner="openai",
                    desktop="sim",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                assert code == 0 and loop.tasks_handled == 1
                return (await http.get("/v1/tasks")).json()["tasks"]

    tasks = asyncio.run(scenario())
    assert [task["goal"] for task in tasks] == ["create notes.txt with hello"]
    assert (
        tasks[0]["status"] == "completed"
        and tasks[0]["verification"]["status"] == "verified"
    )
    assert any("-> listening for the command" in line for line in lines)
    assert any(line.startswith("Done (verified):") for line in lines)


def test_voice_loop_surfaces_task_creation_errors():
    settings = Settings(companion_url=None, openai_api_key=None)
    pet = RecordingPet()
    transcriber = FakeTranscriber("Zoro open notepad")
    suggester = FakeCriteriaSuggester([])  # nothing verifiable -> 400 criteria_required

    class _DummyPlanner:
        pass

    app = create_app(
        settings,
        pet=pet,
        transcriber=transcriber,
        criteria_suggester=suggester,
        planner_factory=lambda req, driver, st: _DummyPlanner(),
        desktop_factory=lambda req, st: SimDesktop(),
    )
    lines: list[str] = []
    captures = 0

    async def record():
        nonlocal captures
        captures += 1
        if captures > 1:
            raise asyncio.CancelledError  # stop the loop like Ctrl+C would
        return _wav(200, amp=0.4)

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:7790"
            ) as http:
                loop = VoiceLoop(
                    brain_url="http://127.0.0.1:7790",
                    companion_url="",
                    wake="zoro",
                    once=False,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    planner="openai",
                    desktop="sim",
                )
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(loop.run(), timeout=10)
                assert loop.tasks_handled == 0
                return (await http.get("/v1/tasks")).json()["tasks"]

    tasks = asyncio.run(scenario())
    assert tasks == []
    assert any("Could not start that task" in line for line in lines)
    assert any("No verifiable success criteria" in line for line in lines)
    # No task was created, so the orchestrator never animates the pet; the loop's own
    # "oops" cue goes to the companion client (covered below with a mock transport).
    assert pet.calls == []


def test_voice_loop_sends_oops_pet_cue_when_task_creation_fails():
    pet_requests: list[dict] = []

    def pet_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/pet/react"
        pet_requests.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "applied": True})

    def brain_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/voice/transcribe":
            return httpx.Response(200, json={"transcript": "Zoro open notepad"})
        if request.url.path == "/v1/tasks" and request.method == "POST":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error": "criteria_required",
                    "message": "No verifiable success criteria could be derived for this goal.",
                },
            )
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    lines: list[str] = []

    async def scenario():
        brain = httpx.AsyncClient(
            transport=httpx.MockTransport(brain_handler),
            base_url="http://127.0.0.1:7790",
        )
        pet_client = httpx.AsyncClient(
            transport=httpx.MockTransport(pet_handler), base_url="http://pet.test"
        )
        async with brain, pet_client:
            loop = VoiceLoop(
                brain_url="http://127.0.0.1:7790",
                companion_url="http://pet.test",
                wake="zoro",
                once=True,
                client=brain,
                pet_client=pet_client,
                record=lambda: _wav(150, amp=0.3),
                printer=lines.append,
                poll_interval=0.01,
                max_questions=1,
            )
            return await loop._cycle()  # noqa: SLF001

    assert asyncio.run(scenario()) is False
    assert len(pet_requests) == 1
    cue = pet_requests[0]
    assert cue["animation"] == "oops"
    assert cue["duration_ms"] == 5000 and cue["priority"] == 2
    assert "No verifiable success criteria" in cue["speech"]
    assert any("Could not start that task" in line for line in lines)


# ======================================================================================
# Offline wake word + push-to-talk modes
# ======================================================================================


class _FakeWakeListener:
    """Minimal WakeWordListener stub: returns scripted transcripts, then None."""

    def __init__(self, transcripts: list[str]) -> None:
        self._transcripts = list(transcripts)
        self.heard = 0

    async def hear(self) -> str | None:
        self.heard += 1
        return self._transcripts.pop(0) if self._transcripts else None

    async def aclose(self) -> None:
        return None


def test_voice_loop_hear_uses_offline_listener_and_never_touches_mic():
    listener = _FakeWakeListener(["zoro make a file"])
    mic_touched: list[bool] = []

    async def record():
        mic_touched.append(True)
        return _wav(100, amp=0.3)

    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=record,
        wake_listener=listener,
        printer=lambda message: None,
    )
    result = asyncio.run(loop._hear())
    assert result == "zoro make a file"
    assert listener.heard == 1
    # Offline mode bypasses the microphone + the brain's STT endpoint entirely.
    assert mic_touched == []


def test_voice_loop_cycle_offline_listener_applies_wake_word():
    listener = _FakeWakeListener(["zoro create notes"])
    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=lambda: None,
        wake="zoro",
        wake_listener=listener,
        printer=lambda message: None,
    )
    created: list[str] = []

    async def fake_create_task(goal):
        created.append(goal)
        return {"id": "t1", "goal": goal}

    async def fake_follow(task_id):
        return None

    loop._create_task = fake_create_task  # type: ignore[method-assign]
    loop._follow = fake_follow  # type: ignore[method-assign]
    handled = asyncio.run(loop._cycle())
    assert handled is True
    # match_wake strips the wake word; the remaining command becomes the goal.
    assert created == ["create notes"]
    assert loop.tasks_handled == 1


def test_voice_loop_wait_for_ptt_fires_when_trigger_returns_true():
    polls = {"n": 0}

    def trigger() -> bool:
        polls["n"] += 1
        return polls["n"] >= 3  # fires on the third poll

    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=lambda: None,
        ptt=True,
        ptt_trigger=trigger,
        poll_interval=0.001,
        printer=lambda message: None,
    )
    assert asyncio.run(loop._wait_for_ptt()) is True
    assert polls["n"] >= 3


def test_voice_loop_wait_for_ptt_without_trigger_stays_idle():
    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=lambda: None,
        ptt=True,
        ptt_trigger=None,
        poll_interval=0.001,
        printer=lambda message: None,
    )
    # No trigger source: idle (False) rather than crash.
    assert asyncio.run(loop._wait_for_ptt()) is False


def test_voice_loop_ptt_cycle_treats_whole_utterance_as_command():
    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=lambda: None,
        ptt=True,
        ptt_trigger=lambda: True,
        printer=lambda message: None,
    )
    created: list[str] = []

    async def fake_hear():
        return "create notes file please"

    async def fake_create_task(goal):
        created.append(goal)
        return {"id": "t1", "goal": goal}

    async def fake_follow(task_id):
        return None

    loop._hear = fake_hear  # type: ignore[method-assign]
    loop._create_task = fake_create_task  # type: ignore[method-assign]
    loop._follow = fake_follow  # type: ignore[method-assign]
    handled = asyncio.run(loop._ptt_cycle())
    assert handled is True
    # Push-to-talk: the ENTIRE transcript is the goal - no wake word required.
    assert created == ["create notes file please"]
    assert loop.tasks_handled == 1
