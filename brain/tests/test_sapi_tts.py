"""SAPI TTS tests: Speaker degrades gracefully and speaks without blocking,
using a fake win32com so no audio device is needed."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace

from zoro_brain.sapi_tts import Speaker


class FakeVoice:
    def __init__(self) -> None:
        self.spoken: list[str] = []
        self.rate: int | None = None

    def Speak(self, text: str, flags: int = 0) -> None:
        self.spoken.append(str(text))

    def __setattr__(self, name: str, value: object) -> None:
        if name == "Rate":
            object.__setattr__(self, "rate", int(value))
        else:
            object.__setattr__(self, name, value)


class FakeWin32:
    def __init__(self, voice: FakeVoice | None = None, fail: bool = False) -> None:
        self.voice = voice or FakeVoice()
        self.fail = fail
        self.dispatch_calls = 0

    def Dispatch(self, progid: str) -> FakeVoice:
        self.dispatch_calls += 1
        if self.fail:
            raise RuntimeError("SAPI unavailable")
        return self.voice


def _install_fake(monkeypatch, fake: FakeWin32) -> None:
    """Make ``import win32com.client`` inside speak() return our fake.

    ``pythoncom`` is faked too so the speak thread performs no real COM
    initialization: a real ``CoInitialize`` can be slow or contend for the COM
    apartment under full-suite load, which made the fire-and-forget assertion
    flaky. With both faked, the thread body is fast and deterministic.
    """
    pkg = SimpleNamespace()
    pkg.client = fake
    monkeypatch.setitem(sys.modules, "win32com", pkg)
    monkeypatch.setitem(sys.modules, "win32com.client", fake)
    monkeypatch.setitem(
        sys.modules,
        "pythoncom",
        SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None),
    )


def _wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def test_speaker_speaks(monkeypatch) -> None:
    voice = FakeVoice()
    _install_fake(monkeypatch, FakeWin32(voice))

    speaker = Speaker()
    assert speaker.available is True
    speaker.speak("hello zoro")

    assert _wait_for(lambda: voice.spoken == ["hello zoro"])
    assert voice.rate == 0


def test_speaker_degrades_when_sapi_fails(monkeypatch) -> None:
    _install_fake(monkeypatch, FakeWin32(fail=True))
    speaker = Speaker()
    assert speaker.available is False
    # Never raises, even when SAPI is broken.
    speaker.speak("this should not crash")


def test_speaker_degrades_when_win32com_missing(monkeypatch) -> None:
    import builtins

    original_import = builtins.__import__

    def selective_import(name, *args, **kwargs):
        if name == "win32com" or name == "win32com.client":
            raise ImportError("no win32com")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", selective_import)
    # Also clear any cached modules so the import is re-attempted.
    monkeypatch.delitem(sys.modules, "win32com.client", raising=False)
    monkeypatch.delitem(sys.modules, "win32com", raising=False)

    speaker = Speaker()
    assert speaker.available is False
    speaker.speak("still fine")


def test_speak_is_fire_and_forget(monkeypatch) -> None:
    voice = FakeVoice()
    _install_fake(monkeypatch, FakeWin32(voice))

    speaker = Speaker()

    # Core fire-and-forget contract: speak() never blocks. It hands each utterance
    # to its own daemon thread and returns immediately (empty text is a no-op).
    started = time.monotonic()
    speaker.speak("first")
    speaker.speak("second")
    speaker.speak("")
    assert time.monotonic() - started < 1.0, "speak() blocked instead of returning"

    # The two non-empty utterances are dispatched on those daemon threads. One
    # thread per call means completion ORDER is not deterministic, so wait for both
    # (membership, not sequence). The threads do only fake work and finish in
    # milliseconds; the generous timeout merely absorbs transient thread contention
    # when the whole suite is running.
    assert _wait_for(lambda: set(voice.spoken) == {"first", "second"}, timeout=15.0)
    assert set(voice.spoken) == {"first", "second"}


# ---- VoiceLoop integration --------------------------------------------------------


def test_voice_loop_says_via_speaker(monkeypatch) -> None:
    from zoro_brain.voice import VoiceLoop

    voice = FakeVoice()
    _install_fake(monkeypatch, FakeWin32(voice))
    speaker = Speaker()
    assert speaker.available is True

    loop = VoiceLoop(
        brain_url="http://127.0.0.1:7790",
        record=lambda: None,
        printer=lambda message: None,
        speaker=speaker,
    )
    loop._say("speak me")  # type: ignore[attr-defined]

    assert _wait_for(lambda: voice.spoken == ["speak me"])
