"""Offline wake-word listener tests: no microphone, no subprocess, no API key.

Covers the pure helpers (script builder, line parser), the availability probe,
the unavailable listener, the factory contract, and ``WindowsSpeechListener.hear``
driven through a monkeypatched async-generator subprocess runner.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from zoro_brain import wake_word
from zoro_brain.wake_word import (
    LocalSpeechError,
    UnavailableWakeWordListener,
    WindowsSpeechListener,
    build_powershell_script,
    create_local_listener,
    is_local_speech_available,
    parse_heard_line,
)


class FakeListener:
    """Minimal :class:`wake_word.WakeWordListener` stub for interface tests."""

    def __init__(self, transcript: str | None) -> None:
        self.transcript = transcript
        self.closed = False
        self.calls = 0

    async def hear(self) -> str | None:
        self.calls += 1
        return self.transcript

    async def aclose(self) -> None:
        self.closed = True


# ---- UnavailableWakeWordListener ------------------------------------------------------


def test_unavailable_listener_hear_raises_and_aclose_is_noop() -> None:
    listener = UnavailableWakeWordListener()

    async def scenario() -> None:
        with pytest.raises(LocalSpeechError):
            await listener.hear()
        assert await listener.aclose() is None

    asyncio.run(scenario())


# ---- Availability probe ----------------------------------------------------------------


def test_availability_probe_returns_bool_and_never_raises() -> None:
    assert isinstance(is_local_speech_available(), bool)

    def exploding_probe() -> bool:
        raise RuntimeError("probe exploded")

    # Monkeypatching the internal probe must not let the exception escape.
    original = wake_word._probe_recognizers
    wake_word._probe_recognizers = exploding_probe  # type: ignore[assignment]
    try:
        assert is_local_speech_available() is False
    finally:
        wake_word._probe_recognizers = original  # type: ignore[assignment]


# ---- Pure helpers ---------------------------------------------------------------------


def test_build_powershell_script_contains_grammar_and_language() -> None:
    script = build_powershell_script("zoro", ["zorro"], "en-US")
    assert script.strip()
    assert "SpeechRecognitionEngine" in script
    assert "zoro" in script
    assert "zorro" in script
    assert "en-US" in script


def test_build_powershell_script_without_language_omits_culture() -> None:
    script = build_powershell_script("zoro", ["zorro"], None)
    assert "SpeechRecognitionEngine" in script
    assert "en-US" not in script


def test_parse_heard_line_cleans_and_rejects_blank() -> None:
    assert parse_heard_line("  zoro create notes  ") == "zoro create notes"
    assert parse_heard_line("zoro\topen  github") == "zoro open github"
    assert parse_heard_line("") is None
    assert parse_heard_line("   \t  ") is None
    assert parse_heard_line("\n") is None


# ---- Listener + match_wake integration contract ---------------------------------------


def test_fake_listener_transcript_flows_through_match_wake() -> None:
    from zoro_brain.voice import match_wake

    listener = FakeListener("zoro create notes")
    transcript = asyncio.run(listener.hear())
    assert transcript == "zoro create notes"
    assert match_wake(transcript, "zoro") == "create notes"
    # A transcript without the wake word yields no command (loop ignores it).
    assert match_wake("open the browser", "zoro") is None
    asyncio.run(listener.aclose())
    assert listener.closed is True


# ---- Factory --------------------------------------------------------------------------


def test_create_local_listener_returns_a_listener_without_raising() -> None:
    listener = create_local_listener(wake="zoro")
    assert isinstance(listener, (WindowsSpeechListener, UnavailableWakeWordListener))
    assert callable(listener.hear)
    assert callable(listener.aclose)
    asyncio.run(listener.aclose())


def test_windows_listener_aliases_come_from_voice_table() -> None:
    listener = WindowsSpeechListener(wake="zoro")
    assert "zoro" in listener._aliases
    assert "zorro" in listener._aliases


# ---- WindowsSpeechListener.hear with a fake subprocess runner -------------------------


def _install_fake_runner(
    listener: WindowsSpeechListener,
    script_lines: list[str] | None = None,
    *,
    error: BaseException | None = None,
    hang: bool = False,
) -> dict[str, int]:
    """Replace ``listener._run_powershell`` with a fake async generator."""
    calls = {"count": 0}

    async def fake_runner(script: str) -> AsyncIterator[str]:
        calls["count"] += 1
        assert "SpeechRecognitionEngine" in script
        if hang:
            await asyncio.sleep(30)  # cancelled by the hear() timeout
        if error is not None:
            raise error
        for line in script_lines or []:
            yield line

    listener._run_powershell = fake_runner  # type: ignore[method-assign]
    return calls


def test_windows_listener_hear_returns_first_wake_transcript() -> None:
    listener = WindowsSpeechListener(wake="zoro", timeout_seconds=5.0)
    calls = _install_fake_runner(
        listener, ["um background noise", "zoro create notes", "zoro never reached"]
    )

    async def scenario() -> str | None:
        return await listener.hear()

    assert asyncio.run(scenario()) == "zoro create notes"
    assert calls["count"] == 1


def test_windows_listener_hear_returns_none_when_no_wake_heard() -> None:
    listener = WindowsSpeechListener(wake="zoro", timeout_seconds=5.0)
    _install_fake_runner(listener, ["just noise", "   ", "more noise"])

    async def scenario() -> str | None:
        return await listener.hear()

    assert asyncio.run(scenario()) is None


def test_windows_listener_hear_timeout_returns_none() -> None:
    listener = WindowsSpeechListener(wake="zoro", timeout_seconds=0.05)
    _install_fake_runner(listener, hang=True)

    async def scenario() -> str | None:
        return await listener.hear()

    assert asyncio.run(scenario()) is None


def test_windows_listener_hear_wraps_unexpected_runner_errors() -> None:
    listener = WindowsSpeechListener(wake="zoro", timeout_seconds=5.0)
    _install_fake_runner(listener, error=OSError("no microphone"))

    async def scenario() -> None:
        with pytest.raises(LocalSpeechError):
            await listener.hear()

    asyncio.run(scenario())


def test_windows_listener_hear_propagates_local_speech_error() -> None:
    listener = WindowsSpeechListener(wake="zoro", timeout_seconds=5.0)
    _install_fake_runner(listener, error=LocalSpeechError("PowerShell not found."))

    async def scenario() -> None:
        with pytest.raises(LocalSpeechError, match="PowerShell not found"):
            await listener.hear()

    asyncio.run(scenario())


def test_windows_listener_aclose_is_safe_without_process() -> None:
    listener = WindowsSpeechListener(wake="zoro")
    assert asyncio.run(listener.aclose()) is None
