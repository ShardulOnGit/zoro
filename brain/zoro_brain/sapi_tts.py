"""Local text-to-speech using Windows SAPI (``System.Speech.Synthesis`` via COM).

No cloud call and no API key are involved: Windows speaks locally through the
default audio device. Safe to import and instantiate on any machine - when SAPI
is unavailable the speaker silently degrades to a no-op so the voice loop can
still run (output falls back to the console printer).

``speak`` is fire-and-forget: each utterance is spoken on a daemon thread so the
calling (async) event loop is never blocked.
"""

from __future__ import annotations

import threading


class Speaker:
    """Speak text aloud with the Windows SAPI default voice.

    ``speak`` never raises: SAPI errors are caught and swallowed so a missing or
    broken audio device never crashes the voice loop.
    """

    def __init__(self) -> None:
        self._available = self._probe()

    @staticmethod
    def _probe() -> bool:
        try:
            import win32com.client  # type: ignore[import-not-found]

            win32com.client.Dispatch("SAPI.SpVoice")
            return True
        except Exception:  # pragma: no cover - depends on the host machine
            return False

    @property
    def available(self) -> bool:
        return self._available

    def speak(self, text: str) -> None:
        """Speak ``text`` aloud (best effort, never raises, never blocks).

        A no-op when the speaker is unavailable: there is no point spawning a
        background thread that can only fail, and doing so would import the real
        COM stack (``pythoncom`` / ``win32com``) off-thread for nothing.
        """
        if not text or not self._available:
            return

        def _speak() -> None:
            # SAPI SpVoice is a single-threaded-apartment COM object: initialize
            # COM on this thread, create and use the voice here so cross-apartment
            # calls just work.
            try:
                import pythoncom  # type: ignore[import-not-found]
                import win32com.client  # type: ignore[import-not-found]

                pythoncom.CoInitialize()
                try:
                    voice = win32com.client.Dispatch("SAPI.SpVoice")
                    try:
                        voice.Rate = 0
                    except Exception:  # pragma: no cover - depends on the SAPI voice
                        pass
                    voice.Speak(str(text))
                finally:
                    pythoncom.CoUninitialize()
            except Exception:  # pragma: no cover - depends on the host machine
                pass

        thread = threading.Thread(target=_speak, daemon=True)
        thread.start()
