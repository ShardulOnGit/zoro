"""Client for the Zoro companion (the desktop pet) at ``POST /v1/pet/react``.

The pet is strictly best-effort: a missing or paused companion must never stall or fail a
task, so every call is short-timed, swallows transport errors, and reports success as a bool.
"""

from __future__ import annotations

from typing import Protocol

import httpx

MAX_SPEECH_CHARS = 240
MIN_DURATION_MS = 100
MAX_DURATION_MS = 600_000


def clamp_speech(speech: str | None) -> str | None:
    """Fit a speech line into the companion contract (<= 240 chars) without cutting mid-word."""
    if speech is None:
        return None
    text = " ".join(speech.split())
    if not text:
        return None
    if len(text) <= MAX_SPEECH_CHARS:
        return text
    cut = text[: MAX_SPEECH_CHARS - 3].rstrip()
    if " " in cut and len(cut) > MAX_SPEECH_CHARS // 2:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "..."


class PetClient(Protocol):
    async def react(
        self,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> bool: ...

    async def aclose(self) -> None: ...


class NullPet:
    """No-op pet used when no companion is configured."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def react(
        self,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> bool:
        self.calls.append(
            {
                "animation": animation,
                "speech": clamp_speech(speech),
                "duration_ms": duration_ms,
                "priority": priority,
            }
        )
        return False

    async def aclose(self) -> None:
        return None


class CompanionPet:
    """HTTP client for the companion's ``POST /v1/pet/react`` endpoint."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 1.5,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._timeout = timeout
        self._client = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(
                    connect=0.3, read=self._timeout, write=self._timeout, pool=0.3
                ),
            )
        return self._client

    async def react(
        self,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> bool:
        payload: dict[str, object] = {"animation": animation}
        line = clamp_speech(speech)
        if line:
            payload["speech"] = line
        if duration_ms is not None:
            payload["duration_ms"] = max(
                MIN_DURATION_MS, min(MAX_DURATION_MS, int(duration_ms))
            )
        if priority is not None:
            payload["priority"] = max(0, min(3, int(priority)))
        try:
            response = await self._get_client().post("/v1/pet/react", json=payload)
            if response.status_code != 200:
                return False
            body = response.json()
            return bool(body.get("applied"))
        except Exception:  # noqa: BLE001 - the pet must never break the agent
            return False

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001
                pass
        self._client = None
