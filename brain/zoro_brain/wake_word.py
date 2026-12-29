"""Offline wake word detection via Windows local speech recognition.

Zoro's voice loop normally transcribes the microphone through a cloud STT API
(which requires an API key). This module adds a keyless fallback: the wake word
and the command that follows it are recognized locally with Windows' built-in
speech engine (``System.Speech.Recognition`` driven from PowerShell), so
``--voice`` can work without any API key.

Structure (chosen so the logic is testable without a microphone):

- :func:`build_powershell_script` is a pure function producing the recognition
  script (wake word + aliases grammar plus dictation, one phrase per stdout line).
- :func:`parse_heard_line` cleans one stdout line into a transcript (or ``None``).
- :class:`WindowsSpeechListener` runs the script as a subprocess and returns the
  first wake-word utterance it hears. Its subprocess runner
  (:meth:`WindowsSpeechListener._run_powershell`) is an async generator that
  tests can swap out.
- :func:`is_local_speech_available` / :func:`create_local_listener` probe the
  machine and never raise; when recognition is missing the caller receives an
  :class:`UnavailableWakeWordListener` whose ``hear`` raises
  :class:`LocalSpeechError`.

``voice`` is imported lazily (inside functions) so there is zero chance of an
import cycle, and nothing risky (sounddevice / win32com / openai) is imported
at module import time.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Protocol

__all__ = [
    "LocalSpeechError",
    "WakeWordListener",
    "UnavailableWakeWordListener",
    "WindowsSpeechListener",
    "is_local_speech_available",
    "create_local_listener",
    "build_powershell_script",
    "parse_heard_line",
]


class LocalSpeechError(RuntimeError):
    """Local (offline) speech recognition is unavailable or failed."""


class WakeWordListener(Protocol):
    """Produces a local transcript of one spoken utterance, with no API key."""

    async def hear(self) -> str | None:
        """Return the locally-recognized transcript of one utterance, or None
        if nothing was heard / silence. Never raises for 'no speech'."""
        ...

    async def aclose(self) -> None: ...


class UnavailableWakeWordListener:
    """Returned when local speech recognition is not available on this machine.

    ``hear`` raises :class:`LocalSpeechError` with a clear message so callers
    get an actionable error instead of silent failure; ``aclose`` is a no-op.
    """

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or (
            "Windows local speech recognition (System.Speech) is not available "
            "on this machine."
        )

    async def hear(self) -> str | None:
        raise LocalSpeechError(self.reason)

    async def aclose(self) -> None:
        return None


# ======================================================================================
# Availability probe (fast, never raises - safe to call on startup)
# ======================================================================================

_SPEECH_RECOGNIZER_KEY = r"SOFTWARE\Microsoft\Shared Tools\Speech Recognizers"


def _probe_recognizers() -> bool:
    """Best-effort check that Windows desktop speech recognition looks usable.

    Enumerates installed SAPI recognizers from the registry and falls back to
    checking for the .NET ``System.Speech`` assembly on disk. May be replaced in
    tests; :func:`is_local_speech_available` guarantees a bool regardless.
    """
    if sys.platform != "win32":
        return False
    try:
        import winreg  # lazy: Windows-only stdlib module

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SPEECH_RECOGNIZER_KEY) as key:
            index = 0
            while True:
                try:
                    winreg.EnumKey(key, index)
                except OSError:
                    break
                index += 1
            if index > 0:
                return True
    except Exception:  # noqa: BLE001 - the probe must never raise
        pass
    try:
        import glob

        windir = os.environ.get("WINDIR") or r"C:\Windows"
        pattern = os.path.join(
            windir,
            "Microsoft.NET",
            "assembly",
            "GAC_MSIL",
            "System.Speech",
            "v4.0_*",
            "System.Speech.dll",
        )
        return bool(glob.glob(pattern))
    except Exception:  # noqa: BLE001
        return False


def is_local_speech_available() -> bool:
    """True when Windows desktop speech recognition looks usable.

    Must NOT raise and must be fast (it may be called on startup): any probe
    failure is reported as ``False``.
    """
    try:
        return bool(_probe_recognizers())
    except Exception:  # noqa: BLE001
        return False


# ======================================================================================
# Pure helpers (unit-testable without PowerShell)
# ======================================================================================


def _ps_quote(text: str) -> str:
    """Quote ``text`` as a PowerShell single-quoted string literal."""
    return "'" + text.replace("'", "''") + "'"


def build_powershell_script(wake: str, aliases: list[str], language: str | None) -> str:
    """Build the PowerShell script that runs local speech recognition.

    The script creates a ``System.Speech.Recognition.SpeechRecognitionEngine``
    with a grammar holding the wake word and its aliases (case-insensitive by
    default) plus free dictation so the command after the wake word is heard
    too. Every recognized phrase is printed to stdout as one line until the
    process is killed.
    """
    phrases: list[str] = []
    for phrase in [wake, *(aliases or [])]:
        cleaned = " ".join((phrase or "").split())
        if cleaned and cleaned not in phrases:
            phrases.append(cleaned)
    phrases_literal = ", ".join(_ps_quote(phrase) for phrase in phrases) or "''"
    language = (language or "").strip()
    if language:
        engine_line = (
            "$engine = New-Object "
            f"System.Speech.Recognition.SpeechRecognitionEngine({_ps_quote(language)})"
        )
    else:
        engine_line = (
            "$engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine"
        )
    return f"""$ErrorActionPreference = 'Stop'
try {{
    Add-Type -AssemblyName System.Speech
    {engine_line}
    $builder = New-Object System.Speech.Recognition.GrammarBuilder
    foreach ($phrase in @({phrases_literal})) {{
        $null = $builder.Append($phrase)
    }}
    $null = $builder.Append((New-Object System.Speech.Recognition.DictationGrammar))
    $grammar = New-Object System.Speech.Recognition.Grammar($builder)
    $engine.LoadGrammar($grammar)
    $engine.SetInputToDefaultAudioDevice()
    while ($true) {{
        $result = $engine.Recognize()
        if ($null -ne $result) {{
            Write-Output $result.Text
        }}
    }}
}} catch {{
    Write-Error $_
    exit 1
}}
"""


def parse_heard_line(line: str) -> str | None:
    """Clean one stdout line into a transcript; ``None`` for blank/junk lines."""
    cleaned = " ".join((line or "").split())
    return cleaned or None


def _wake_aliases(wake: str) -> list[str]:
    """Wake-word aliases for ``wake`` (lazy import: the alias table lives in voice)."""
    try:
        from .voice import _WAKE_ALIASES, _WORD_RE  # lazy: zero cycle risk
    except Exception:  # noqa: BLE001 - fall back to the raw wake word
        fallback = (wake or "").strip()
        return [fallback] if fallback else []
    words = [word.lower() for word in _WORD_RE.findall(wake or "")]
    if not words:
        fallback = (wake or "").strip()
        return [fallback] if fallback else []
    ordered: list[str] = []
    for alias in (words[0], *_WAKE_ALIASES.get(words[0], ())):
        if alias and alias not in ordered:
            ordered.append(alias)
    return ordered


# ======================================================================================
# The real listener
# ======================================================================================


class WindowsSpeechListener:
    """Detect the wake word with Windows local speech recognition (no API key).

    Each :meth:`hear` run spawns a PowerShell subprocess running the recognition
    script and returns the first recognized line that contains a wake-word
    variant (the raw transcript - the voice loop applies :func:`match_wake`).
    ``None`` means nothing was heard within ``timeout_seconds``. Subprocess and
    recognition failures raise :class:`LocalSpeechError`.
    """

    def __init__(
        self,
        *,
        wake: str = "zoro",
        language: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.wake = wake
        self.language = language
        self.timeout_seconds = float(timeout_seconds)
        self._aliases = _wake_aliases(wake)
        self._process: asyncio.subprocess.Process | None = None

    async def hear(self) -> str | None:
        from .voice import match_wake  # lazy: zero cycle risk

        script = build_powershell_script(self.wake, self._aliases, self.language)

        async def _scan() -> str | None:
            runner = self._run_powershell(script)
            try:
                async for raw in runner:
                    cleaned = parse_heard_line(raw)
                    if cleaned is None:
                        continue
                    if match_wake(cleaned, self.wake) is not None:
                        return cleaned
                return None
            finally:
                with contextlib.suppress(Exception):
                    await runner.aclose()

        try:
            return await asyncio.wait_for(_scan(), timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return None
        except LocalSpeechError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LocalSpeechError(
                f"Local speech recognition failed: {type(exc).__name__}: {exc}"
            ) from exc

    async def aclose(self) -> None:
        process = self._process
        self._process = None
        if process is not None and process.returncode is None:
            with contextlib.suppress(Exception):
                process.terminate()

    async def _run_powershell(self, script: str) -> AsyncIterator[str]:
        """Spawn PowerShell and yield each recognized phrase line.

        The subprocess is always terminated when this generator finishes, is
        closed early, or is cancelled. Tests may replace this coroutine on the
        instance with a fake async generator.
        """
        exe = shutil.which("powershell") or shutil.which("pwsh")
        if not exe:
            raise LocalSpeechError(
                "PowerShell was not found on PATH; local speech recognition "
                "cannot start."
            )
        process = await asyncio.create_subprocess_exec(
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._process = process
        try:
            stdout = process.stdout
            if stdout is None:  # pragma: no cover - defensive
                raise LocalSpeechError("Speech recognition subprocess had no stdout.")
            while True:
                raw = await stdout.readline()
                if not raw:
                    break
                yield raw.decode("utf-8", "replace").rstrip("\r\n")
            code = await process.wait()
            if code not in (0, None):
                detail = ""
                if process.stderr is not None:
                    try:
                        stderr_bytes = await asyncio.wait_for(
                            process.stderr.read(), timeout=2.0
                        )
                        detail = stderr_bytes.decode("utf-8", "replace").strip()
                    except Exception:  # noqa: BLE001
                        detail = ""
                suffix = f": {detail[:300]}" if detail else "."
                raise LocalSpeechError(
                    f"Local speech recognition exited with code {code}{suffix}"
                )
        finally:
            self._process = None
            if process.returncode is None:
                with contextlib.suppress(Exception):
                    process.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(process.wait(), timeout=2.0)


def create_local_listener(
    *,
    wake: str = "zoro",
    language: str | None = None,
    timeout_seconds: float = 15.0,
) -> WakeWordListener:
    """Build a Windows local-speech listener, or an UnavailableWakeWordListener
    when local recognition is not available. Never raises."""
    try:
        if not is_local_speech_available():
            return UnavailableWakeWordListener()
        return WindowsSpeechListener(
            wake=wake, language=language, timeout_seconds=timeout_seconds
        )
    except Exception:  # noqa: BLE001 - the factory must never raise
        return UnavailableWakeWordListener()
